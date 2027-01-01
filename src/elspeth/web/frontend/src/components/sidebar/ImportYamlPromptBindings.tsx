import { blobLabel } from "@/lib/blobIdentity";
import type { ChangeEvent, JSX } from "react";
import type { ImportMissingPrompt } from "@/api/client";
import { Button, Input } from "@/components/ui";
import {
  COMMON_PROMPT_ANSWER,
  stepOffersCommonPrompt,
  type PromptAnswers,
  type StepPrompts,
} from "@/lib/importMissingFiles";
import type { BlobMetadata } from "@/types/api";

function promptLabel(prompt: ImportMissingPrompt): string {
  switch (prompt.role) {
    case "query":
    case "other":
      return prompt.name;
    case "common":
      return "Common prompt";
    case "system":
      return "System prompt";
    default: {
      const exhaustive: never = prompt.role;
      return exhaustive;
    }
  }
}

export interface ImportYamlPromptBindingsProps {
  steps: StepPrompts[];
  files: BlobMetadata[];
  answers: PromptAnswers;
  disabled: boolean;
  /** Progress of the files being added, for example "Uploading 3 of 32…"; null when idle. */
  uploadStatus: string | null;
  uploadError: React.ReactNode;
  onAnswer: (fieldPath: string, answer: string) => void;
  onUseCommonForRest: (step: StepPrompts) => void;
  onAddFiles: (event: ChangeEvent<HTMLInputElement>) => void;
  onMatchByName: () => void;
}

/** One row for each prompt without its file, answered with a file or the step's common prompt. */
export function ImportYamlPromptBindings({
  steps,
  files,
  answers,
  disabled,
  uploadStatus,
  uploadError,
  onAnswer,
  onUseCommonForRest,
  onAddFiles,
  onMatchByName,
}: ImportYamlPromptBindingsProps): JSX.Element | null {
  if (steps.length === 0) return null;
  const busy = disabled || uploadStatus !== null;
  return (
    <section className="import-yaml-source-bindings" aria-label="Files for prompts and other options">
      <div className="import-yaml-source-bindings-heading">Files for prompts and other options</div>
      <p className="field-hint">
        Add all files at once. Match by file name gives q01.txt to the query q01. Check each row before you import.
      </p>
      <div className="import-yaml-prompt-tools">
        <Input type="file" multiple className="input" aria-label="Add files for prompts and other options" onChange={onAddFiles} disabled={busy} />
        <Button onClick={onMatchByName} disabled={busy || files.length === 0}>
          Match by file name
        </Button>
      </div>
      {uploadStatus !== null && <p className="field-hint" role="status">{uploadStatus}</p>}
      {uploadError !== null && <p className="validation-banner-fail-title" role="alert">{uploadError}</p>}
      {steps.map((step) => {
        const offersCommon = stepOffersCommonPrompt(step, answers);
        const hasOpenQuery = step.prompts.some((prompt) => prompt.role === "query" && !answers[prompt.field_path]);
        return (
          <div key={step.step} className="import-yaml-source-bindings-list" role="group" aria-label={`Files for ${step.step}`}>
            <div className="import-yaml-source-binding-name">{step.step}</div>
            {step.prompts.map((prompt) => {
              const answer = answers[prompt.field_path] ?? "";
              return (
                <label key={prompt.field_path} className="import-yaml-prompt-row">
                  <span>{promptLabel(prompt)}</span>
                  <select
                    className="input"
                    aria-label={`File for ${promptLabel(prompt)} in ${step.step}`}
                    value={answer === COMMON_PROMPT_ANSWER && !offersCommon ? "" : answer}
                    onChange={(event) => onAnswer(prompt.field_path, event.target.value)}
                    disabled={busy}
                  >
                    <option value="">No file chosen</option>
                    {prompt.role === "query" && offersCommon && (
                      <option value={COMMON_PROMPT_ANSWER}>Uses the common prompt</option>
                    )}
                    {files.map((file) => <option key={file.id} value={file.id}>{blobLabel(file, files)}</option>)}
                  </select>
                </label>
              );
            })}
            {offersCommon && hasOpenQuery && (
              <Button onClick={() => onUseCommonForRest(step)} disabled={busy}>
                Use the common prompt for the rest
              </Button>
            )}
          </div>
        );
      })}
    </section>
  );
}
