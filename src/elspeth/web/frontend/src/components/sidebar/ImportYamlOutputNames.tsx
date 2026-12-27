import type { JSX } from "react";
import type { ImportMissingOutput } from "@/api/client";
import { Input } from "@/components/ui";

export interface ImportYamlOutputNamesProps {
  outputs: ImportMissingOutput[];
  /** File names by output name. */
  names: Readonly<Record<string, string>>;
  disabled: boolean;
  onName: (output: string, name: string) => void;
}

/** One field for each output without a path. */
export function ImportYamlOutputNames({ outputs, names, disabled, onName }: ImportYamlOutputNamesProps): JSX.Element | null {
  if (outputs.length === 0) return null;
  return (
    <section className="import-yaml-source-bindings" aria-label="Output files">
      <div className="import-yaml-source-bindings-heading">Output files</div>
      <p className="field-hint">Name the file that each output writes, for example results.json. It is kept with this session.</p>
      <div className="import-yaml-source-bindings-list">
        {outputs.map((output) => (
          <label key={output.name} className="import-yaml-prompt-row">
            <span>{output.name}</span>
            <Input
              aria-label={`File name for output ${output.name}`}
              value={names[output.name] ?? ""}
              onChange={(event) => onName(output.name, event.target.value)}
              disabled={disabled}
              autoComplete="off"
              spellCheck={false}
            />
          </label>
        ))}
      </div>
    </section>
  );
}
