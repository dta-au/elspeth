"""Tests for composer MCP session persistence."""

from __future__ import annotations

import json
import multiprocessing
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from elspeth.composer_mcp.session import (
    CorruptSessionFileError,
    InvalidSessionIdError,
    SessionManager,
    SessionNotFoundError,
    SessionToken,
    StaleSessionVersionError,
    fcntl_module,
)
from elspeth.contracts.hashing import declared_json
from elspeth.web.composer.state import NodeSpec, SourceSpec


def _race_session_save(
    scratch_dir: str,
    session_id: str,
    candidate_name: str,
    ready: object,
    results: object,
) -> None:
    """Load a base, rendezvous with the peer, then attempt one CAS save."""
    try:
        manager = SessionManager(Path(scratch_dir))
        checkout = manager.checkout(session_id)
        candidate = checkout.state.with_metadata({"name": candidate_name})
        ready.wait(timeout=60)  # type: ignore[attr-defined]
        manager.save_if_current(session_id, candidate, expected_token=checkout.token)
    except StaleSessionVersionError:
        results.put(("conflict", candidate_name))  # type: ignore[attr-defined]
    except Exception as exc:
        results.put(("error", f"{type(exc).__name__}: {exc}"))  # type: ignore[attr-defined]
    else:
        results.put(("saved", candidate_name))  # type: ignore[attr-defined]


class TestSessionManager:
    @pytest.fixture()
    def scratch_dir(self, tmp_path: Path) -> Path:
        return tmp_path / "scratch"

    @pytest.fixture()
    def manager(self, scratch_dir: Path) -> SessionManager:
        return SessionManager(scratch_dir)

    def test_new_session_returns_empty_state(self, manager: SessionManager) -> None:
        session_id, state = manager.new_session()
        assert session_id
        assert state.sources == {}
        assert state.nodes == ()
        assert state.edges == ()
        assert state.outputs == ()
        assert state.version == 1

    def test_new_session_with_name(self, manager: SessionManager) -> None:
        _session_id, state = manager.new_session(name="my-pipeline")
        assert state.metadata.name == "my-pipeline"

    def test_save_and_load_round_trip(self, manager: SessionManager) -> None:
        session_id, state = manager.new_session()
        source = SourceSpec(
            plugin="csv",
            on_success="source_out",
            options={"path": "data/input.csv"},
            on_validation_failure="discard",
        )
        state = state.with_source(source)
        manager.save(session_id, state)
        loaded = manager.load(session_id)
        # with_source() stores under the default named root "source" in the
        # multi-source `sources` map (the singular `source` attribute is deleted).
        assert loaded.sources["source"] is not None
        assert loaded.sources["source"].plugin == "csv"
        assert loaded.sources["source"].on_success == "source_out"
        assert loaded.version == state.version

    def test_queue_node_round_trips_without_migration(self, manager: SessionManager) -> None:
        """A canonical structural queue node persists and reloads verbatim
        through composer MCP session storage (elspeth-a5b86149d4)."""
        session_id, state = manager.new_session()
        queue = NodeSpec(
            id="inbound",
            node_type="queue",
            plugin=None,
            input="inbound",
            on_success=None,
            on_error=None,
            options={"description": "Orders and refunds interleave here"},
            condition=None,
            routes=None,
            fork_to=None,
            branches=None,
            policy=None,
            merge=None,
        )
        state = state.with_node(queue)
        manager.save(session_id, state)
        loaded = manager.load(session_id)
        reloaded = next(n for n in loaded.nodes if n.id == "inbound")
        assert reloaded.node_type == "queue"
        assert reloaded.input == "inbound"
        assert reloaded.plugin is None
        assert reloaded.on_success is None
        assert dict(reloaded.options) == {"description": "Orders and refunds interleave here"}

    def test_load_nonexistent_raises(self, manager: SessionManager) -> None:
        # 12 lowercase hex — valid shape, just not on disk. The shape check
        # runs at the _session_path chokepoint, so a malformed id would
        # raise InvalidSessionIdError before we can test missing-file
        # behaviour; a valid-shape id exercises the file-existence path.
        missing = "0" * 12
        with pytest.raises(SessionNotFoundError, match=missing):
            manager.load(missing)

    def test_delete_nonexistent_before_scratch_exists_raises_session_not_found(self, manager: SessionManager) -> None:
        missing = "0" * 12
        with pytest.raises(SessionNotFoundError, match=missing):
            manager.delete(missing)

    def test_list_sessions_empty(self, manager: SessionManager) -> None:
        assert manager.list_sessions() == []

    def test_list_sessions_after_save(self, manager: SessionManager) -> None:
        sid1, s1 = manager.new_session(name="first")
        manager.save(sid1, s1)
        sid2, s2 = manager.new_session(name="second")
        manager.save(sid2, s2)
        sessions = manager.list_sessions()
        assert len(sessions) == 2
        names = {s["name"] for s in sessions}
        assert names == {"first", "second"}

    def test_save_creates_scratch_dir(self, tmp_path: Path) -> None:
        scratch = tmp_path / "nonexistent" / "scratch"
        manager = SessionManager(scratch)
        sid, state = manager.new_session()
        manager.save(sid, state)
        assert scratch.exists()

    def test_delete_session(self, manager: SessionManager) -> None:
        sid, state = manager.new_session()
        manager.save(sid, state)
        manager.delete(sid)
        with pytest.raises(SessionNotFoundError):
            manager.load(sid)

    def test_delete_session_preserves_events_sidecar(self, manager: SessionManager, scratch_dir: Path) -> None:
        """Session deletion removes mutable state, not append-only audit evidence."""
        from elspeth.composer_mcp.audit import events_sidecar_path

        sid, state = manager.new_session()
        manager.save(sid, state)
        sidecar = events_sidecar_path(scratch_dir, sid)
        sidecar.write_text('{"tool_name":"save_session"}\n', encoding="utf-8")
        manager.delete(sid)
        with pytest.raises(SessionNotFoundError):
            manager.load(sid)
        assert sidecar.read_text(encoding="utf-8") == '{"tool_name":"save_session"}\n'

    def test_saved_file_is_valid_json(self, manager: SessionManager, scratch_dir: Path) -> None:
        sid, state = manager.new_session(name="json-check")
        manager.save(sid, state)
        files = list(scratch_dir.glob("*.json"))
        assert len(files) == 1
        data = json.loads(files[0].read_text())
        assert data["metadata"]["name"] == "json-check"

    def test_save_rejects_stale_version_and_preserves_newer_state(self, manager: SessionManager) -> None:
        sid, original = manager.new_session(name="original")
        manager.save(sid, original)
        checkout = manager.checkout(sid)
        newer = original.with_metadata({"name": "newer"})
        saved = manager.save_if_current(sid, newer, expected_token=checkout.token)

        with pytest.raises(StaleSessionVersionError, match="stale") as refusal:
            manager.save_if_current(sid, original, expected_token=saved.token)
        assert f"incoming version {original.version}, on-disk version {newer.version}" in str(refusal.value)

        loaded = manager.load(sid)
        assert loaded.metadata.name == "newer"
        assert loaded.version == newer.version

    def test_divergent_saves_from_same_base_allow_exactly_one_winner(
        self,
        scratch_dir: Path,
    ) -> None:
        creator = SessionManager(scratch_dir)
        sid, original = creator.new_session(name="original")
        creator.save(sid, original)

        first_manager = SessionManager(scratch_dir)
        second_manager = SessionManager(scratch_dir)
        first_checkout = first_manager.checkout(sid)
        second_checkout = second_manager.checkout(sid)
        first_candidate = first_checkout.state.with_metadata({"name": "first"})
        second_candidate = second_checkout.state.with_metadata({"name": "second"})
        ready = threading.Barrier(2)

        def save_candidate(manager: SessionManager, candidate_name: str, expected_token: SessionToken) -> tuple[str, str]:
            candidate = first_candidate if candidate_name == "first" else second_candidate
            ready.wait(timeout=60)
            try:
                manager.save_if_current(sid, candidate, expected_token=expected_token)
            except StaleSessionVersionError:
                return "conflict", candidate_name
            return "saved", candidate_name

        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = [
                future.result(timeout=90)
                for future in (
                    executor.submit(save_candidate, first_manager, "first", first_checkout.token),
                    executor.submit(save_candidate, second_manager, "second", second_checkout.token),
                )
            ]

        assert sorted(status for status, _name in outcomes) == ["conflict", "saved"]
        winner = next(name for status, name in outcomes if status == "saved")
        reloaded = SessionManager(scratch_dir).load(sid)
        assert reloaded.metadata.name == winner
        assert reloaded.version == original.version + 1

    def test_same_manager_divergent_branch_preserves_first_winner(
        self,
        scratch_dir: Path,
    ) -> None:
        manager = SessionManager(scratch_dir)
        sid, original = manager.new_session(name="original")
        manager.save(sid, original)
        checkout = manager.checkout(sid)
        winner = checkout.state.with_metadata({"name": "winner"})
        stale_branch = checkout.state.with_metadata({"name": "stale-branch"})

        manager.save_if_current(sid, winner, expected_token=checkout.token)
        with pytest.raises(StaleSessionVersionError) as refusal:
            manager.save_if_current(sid, stale_branch, expected_token=checkout.token)
        assert stale_branch.version == winner.version
        assert f"both copies are version {winner.version} but their contents differ" in str(refusal.value)

        assert SessionManager(scratch_dir).load(sid) == winner

    @pytest.mark.skipif(fcntl_module is None, reason="cross-process session CAS requires fcntl.flock")
    def test_divergent_saves_from_same_base_allow_one_cross_process_winner(
        self,
        scratch_dir: Path,
    ) -> None:
        creator = SessionManager(scratch_dir)
        sid, original = creator.new_session(name="original")
        path = creator.save(sid, original)

        context = multiprocessing.get_context("spawn")
        ready = context.Barrier(3)
        results = context.Queue()
        processes = [
            context.Process(
                target=_race_session_save,
                args=(str(scratch_dir), sid, candidate_name, ready, results),
            )
            for candidate_name in ("first-process", "second-process")
        ]

        try:
            for process in processes:
                process.start()
            ready.wait(timeout=60)
            for process in processes:
                process.join(timeout=60)

            assert all(not process.is_alive() for process in processes)
            assert [process.exitcode for process in processes] == [0, 0]
            outcomes = [results.get(timeout=60) for _process in processes]
        finally:
            for process in processes:
                if process.is_alive():
                    process.terminate()
                process.join(timeout=5)
            results.close()
            results.join_thread()

        assert sorted(status for status, _name in outcomes) == ["conflict", "saved"]
        winner = next(name for status, name in outcomes if status == "saved")
        reloaded = SessionManager(scratch_dir).load(sid)
        assert reloaded.metadata.name == winner
        assert reloaded.version == original.version + 1
        assert path.read_bytes() == declared_json(reloaded.to_dict()).encode("utf-8")

    def test_identical_stale_resave_is_noop_and_refreshes_cas_token(
        self,
        scratch_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        creator = SessionManager(scratch_dir)
        sid, original = creator.new_session(name="original")
        creator.save(sid, original)

        first_manager = SessionManager(scratch_dir)
        second_manager = SessionManager(scratch_dir)
        first_checkout = first_manager.checkout(sid)
        second_checkout = second_manager.checkout(sid)
        first_candidate = first_checkout.state.with_metadata({"name": "identical"})
        second_candidate = second_checkout.state.with_metadata({"name": "identical"})
        first_manager.save_if_current(sid, first_candidate, expected_token=first_checkout.token)

        atomic_writes: list[bytes] = []
        original_atomic_write = second_manager._atomic_write

        def recording_atomic_write(path: Path, serialized: bytes) -> None:
            atomic_writes.append(serialized)
            original_atomic_write(path, serialized)

        monkeypatch.setattr(second_manager, "_atomic_write", recording_atomic_write)

        idempotent = second_manager.save_if_current(sid, second_candidate, expected_token=second_checkout.token)
        assert atomic_writes == []

        next_candidate = second_candidate.with_metadata({"name": "after-idempotent"})
        second_manager.save_if_current(sid, next_candidate, expected_token=idempotent.token)
        assert len(atomic_writes) == 1
        assert SessionManager(scratch_dir).load(sid) == next_candidate

    def test_missing_token_identical_resave_is_noop_and_refreshes_cas_token(
        self,
        scratch_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        creator = SessionManager(scratch_dir)
        sid, original = creator.new_session(name="original")
        creator.save(sid, original)

        untracked_manager = SessionManager(scratch_dir)
        atomic_writes: list[bytes] = []
        original_atomic_write = untracked_manager._atomic_write

        def recording_atomic_write(path: Path, serialized: bytes) -> None:
            atomic_writes.append(serialized)
            original_atomic_write(path, serialized)

        monkeypatch.setattr(untracked_manager, "_atomic_write", recording_atomic_write)

        idempotent = untracked_manager.save_if_current(sid, original, expected_token=None)
        assert atomic_writes == []

        candidate = original.with_metadata({"name": "after-idempotent"})
        untracked_manager.save_if_current(sid, candidate, expected_token=idempotent.token)
        assert len(atomic_writes) == 1
        assert SessionManager(scratch_dir).load(sid) == candidate

    def test_save_without_base_token_rejects_divergent_existing_session(
        self,
        scratch_dir: Path,
    ) -> None:
        creator = SessionManager(scratch_dir)
        sid, original = creator.new_session(name="original")
        creator.save(sid, original)

        untracked_manager = SessionManager(scratch_dir)
        divergent = original.with_metadata({"name": "untracked"})

        with pytest.raises(StaleSessionVersionError):
            untracked_manager.save(sid, divergent)

        assert SessionManager(scratch_dir).load(sid) == original

    def test_failed_replace_does_not_refresh_token_and_retry_can_succeed(
        self,
        scratch_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        creator = SessionManager(scratch_dir)
        sid, original = creator.new_session(name="before")
        creator.save(sid, original)

        manager = SessionManager(scratch_dir)
        checkout = manager.checkout(sid)
        candidate = checkout.state.with_metadata({"name": "after"})

        with monkeypatch.context() as replace_failure:

            def fail_replace(_self: Path, _target: Path) -> None:
                raise OSError("replace failed")

            replace_failure.setattr(Path, "replace", fail_replace)
            with pytest.raises(OSError, match="replace failed"):
                manager.save_if_current(sid, candidate, expected_token=checkout.token)

        manager.save_if_current(sid, candidate, expected_token=checkout.token)
        assert SessionManager(scratch_dir).load(sid) == candidate

    def test_corrupt_file_save_failure_preserves_bytes_and_previous_token(
        self,
        scratch_dir: Path,
    ) -> None:
        creator = SessionManager(scratch_dir)
        sid, original = creator.new_session(name="before")
        path = creator.save(sid, original)

        manager = SessionManager(scratch_dir)
        checkout = manager.checkout(sid)
        candidate = checkout.state.with_metadata({"name": "after"})
        original_bytes = path.read_bytes()
        corrupt_bytes = b"{not valid JSON"
        path.write_bytes(corrupt_bytes)

        with pytest.raises(CorruptSessionFileError):
            manager.save_if_current(sid, candidate, expected_token=checkout.token)
        assert path.read_bytes() == corrupt_bytes

        path.write_bytes(original_bytes)
        manager.save_if_current(sid, candidate, expected_token=checkout.token)
        assert SessionManager(scratch_dir).load(sid) == candidate

    @pytest.mark.parametrize("encoding", ["utf-16", "utf-32", "utf-8-sig"])
    def test_non_strict_utf8_session_is_corrupt_and_preserves_checkout(
        self,
        scratch_dir: Path,
        encoding: str,
    ) -> None:
        creator = SessionManager(scratch_dir)
        sid, original = creator.new_session(name="before")
        path = creator.save(sid, original)

        manager = SessionManager(scratch_dir)
        checkout = manager.checkout(sid)
        candidate = checkout.state.with_metadata({"name": "after"})
        original_bytes = path.read_bytes()
        non_utf8_bytes = json.dumps(original.to_dict(), sort_keys=True).encode(encoding)
        path.write_bytes(non_utf8_bytes)

        with pytest.raises(CorruptSessionFileError):
            manager.save_if_current(sid, candidate, expected_token=checkout.token)
        assert path.read_bytes() == non_utf8_bytes

        path.write_bytes(original_bytes)
        manager.save_if_current(sid, candidate, expected_token=checkout.token)
        assert SessionManager(scratch_dir).load(sid) == candidate

    def test_delete_invalidates_checkout_but_tokenless_create_can_recreate(
        self,
        scratch_dir: Path,
    ) -> None:
        manager = SessionManager(scratch_dir)
        sid, state = manager.new_session(name="recreated")
        manager.save(sid, state)
        checkout = manager.checkout(sid)

        manager.delete(sid)
        with pytest.raises(StaleSessionVersionError) as refusal:
            manager.save_if_current(sid, state, expected_token=checkout.token)
        assert f"incoming version {state.version}, no saved session (on-disk version 0)" in str(refusal.value)
        assert "Reload" not in str(refusal.value)
        manager.save(sid, state)

        assert SessionManager(scratch_dir).load(sid) == state

    def test_save_pre_replace_failure_preserves_prior_file(
        self,
        manager: SessionManager,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        sid, original = manager.new_session(name="before")
        manager.save(sid, original)
        checkout = manager.checkout(sid)
        updated = original.with_metadata({"name": "after"})

        def fail_replace(_self: Path, _target: Path) -> None:
            raise OSError("replace failed")

        monkeypatch.setattr(Path, "replace", fail_replace)

        with pytest.raises(OSError, match="replace failed"):
            manager.save_if_current(sid, updated, expected_token=checkout.token)

        loaded = manager.load(sid)
        assert loaded.metadata.name == "before"
        assert loaded.version == original.version

    def test_list_sessions_skips_invalid_filename_even_with_valid_payload(
        self,
        manager: SessionManager,
        scratch_dir: Path,
    ) -> None:
        sid, state = manager.new_session(name="canonical")
        manager.save(sid, state)
        scratch_dir.mkdir(parents=True, exist_ok=True)
        (scratch_dir / "legacy.backup.json").write_text(json.dumps(state.to_dict()))

        sessions = manager.list_sessions()

        assert {session["session_id"] for session in sessions} == {sid}

    def test_list_sessions_skips_valid_shape_filename_with_malformed_json(
        self,
        manager: SessionManager,
        scratch_dir: Path,
    ) -> None:
        sid, state = manager.new_session(name="canonical")
        manager.save(sid, state)
        scratch_dir.mkdir(parents=True, exist_ok=True)
        (scratch_dir / "000000000000.json").write_text("{not valid json")

        sessions = manager.list_sessions()

        assert {session["session_id"] for session in sessions} == {sid}

    def test_list_sessions_skips_valid_shape_filename_missing_required_fields(
        self,
        manager: SessionManager,
        scratch_dir: Path,
    ) -> None:
        sid, state = manager.new_session(name="canonical")
        manager.save(sid, state)
        scratch_dir.mkdir(parents=True, exist_ok=True)
        (scratch_dir / "111111111111.json").write_text(
            json.dumps(
                {
                    "metadata": {},
                    "source": None,
                    "nodes": [],
                    "edges": [],
                    "outputs": [],
                }
            )
        )

        sessions = manager.list_sessions()

        assert {session["session_id"] for session in sessions} == {sid}


class TestSessionIdValidation:
    """Tier-3 boundary guards: session_id comes from LLM-controlled MCP args.

    The MCP server passes ``arguments["session_id"]`` straight through to
    ``SessionManager``. Without validation at this boundary, an attacker can
    supply absolute paths or traversal sequences to coerce ``_session_path``
    into arbitrary filesystem targets — a CWE-22 path traversal. These tests
    fix the contract: any session_id that did not come from ``new_session``
    (which emits ``uuid.uuid4().hex[:12]``) is rejected outright.
    """

    @pytest.fixture()
    def scratch_dir(self, tmp_path: Path) -> Path:
        return tmp_path / "scratch"

    @pytest.fixture()
    def manager(self, scratch_dir: Path) -> SessionManager:
        return SessionManager(scratch_dir)

    @pytest.mark.parametrize(
        "bad_id",
        [
            "",
            ".",
            "..",
            "../../../etc/passwd",
            "..\\..\\windows\\system32",
            "/etc/passwd",
            "/tmp/elspeth-pwn",
            "C:\\Windows\\System32\\config",
            "abc/def",
            "abc\\def",
            "abc def",
            "abcdef",  # 6 chars — too short
            "abcdef0123456",  # 13 chars — too long
            "ABCDEF012345",  # uppercase — new_session emits lowercase
            "abcdef01234g",  # non-hex char 'g'
            "abcdef01234.",  # trailing dot
            ".abcdef01234",  # leading dot
            "\x00bcdef01234",  # embedded NUL
            "abcdef01234\n",  # trailing newline
            # Fullwidth-hex homoglyphs (U+FF21..U+FF26, U+FF10..U+FF15) —
            # visually resemble "ABCDEF012345" but are not ASCII and must
            # be rejected by the regex.
            "\uff21\uff22\uff23\uff24\uff25\uff26\uff10\uff11\uff12\uff13\uff14\uff15",
        ],
    )
    def test_save_rejects_malformed_session_id(self, manager: SessionManager, bad_id: str) -> None:
        _sid, state = manager.new_session()
        with pytest.raises(InvalidSessionIdError):
            manager.save(bad_id, state)

    @pytest.mark.parametrize("bad_id", ["", "..", "/etc/passwd", "abc/def", "abcdef"])
    def test_load_rejects_malformed_session_id(self, manager: SessionManager, bad_id: str) -> None:
        with pytest.raises(InvalidSessionIdError):
            manager.load(bad_id)

    @pytest.mark.parametrize("bad_id", ["", "..", "/etc/passwd", "abc/def", "abcdef"])
    def test_delete_rejects_malformed_session_id(self, manager: SessionManager, bad_id: str) -> None:
        with pytest.raises(InvalidSessionIdError):
            manager.delete(bad_id)

    def test_invalid_session_id_error_is_value_error(self) -> None:
        """MCP server catches ValueError at server.py:375 and returns a
        clean isError response. Subclassing ValueError preserves that flow
        while giving tests a specific type to assert on.
        """
        assert issubclass(InvalidSessionIdError, ValueError)

    def test_save_with_absolute_path_does_not_write_outside_scratch(
        self,
        manager: SessionManager,
        scratch_dir: Path,
        tmp_path: Path,
    ) -> None:
        """Proof-of-exploit regression: a pre-fix attacker could write to any
        *.json path. Confirm the target stays untouched and the scratch dir
        has no new files (the write must fail before any filesystem action).
        """
        _sid, state = manager.new_session()
        sentinel = tmp_path / "sentinel"
        sentinel.write_text("original")
        # Absolute-path override: Path("scratch") / "/..." discards "scratch"
        malicious = str(sentinel)  # "/.../sentinel" → write target "/.../sentinel.json"
        with pytest.raises(InvalidSessionIdError):
            manager.save(malicious, state)
        assert sentinel.read_text() == "original"
        assert not (tmp_path / "sentinel.json").exists()
        # No scratch dir created from an attack attempt.
        assert not scratch_dir.exists() or list(scratch_dir.glob("*.json")) == []

    def test_delete_with_traversal_does_not_remove_external_file(
        self,
        manager: SessionManager,
        tmp_path: Path,
    ) -> None:
        """Delete primitive must be neutralised — the target file survives."""
        target = tmp_path / "keepme.json"
        target.write_text('{"keep": true}')
        with pytest.raises(InvalidSessionIdError):
            manager.delete(str(target.with_suffix("")))
        assert target.exists()

    def test_load_with_traversal_does_not_read_external_file(
        self,
        manager: SessionManager,
        tmp_path: Path,
    ) -> None:
        """Read primitive must be neutralised — no filesystem access occurs.
        In particular, no JSONDecodeError should surface (that would confirm
        we at least opened the file), and no SessionNotFoundError either
        (that would confirm we checked existence). The validator short-
        circuits before any I/O.
        """
        secret = tmp_path / "secret.json"
        secret.write_text("not-json-content-that-would-leak-via-decode-error")
        with pytest.raises(InvalidSessionIdError):
            manager.load(str(secret.with_suffix("")))

    def test_new_session_id_always_passes_validator(self, manager: SessionManager) -> None:
        """Invariant: the shape enforced by the validator matches what
        new_session emits. If the generator format ever changes, this test
        fails and forces the validator to be updated alongside.
        """
        allowlist = re.compile(r"^[a-f0-9]{12}$")
        for _ in range(64):
            session_id, _state = manager.new_session()
            assert allowlist.match(session_id), f"new_session emitted {session_id!r} — update _SESSION_ID_RE"

    def test_valid_session_id_still_works_after_validation(self, manager: SessionManager) -> None:
        """Regression: legitimate round-trips are unaffected by the guard."""
        sid, state = manager.new_session(name="roundtrip")
        manager.save(sid, state)
        loaded = manager.load(sid)
        assert loaded.metadata.name == "roundtrip"
        manager.delete(sid)
