"""One supervised local issuer and one independently observed request.

A trusted launcher gives only the reporting endpoint to its direct child,
then watches that live child. A permanent join precedes reporting. The
parent retains an OS process handle and accepts one kernel-attributed packet
on its private socket. Loss of either observation leaves recovery blocked.
No path accepts an external certificate or recovers across supervisor loss.
"""

from __future__ import annotations

import os
import select
import socket
import struct
from dataclasses import dataclass
from datetime import UTC
from pathlib import Path
from threading import current_thread
from types import TracebackType
from typing import Self, final
from uuid import uuid4

from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.payload_identity import PayloadBinding, PayloadLedgerError
from elspeth.core.payload_ledger import effects
from elspeth.core.payload_ledger.issuance import D17Proof, Issuance, VerifiedExecutorExit, VerifiedRequestDrain

_CREDENTIALS = struct.Struct("iII")
_PACKET_SIZE = 65


@dataclass(frozen=True, slots=True)
class _Target:
    binding: PayloadBinding
    activation_id: str
    mount: effects.MountObservation

    def packet(self, request: Issuance, *, sent: bool) -> bytes:
        """Bind a fixed-size report to the entire issued call and activation."""
        reservation = request.reservation
        epoch, member = reservation.epoch, reservation.member
        digest = stable_hash(
            (
                self.activation_id,
                self.binding.store_id,
                self.binding.namespace,
                self.binding.root_id,
                os.fsencode(self.binding.root).hex(),
                self.mount.filesystem,
                str(self.mount.mount_id),
                str(self.mount.device),
                str(self.mount.root_inode),
                epoch.epoch_id,
                epoch.executor_id,
                epoch.storage,
                member.work_id,
                member.sha256,
                str(member.incarnation),
                reservation.origin.value,
                reservation.original_receipt,
                reservation.original_hint,
                request.issuance_id,
                request.issued_at.astimezone(UTC).isoformat(),
                sent,
            )
        )
        return (b"R" if sent else b"U") + digest.encode("ascii")


@final
@dataclass(frozen=True, slots=True, repr=False)
class LocalReporter:
    """Child endpoint. The joined, original issuer supplies all request facts."""

    _target: _Target
    _sender: socket.socket

    def record(self, joined: effects.JoinedIssuer, issuance_id: str) -> bool:
        if type(joined) is not effects.JoinedIssuer or joined.epoch.binding != self._target.binding or joined.epoch.storage != "local":
            return False
        try:
            request = joined.request(issuance_id)
            if request is None or request.issuance.reservation.epoch != joined.epoch:
                return False
            issuer = joined._issuer
            if issuer._local is None or issuer._local.mount != self._target.mount:
                return False
            with effects._root(self._target.binding) as fd:
                effects._require_local(issuer._scope, fd, issuer._local)
            if request.sent:
                if request.outcome is None or request.outcome.issuance is not request.issuance:
                    return False
                request.outcome.require_definitive()
            else:
                issuer.certify_unsent(request.issuance).require_unsent()
            packet = self._target.packet(request.issuance, sent=request.sent)
            with self._sender:
                return self._sender.send(packet, socket.MSG_DONTWAIT) == len(packet)
        except (OSError, PayloadLedgerError):
            return False


@dataclass(frozen=True, slots=True, repr=False)
class _Child:
    descriptor: int
    pid: int
    start_ticks: int
    machine_id: str
    boot_id: str
    pid_namespace: int

    @classmethod
    def observe(cls, pid: int) -> Self:
        # Pin the incarnation before reading /proc. waitid confirms the same
        # unreaped direct child was still alive after the entire observation.
        descriptor = os.pidfd_open(pid)
        try:
            proc = Path("/proc") / str(pid)
            identity, separator, rest = (proc / "stat").read_bytes().rpartition(b") ")
            fields = rest.split()
            if not separator or identity.partition(b" (")[0] != str(pid).encode("ascii") or len(fields) < 20:
                raise PayloadLedgerError("Missing supervised process identity")
            child = cls(
                descriptor,
                pid,
                int(fields[19]),
                Path("/etc/machine-id").read_text(encoding="ascii").strip(),
                Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip(),
                (proc / "ns/pid").stat().st_ino,
            )
            if (
                int(fields[1]) != os.getpid()
                or child.pid_namespace != Path("/proc/self/ns/pid").stat().st_ino
                or (proc / "ns/mnt").stat().st_ino != Path("/proc/self/ns/mnt").stat().st_ino
                or os.waitid(os.P_PIDFD, descriptor, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
            ):
                raise PayloadLedgerError("Expected a live direct child in this local namespace")
            return child
        except BaseException:
            os.close(descriptor)
            raise

    def exited(self) -> bool:
        # Remains observable after a multiprocessing launcher reaps the child.
        poll = select.poll()
        poll.register(self.descriptor, select.POLLIN)
        return any(events & select.POLLIN for _, events in poll.poll(0))


@final
class LocalSupervisor:
    """Parent-owned, bounded verifier for one qualified local activation."""

    def __init__(self, *, binding: PayloadBinding, activation_id: str, mount: effects.MountObservation) -> None:
        if (
            type(binding) is not PayloadBinding
            or type(activation_id) is not str
            or not activation_id.strip()
            or len(activation_id) > 128
            or "\x00" in activation_id
            or type(mount) is not effects.MountObservation
            or mount.filesystem not in {"ext4", "xfs", "btrfs"}
        ):
            raise PayloadLedgerError("Expected a local payload supervisor activation")
        self._target = _Target(binding, activation_id, mount)
        self._original = self
        self._owner = os.getpid()
        self._thread = current_thread()
        self._child: _Child | None = None
        self._received = False
        self._packet: bytes | None = None
        self._proof: D17Proof | None = None
        self._receiver, sender = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self._receiver.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
        self._receiver.setblocking(False)
        self.reporter = LocalReporter(self._target, sender)

    def _active(self) -> bool:
        return self._original is self and self._owner == os.getpid() and self._thread is current_thread() and self._receiver.fileno() != -1

    def matches(self, *, binding: PayloadBinding, activation_id: str, mount: effects.MountObservation) -> bool:
        return self._active() and self._target == _Target(binding, activation_id, mount)

    def watch(self, pid: int) -> None:
        if not self._active() or self._child is not None or type(pid) is not int or pid <= 0:
            raise PayloadLedgerError("Expected a new supervised payload issuer")
        try:
            self._child = _Child.observe(pid)
        except (OSError, ValueError, OverflowError):
            raise PayloadLedgerError("Cannot observe a live local payload child") from None
        self.reporter._sender.close()

    def _receive(self, child: _Child) -> bytes | None:
        packet, ancillary, flags, _ = self._receiver.recvmsg(_PACKET_SIZE, socket.CMSG_SPACE(_CREDENTIALS.size))
        extra, credentials, extra_flags, _ = self._receiver.recvmsg(1, socket.CMSG_SPACE(_CREDENTIALS.size))
        if (
            flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC)
            or len(packet) != _PACKET_SIZE
            or ancillary != [(socket.SOL_SOCKET, socket.SCM_CREDENTIALS, _CREDENTIALS.pack(child.pid, os.getuid(), os.getgid()))]
            or extra
            or credentials
            or extra_flags
        ):
            return None
        return packet

    def proof_for(self, issuance: Issuance) -> D17Proof | None:
        """Never wait, including while a stopped issuer still owns its permit."""
        child = self._child
        if not self._active() or child is None or type(issuance) is not Issuance:
            return None
        if self._proof is not None:
            return self._proof if self._proof.drain.issuance == issuance else None
        epoch = issuance.reservation.epoch
        if epoch.binding != self._target.binding or epoch.storage != "local":
            return None
        try:
            if not child.exited():
                return None
            if not self._received:
                # Even a malformed or unreadable channel consumes this one
                # observation. A later lookup must never select a new packet.
                self._received = True
                self._packet = self._receive(child)
            packet = self._packet
            if packet is None or packet != self._target.packet(issuance, sent=packet[:1] == b"R"):
                return None
            death = VerifiedExecutorExit(
                epoch,
                "linux-pidfd",
                uuid4().hex,
                machine_id=child.machine_id,
                boot_id=child.boot_id,
                pid_namespace=child.pid_namespace,
                pid=child.pid,
                start_ticks=child.start_ticks,
                nonce=epoch.executor_id.partition("-")[2].partition("-")[0],
            )
            verifier = "joined-local-returned" if packet[:1] == b"R" else "joined-local-unsent"
            drain = VerifiedRequestDrain(issuance, verifier, death.receipt_id, packet[1:].decode("ascii"))
            self._proof = D17Proof(death, drain, uuid4().hex)
            return self._proof
        except (OSError, PayloadLedgerError):
            return None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None) -> None:
        if self._active():
            self._receiver.close()
            self.reporter._sender.close()
            if self._child is not None:
                os.close(self._child.descriptor)
