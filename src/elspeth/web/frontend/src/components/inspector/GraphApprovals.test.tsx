import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { CompositionState } from "@/types";
import type { InterpretationEvent } from "@/types/interpretation";
import { compositionStateAuthorityFields } from "@/test/composerFixtures";
import { ApprovalsTable } from "./GraphApprovals";
import { approvalRows } from "./approvalRows";
import { GraphOutputs } from "./GraphOutputs";
import { AutomaticDefinitions } from "../audit/AutomaticDefinitions";

const event: InterpretationEvent = {
  id: "approval", session_id: "session", composition_state_id: "state",
  affected_node_id: "summarize_page", tool_call_id: "tool",
  kind: "pipeline_decision", user_term: "prompt_injection_shield_recommendation",
  llm_draft: "Review untrusted page content.", accepted_value: "Review untrusted page content.",
  choice: "accepted_as_drafted", created_at: "2026-09-20T07:00:00Z",
  resolved_at: "2026-09-20T07:01:00Z", actor: "user:owner:1",
  interpretation_source: "user_approved", model_identifier: "planner",
  model_version: "1", provider: "provider", composer_skill_hash: "hash",
  arguments_hash: "hash", hash_domain_version: "v2",
  runtime_model_identifier_at_resolve: null, runtime_model_version_at_resolve: null,
  approved_prompt_artifact_hash: null,
};

function stateWithTitle(eventId: string): CompositionState {
  return {
    id: "state", ...compositionStateAuthorityFields, version: 1,
    sources: {}, outputs: [], edges: [], metadata: { name: null, description: null },
    nodes: [{
      id: "summarize_page", node_type: "transform", plugin: "llm",
      input: "pages", on_success: "results", on_error: "discard",
      options: {
        profile: "sonnet",
        interpretation_requirements: [{
          id: "decision", event_id: eventId, kind: event.kind, user_term: event.user_term,
          status: "resolved", display_title: "Protect the summary from page instructions",
        }],
      },
    }],
  };
}

describe("ApprovalsTable", () => {
  const gate: InterpretationEvent = {
    ...event, user_term: "gate_condition_authored", affected_node_id: "g", surface_origin: "composer_llm",
    llm_draft: "Use 80 as cutoff.", accepted_value: "Use 80 as cutoff.",
    decision: { shown_by_value: true, llm_gave_text: true, facts: [
      { name: "condition", label: null, value: "row['score'] >= 50" },
      { name: "route", label: "true", value: "main" },
      { name: "route", label: "false", value: "discard" },
      { name: "on_error", label: null, value: "discard" },
    ] },
  };

  it("separates the saved condition and destinations from the model's wording", () => {
    const automatic: InterpretationEvent = { ...gate, choice: "opted_out", interpretation_source: "auto_interpreted_opt_out" };
    render(<><ApprovalsTable rows={approvalRows([gate], null)} /><AutomaticDefinitions events={[automatic]} /></>);
    for (const value of ["row['score'] >= 50", "main", "discard"]) expect(screen.getAllByText(value)).toHaveLength(2);
    expect(screen.getAllByText(/Use 80 as cutoff/)).toHaveLength(2);
  });

  it("keeps a reopened decision without wording and a scoped refusal distinct", () => {
    const reopened = { ...gate, decision: { ...gate.decision!, llm_gave_text: false } };
    const refused = { ...reopened, id: "other", decision: { ...reopened.decision, facts: [], refusal: "Version unavailable" } };
    render(<ApprovalsTable rows={approvalRows([reopened, refused], null)} />);
    expect(screen.getByText("row['score'] >= 50")).toBeVisible();
    expect(screen.queryByText(/Use 80 as cutoff/)).toBeNull();
    expect(screen.getByText("Version unavailable")).toBeVisible();
  });

  it("shows the title of a spaced term at its own event", () => {
    const state = stateWithTitle(event.id);
    const answer = { ...event, kind: "vague_term" as const, user_term: "tone" };
    state.nodes[0].options.interpretation_requirements = [
      { kind: answer.kind, event_id: answer.id, user_term: " tone ", display_title: "How to address the reader" },
    ];
    render(<ApprovalsTable rows={approvalRows([answer], state)} />);
    expect(screen.getByRole("rowheader")).toHaveTextContent(/^How to address the reader for summarize_page/);
  });

  it.each([
    "aws_bedrock_prompt_shield",
    "aws_bedrock_content_safety",
    "aws_textract_document_analysis",
  ])("shows %s profile aliases in both tables", (plugin) => {
    const state = stateWithTitle(event.id);
    state.nodes[0].plugin = plugin;
    state.nodes[0].options.profile = "approved-documents";
    render(<><ApprovalsTable rows={approvalRows([event], state)} /><GraphOutputs state={state} /></>);
    // Routing shows the binding; Approvals says in words that it is the
    // CURRENT one, beside a value approved earlier (L4).
    const labels = [screen.getByText("profile approved-documents"), screen.getByText("Now: profile approved-documents")];
    for (const label of labels) expect(label).toHaveClass("graph-output-detail");
  });

  it("shows an S3 source profile in both tables", () => {
    const state = stateWithTitle(event.id);
    state.nodes = [];
    state.sources = { documents: {
      plugin: "aws_s3", options: { profile: "approved-documents" },
      on_success: "results", on_validation_failure: "discard",
    } };
    render(<><ApprovalsTable rows={approvalRows([{ ...event, affected_node_id: "source:documents" }], state)} /><GraphOutputs state={state} /></>);
    expect(screen.getByText("profile approved-documents")).toBeInTheDocument();
    expect(screen.getByText("Now: profile approved-documents")).toBeInTheDocument();
  });

  it("shows Azure Document Intelligence model selection in both tables", () => {
    const state = stateWithTitle(event.id);
    state.nodes[0].plugin = "azure_document_intelligence";
    state.nodes[0].options = { model_id: "prebuilt-layout" };
    render(<><ApprovalsTable rows={approvalRows([event], state)} /><GraphOutputs state={state} /></>);
    const labels = [screen.getByText("model prebuilt-layout"), screen.getByText("Now: model prebuilt-layout")];
    for (const label of labels) expect(label).toHaveClass("graph-output-detail");
  });

  it("shows the saved LLM title with styled node and profile details", () => {
    render(<ApprovalsTable rows={approvalRows([event], stateWithTitle(event.id))} />);
    const name = screen.getByRole("rowheader");
    expect(name).toHaveTextContent("Protect the summary from page instructions for summarize_page");
    expect(within(name).getByText("summarize_page").tagName).toBe("CODE");
    expect(within(name).getByText("llm")).toHaveClass("graph-output-detail");
    const binding = within(name).getByText("Now: profile sonnet");
    expect(binding).toHaveClass("graph-output-detail");
    // Visible words, not a hover title.
    expect(binding).not.toHaveAttribute("title");
    expect(screen.getByText(event.accepted_value!)).toBeInTheDocument();
  });

  it("uses a readable fallback for historical approvals instead of another event's title", () => {
    render(<ApprovalsTable rows={approvalRows([event], stateWithTitle("newer-approval"))} />);
    expect(screen.getByRole("rowheader")).toHaveTextContent("Prompt injection protection for summarize_page");
    expect(screen.queryByText(/Protect the summary from page instructions/)).not.toBeInTheDocument();
  });

  it("keeps system and user prompt roles explicit when a saved custom title exists", () => {
    const promptEvent: InterpretationEvent = {
      ...event, kind: "llm_prompt_template", user_term: "llm_prompt_template:summarize_page",
      accepted_value: "System prompt:\nSummarize faithfully.\n\nPrompt template:\nSummarize {{ row.text }}.",
    };
    const state = stateWithTitle(event.id);
    state.nodes[0].options.interpretation_requirements = [{
      event_id: event.id, kind: promptEvent.kind, user_term: promptEvent.user_term,
      display_title: "Summarization instructions",
    }];
    render(<ApprovalsTable rows={approvalRows([promptEvent], state)} />);
    expect(screen.getByRole("rowheader")).toHaveTextContent("Summarization instructions (system and user prompts)");
  });
});
