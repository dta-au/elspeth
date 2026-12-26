"""Checkpoint compatibility validation for resume operations.

Validates that a checkpoint can be safely resumed with the current
pipeline configuration by checking checkpoint format and topological
compatibility.
"""

from collections.abc import Collection

from elspeth.contracts import Checkpoint, ResumeCheck
from elspeth.contracts.checkpoint import ResumeRefusalCause
from elspeth.core.canonical import compute_full_topology_hash
from elspeth.core.dag import ExecutionGraph


class CheckpointCompatibilityValidator:
    """Validates checkpoint compatibility with current execution graph.

    Separates topology validation logic from RecoveryManager's concern
    of "can this run be resumed?" (status checks, checkpoint existence).

    A checkpoint is compatible iff the format version matches exactly and
    the FULL topology (ALL nodes + edges) is unchanged. The full-topology
    hash embeds every node's id, plugin, type, and config hash, so
    node-removal and node-config drift are detected by the single hash
    comparison (the former per-anchor-node existence/config checks were
    strictly subsumed by it and were deleted with the token/node checkpoint
    anchor, F2 2026-06-10).

    In multi-sink DAGs, upstream-only validation allowed changes to sibling
    branches (other sink paths) to go undetected, causing a single run to
    contain outputs produced under different pipeline configurations.

    ANY topology change (including downstream or sibling branches)
    invalidates the checkpoint, enforcing: one run_id = one configuration.
    """

    def validate(
        self,
        checkpoint: Checkpoint,
        current_graph: ExecutionGraph,
        *,
        recorded_node_ids: Collection[str] | None = None,
    ) -> ResumeCheck:
        """Validate checkpoint compatibility with current graph topology.

        Args:
            checkpoint: The checkpoint to validate
            current_graph: Current execution graph from config
            recorded_node_ids: The nodes of the run, so a refusal can name the new and changed steps

        Returns:
            ResumeCheck with can_resume=True if compatible,
            or can_resume=False with specific reason if not.
        """
        format_check = self.validate_format_version(checkpoint)
        if not format_check.can_resume:
            return format_check

        # FULL topology (ALL nodes + edges + per-node config hashes) must be
        # unchanged. Validate the entire DAG; this catches node removal,
        # node-config drift, and changes to sibling branches in multi-sink DAGs.
        current_topology_hash = self.compute_full_topology_hash(current_graph)
        checkpoint_topology_hash = checkpoint.full_topology_hash

        if checkpoint_topology_hash != current_topology_hash:
            # Provide detailed diagnostic
            return self._create_topology_mismatch_error(
                checkpoint,
                current_graph,
                checkpoint_topology_hash,
                current_topology_hash,
                recorded_node_ids,
            )

        # All validations passed
        return ResumeCheck(can_resume=True)

    def validate_format_version(
        self,
        checkpoint: Checkpoint,
    ) -> ResumeCheck:
        """Validate checkpoint format compatibility for resume.

        Cross-version resume is unsupported in both directions: older
        checkpoints may reference obsolete resume state, and newer checkpoints
        may carry state this runtime cannot interpret.
        """
        if checkpoint.format_version is None:
            return ResumeCheck(
                can_resume=False,
                cause=ResumeRefusalCause.CHECKPOINT_FORMAT_MISSING,
                reason=f"Checkpoint '{checkpoint.checkpoint_id}' is missing format_version. "
                "Resume not supported for unversioned checkpoints. "
                "Please restart pipeline from beginning.",
            )

        if checkpoint.format_version != Checkpoint.CURRENT_FORMAT_VERSION:
            return ResumeCheck(
                can_resume=False,
                cause=ResumeRefusalCause.CHECKPOINT_FORMAT_INCOMPATIBLE,
                reason=f"Checkpoint '{checkpoint.checkpoint_id}' has incompatible format version "
                f"(checkpoint: v{checkpoint.format_version}, current: v{Checkpoint.CURRENT_FORMAT_VERSION}). "
                "Resume requires exact format version match. "
                "Please restart pipeline from beginning.",
            )

        return ResumeCheck(can_resume=True)

    def compute_full_topology_hash(
        self,
        graph: ExecutionGraph,
    ) -> str:
        """Delegate to canonical.compute_full_topology_hash().

        Changed from upstream-only to full DAG hashing.
        """
        return compute_full_topology_hash(graph)

    def _create_topology_mismatch_error(
        self,
        checkpoint: Checkpoint,
        current_graph: ExecutionGraph,
        expected_hash: str,
        actual_hash: str,
        recorded_node_ids: Collection[str] | None,
    ) -> ResumeCheck:
        """Create detailed error message for topology mismatch.

        Args:
            checkpoint: The checkpoint being validated
            current_graph: Current execution graph
            expected_hash: Topology hash from checkpoint
            actual_hash: Topology hash from current graph
            recorded_node_ids: The nodes of the run, or None when the caller has not read them

        Returns:
            ResumeCheck with detailed mismatch information.
        """
        # The id of a node ends in the hash of its options: a new step, or one with other options, is not recorded.
        changed = [] if recorded_node_ids is None else sorted(set(current_graph.get_nx_graph().nodes()) - set(recorded_node_ids))
        names = ", ".join(node_id.rpartition("_")[0] or node_id for node_id in changed)
        steps = f"These steps are new or have other options than at the start: {names}. " if names else ""
        return ResumeCheck(
            can_resume=False,
            cause=ResumeRefusalCause.CHECKPOINT_TOPOLOGY_CHANGED,
            reason=f"Pipeline configuration changed since checkpoint was created. "
            f"Resuming would produce outputs under a different configuration, "
            f"violating audit integrity (one run_id must map to one configuration). "
            f"{steps}"
            f"Resume with the options, the passwords and the ELSPETH_FINGERPRINT_KEY that the run started with. "
            f"(Expected topology hash: {expected_hash[:8]}..., Actual: {actual_hash[:8]}...)",
        )
