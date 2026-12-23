# State-engine proof catalog v3

Catalog v3 uses catalog schema 2 and assessment schema 3. It replaces the v2
applicability profiles with an explicit policy for every
`(leg, case, profile, dimension)` cell. A required cell has a null reason; a
reviewed `not_applicable` cell has a non-empty catalog reason.

The catalog and assessment schemas in this directory are normative. Catalog
v3 preserves v2 semantic contracts except PB-09, PB-01, F-07, RM-05, and retired RM-09/RM-10. PB-09 cases additionally
carry a live plugin key and a closed provider/authentication variant identity.

F-07 protects a lease that has not run out, unless its worker has left the run.
v2 protected such a lease also when its worker had left. A worker that has left
can no longer write to the Landscape, so its lease ends when it leaves. A worker
whose registration is missing is not known to have left, and its lease ends by
its time:
`tests/testcontainer/core/test_sign_off_against_a_write_postgres.py` proves that
a write and the sign-off of its worker exclude each other.

RM-05 lets a worker drop its copy of a row that another worker failed. v2 kept
every failed row loud, because nothing took it back in a run that went on. The
leader now does so at the end of its input, once that worker has left, a resume
does it at its start, and no run completes over such a row:
`tests/e2e/recovery/test_continuations_failed_by_another_worker.py`. A worker's
own failure without an outcome still ends it.

QR retired RM-09 and RM-10 when resume switched to durable scheduler work and
barrier-journal restoration. Their stable leg IDs remain in the catalog, with
reviewed `not_applicable` cells for every profile and dimension. PB-01 now
requires durable PENDING_SINK work for a source-quarantined row. RC-02
`boundary_composition` remains required: the retained SQLite single-process
selector node
`tests/e2e/recovery/test_concurrent_resume.py::TestTwoResumesSameRunId::test_running_with_dead_seat_is_resumable_takeover_completes_once`
exercises the public resume boundary, expired-seat takeover, epoch fencing,
and one completion. Later assessments must establish the other required
profiles with their own executable evidence; the deleted payload-restore test
is not an owner for this cell.

Assessment schema 3 records the runner and exact argument vector on every
evidence item. Local provenance binds the captured checkout Python executable
and platform. Protected-live provenance binds the GitHub repository, workflow
path and frozen-workflow digest, frozen baseline SHA, run and attempt, numeric
job identity, runner image, selector lane, authenticated artifact digest, and
scrub-report digest.

Current baselines name every prospective publication file in
`publication_paths`. Validation accepts only the exact docs overlay at the
frozen commit, or a clean single docs-only publication child whose changed
paths equal that list. Directories, globs, undeclared files, later descendants,
and non-document changes are invalid.

Protected-live results enter an assessment only through
`state_engine_assessment.py ingest-live-evidence`. The operation independently
queries the read-only GitHub Actions API and downloads the API-selected archive;
the artifact manifest cannot authenticate itself. The authenticated archive
must byte-match an exact five-file envelope (`manifest.json`, `junit.xml`,
`profile.json`, `nodes.txt`, and `scrub-report.json`) and is materialized under
deterministic per-lane publication names. Raw stdout, stderr, provider values,
and environment values are never accepted.

This directory is the maintained current proof catalog. Historical v2 bytes
remain pinned for strict reruns of v2 assessments.
