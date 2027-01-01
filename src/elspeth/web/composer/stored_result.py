"""The link between an invocation and the display text written alongside it."""

from elspeth.contracts.composer_audit import ComposerToolStatus
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import canonical_json
from elspeth.web.composer.stored_tool_invocation import StoredToolInvocation


def require_invocation_display(content: str, invocation: StoredToolInvocation) -> None:
    """Match audit_storage.redacted_tool_invocation_content_and_record, including absences."""
    if invocation.result_canonical is not None:
        if content != invocation.result_canonical:
            raise AuditIntegrityError("Stored display differs from the recorded tool result")
        return
    # The public error fields are the exact projections included by the writer.
    if invocation.status is ComposerToolStatus.ARG_ERROR:
        expected = canonical_json(
            {
                "_redaction_status": invocation.status.value,
                "error_class": invocation.error_class,
                "error_category": invocation.error_category,
                "error_message": invocation.error_message,
            }
        )
    else:
        substituted = invocation.status in (ComposerToolStatus.SUCCESS, ComposerToolStatus.FAILED)
        expected = canonical_json(
            {
                "_redaction_status": "failure" if substituted else invocation.status.value,
                "error_class": invocation.error_class,
                "error_message": invocation.error_message,
            }
        )
    if content != expected:
        raise AuditIntegrityError("Stored display differs from the recorded tool disposition")
