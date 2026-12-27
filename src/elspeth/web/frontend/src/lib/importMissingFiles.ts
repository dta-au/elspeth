import type { ImportMissingFiles, ImportMissingPrompt } from "@/api/client";

/** The answer "this query uses the step's common prompt"; every other answer is a file id. */
export const COMMON_PROMPT_ANSWER = "common-prompt";

/** Answers by field path. */
export type PromptAnswers = Readonly<Record<string, string>>;

export interface StepPrompts {
  step: string;
  prompts: ImportMissingPrompt[];
}

export function promptsByStep(prompts: readonly ImportMissingPrompt[]): StepPrompts[] {
  const steps = new Map<string, ImportMissingPrompt[]>();
  for (const prompt of prompts) steps.set(prompt.step, [...(steps.get(prompt.step) ?? []), prompt]);
  return [...steps.entries()].map(([step, stepPrompts]) => ({ step, prompts: stepPrompts }));
}

export function lacksNothing(files: ImportMissingFiles): boolean {
  return files.sources.length === 0 && files.prompts.length === 0 && files.outputs.length === 0
    && files.steps_without_names.length === 0;
}

/** Whether the step has a common prompt once the chosen files are attached. */
export function stepOffersCommonPrompt({ prompts }: StepPrompts, answers: PromptAnswers): boolean {
  return prompts.some((prompt) => prompt.has_common_prompt || (prompt.role === "common" && Boolean(answers[prompt.field_path])));
}

export interface PromptAnswerSummary {
  inlineBlobBindings: Record<string, { blob_id: string }>;
  commonPromptQueries: string[];
  /** Queries the import would refuse: they would silently use the common prompt. */
  undecided: number;
  /** Prompts without a file in a step that cannot run without them. */
  open: number;
}

export function summarisePromptAnswers(steps: readonly StepPrompts[], answers: PromptAnswers): PromptAnswerSummary {
  const summary: PromptAnswerSummary = { inlineBlobBindings: {}, commonPromptQueries: [], undecided: 0, open: 0 };
  for (const step of steps) {
    const offersCommon = stepOffersCommonPrompt(step, answers);
    for (const prompt of step.prompts) {
      const answer = answers[prompt.field_path] ?? "";
      const asksForCommon = answer === COMMON_PROMPT_ANSWER;
      // The common prompt can be taken away again after a query was pointed at it.
      if (asksForCommon && offersCommon) summary.commonPromptQueries.push(prompt.field_path);
      else if (answer !== "" && !asksForCommon) summary.inlineBlobBindings[prompt.field_path] = { blob_id: answer };
      else if (prompt.role === "query" && offersCommon) summary.undecided += 1;
      else if (prompt.needed && prompt.role !== "other" && prompt.field_path.startsWith("node:")) summary.open += 1;
    }
  }
  return summary;
}

export interface NamedFile { id: string; filename: string }

function stem(filename: string): string {
  const dot = filename.lastIndexOf(".");
  return dot > 0 ? filename.slice(0, dot) : filename;
}

/**
 * Fill the prompts that have no answer with the file whose name, without its
 * ending, is exactly the prompt's name. `preferred` are the files added in
 * this window: they win over an older file of the same name. Two equally good
 * files fill nothing, and neither does a name that two steps use, because
 * nobody could see which one was meant.
 */
export function matchPromptFiles(
  prompts: readonly ImportMissingPrompt[],
  answers: PromptAnswers,
  files: readonly NamedFile[],
  preferred: ReadonlySet<string>,
): Record<string, string> {
  const next: Record<string, string> = { ...answers };
  const uses = new Map<string, number>();
  for (const prompt of prompts) uses.set(prompt.name, (uses.get(prompt.name) ?? 0) + 1);
  for (const prompt of prompts) {
    if (next[prompt.field_path] || uses.get(prompt.name) !== 1) continue;
    const named = files.filter((file) => stem(file.filename) === prompt.name);
    const added = named.filter((file) => preferred.has(file.id));
    const candidates = added.length > 0 ? added : named;
    if (candidates.length === 1) next[prompt.field_path] = candidates[0].id;
  }
  return next;
}
