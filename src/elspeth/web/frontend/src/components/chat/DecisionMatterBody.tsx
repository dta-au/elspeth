import type { DecisionFact, DecisionMatter, InterpretationEvent } from "@/types/interpretation";
import { reviewAuthor } from "./promptTemplateDisplay";

const FACT_NAMES: Readonly<Record<DecisionFact["name"], string>> = {
  condition: "Condition",
  route: "Route",
  fork_to: "Copied to",
  on_error: "Rows it cannot route go to",
  abuse_contact: "Contact address sent with each request",
  scraping_reason: "Reason sent with each request",
  allowed_hosts: "Allowed hosts",
  request: "Request",
  llm_step: "Model step",
  shield_risk: "Risk",
  whole_row: "Whole row",
  model_input: "Model input",
  step_before: "Step before it",
  shield_before: "Prompt shield before it",
  shield_field: "Field checked by the prompt shield",
  shield_scope: "Top-level text fields for prompt shield",
  source_before: "Source before it",
  branch_order: "Order of merged branches",
  select_only: "Keep only the mapped fields",
  mapping: "Save field as",
  removed_field: "Remove scraped field",
};

const REQUEST_NAMES: Readonly<Record<string, string>> = {
  address: "Address",
  address_field: "Address from row field",
  allowed_origins: "Allowed site",
  method: "Method",
  body_fields: "Body from row field",
  query: "Query parameter",
  query_fields: "Query parameter from row field",
  header_names: "Header sent",
  header_fields: "Header from row field",
  pagination: "Paging",
};

function factName(fact: DecisionFact): string {
  if (fact.name === "model_input") return `${fact.label} field`;
  if (fact.name === "request" && fact.label !== null) return REQUEST_NAMES[fact.label] ?? FACT_NAMES.request;
  if (fact.name === "mapping" && fact.label !== null) return `Save ${fact.label} as`;
  if (fact.name === "route") return `When ${fact.label ?? "(unnamed)"}, rows go to`;
  if (fact.name === "shield_field" && fact.label !== null) return `Field checked by prompt shield ${JSON.stringify(fact.label)}`;
  if (fact.name === "shield_scope") return `${FACT_NAMES.shield_scope} ${JSON.stringify(fact.label)}`;
  if (fact.name === "branch_order" && fact.label !== null) return `Order of merged branches in ${JSON.stringify(fact.label)}`;
  return FACT_NAMES[fact.name];
}

function factValue(fact: DecisionFact): string {
  if (fact.name === "on_error" && fact.value === "discard") return "no output (discard). These rows are dropped and only recorded in the audit trail.";
  if (fact.name === "llm_step" || fact.name === "model_input" || fact.name === "shield_field") return JSON.stringify(fact.value);
  if (fact.name === "step_before" || fact.name === "shield_before") {
    const step = JSON.stringify(fact.value);
    const plugin = fact.label === null ? "" : ` (${JSON.stringify(fact.label)})`;
    const feeds = fact.feeds.map((name) => JSON.stringify(name)).join(", ");
    return `${step}${plugin} (feeds ${feeds})`;
  }
  if (fact.name === "source_before" && fact.label !== null) {
    return `${JSON.stringify(fact.value)} (feeds ${JSON.stringify(fact.label)})`;
  }
  return fact.value;
}

export function MissingDecisionReason() {
  return <>No reason was given for this decision.</>;
}

/** Display the values on the card separately from the words that accompanied it. */
export function historicalValue(event: InterpretationEvent) {
  if (event.interpretation_source === "auto_interpreted_no_surfaces") return "No definition was recorded.";
  if (event.kind !== "pipeline_decision") return event.accepted_value ?? "No definition was recorded.";
  const matter = event.decision;
  const author = reviewAuthor(event) === "llm" ? "The LLM wrote"
    : event.surface_origin === "yaml_import" ? "Imported wording" : "Recorded wording";
  return <>
    {matter?.facts.length ? <DecisionFacts matter={matter} />
      : <p>{matter?.refusal ?? "The reviewed values are unavailable."}</p>}
    {matter?.llm_gave_text === false ? <MissingDecisionReason />
      : event.llm_draft && <p>{author}: <span>{event.llm_draft}</span></p>}
  </>;
}

function DecisionFacts({ matter }: { matter: DecisionMatter }) {
  return (
    <>
      <dl className="ack-card-decision-facts">
        {matter.facts.map((fact, index) => (
          <div key={index}>
            <dt>{factName(fact)}</dt>
            <dd>
              <code>{factValue(fact)}</code>
            </dd>
          </div>
        ))}
      </dl>
      {matter.facts.some((fact) => fact.name === "llm_step") && (
        <p className="ack-card-decision-scope">This decision covers these steps, links and the text, query, image and document fields the step reads. Other settings of these steps are not covered.</p>
      )}
    </>
  );
}

/** Show the current pipeline values first, then any recorded reason. */
export function DecisionMatterBody({ matter, llmText, byLlm }: { matter: DecisionMatter; llmText: string; byLlm?: boolean }) {
  return (
    <div className="ack-card-decision-matter">
      <DecisionFacts matter={matter} />
      <p className="ack-card-decision">
        {matter.llm_gave_text && llmText
          ? <>{byLlm ? "The LLM wrote" : "Reason"}: {llmText}</>
          : <MissingDecisionReason />}
      </p>
    </div>
  );
}
