/**
 * The required-control refusal carries its missing controls as typed entries.
 * The client decodes them exactly, or rejects the response: it never drops them.
 */

import { describe, expect, it } from "vitest";
import { parseResponse } from "./client";

const ENTRY = {
  control_capability: "prompt_shield",
  control_role: "input",
  control_plugin: "aws_bedrock_prompt_shield",
  uncovered_llm_steps: 1,
};

function refusal(missingControls: unknown): Response {
  return new Response(
    JSON.stringify({
      detail: {
        detail: "This proposal cannot be accepted as it stands.",
        error_type: "proposal_required_controls_changed",
        tool_name: "upsert_node",
        missing_controls: missingControls,
      },
    }),
    { status: 422 },
  );
}

async function failure(response: Response): Promise<unknown> {
  return parseResponse(response).then(
    () => {
      throw new Error("a 422 must not parse as success");
    },
    (error: unknown) => error,
  );
}

describe("required-control refusal decoding", () => {
  it("decodes the typed entries onto the ApiError", async () => {
    const both = [ENTRY, { ...ENTRY, control_capability: "content_safety", control_role: "output", control_plugin: "aws_bedrock_content_safety", uncovered_llm_steps: 2 }];
    expect(await failure(refusal(both))).toMatchObject({
      status: 422,
      error_type: "proposal_required_controls_changed",
      missing_controls: both,
    });
  });

  it("leaves the field absent when the server sent none", async () => {
    const response = new Response(JSON.stringify({ detail: { detail: "No change.", error_type: "proposal_no_change" } }), { status: 422 });
    const error = await failure(response);
    expect(error).toMatchObject({ status: 422, error_type: "proposal_no_change" });
    expect(Object.prototype.hasOwnProperty.call(error, "missing_controls")).toBe(false);
  });

  it.each([
    ["an empty list", []],
    ["a non-list", ENTRY],
    ["an extra key", [{ ...ENTRY, extra: true }]],
    ["a missing key", [{ control_capability: "prompt_shield", control_role: "input", control_plugin: "aws_bedrock_prompt_shield" }]],
    ["a capability that is no control", [{ ...ENTRY, control_capability: "llm" }]],
    ["an unknown role", [{ ...ENTRY, control_role: "both" }]],
    ["an empty plugin", [{ ...ENTRY, control_plugin: "" }]],
    ["a zero step count", [{ ...ENTRY, uncovered_llm_steps: 0 }]],
    ["a fractional step count", [{ ...ENTRY, uncovered_llm_steps: 1.5 }]],
  ])("rejects %s instead of dropping it", async (_label, malformed) => {
    const error = await failure(refusal(malformed));
    expect(error).toBeInstanceOf(Error);
    expect(Object.prototype.hasOwnProperty.call(error, "status")).toBe(false);
  });
});
