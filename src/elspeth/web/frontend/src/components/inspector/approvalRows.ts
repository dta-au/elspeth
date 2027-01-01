import type { InterpretationEvent } from "@/types/interpretation";
import type { CompositionState } from "@/types";
import { pluginBindingLabel } from "@/lib/pluginBindingLabel";
import { sourceComponentId } from "@/utils/compositionState";
import { reviewTermName } from "../chat/promptTemplateDisplay";
import { historicalValue } from "../chat/DecisionMatterBody";

const APPROVAL_DATE_FORMATTER = new Intl.DateTimeFormat(undefined, {
  dateStyle: "medium",
  timeStyle: "short",
});

function promptApprovalName(value: string): string {
  if (value.startsWith("System prompt:\n") && value.includes("\n\nPrompt template:\n")) {
    return "System and user prompts";
  }
  if (value.startsWith("Multi-query LLM node:")) {
    return value.includes("System prompt (sent with every query):\n(none)")
      ? "User query prompts"
      : "System and query prompts";
  }
  return "User prompt";
}

const DECISION_NAMES: Readonly<Record<string, string>> = {
  prompt_injection_shield_recommendation: "Prompt injection protection",
  drop_raw_html_fields: "Remove raw HTML before saving",
  web_scrape_http_identity: "Website request identity",
  gate_condition_authored: "Row routing condition",
};

function fallbackApprovalName(event: InterpretationEvent): string {
  if (event.kind === "llm_prompt_template") return promptApprovalName(event.accepted_value ?? "");
  if (event.kind === "llm_model_choice") return "LLM model selection";
  if (event.kind === "source_data_contract") return "Required source columns";
  if (event.kind === "invented_source") return "Generated source data";
  if (event.kind === "pipeline_decision") return DECISION_NAMES[event.user_term ?? ""] ?? "Pipeline decision";
  return event.user_term ?? "Interpretation";
}

function authoredApprovalName(event: InterpretationEvent, options: Record<string, unknown> | undefined): string | null {
  const requirements = options?.interpretation_requirements;
  if (!Array.isArray(requirements)) return null;
  for (const requirement of requirements) {
    if (typeof requirement !== "object" || requirement === null) continue;
    if (requirement.event_id === event.id && requirement.kind === event.kind && reviewTermName(requirement.user_term) === reviewTermName(event.user_term)
      && typeof requirement.display_title === "string" && requirement.display_title.trim()) {
      return requirement.display_title;
    }
  }
  return null;
}

export interface ApprovalRow {
  id: string;
  name: string;
  nodeName: string | null;
  plugin: string | null;
  /** The step's configuration NOW; `value` is what was approved THEN. */
  binding: string | null;
  value: React.ReactNode;
  resolvedAt: string;
  dateLabel: string;
}

/** One row per approved interpretation, shared by the Workflow tab's Approvals
 *  table and the Approvals tab. Throws on a malformed approval (fail closed);
 *  both callers sit inside an ErrorBoundary. */
export function approvalRows(
  events: ReadonlyArray<InterpretationEvent>,
  state: CompositionState | null,
): ApprovalRow[] {
  return events.map((event) => {
    if (event.user_term === null || event.accepted_value === null || event.resolved_at === null) {
      throw new Error("approved interpretation is missing its name, value, or approval time");
    }
    const approvedAt = new Date(event.resolved_at);
    const source = state && Object.entries(state.sources).find(([name]) => sourceComponentId(name) === event.affected_node_id);
    const component = source?.[1]
      ?? state?.nodes.find((node) => node.id === event.affected_node_id)
      ?? state?.outputs.find((output) => output.name === event.affected_node_id);
    const authoredName = authoredApprovalName(event, component?.options);
    const fallbackName = fallbackApprovalName(event);
    const name = authoredName === null
      ? fallbackName
      : event.kind === "llm_prompt_template"
        ? `${authoredName} (${fallbackName.toLowerCase()})`
        : authoredName;
    return {
      id: event.id,
      name,
      nodeName: source?.[0] ?? event.affected_node_id,
      plugin: component?.plugin ?? null,
      binding: component ? pluginBindingLabel(component.plugin, component.options) : null,
      value: historicalValue(event),
      resolvedAt: event.resolved_at,
      dateLabel: Number.isNaN(approvedAt.getTime())
        ? event.resolved_at
        : APPROVAL_DATE_FORMATTER.format(approvedAt),
    };
  });
}
