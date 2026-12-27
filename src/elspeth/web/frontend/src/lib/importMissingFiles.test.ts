import { describe, expect, it } from "vitest";
import type { ImportMissingPrompt } from "@/api/client";
import { COMMON_PROMPT_ANSWER, matchPromptFiles, promptsByStep, summarisePromptAnswers } from "./importMissingFiles";

const query = (name: string, over: Partial<ImportMissingPrompt> = {}): ImportMissingPrompt => ({
  step: "rate", field_path: `node:rate.options.queries.${name}.template`, role: "query", name,
  has_common_prompt: false, needed: true, ...over,
});
const common: ImportMissingPrompt = {
  step: "rate", field_path: "node:rate.options.prompt_template", role: "common", name: "prompt_template",
  has_common_prompt: false, needed: false,
};
const Q01 = query("q01").field_path;
const Q02 = query("q02").field_path;

describe("summarisePromptAnswers", () => {
  it("waits for each query that would fall back to the common prompt", () => {
    const steps = promptsByStep([query("q01", { has_common_prompt: true }), query("q02", { has_common_prompt: true })]);
    expect(summarisePromptAnswers(steps, {})).toMatchObject({ undecided: 2, open: 0 });
    expect(summarisePromptAnswers(steps, { [Q01]: "file-1", [Q02]: COMMON_PROMPT_ANSWER })).toEqual({
      inlineBlobBindings: { [Q01]: { blob_id: "file-1" } }, commonPromptQueries: [Q02], undecided: 0, open: 0,
    });
  });

  it("counts open prompts without blocking, and leaves out a common prompt that no query needs", () => {
    expect(summarisePromptAnswers(promptsByStep([common, query("q01"), query("q02")]), {})).toMatchObject({ undecided: 0, open: 2 });
    expect(summarisePromptAnswers(promptsByStep([{ ...common, needed: true }]), {})).toMatchObject({ undecided: 0, open: 1 });
  });

  it("asks about the queries once the common prompt gets a file, and forgets their answer when it is taken away", () => {
    const steps = promptsByStep([common, query("q01"), query("q02")]);
    const answers = { [Q01]: COMMON_PROMPT_ANSWER };
    expect(summarisePromptAnswers(steps, { ...answers, [common.field_path]: "file-1" }))
      .toMatchObject({ commonPromptQueries: [Q01], undecided: 1, open: 0 });
    expect(summarisePromptAnswers(steps, answers)).toMatchObject({ commonPromptQueries: [], undecided: 0, open: 2 });
  });
});

describe("matchPromptFiles", () => {
  const prompts = [query("q01"), query("q02")];
  const file = (id: string, filename: string) => ({ id, filename });

  it("matches the exact name without its ending and keeps an answer already given", () => {
    const files = [file("a", "q01.txt"), file("b", "q02.md"), file("c", "q02-old.txt")];
    expect(matchPromptFiles(prompts, { [Q01]: "mine" }, files, new Set())).toEqual({ [Q01]: "mine", [Q02]: "b" });
  });

  it("prefers the file added in this window and fills nothing when two are equally good", () => {
    const files = [file("old", "q01.txt"), file("new", "q01.txt"), file("x", "q02.txt"), file("y", "q02.md")];
    expect(matchPromptFiles(prompts, {}, files, new Set(["new"]))).toEqual({ [Q01]: "new" });
  });

  it("does not guess between two steps that use the same query name", () => {
    const twice = [query("q01"), query("q01", { step: "other", field_path: "node:other.options.queries.q01.template" })];
    expect(matchPromptFiles(twice, {}, [file("a", "q01.txt")], new Set())).toEqual({});
  });
});
