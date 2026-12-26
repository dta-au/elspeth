import type { DecisionFact, DecisionMatter } from "@/types/interpretation";

const FACT_NAMES: Readonly<Record<DecisionFact["name"], string>> = {
  condition: "Condition",
  route: "Route",
  fork_to: "Copied to",
  on_error: "Rows it cannot route go to",
  abuse_contact: "Contact address sent with each request",
  scraping_reason: "Reason sent with each request",
  allowed_hosts: "Allowed hosts",
  llm_step: "Runs without a prompt shield",
  step_before: "Step before it",
  select_only: "Keep only the mapped fields",
  mapping: "Save field as",
  removed_field: "Remove scraped field",
};

function factName(fact: DecisionFact): string {
  if (fact.name === "mapping" && fact.label !== null) return `Save ${fact.label} as`;
  if (fact.name === "route") return `When ${fact.label ?? "(unnamed)"}, rows go to`;
  return FACT_NAMES[fact.name];
}

function factValue(fact: DecisionFact): string {
  if (fact.name === "on_error" && fact.value === "discard") return "no output (discard)";
  return fact.name === "step_before" && fact.label !== null ? `${fact.value} (${fact.label})` : fact.value;
}

/**
 * The matter of an open decision: the values as they stand in the pipeline
 * first, then the LLM's words as its words. The two are not compared.
 */
export function DecisionMatterBody({ matter, llmText }: { matter: DecisionMatter; llmText: string }) {
  return (
    <div className="ack-card-decision-matter">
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
      <p className="ack-card-decision">
        {matter.llm_gave_text ? <>The LLM wrote: {llmText}</> : "The LLM gave no reason for this decision."}
      </p>
    </div>
  );
}
