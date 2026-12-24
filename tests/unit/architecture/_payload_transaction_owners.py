"""Closed transaction routes for the payload ledger's own tables.

The Landscape gate retains its table, raw SQL, provisioning, business fence,
and retirement-mark checks. Ledger operations also have a different class
of callers. An acquisition uses a bounded transaction factory with an
authority callback. Purge, grant and staging decisions supply their own
durable openers. Verify each incoming route and every connection transfer,
including module-qualified calls and plain function imports.
"""

from __future__ import annotations

import ast
import hashlib
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from functools import lru_cache

from tests.unit.architecture import test_web_landscape_mutation_fencing as fence

type _Key = tuple[str, str]
type _Function = ast.FunctionDef | ast.AsyncFunctionDef

_PREFIX = "elspeth.core.payload_ledger."
_BUSINESS = "elspeth.core.landscape."
_BRIDGE = "runtime.RunPayloadPublication.publish_on"
_PRIOR = "runtime.RunPayloadPublication.require_prior_on"

# Each named operation accepts the existing transaction's conn. All its
# callees that may perform ledger writes are listed in lexical order. The
# leaves write directly. Keep the forwarding functions in the same graph.
_OPERATIONS: dict[str, tuple[str, ...]] = {
    "admission._promote": (),
    "admission.admit_run_on": ("authority.retire_staging_on", "admission._promote"),
    "arbitration._clear_on": (),
    "arbitration._reserve_on": (),
    "attempts._acquire_page": ("transitions.transition_digest", "attempts._link_quarantines"),
    "attempts._link_quarantines": (),
    "attempts.abort_on": ("attempts.end_attempt_protection_on", "protection.refresh_hints_on"),
    "attempts.claim_on": ("attempts._acquire_page",),
    "attempts.end_attempt_protection_on": (),
    "attempts.reap_on": (),
    "attempts.retire_holder_attempts_on": ("attempts.end_attempt_protection_on", "protection.refresh_hints_on"),
    "attempts.seal_on": ("transitions.transition_digest",),
    "authority.renew_staging_on": (),
    "authority.reserve_holder_on": (),
    "authority.retire_staging_on": ("attempts.retire_holder_attempts_on",),
    "closure._add_member": (),
    "closure._begin": ("closure._add_member",),
    "closure._discover": ("closure._discrepancy",) * 5
    + (
        "closure._add_member",
        "closure._move",
        "closure._move",
        "closure._gate",
        "closure._move",
        "closure._discrepancy",
    ),
    "closure._discrepancy": ("protection.quarantine_on",),
    "closure._gate": ("closure._discrepancy", "closure._inspect"),
    "closure._inspect": ("closure._discrepancy",),
    "closure._move": (),
    "closure._release_page": ("closure._move", "issuance.return_page_on", "closure._unassign_seed"),
    "closure._save": (),
    "closure._settle_edge": (),
    "closure._settle_edges": ("closure._settle_edge",),
    "closure._settle_obligations": (),
    "closure._settle_receipts": (),
    "closure._unassign_seed": (),
    "closure._verify": ("closure._discrepancy",) * 4 + ("closure._move", "closure._inspect", "closure._move"),
    "closure.admit_closure_on": ("closure.admit_page_on",),
    "closure.admit_page_on": (
        "closure._discrepancy",
        "closure._discrepancy",
        "closure._inspect",
        "closure._save",
        "issuance.reserve_on",
        "closure._save",
    ),
    "closure.advance_closure_on": ("closure._discover", "closure._verify", "closure._release_page", "closure._save"),
    "closure.begin_closure_on": ("closure._begin",),
    "closure.begin_reconcile_on": ("closure._begin",),
    "closure.finish_closure_on": (
        "closure._settle_edges",
        "closure._settle_obligations",
        "closure._settle_receipts",
        "closure._move",
        "closure._save",
        "closure._discrepancy",
        "closure._save",
    ),
    "closure.recover_closure_on": ("closure._save",),
    "closure.return_closure_on": ("issuance.return_page_on", "closure._unassign_seed", "closure._save"),
    "closure.withdraw_closure_on": ("closure._save",),
    "discrepancy._insert_event_on": (),
    "discrepancy._link_on": ("discrepancy._insert_event_on",),
    "discrepancy._original_on": ("discrepancy._insert_event_on",),
    "discrepancy.clear_quarantine_on": ("discrepancy._link_on",),
    "discrepancy.observe_on": ("discrepancy._original_on", "discrepancy._insert_event_on"),
    "discrepancy.record_discrepancy_on": ("discrepancy._original_on",),
    "discrepancy.record_repair_on": ("discrepancy._link_on",),
    "inline._record_on": ("inline._register_on", "publication.write_publications_on"),
    "inline._register_on": ("transitions.transition_digest",),
    "inline.record_on": ("inline._record_on", "inline._record_on"),
    "issuance._decision": (),
    "issuance._dispose": ("issuance._decision",),
    "issuance._new_permit": ("issuance._decision",),
    "issuance._record_outcome": ("issuance._dispose",),
    "issuance._return_member": ("issuance._decision",),
    "issuance._return_unissued": ("issuance._return_member",),
    "issuance.certify_unsent_on": ("issuance._dispose",),
    "issuance.close_epoch_on": ("issuance._return_unissued",),
    "issuance.issue_on": ("issuance._new_permit",),
    "issuance.open_epoch_on": (),
    "issuance.reserve_on": ("issuance._decision",),
    "issuance.return_page_on": ("issuance._return_member",),
    "issuance.retry_on": ("issuance._record_outcome", "issuance._new_permit"),
    "issuance.settle_on": ("issuance._record_outcome",),
    "issuance.transfer_on": ("issuance._dispose", "issuance._decision"),
    "pins._close": (),
    "pins._insert_pin_on": (),
    "pins._issue": ("pins._insert_pin_on",),
    "pins._release": (),
    "pins._renew_live_pin": (),
    "pins.accept_import_on": (),
    "pins.activate_share_on": ("publication.publish_on",),
    "pins.close_grant_on": ("pins._close",),
    "pins.expire_grant_on": ("pins._close",),
    "pins.expire_pin_on": ("pins._release",),
    "pins.issue_share_pin_on": ("pins._issue",),
    "pins.release_pin_on": ("pins._release",),
    "pins.store_drafted_pin_on": ("pins._insert_pin_on",),
    "protection.quarantine_on": ("discrepancy.record_discrepancy_on",),
    "protection.refresh_hints_on": ("transitions.transition_digest",),
    "publication._connect_on": (),
    "publication._insert_declarations_on": (),
    "publication._insert_headers_on": (),
    "publication._publish_on": ("publication._write_on",),
    "publication._write_on": ("publication._insert_headers_on", "publication._insert_declarations_on", "publication._connect_on"),
    "publication._write_staged_on": ("publication._insert_headers_on", "publication._insert_declarations_on"),
    "publication.publish_on": ("publication._publish_on",),
    "publication.publish_receipt_page_on": ("publication._publish_on",),
    "publication.store_staged_rows_on": ("publication._write_staged_on",),
    "publication.write_publications_on": ("publication._write_on",),
    "retirement._record_ownership": ("retirement._retire_claims",),
    "retirement._retire_claims": (),
    "retirement.retire_on": ("retirement._record_ownership", "protection.refresh_hints_on"),
    # An executing RUN records its staged attempts with the publications of a page, of which one publication is the
    # smallest. Every other authority, and an earlier publication of the page, takes the two-phase comparison.
    _BRIDGE: ("runtime.publish_page_on", "publication.publish_on"),
    # A retry that finds its publication keeps the attempt it staged for the comparison. It publishes nothing.
    _PRIOR: ("inline.record_on",),
    "runtime.publish_page_on": ("inline.record_on", "publication.publish_receipt_page_on"),
    "runtime.require_prior_page_on": ("inline.record_on",),
    "seat.invalidate_displaced_on": ("attempts.end_attempt_protection_on", "protection.refresh_hints_on"),
    "transitions.transition_digest": (),
}

# Each reviewed owner binds its opener, callback, connection, operation and
# confirmation in the same function. Pin only that executable function and
# check the resolved imports and transferred connection separately.
_OWNERS: dict[str, tuple[str, tuple[str, ...]]] = {
    "arbitration._window": ("9bad917845cc1d6509f5b527", ("arbitration._reserve_on", "arbitration._clear_on")),
    "cleanup.expire_source_pins": ("fab04347b9a94f446bb389f2", ("pins.expire_pin_on",)),
    "cleanup.expire_staging": ("9e0d1d8ae3c3131daa600637", ("authority.retire_staging_on",)),
    "cleanup.reap_invalidated": ("ed4471ed8f49b685390c8a20", ("attempts.reap_on",)),
    "effects.PayloadIssuer.__init__": ("059e0363736498e932c3a3d4", ("issuance.open_epoch_on",)),
    "effects.PayloadIssuer._record": ("fdba5814d3c6cc3364e5fb40", ("issuance.issue_on", "issuance.retry_on")),
    # A temp that no acquisition names: the decision commits before the unlink and the outcome after it.
    "effects.cleanup_orphan_temp": ("2574e59556b7217a6837b7f2", ("discrepancy._insert_event_on", "discrepancy._insert_event_on")),
    # A page retains admitted members. Close confirms their bounded return
    # on the fresh reader or leaves the corresponding authority unresolved.
    "executor._Batch._close": ("34d0aa20784c1a43eb7bce72", ("issuance.close_epoch_on",)),
    "executor._Batch._nominate_orphan": ("84a380a24d9ba832082738bf", ("closure.begin_reconcile_on",)),
    "executor._Batch._nominated": ("39df00a0a617abc76960e16f", ("closure.begin_closure_on",)),
    "executor._Batch._page": (
        "94f1a92bf621dfe8add6f085",
        ("closure.admit_page_on", "closure.finish_closure_on", "closure.advance_closure_on"),
    ),
    "executor._Batch._recover": ("6c11896c7408c77fd44ec20a", ("closure.recover_closure_on",)),
    "executor._Batch._retire_member": ("1dcbe3e6f4b92539fc240f2e", ("retirement.retire_on", "discrepancy.record_discrepancy_on")),
    # The two parts of a give-back. Each commits one page and reads it back.
    "executor._Batch._return_page": ("14460716b258777015a41ad6", ("closure.return_closure_on",)),
    "executor._Batch._start_withdrawal": ("82fc0a8fa8dda226af7cb90a", ("closure.withdraw_closure_on",)),
    "executor._Batch._settle": ("44448700a9ab4cdf5d82d369", ("issuance.settle_on", "issuance.certify_unsent_on")),
    # Unissued reservations move in the original decision. A prior issue
    # needs fresh supervision outside SQL followed by its own decision.
    "executor._Batch._transfer": ("89d6f28dc0817c0a28859320", ("issuance.transfer_on",)),
    "executor._Batch._takeover": ("d8e47c35605427a820ab6146", ("issuance.transfer_on",)),
    "grants.HeldShare.accept_import": ("f277000fb1c9e150176a193a", ("pins.accept_import_on",)),
    "grants.HeldShare.retrieve": ("0e93c3eb53b62e6162779e4a", ("discrepancy.observe_on",)),
    "grants.ShareGrants._release": ("aed951bf3ac485ae9dd2a6e6", ("pins.expire_pin_on", "pins.release_pin_on")),
    "grants.ShareGrants._retire": ("45c2d6687ef596058f1594e4", ("authority.retire_staging_on",)),
    "grants.ShareGrants.close": ("60e9e3aadfdf5ab13c8b4295", ("pins.expire_grant_on", "pins.close_grant_on")),
    "grants.ShareGrants.create": ("08ce8244a5a03d616f160033", ("authority.reserve_holder_on", "pins.activate_share_on")),
    "grants.ShareGrants.hold": ("37be7b5f33f36d2c2d0fe2dd", ("pins.issue_share_pin_on",)),
    # Staged attempts that must gain their claims before the owner publishes them register alone, under their own
    # authority, as one bounded repeat: the phase form of the store's three, proven by ``_phase_owner``.
    "inline._settle": ("9a67fb2bedfe17f0df1db887", ("inline._register_on",)),
    "inheritance.prepare_source_pin": (
        "b819fa74e32180ce98b2ef40",
        ("pins.store_drafted_pin_on", "authority.renew_staging_on"),
    ),
    "inheritance.release_source_pin": ("92648fe48b60855e586b442f", ("pins.release_pin_on",)),
    "rejections._save_refused": ("34cde7b9bcc2c7a078bb2fda", ("discrepancy._insert_event_on",)),
    "rejections._save_rejection": ("4dee675751eade2d6eb2b93d", ("discrepancy._insert_event_on",)),
    "runtime.RunPayloadContext.retire_staging": ("f0a2cb9cea251ea7d5bfe321", ("authority.retire_staging_on",)),
    "runtime.RunPayloadContext.stage": ("919038bfcf5e8aaaa0d8e68a", ("authority.reserve_holder_on",)),
    # The three phases of an acquisition, and the record of a refusal or of a
    # lost payload, are repeats after a wait. Each hands a local
    # body to ``durable_phase``, which opens the durable transaction itself;
    # ``_phase_owner`` proves that form. Their routes are unchanged.
    "store.LedgerStore._abort": ("e810114645a616fce7b590bf", ("discrepancy.observe_on", "attempts.abort_on")),
    "store.LedgerStore._claim": ("f08d659ef047ed615eccd553", ("attempts.claim_on",)),
    "store.LedgerStore._save_miss": ("26e8fd5db6fa588a6ca0c36f", ("discrepancy.observe_on",)),
    "store.LedgerStore._seal": ("4a2d36b4f848d40e35d46b4d", ("attempts.seal_on", "discrepancy.record_repair_on")),
}

# For these owners the statement binding depends on page order, repeated
# writes, an insert/update choice, or a helper called from a bounded loop.
# Bind the limit, input selection, same-connection savepoint, progress and
# row-count checks together. An extra loop elsewhere is still refused.
_PAGED = {
    "arbitration._reserve_on": "1104a905cb4ee0d65cdc89d3",
    "attempts._acquire_page": "8162aa6b1e223a6c49e9e929",
    "attempts._link_quarantines": "b5778bafa35b738092731f6a",
    "attempts.abort_on": "3ce277821e9dfc9d4d744656",
    "attempts.claim_on": "f256e891f6c7ca90ea0244b5",
    "attempts.end_attempt_protection_on": "12784606c4d1ee56c4c92cc2",
    "attempts.retire_holder_attempts_on": "8b117a913a4adb10063548bd",
    "attempts.seal_on": "b9dc517b119460059aa7fab6",
    "authority.reserve_holder_on": "00940f424a2016352763084f",
    "closure._discover": "ed98a65f629b50ea84b5b050",
    "inline._register_on": "6bc85e087e452388e0819501",
    "closure._release_page": "584b57e907cdaca93410d109",
    "closure._settle_edge": "374588c95ad89409cb1f1fb1",
    "closure._settle_edges": "fc0c291223e7ff7fb4c6ef3f",
    "closure._settle_obligations": "ef03d66d8338b728f08b97b5",
    "closure._settle_receipts": "4d67b8b4d5075e67a5e1c1a4",
    "closure.admit_page_on": "e0219f6c02547c06d22454d8",
    "closure.advance_closure_on": "ef5ba45b27a4439500b68e27",
    "closure.finish_closure_on": "ccfbb3e91abc02af51d4cdbb",
    "issuance.close_epoch_on": "66be4e91744f59b8a6c6644e",
    "issuance.return_page_on": "7169c28a9513ab2fa0f4651f",
    "pins.store_drafted_pin_on": "0c37928ab320cf958f4ff375",
    "pins._issue": "0fce9e53a62b66038d8d2e0f",
    "pins._release": "499fa00499e2d62110f24f69",
    "protection.refresh_hints_on": "24089a9a929765e013b25f78",
    "publication._connect_on": "f534e01f8fab85627db10a5c",
    "publication._publish_on": "3a3fc4629a38ec1aaf6999d0",
    "publication._write_on": "49d49526a2f66cddf75ed5bf",
    "runtime.publish_page_on": "f03e1611cd88e0a115222865",
    "runtime.require_prior_page_on": "099edcaf7c80549b807c4be1",
    "retirement._record_ownership": "3144db6e14d9dcc99eaac4d9",
    "retirement._retire_claims": "8baa616b7b4f1958c77c57cf",
    "seat.invalidate_displaced_on": "7073ff348a519535583bcb94",
    "publication._insert_declarations_on": "7ba273ddd523bdc925d670cf",
    "publication._insert_headers_on": "09c1a423694af9886f3d735a",
    "publication._write_staged_on": "24779731d835968806fafe57",
}

# These two connection-taking operations have no production caller.
# Their first caller requires an explicit incoming edge and its own proof.
_UNCALLED = {
    "closure.admit_closure_on": "d42fd65a2deb8edad69bc8b1",
    "discrepancy.clear_quarantine_on": "4c45fcd85c9104db822c32ca",
}

# Higher-order factories, before-binding callbacks, and authorization on
# the existing business transaction are part of the same decision.
_CALLBACKS = {
    "admission.admit_run_on": "928b6730f0c82915d2b8de7c",
    # The rows of a large pin and header are stored before the namespace is locked. These two decide under it.
    "pins.issue_drafted_pin_on": "ddf9abc9aa6815eab1298364",
    "publication.publish_staging_on": "8274fc58a8dfcc41285f80a4",
    _BRIDGE: "3e6a7a81871020f6090a048b",
    # Seal pages use the digest and incarnation of each locked acquisition.
    "attempts._coverage_on": "b7e45f2e29d61ba9851ef8cc",
    "attempts._member_evidence_on": "d7a2ce94a06d6b0933ecd40e",
    # 370aa6bc… -> the value below: one named member is asked for with two equalities, a page still with its pairs.
    "attempts._attempts_evidence_on": "96943a89055255ea8875125b",
    "attempts.require_seals_on": "11b8410f9a454f6b5bd19da4",
    # The rows of a pin and of a run header, packed outside the transaction. The owner of each table inserts and counts them.
    "bulk_rows.pack_rows": "7d20d7a987d14f9f0e2ff142",
    "bulk_rows.unpack": "e713e22d19bd32649cfd3db2",
    "pins.draft_source_pin": "1a394d89c90c1ae2c995991d",
    "pins._count_held_on": "41fbf57da7efe8254cd0b1fc",
    # Both nomination and the locked recheck exclude runs and admissions.
    "cleanup._expired": "3191dc2139f53d3cf797771d",
    "cleanup._unadmitted": "7cc978f8641a701502c9ea38",
    "cleanup._limit": "2b53083e3694407092d52fc0",
    "cleanup._Stage.identity": "6a23433aa5159df1edf50787",
    "cleanup._Stage.lock_on": "44b7f5597191660a68500f36",
    "cleanup._Stage.confirmed_on": "7059d61ffb625fd3501d5c84",
    "executor._Batch._confirm_transfer": "9cd7938ccee8705f67a6ea62",
    "executor._Batch._quarantine_on": "c54506118a6881ceb8f96a55",
    "grants.HeldShare._require_on": "5e6c4d8469a10109b4cacbc0",
    "grants.ShareGrants._decision": "354c3e3641b4093f4db1501e",
    "grants.ShareGrants._transaction": "3b0471cb674c6d924071f9aa",
    # The locked authority proof and the one read that decides every staged seal of a publication.
    # A publication without a payload leaves the digest and attempt reads out of that one read.
    "inline.decide_on": "fec5fead137b1baf2790a093",
    "inline.prove_on": "7f3fadbb877a598593066b06",
    "runtime.RunPayloadPublication._validated_on": "662e3502042c505740575ec7",
    _PRIOR: "a21478585608b949e5bfa4da",
    "runtime.RunPayloadPublication._require_active_on": "8936d10ec0691b795d191723",
    # One authority proof covers a page, so all of it comes from one writer.
    "runtime._derived": "4836740a4dc82f12e6492ee9",
    # A page is split only so that one read names a bounded number of payloads.
    "runtime._read_pages": "056a0d2d57f8c94f718960de",
    "runtime._decide_page_on": "e2dc8e9a96e36eb96a7d0251",
}

# These checks also renew what they have just proven, in the transaction of
# their caller. A renewal only moves the stored end of a live pin or staging
# reservation later, which the schema enforces, so it grants no new route to
# a write. Bind the complete check, with every renewal in it. The staging
# context and its store, which open those transactions, are pinned as a whole
# among the callback sources of the finalization gate.
_RENEWALS: dict[str, tuple[str, tuple[str, ...]]] = {
    "admission.renew_preparation_on": ("7fe02e4e5c041bd51ca8ab75", ("authority.renew_staging_on",)),
    "admission._check_manifest": ("2f63f3c97a52d58783471795", ("authority.renew_staging_on", "authority.renew_staging_on")),
    "pins._require_share_use": ("19ac37fa1ed6aa1a09a6de07", ("pins._renew_live_pin",)),
    "pins.require_source_pin_on": ("9638140ac4a71552cb8c8c3f", ("pins._renew_live_pin",)),
    "pins.require_source_pin_page_on": ("82f92e50dffc9abea014f168", ("pins._renew_live_pin",)),
    "store.LedgerStore._authorize": ("b79811842d6b285cc1713fe9", ("authority.renew_staging_on",)),
}

# Business callers remain subject to the Landscape gate. A method of the
# same name is not enough to confer a new route to a publication.
_FORWARD = {
    "data_flow.tokens._PreparedChild.publish_child_on": ("self.publication.publish_on",),
    "data_flow.tokens._require_prior_on": ("rebound.require_prior_on",),
    "data_flow.tokens.RowTokenRepository._reconcile_expansion_replay": ("_require_prior_on",),
    "data_flow.tokens.RowTokenRepository.insert_row_with_token_on": ("publication.publish_on",),
    "execution.calls._CallPublication.publish_on": ("publication.publish_on", "self.pages.publish_on"),
    "execution.calls.CallAuditRepository._insert_allocated_call": ("publication.publish_on",),
    "execution.calls.CallAuditRepository._update_call_refs_on": ("materialized.publication.publish_on",),
    "execution.node_payloads.RoutingPayload.publish_on": ("prepared.require_prior_on", "prepared.publish_on"),
    "execution.node_payloads.publish_fetch_on": ("prepared.publication.publish_on",),
    "execution.node_states.NodeStateRepository._completion_readback": ("publish_fetch_on",),
    "execution.node_states.NodeStateRepository._insert_or_load_routing_decision": ("payload.publish_on",) * 2,
    "execution.operation_payloads.OperationPayload.publish_on": ("self.publication.publish_on",),
    "execution.result_payloads.SinkPayloads.publish_on": ("runtime.require_prior_page_on", "runtime.publish_page_on"),
    "execution.sink_effect_reservation.SinkEffectReservation._reserve_pipeline_locked": ("payloads.publish_on",) * 3,
    "scheduler.leases.SchedulerLeaseRepository._rotate_expired_leases": ("self._payloads.publish_rotations_on",),
    "scheduler.payloads.SchedulerPayloads.publish_batch_on": ("self.publish_on",),
    "scheduler.payloads.SchedulerPayloads.publish_rotations_on": ("self.publish_on", "self.publish_batch_on"),
    "scheduler.payloads.SchedulerPayloads.publish_on": ("prepared.require_prior_on", "prepared.publish_on"),
    "scheduler.queue.SchedulerQueueRepository.enqueue_ready_claimed_on": ("self._payloads.publish_on",),
}
_FENCED = {
    "data_flow.tokens.RowTokenRepository.coalesce_tokens": (
        "_require_prior_on",
        "_require_prior_on",
        "proposed.publish_child_on",
        "effect_publication.publish_on",
    ),
    "data_flow.tokens.RowTokenRepository.fork_token": ("_require_prior_on", "proposed.publish_child_on"),
    "data_flow.tokens.RowTokenRepository.expand_token": (
        "self._reconcile_expansion_replay",
        "self._reconcile_expansion_replay",
        "proposed.publish_child_on",
    ),
    "data_flow.tokens.RowTokenRepository.collect_tokens": ("_require_prior_on", "proposed.publish_child_on"),
    "execution.operations.OperationRepository.begin_operation": ("prepared.publish_on",),
    "execution.operations.OperationRepository.complete_operation": ("prepared.publish_on",),
    "execution_repository.ExecutionRepository.complete_aggregation_result": ("publication.require_prior_on", "publication.publish_on"),
    "scheduler.barrier.BarrierJournalRepository.complete_barrier": ("self._payloads.publish_batch_on",),
    "scheduler.barrier.BarrierJournalRepository.adopt_blocked_barrier_item": ("self._payloads.publish_on",),
    "scheduler.dispositions.SchedulerDispositionRepository._transition": ("prepared.publish_on",),
    "scheduler.dispositions.SchedulerDispositionRepository._transition_with_ready_children": ("scoped.publish_on", "parent.publish_on"),
    "scheduler.leases.SchedulerLeaseRepository.claim_pending_sink": ("self._payloads.publish_on",),
    "scheduler.leases.SchedulerLeaseRepository.claim_ready": ("scoped.publish_on",),
    "scheduler.leases.SchedulerLeaseRepository.requeue_undecided_failed_work": ("self._payloads.publish_rotations_on",),
    "scheduler.queue.SchedulerQueueRepository.enqueue_ready": ("self._payloads.publish_on",),
    "scheduler.queue.SchedulerQueueRepository.ingest_quarantine_row_with_pending_sink": ("self._payloads.publish_on",),
}
_ESTABLISHMENT = {
    "run_lifecycle_repository.RunLifecycleRepository.begin_run": ("publication.store_staged_rows_on", "admission.admit_run_on"),
    "run_coordination_repository.RunCoordinationRepository.acquire_export_leadership": ("seat.invalidate_displaced_on",),
    "run_coordination_repository.RunCoordinationRepository.acquire_reconciliation_leadership": ("seat.invalidate_displaced_on",),
    "run_coordination_repository.RunCoordinationRepository.acquire_run_leadership": ("seat.invalidate_displaced_on",),
}


# A prior-publication check registers the retrying writer's staged attempts, so its callers are routes as well.
_BRIDGE_METHODS = {
    "publish_on",
    "publish_batch_on",
    "publish_child_on",
    "publish_rotations_on",
    "publish_fetch_on",
    "require_prior_on",
    "_require_prior_on",
    "_reconcile_expansion_replay",
}
# Module-level business relays, called by bare name.
_RELAYS = {
    "publish_fetch_on": (_BUSINESS + "execution.node_payloads.publish_fetch_on", "<unresolved fetch publication>"),
    "_require_prior_on": (_BUSINESS + "data_flow.tokens._require_prior_on", "<unresolved prior publication>"),
}
_EXTERNAL = _FORWARD | _FENCED | _ESTABLISHMENT
_CALLS = _OPERATIONS | {name: calls for name, (_, calls) in _OWNERS.items()}
_ROUTES = _CALLS | {name: calls for name, (_, calls) in _RENEWALS.items()} | _EXTERNAL
_SHAPES = _PAGED | _UNCALLED | _CALLBACKS | {name: digest for name, (digest, _) in (_OWNERS | _RENEWALS).items()}
_REVIEWED = _CALLS.keys() | _CALLBACKS.keys() | _RENEWALS.keys()
_REFERENCES = {_PREFIX + symbol: symbol for symbol in _OPERATIONS}
_TERMINALS = {name.rsplit(".", 1)[-1] for name in _OPERATIONS} | _BRIDGE_METHODS
_FACTORIES = {
    "partial": "functools.partial",
    "batched": "itertools.batched",
    "tuple_": "sqlalchemy.tuple_",
    "_coverage_on": _PREFIX + "attempts._coverage_on",
    "_member_evidence_on": _PREFIX + "attempts._member_evidence_on",
    "_attempts_evidence_on": _PREFIX + "attempts._attempts_evidence_on",
    "_expired": _PREFIX + "cleanup._expired",
    "_unadmitted": _PREFIX + "cleanup._unadmitted",
    "read_landscape_decision_time": _BUSINESS + "database_clock.read_landscape_decision_time",
    "verify_membership_fence": _BUSINESS + "run_coordination_repository.verify_membership_fence",
    "verify_and_extend_leader_fence": _BUSINESS + "run_coordination_repository.verify_and_extend_leader_fence",
    "require_no_active_transaction": _BUSINESS + "transaction_ownership.require_no_active_transaction",
    "resolve_run_authority_on": _PREFIX + "admission.resolve_run_authority_on",
    "require_authority_on": _PREFIX + "authority.require_authority_on",
    "require_seal_on": _PREFIX + "attempts.require_seal_on",
    "require_seals_on": _PREFIX + "attempts.require_seals_on",
    "lock_run_admission_on": _PREFIX + "authority.lock_run_admission_on",
    "recheck_payload_binding": _PREFIX + "binding.recheck_payload_binding",
    "durable_transaction": _PREFIX + "durability.durable_transaction",
    "start_transaction": _PREFIX + "arbitration.start_transaction",
    "durable_phase": _PREFIX + "durability.durable_phase",
    "durable_engine_transaction": _PREFIX + "durability.durable_engine_transaction",
    "_transaction": _PREFIX + "arbitration._transaction",
    "ArbitrationScope": _PREFIX + "arbitration.ArbitrationScope",
    "fenced_leader_transaction": _BUSINESS + "run_coordination_repository.fenced_leader_transaction",
}
_ENDS_TRANSACTION = {
    "begin",
    "begin_write",
    "commit",
    "close",
    "dispose",
    "invalidate",
    "rollback",
    "transaction",
    "_transaction",
    "durable_transaction",
    "durable_phase",
    "start_transaction",
    "write_connection",
    "read_only_connection",
}


def _ledger_key(symbol: str) -> _Key:
    module, _, name = symbol.partition(".")
    return (f"{fence._PAYLOAD_LEDGER_PREFIX}{module}.py", name)


def _canonical(path: str, symbol: str) -> str:
    module = path.removeprefix(fence._PAYLOAD_LEDGER_PREFIX).removeprefix(fence._LANDSCAPE_PREFIX)
    return f"{module.removesuffix('.py').replace('/', '.')}.{symbol}"


def _fingerprint(node: ast.AST) -> str:
    return hashlib.sha256(fence.stable_ast_dump(node).encode()).hexdigest()[:24]


def _is_connection(value: ast.AST) -> bool:
    return isinstance(value, ast.Name) and value.id == "conn"


def _forwards(call: ast.Call) -> bool:
    return (
        bool(call.args)
        and _is_connection(call.args[0])
        and not any(isinstance(arg, ast.Starred) for arg in call.args)
        and all(kw.arg not in (None, "conn") for kw in call.keywords)
    )


def _connection_parameter(function: _Function, resolver: fence._Resolver) -> bool:
    params = [arg for arg in (*function.args.posonlyargs, *function.args.args, *function.args.kwonlyargs) if arg.arg == "conn"]
    return (
        len(params) == 1
        and params[0].annotation is not None
        and resolver.qualified_name(params[0].annotation, use=params[0]) in {"sqlalchemy.Connection", "sqlalchemy.engine.Connection"}
        and not fence._parameter_rebound(function, "conn")
    )


def _operation_problem(symbol: str, function: _Function, resolver: fence._Resolver) -> str | None:
    if not _connection_parameter(function, resolver):
        return "missing or rebound Connection parameter"
    for part in fence._walk_same_scope(function):
        if isinstance(part, (ast.With, ast.AsyncWith)):
            for item in part.items:
                if not (
                    isinstance(item.context_expr, ast.Call)
                    and isinstance(item.context_expr.func, ast.Attribute)
                    and item.context_expr.func.attr in {"begin_nested", "execute"}
                    and _is_connection(item.context_expr.func.value)
                ):
                    return "unexpected nested transaction or context"
        if not isinstance(part, ast.Call):
            continue
        # The two exact reviewed bodies can unwind only the failed header
        # admission or the holder retry's own savepoint.
        if (symbol, fence._dotted_name(part.func)) in {
            ("admission.admit_run_on", "tx.rollback"),
            ("authority.reserve_holder_on", "savepoint.rollback"),
        }:
            continue
        if fence._call_name(part) in _ENDS_TRANSACTION:
            return "helper takes ownership of its caller's transaction"
        if fence._call_name(part) in {"scalar", "scalars"} and not part.args and not part.keywords:
            # A zero-argument Result projection executes no statement.
            continue
        if (
            isinstance(part.func, ast.Attribute)
            and part.func.attr in {"execute", "scalar", "scalars", "begin_nested"}
            and (not _is_connection(part.func.value) or fence._is_statically_dead(part, stop=function))
        ):
            return "statement or savepoint outside the helper connection"
    # Paged/branching owners are checked against their exact decision above.
    if symbol not in _PAGED:
        return fence._dml_execution_binding_violation(function, "conn")
    return None


def _factory_problem(function: _Function, resolver: fence._Resolver) -> str | None:
    for node in ast.walk(function):
        if isinstance(node, ast.Name) and node.id in _FACTORIES and isinstance(node.ctx, ast.Load):
            expected = _FACTORIES[node.id]
            if resolver.qualified_name(node, use=node) != expected or fence._trusted_qualified_name_is_mutated(
                expected, resolver=resolver, use=node
            ):
                return f"unexpected binding of {node.id}"
    return None


def _phase_owner(call: ast.Call, resolver: fence._Resolver) -> _Function | None:
    """Name the function whose bounded durable phase runs the local body that holds this call."""
    return fence._durable_phase_owner(fence._lexical_scope(call), resolver)


def _within_owner(symbol: str, function: _Function, call: ast.Call, resolver: fence._Resolver) -> bool:
    if symbol in _FENCED:
        contexts = fence._fenced_contexts(function)
        return (
            len(contexts) == 1
            and contexts[0].connection == "conn"
            and fence._is_descendant(call, contexts[0].owner)
            and not any(
                isinstance(node, ast.Name) and node.id == "conn" and isinstance(node.ctx, (ast.Store, ast.Del))
                for statement in contexts[0].owner.body
                for node in ast.walk(statement)
            )
            and (
                fence._function_fence_violation(function) is None
                if fence._is_expansion_owner(function, resolver)
                else contexts[0].fence in fence._FENCE_QUALIFIED_BY_SCOPE[fence._verb_authority_scope(resolver.unit.path, function.name)]
            )
        )
    if symbol in _FORWARD or symbol in _OPERATIONS or symbol in _RENEWALS:
        return True
    if _phase_owner(call, resolver) is function:
        # Only an acquisition of the store, the record of a refusal and the registration of a staged attempt repeat their phases.
        return symbol.startswith(("store.", "rejections.")) or symbol == "inline._settle"
    owners = [
        item.context_expr
        for ancestor in fence._ancestors(call)
        if isinstance(ancestor, ast.With)
        for item in ancestor.items
        if isinstance(item.context_expr, ast.Call)
        and isinstance(item.optional_vars, ast.Name)
        and item.optional_vars.id == "conn"
        and any(fence._is_descendant(call, statement) or statement is call for statement in ancestor.body)
    ]
    if len(owners) != 1:
        return False
    if symbol.startswith("grants."):
        return fence._dotted_name(owners[0].func) in {"self._decision", "self._service._decision"}
    expected = "_transaction" if symbol == "arbitration._window" else "durable_transaction"
    if symbol.startswith("run_coordination_repository."):
        expected = "durable_engine_transaction"
    return resolver.qualified_name(owners[0].func, use=owners[0]) == _FACTORIES[expected]


def _caller_target(node: ast.Name | ast.Attribute, resolver: fence._Resolver) -> str | None:
    qualified = resolver.qualified_name(node, use=node)
    if qualified in _REFERENCES:
        return _REFERENCES[qualified]
    if isinstance(node, ast.Attribute) and node.attr in _BRIDGE_METHODS:
        return fence._dotted_name(node) or "<unresolved publication>"
    if isinstance(node, ast.Name) and node.id in _RELAYS:
        expected, unresolved = _RELAYS[node.id]
        return node.id if qualified == expected else unresolved
    return None


def _shape_issue(symbol: str, fn: _Function, resolver: fence._Resolver, calls: list[tuple[ast.Call, str]]) -> str | None:
    expected = _ROUTES.get(symbol, ())
    actual = tuple(target for _, target in sorted(calls, key=lambda pair: (pair[0].lineno, pair[0].col_offset)))
    if actual != expected:
        return f"caller graph changed: {actual!r}, expected {expected!r}"
    if symbol in _SHAPES:
        if _fingerprint(fn) != _SHAPES[symbol]:
            return "reviewed transaction, callback or page changed"
        if problem := _factory_problem(fn, resolver):
            return problem
    if symbol in _OPERATIONS and (problem := _operation_problem(symbol, fn, resolver)):
        return problem
    if (symbol in _FORWARD or symbol in _RENEWALS) and not _connection_parameter(fn, resolver):
        return "a relay requires a fixed Connection parameter"
    for call, _ in calls:
        if fence._lexical_scope(call) is not fn and _phase_owner(call, resolver) is not fn:
            return f"unproven direct connection argument at {call.lineno}"
        if not _forwards(call) or fence._is_statically_dead(call, stop=fn):
            return f"unproven direct connection argument at {call.lineno}"
        if symbol in _OPERATIONS and symbol not in _PAGED and fence._has_repeating_ancestor(call, stop=fn):
            return f"unreviewed loop at {call.lineno}"
        if not _within_owner(symbol, fn, call, resolver):
            return f"not inside the owning transaction at {call.lineno}"
    return None


def _local_names(unit: fence.SourceUnit) -> frozenset[str]:
    if unit.path.startswith(fence._PAYLOAD_LEDGER_PREFIX):
        module = unit.path.removeprefix(fence._PAYLOAD_LEDGER_PREFIX).removesuffix(".py")
        return frozenset(name for name in _REVIEWED if name.partition(".")[0] == module)
    if unit.path.startswith(fence._LANDSCAPE_PREFIX):
        module = unit.path.removeprefix(fence._LANDSCAPE_PREFIX).removesuffix(".py").replace("/", ".")
        return frozenset(name for name in _EXTERNAL if name.startswith(module + "."))
    return frozenset()


def _page_problem(unit: fence.SourceUnit) -> str | None:
    module = unit.path.removeprefix(fence._PAYLOAD_LEDGER_PREFIX).removesuffix(".py")
    if module in {"attempts", "pins", "publication", "retirement", "seat"}:
        assignments = [
            node
            for node in ast.walk(unit.tree)
            if isinstance(node, ast.Name) and node.id == "_PAGE" and isinstance(node.ctx, (ast.Store, ast.Del))
        ]
        if len(assignments) != 1 or not any(
            isinstance(node, ast.Assign)
            and node.targets == assignments
            and isinstance(node.value, ast.Constant)
            and type(node.value.value) is int
            and node.value.value == 100
            for node in unit.tree.body
        ):
            return "ledger page bound changed"
    if module == "cleanup":
        resolver = fence._resolver_for_unit(unit)
        if any(
            isinstance(node, ast.Name) and node.id == "_PAGE" and resolver.qualified_name(node, use=node) != _PREFIX + "attempts._PAGE"
            for node in ast.walk(unit.tree)
        ):
            return "cleanup uses another page bound"
    if module == "closure":
        checks = [fn for fn in unit.tree.body if isinstance(fn, ast.FunctionDef) and fn.name == "_page"]
        if len(checks) != 1 or ast.unparse(checks[0]) != (
            "def _page(limit: int) -> None:\n"
            "    if type(limit) is not int or not 1 <= limit <= 100:\n"
            "        raise PayloadClosureError('Closure page size must be between 1 and 100')"
        ):
            return "closure page guard changed"
    return None


@lru_cache(maxsize=4096)
def _unit_problems(unit: fence.SourceUnit) -> tuple[str, ...]:
    """Resolve the whole production surface, including non-owners and callable escapes."""
    required = _local_names(unit)
    ledger = unit.path.startswith(fence._PAYLOAD_LEDGER_PREFIX)
    if ledger and (issue := _page_problem(unit)):
        return (issue,)
    if unit.path in {fence._PAYLOAD_ARBITRATION_PATH, fence._PAYLOAD_DURABILITY_PATH} and not fence._payload_transaction_calls(unit):
        return ("transaction factory or guarded settings changed",)
    definitions: dict[str, list[_Function]] = defaultdict(list)
    edges: dict[str, list[tuple[ast.Call, str]]] = defaultdict(list)
    problems: list[str] = []
    imports = {
        alias.asname
        for node in ast.walk(unit.tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
        if alias.name in _TERMINALS and alias.asname is not None
    }
    names = _TERMINALS | imports
    resolver = fence._resolver_for_unit(unit)
    permitted = {target for name in required for target in _ROUTES.get(name, ())}
    for node in ast.walk(unit.tree):
        if isinstance(node, ast.ImportFrom):
            module = resolver._absolute_import_module(node)
            if module.startswith(_PREFIX):
                for alias in node.names:
                    qualified = f"{module}.{alias.name}"
                    if alias.name == "*" or (qualified in _REFERENCES and _REFERENCES[qualified] not in permitted):
                        problems.append(f"unreviewed ledger import at {node.lineno}")
            continue
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            symbol = _canonical(unit.path, fence._symbol(node))
            if symbol in required:
                parents = fence._ancestors(node)
                parent = next(parents, None)
                if isinstance(parent, ast.ClassDef):
                    parent = next(parents, None)
                if not isinstance(parent, ast.Module):
                    problems.append(f"expected unconditional definition for {symbol}")
                definitions[symbol].append(node)
            continue
        if isinstance(node, ast.Name):
            if node.id not in names or not isinstance(node.ctx, ast.Load):
                continue
        elif not isinstance(node, ast.Attribute) or node.attr not in _TERMINALS:
            continue
        target = _caller_target(node, resolver)
        if target is None:
            continue
        parent = next(fence._ancestors(node), None)
        if not isinstance(parent, ast.Call) or parent.func is not node:
            problems.append(f"ledger callable escapes at {node.lineno}")
            continue
        symbol = _canonical(unit.path, fence._symbol(_phase_owner(parent, resolver) or parent))
        if symbol not in required:
            problems.append(f"unreviewed caller {symbol} of {target}")
            continue
        edges[symbol].append((parent, target))
    for symbol in sorted(required):
        owners = definitions[symbol]
        if len(owners) != 1:
            problems.append(f"expected one definition for {symbol}")
        elif issue := _shape_issue(symbol, owners[0], resolver, edges[symbol]):
            problems.append(f"{symbol} {issue}")
    if ledger and required and fence.stable_ast_dump(unit.tree) != fence.stable_ast_dump(ast.parse(unit.source)):
        problems.append("source and parsed ledger differ")
    return tuple(problems)


def _site_key(site: fence.DmlIdentity) -> tuple[str, str, str, str, str, int, str, int]:
    # scripts.fencing_inventory can load the host gate as a second module.
    # Compare its complete identity fields, independent of dataclass identity.
    return site.path, site.symbol, site.table, site.operation, site.fingerprint, site.ordinal, site.authority, site.line


@lru_cache(maxsize=128)
def _writes(unit: fence.SourceUnit) -> tuple[fence.DmlIdentity, ...]:
    return fence.scan_dml_identities((unit,))


def ledger_ownership_problems(units: Sequence[fence.SourceUnit], dml: Sequence[fence.DmlIdentity]) -> tuple[str, ...]:
    """Report the failed witnesses independently from the inventory and business gates."""
    paths = Counter(unit.path for unit in units)
    if any(count != 1 for count in paths.values()):
        return ("duplicate source unit",)
    if any(_ledger_key(name)[0] not in paths for name in _REVIEWED):
        return ("incomplete ledger sources",)
    external = {name for unit in units if unit.path.startswith(fence._LANDSCAPE_PREFIX) for name in _local_names(unit)}
    if external != _EXTERNAL.keys():
        return ("incomplete business transaction sources",)
    writes = tuple(site for unit in units if unit.path.startswith(fence._PAYLOAD_LEDGER_PREFIX) for site in _writes(unit))
    if Counter(_site_key(site) for site in writes) != Counter(
        _site_key(site) for site in dml if site.path.startswith(fence._PAYLOAD_LEDGER_PREFIX)
    ):
        return ("ledger DML does not match source",)
    reviewed = {_ledger_key(name) for name in _OPERATIONS}
    actual = {(s.path, s.symbol) for s in writes if s.table in fence._PAYLOAD_LEDGER_TABLES} - fence._PAYLOAD_PROVISIONING_WRITERS
    if not actual or not actual <= reviewed or not {_ledger_key(name) for name, targets in _OPERATIONS.items() if not targets} <= actual:
        return ("unexpected or missing ledger writer",)
    return tuple(f"{unit.path} {error}" for unit in units for error in _unit_problems(unit))


def proven_ledger_writers(units: Iterable[fence.SourceUnit], dml: Sequence[fence.DmlIdentity]) -> frozenset[_Key]:
    """Return only the ledger's connection-taking writers and their exact proven relays."""
    if ledger_ownership_problems(tuple(units), dml):
        return frozenset()
    return frozenset(_ledger_key(name) for name in _OPERATIONS)
