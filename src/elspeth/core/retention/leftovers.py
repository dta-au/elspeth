"""Report and remove payload files that no ledger record accounts for, on an enrolled deployment.

The admission is the one purge uses. A leftover belongs to no run, so there is
no retention cutoff: the minimum age and the ledger decide.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from threading import Event

from elspeth.core.payload_ledger import effects
from elspeth.core.payload_ledger.activation import ActivationTarget, ActiveDeployment
from elspeth.core.payload_ledger.binding import PayloadBindingError
from elspeth.core.payload_ledger.executor import PurgeQualification
from elspeth.core.payload_ledger.leftovers import LeftoverProgress, LeftoverSweep, LeftoverTotals, run_sweep
from elspeth.core.retention.purge import _POLICY, PurgeManager

# One window of this command is shorter than the time a run waits for a payload (RunPayloadPolicy.operation_seconds),
# also with every attempt to record the result: 3 + 3 x 2 seconds against 10. A run that stores the bytes of a
# file under removal then normally outlasts the removal.
_LEFTOVER_POLICY = replace(_POLICY, batch_seconds=3, disposition_seconds=2)


def _unobserved(step: LeftoverProgress) -> None:
    """The counting pass prints nothing. The removal pass reports each file."""


class LeftoverManager(PurgeManager):
    """Bind the sweep to the deployment's verified database and payload root."""

    def report_leftovers(
        self,
        *,
        active: ActiveDeployment,
        min_age_seconds: float,
        observe: Callable[[LeftoverProgress], None],
        stop: Event | None = None,
    ) -> LeftoverTotals:
        """List the files and change nothing. Keep target.launch(inspect_only=True) open through the DB close."""
        if type(active) is not ActiveDeployment:
            raise PayloadBindingError("Expected an enrolled deployment for inspection")
        active.require_inspection()
        # The admission of a preview. Its cutoff is not used.
        binding, _ = self._admit(active, 1)
        with LeftoverSweep(self._db, binding, min_age_seconds=min_age_seconds, policy=_LEFTOVER_POLICY, stop=stop) as sweep:
            return run_sweep(sweep, observe)

    def remove_leftovers(
        self,
        *,
        target: ActivationTarget,
        min_age_seconds: float,
        actor_id: str,
        confirm: Callable[[LeftoverTotals], None],
        database_is_current: bool = False,
        observe: Callable[[LeftoverProgress], None],
        stop: Event | None = None,
    ) -> LeftoverTotals:
        """Count what would go, let the caller confirm it, then remove through the reconcile route.

        ``confirm`` receives the counts of a full read-only pass and raises to
        decline. Each file is decided again under the namespace lock. A file
        later than every run on record is the sign of a database older than
        the folder: nothing is removed then, unless the caller states that
        this is the newest copy of the database.
        """
        if not isinstance(target, ActivationTarget):
            raise PayloadBindingError("Expected an enrolled deployment")
        with target.launch() as active:
            binding, _ = self._admit(active, 1)
            with LeftoverSweep(self._db, binding, min_age_seconds=min_age_seconds, policy=_LEFTOVER_POLICY, stop=stop) as survey:
                found = run_sweep(survey, _unobserved)
            if not found.complete:
                return found
            if found.later and not database_is_current:
                found.refused = True
                return found
            confirm(found)
            qualification = PurgeQualification(
                db=self._db,
                binding=binding,
                storage=effects.StorageProfile.LOCAL,
                mount=effects.observe_mount(binding),
                activation_id=active.activation_id,
            )
            with LeftoverSweep(
                self._db,
                binding,
                min_age_seconds=min_age_seconds,
                policy=_LEFTOVER_POLICY,
                actor_id=actor_id,
                qualification=qualification,
                database_is_current=database_is_current,
                stop=stop,
            ) as sweep:
                return run_sweep(sweep, observe)
