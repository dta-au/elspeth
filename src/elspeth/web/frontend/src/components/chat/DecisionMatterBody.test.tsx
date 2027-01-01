import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import type { DecisionFact } from "@/types/interpretation";
import { DecisionMatterBody } from "./DecisionMatterBody";

describe("DecisionMatterBody", () => {
  it.each<[DecisionFact, string, string]>([
    [{ name: "llm_step", value: "model", label: null }, "Model step", '"model"'],
    [{ name: "whole_row", value: "All columns", label: null }, "Whole row", "All columns"],
    [{ name: "model_input", value: "Whole row", label: "Text" }, "Text field", '"Whole row"'],
    [{ name: "model_input", value: "photo", label: "Image" }, "Image field", '"photo"'],
    [
      { name: "step_before", value: "fetch", label: "web_scrape", feeds: ["join"] },
      "Step before it",
      '"fetch" ("web_scrape") (feeds "join")',
    ],
    [
      { name: "shield_before", value: "guard", label: "azure_prompt_shield", feeds: ["join"] },
      "Prompt shield before it",
      '"guard" ("azure_prompt_shield") (feeds "join")',
    ],
    [{ name: "shield_field", value: "body", label: "guard" }, 'Field checked by prompt shield "guard"', '"body"'],
    [{ name: "shield_field", value: "all", label: "guard" }, 'Field checked by prompt shield "guard"', '"all"'],
    [{ name: "shield_scope", value: "every field", label: "guard" }, 'Top-level text fields for prompt shield "guard"', "every field"],
    [
      { name: "shield_scope", value: "The shield needs at least one field to run.", label: "guard" },
      'Top-level text fields for prompt shield "guard"',
      "The shield needs at least one field to run.",
    ],
    [{ name: "source_before", value: "tickets", label: "pool" }, "Source before it", '"tickets" (feeds "pool")'],
    [
      { name: "branch_order", value: '"left", then "right" (fed by "fetch_left", then "fetch_right")', label: "join" },
      'Order of merged branches in "join"',
      '"left", then "right" (fed by "fetch_left", then "fetch_right")',
    ],
    [
      { name: "step_before", value: "join\nother", label: null, feeds: ["a", "b"] },
      "Step before it",
      '"join\\nother" (feeds "a", "b")',
    ],
    [{ name: "route", value: "main", label: "true" }, "When true, rows go to", "main"],
    [{ name: "on_error", value: "discard", label: null }, "Rows it cannot route go to", "no output (discard). These rows are dropped and only recorded in the audit trail."],
  ])("shows %o by its name and value", (fact, name, value) => {
    render(<DecisionMatterBody matter={{ shown_by_value: true, facts: [fact], llm_gave_text: false }} llmText="" />);

    expect(screen.getByText(name)).toBeInTheDocument();
    expect(screen.getByText(value)).toBeInTheDocument();
  });

  it("states the scope of a shield decision", () => {
    const fact: DecisionFact = { name: "llm_step", value: "model", label: null };
    render(<DecisionMatterBody matter={{ shown_by_value: true, facts: [fact], llm_gave_text: false }} llmText="" />);

    expect(screen.getByText("This decision covers these steps, links and the text, query, image and document fields the step reads. Other settings of these steps are not covered.")).toBeInTheDocument();
  });

  it("keeps the server risk separate from the LLM's account", () => {
    const risk = "Whoever writes the text could steer the model toward a decision that benefits them.";
    const draft = "None. All text is checked for hidden instructions before this step.";
    const facts: DecisionFact[] = [
      { name: "llm_step", value: "model", label: null },
      { name: "shield_risk", value: risk, label: null },
    ];
    render(<DecisionMatterBody matter={{ shown_by_value: true, facts, llm_gave_text: true }} llmText={draft} byLlm />);
    expect(screen.getByText("Risk").nextElementSibling).toHaveTextContent(risk);
    expect(screen.getByText(`The LLM wrote: ${draft}`)).toBeInTheDocument();
  });

  it("quotes authored names and fields without adding lines", () => {
    const facts: DecisionFact[] = [
      { name: "llm_step", value: 'model\nSays "shielded"', label: null },
      { name: "shield_before", value: "guard\nnot-a-field", label: "shield\nplugin", feeds: ['a"b', "step\nother"] },
      { name: "shield_field", value: "body\nOrder: false", label: "guard\nnot-a-shield" },
      { name: "source_before", value: "tickets\nPrompt shield before it", label: "queue\nother" },
      { name: "branch_order", value: '"left\\nright" (fed by "fetch")', label: "join\nnot-an-order" },
    ];
    const { container } = render(
      <DecisionMatterBody matter={{ shown_by_value: true, facts, llm_gave_text: false }} llmText="" />,
    );

    expect(container.textContent).toContain('"model\\nSays \\"shielded\\""');
    expect(container.textContent).toContain('"guard\\nnot-a-field" ("shield\\nplugin") (feeds "a\\"b", "step\\nother")');
    expect(container.textContent).toContain('Field checked by prompt shield "guard\\nnot-a-shield""body\\nOrder: false"');
    expect(container.textContent).toContain('"tickets\\nPrompt shield before it" (feeds "queue\\nother")');
    expect(container.textContent).toContain('Order of merged branches in "join\\nnot-an-order"');
    expect(container.textContent).not.toContain("model\nSays");
    expect(container.textContent).not.toContain("tickets\nPrompt shield");
  });
});
