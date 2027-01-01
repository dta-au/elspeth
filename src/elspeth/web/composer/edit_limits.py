"""Check the projected edit against each active reviewer's text limit."""

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from elspeth.web.composer import advisor_context
from elspeth.web.composer.prompt_guard import PromptGuardMount, excessive_length, inspection_text, prompt_guard_enforces_character_limits
from elspeth.web.composer.prompts import build_state_context_message
from elspeth.web.composer.tools import ADVISOR_TRIGGER_DETERMINISTIC_EARLY

if TYPE_CHECKING:
    from elspeth.web.catalog.policy_view import PolicyCatalogView
    from elspeth.web.composer.protocol import ComposerSettings
    from elspeth.web.composer.state import CompositionState


class EditTooLong(Exception):
    """An authored unit cannot be carried whole in the next request."""


@dataclass(slots=True)
class EditLimits:
    """One planner request or sequential tool batch. A refusal ends the attempt."""

    settings: ComposerSettings
    composer: PromptGuardMount | None
    advisor: PromptGuardMount | None
    refusal: str | None = None

    def check(self, before: CompositionState, state: CompositionState, catalog: PolicyCatalogView) -> str | None:
        mode = self.settings.composer_prompt_guard_mode
        if prompt_guard_enforces_character_limits(mount=self.composer, mode=mode):
            message = build_state_context_message(state, catalog, plugin_snapshot=catalog.snapshot)
            assert message.content_parts is not None
            for part in message.content_parts:
                if part.trust is None and (over := excessive_length(inspection_text(part))):
                    size, limit = over
                    self.refusal = f"One text in this edit has {size:,} characters. The limit is {limit:,} characters."
                    return self.refusal
        if prompt_guard_enforces_character_limits(mount=self.advisor, mode=mode):
            request = advisor_context.AdvisorContextRequest(ADVISOR_TRIGGER_DETERMINISTIC_EARLY, "", (), ())
            cap = self.settings.composer_advisor_max_prompt_tokens * advisor_context.ADVISOR_CHARS_PER_TOKEN
            summary = advisor_context.fit_advisor_checkpoint_summary(state, request, cap)
            fitted = replace(request, schema_excerpt="".join(p.text for p in summary.values), summary_parts=summary)
            for part in advisor_context.advisor_user_content_parts(fitted):
                if part.trust is None and (over := excessive_length(inspection_text(part))):
                    size, limit = over
                    lengths = ""
                    if before.metadata.name != state.metadata.name:
                        lengths += f"The name has {len(state.metadata.name):,} characters. "
                    if before.metadata.description != state.metadata.description:
                        lengths += f"The description has {len(state.metadata.description):,} characters. "
                    self.refusal = f"{lengths}The review needs {size:,} characters in one part. The limit is {limit:,} characters."
                    return self.refusal
        return None
