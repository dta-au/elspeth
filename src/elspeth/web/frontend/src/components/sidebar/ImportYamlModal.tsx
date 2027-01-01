import { blobLabel } from "@/lib/blobIdentity";
import { type JSX, useDeferredValue, useEffect, useId, useMemo, useRef, useState } from "react";
import { parseDocument } from "yaml";
import * as api from "@/api/client";
import { canRetryUpload, uploadRefusalMessage } from "@/stores/blobStore";
import { UPLOAD_READERS_NOTE } from "@/utils/bytes";
import { ConfirmDialog } from "@/components/common/ConfirmDialog";
import { Button, Input } from "@/components/ui";
import { useFocusTrap } from "@/hooks/useFocusTrap";
import {
  OPEN_CATALOG_EVENT,
  OPEN_IMPORT_YAML_MODAL_EVENT,
} from "@/lib/composer-events";
import { PREFILL_CHAT_INPUT_EVENT } from "@/components/catalog/PluginCard";
import {
  UnavailableComponentRow,
  unavailablePluginDisplayName,
} from "@/components/catalog/UnavailableComponentRow";
import { captureSessionPublicationGuard, useSessionStore } from "@/stores/sessionStore";
import { requestValidateAfterImport } from "@/stores/subscriptions";
import type { ImportMissingFiles, ImportMissingOutput, ImportMissingSource } from "@/api/client";
import type { BlobMetadata } from "@/types/api";
import type { ApiError, PluginPolicyFinding } from "@/types/index";
import { isPromptTextMimeType } from "@/lib/blobBindings";
import { missingPromptMessage } from "@/lib/validationHumaniser";
import {
  COMMON_PROMPT_ANSWER,
  lacksNothing,
  matchPromptFiles,
  promptsByStep,
  summarisePromptAnswers,
  type StepPrompts,
} from "@/lib/importMissingFiles";
import { ImportYamlOutputNames } from "./ImportYamlOutputNames";
import { ImportYamlPromptBindings } from "./ImportYamlPromptBindings";
import { hasCompositionContent } from "@/utils/compositionState";
import { plural } from "@/utils/plural";
import { composerYamlDraft, setComposerYamlDraft, useComposerDraftStore } from "@/stores/composerDraftStore";

export const IMPORT_YAML_CONFIRM_TITLE = "Replace current pipeline";
export const IMPORT_YAML_CONFIRM_CONFIRM_LABEL = "Replace pipeline";
export const IMPORT_YAML_CONFIRM_CANCEL_LABEL = "Keep current pipeline";

/** The existing version remains available after import. */
export function buildImportConfirmMessage(): string {
  return (
    "Importing will replace the current pipeline with the one in this YAML. " +
    "The version you have now stays in your version history, and you can " +
    "revert to it afterwards."
  );
}

/** Success copy -- pinned as a helper so tests assert the exact string. */
export function buildImportSuccessMessage(version: number): string {
  return `Imported as version ${version}.`;
}

export const IMPORT_YAML_NOT_RUNNABLE_INTRO =
  "Validation found problems with this pipeline. It has been saved, but is not ready to run:";
// Used when is_valid is false but the backend sent no validation_errors
// entries -- IMPORT_YAML_NOT_RUNNABLE_INTRO's trailing colon promises a list
// that would otherwise render empty.
export const IMPORT_YAML_NOT_RUNNABLE_INTRO_NO_DETAIL =
  "Validation found problems with this pipeline. It has been saved, but is not ready to run.";

// Mirrors the backend MAX_RUNTIME_YAML_IMPORT_CHARS (web/composer/yaml_importer.py).
export const MAX_IMPORT_YAML_CHARS = 524_288;

export const IMPORT_YAML_422_MESSAGE =
  `This paste could not be imported: it is empty, or larger than the ${MAX_IMPORT_YAML_CHARS / 1024} KB limit.`;
export const IMPORT_YAML_UNSAFE_MESSAGE =
  "Pipeline YAML could not be read safely. Remove aliases or reduce nesting.";

const IMPORT_YAML_GENERIC_ERROR_DETAIL = "Failed to import YAML. Please try again.";

export const IMPORT_YAML_SECTION_KEYS = [
  "sources",
  "transforms",
  "gates",
  "row_unions",
  "aggregations",
  "coalesce",
  "queues",
  "collectors",
  "scopes",
  "sinks",
] as const;

// Client-side import preflight mirrors only the backend's first hard gates:
// syntactically valid YAML, mapping root, and at least one runtime pipeline
// section. Plugin/schema validation remains server-owned.
export const IMPORT_YAML_SECTIONS_REQUIRED_MESSAGE =
  `Pipeline YAML must define at least one pipeline section: ${IMPORT_YAML_SECTION_KEYS.slice(0, -1).join(", ")}, or ${IMPORT_YAML_SECTION_KEYS[IMPORT_YAML_SECTION_KEYS.length - 1]}.`;

export const IMPORT_YAML_SINGULAR_SOURCE_REMOVED_MESSAGE =
  'Section "source" was removed by ADR-025. Use the "sources" mapping instead.';

interface ImportErrorInfo {
  title: string;
  detail: string;
}

function isPluginPolicyReason(
  reason: string | undefined,
): reason is PluginPolicyFinding["reason_code"] {
  return (
    reason === "plugin_not_enabled" ||
    reason === "plugin_not_installed" ||
    reason === "plugin_unavailable" ||
    reason === "credential_unavailable" ||
    reason === "profile_unavailable"
  );
}

/**
 * Map an import failure to display copy.
 *
 * 400s (structural defects, anchors/aliases, unbound blob-storage paths,
 * literal credentials) and 404/409 (blob lookup) all carry a plain,
 * user-language HTTPException detail string from the backend -- rendered
 * verbatim. A plugin-policy 422 carries a structured discriminator and
 * component identity, handled explicitly below. Other 422s come from the
 * request body's own Pydantic field constraint (empty/oversized yaml, or an
 * unknown field), and FastAPI's default validation-error body is an array
 * (not a string), so `parseResponse` cannot extract a usable `detail` from it
 * -- it falls back to `response.statusText` ("Unprocessable Entity"), which
 * is not useful to a user.
 */
function describeImportError(apiErr: ApiError): ImportErrorInfo {
  if (apiErr.status === 422 && isPluginPolicyReason(apiErr.error_type)) {
    const subject =
      apiErr.component_id && apiErr.plugin_id
        ? `Component ${apiErr.component_id} (${apiErr.plugin_id})`
        : "A pipeline component";
    return {
      title: "Could not import this pipeline.",
      detail: `${subject} is ${unavailableReasonLabel(apiErr.error_type).toLowerCase()} under the current plugin policy.`,
    };
  }
  // The credential guard's 422 carries its own public reason and corrective
  // action; it is not a body-validation failure.
  if (
    apiErr.status === 422 &&
    apiErr.error_type === "credential_material_rejected" &&
    apiErr.detail &&
    apiErr.detail.trim().length > 0
  ) {
    return { title: "Could not import this pipeline.", detail: apiErr.detail };
  }
  if (apiErr.status === 422) {
    return { title: "Could not import this paste.", detail: IMPORT_YAML_422_MESSAGE };
  }
  return {
    title: "Could not import this pipeline.",
    detail: apiErr.detail && apiErr.detail.trim().length > 0
      ? apiErr.detail
      : IMPORT_YAML_GENERIC_ERROR_DETAIL,
  };
}

interface ImportSuccessInfo {
  version: number;
  isValid: boolean;
  needsReview: boolean;
  validationErrors: string[];
  pluginPolicyFindings: PluginPolicyFinding[];
}

function unavailableReasonLabel(reason: PluginPolicyFinding["reason_code"]): string {
  return {
    plugin_not_enabled: "Not enabled",
    plugin_not_installed: "Not installed",
    plugin_unavailable: "Unavailable",
    credential_unavailable: "Credential unavailable",
    profile_unavailable: "Profile unavailable",
  }[reason];
}

function pluginKind(pluginId: string): string {
  return pluginId.split(":", 1)[0] || "plugin";
}

type ImportPhase = "draft" | "confirming" | "submitting" | "success";

interface ImportYamlModalProps {
  onClose: () => void;
}

interface ImportYamlDraftAnalysis {
  hasText: boolean;
  canImport: boolean;
  // Whether client-side YAML preflight recognised pipeline sections and
  // produced a real preview. Import stays disabled for syntax/root-section
  // failures; deeper plugin/schema validation remains server-owned.
  sectionsParsed: boolean;
  sourceCount: number;
  stepCount: number;
  outputCount: number;
  validationMessage: string;
}

type ImportYamlSection = (typeof IMPORT_YAML_SECTION_KEYS)[number];

type ImportYamlSectionCountTarget = "source" | "step" | "output" | "metadata";
type ImportYamlSectionContainerShape = "mapping" | "list";

interface ImportYamlSectionMetadata {
  countTarget: ImportYamlSectionCountTarget;
  containerShape: ImportYamlSectionContainerShape;
}

const IMPORT_YAML_SECTION_METADATA = {
  sources: { countTarget: "source", containerShape: "mapping" },
  transforms: { countTarget: "step", containerShape: "list" },
  gates: { countTarget: "step", containerShape: "list" },
  row_unions: { countTarget: "step", containerShape: "list" },
  aggregations: { countTarget: "step", containerShape: "list" },
  coalesce: { countTarget: "step", containerShape: "list" },
  queues: { countTarget: "step", containerShape: "mapping" },
  collectors: { countTarget: "step", containerShape: "list" },
  scopes: { countTarget: "metadata", containerShape: "list" },
  sinks: { countTarget: "output", containerShape: "mapping" },
} as const satisfies Readonly<Record<ImportYamlSection, ImportYamlSectionMetadata>>;

function importYamlSection(key: string): ImportYamlSection | undefined {
  return Object.prototype.hasOwnProperty.call(IMPORT_YAML_SECTION_METADATA, key)
    ? (key as ImportYamlSection)
    : undefined;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function offsetToLineColumn(text: string, offset: number): { line: number; column: number } {
  let line = 1;
  let column = 1;
  const cappedOffset = Math.max(0, Math.min(offset, text.length));
  for (let index = 0; index < cappedOffset; index += 1) {
    if (text[index] === "\n") {
      line += 1;
      column = 1;
    } else {
      column += 1;
    }
  }
  return { line, column };
}

function yamlParseFailureMessage(yamlText: string, error: unknown): string {
  const detail =
    typeof error === "object" &&
    error !== null &&
    "message" in error &&
    typeof error.message === "string"
      ? error.message
      : "Invalid YAML syntax.";
  const offset =
    typeof error === "object" &&
    error !== null &&
    "pos" in error &&
    Array.isArray(error.pos) &&
    typeof error.pos[0] === "number"
      ? error.pos[0]
      : null;
  if (offset === null) {
    return `YAML parse failed: ${detail}`;
  }
  const location = offsetToLineColumn(yamlText, offset);
  return `YAML parse failed near line ${location.line}, column ${location.column}: ${detail}`;
}

function countRecordEntries(value: unknown, sectionName: string): number | string {
  if (!isRecord(value)) {
    return `Section "${sectionName}" must be a mapping.`;
  }
  return Object.keys(value).length;
}

function countSequenceEntries(value: unknown, sectionName: string): number | string {
  if (!Array.isArray(value)) {
    return `Section "${sectionName}" must be a list.`;
  }
  return value.length;
}

function countParsedSectionEntries(
  section: ImportYamlSection,
  value: unknown,
): number | string {
  const { containerShape } = IMPORT_YAML_SECTION_METADATA[section];
  switch (containerShape) {
    case "mapping":
      return countRecordEntries(value, section);
    case "list":
      return countSequenceEntries(value, section);
    default: {
      const exhaustiveShape: never = containerShape;
      return exhaustiveShape;
    }
  }
}

type ImportYamlParsedDocument = ReturnType<typeof parseDocument>;

interface ParsedImportYamlDraft {
  hasText: boolean;
  document: ImportYamlParsedDocument | null;
  root: unknown;
  validationMessage: string | null;
}

function parseImportYamlDraft(yamlText: string): ParsedImportYamlDraft {
  // Python's backend limit counts Unicode code points, not UTF-16 units.
  // Only count code points in the bounded ambiguous interval; do not allocate
  // an Array for arbitrarily large pasted input.
  if (yamlText.length > MAX_IMPORT_YAML_CHARS && (
    yamlText.length > 2 * MAX_IMPORT_YAML_CHARS ||
    Array.from(yamlText).length > MAX_IMPORT_YAML_CHARS
  )) {
    return { hasText: true, document: null, root: null, validationMessage: IMPORT_YAML_422_MESSAGE };
  }
  if (yamlText.trim().length === 0) {
    return { hasText: false, document: null, root: null, validationMessage: null };
  }
  try {
    const document = parseDocument(yamlText, { prettyErrors: false });
    return {
      hasText: true,
      document,
      // The backend refuses aliases before construction. Keep that rule here,
      // before materialization, and contain parser/conversion exceptions.
      root: document.errors.length > 0 ? null : document.toJS({ maxAliasCount: 0 }),
      validationMessage: null,
    };
  } catch {
    return { hasText: true, document: null, root: null, validationMessage: IMPORT_YAML_UNSAFE_MESSAGE };
  }
}

function analyseImportYamlDraftFromParsed(
  yamlText: string,
  parsedDraft: ParsedImportYamlDraft,
): ImportYamlDraftAnalysis {
  if (!parsedDraft.hasText) {
    return {
      hasText: false,
      canImport: false,
      sectionsParsed: false,
      sourceCount: 0,
      stepCount: 0,
      outputCount: 0,
      validationMessage: "Paste YAML to preview it.",
    };
  }

  const parsed = parsedDraft.document;
  if (parsedDraft.validationMessage !== null) {
    return {
      hasText: true,
      canImport: false,
      sectionsParsed: false,
      sourceCount: 0,
      stepCount: 0,
      outputCount: 0,
      validationMessage: parsedDraft.validationMessage,
    };
  }
  if (parsed === null) {
    return {
      hasText: false,
      canImport: false,
      sectionsParsed: false,
      sourceCount: 0,
      stepCount: 0,
      outputCount: 0,
      validationMessage: "Paste YAML to preview it.",
    };
  }
  if (parsed.errors.length > 0) {
    return {
      hasText: true,
      canImport: false,
      sectionsParsed: false,
      sourceCount: 0,
      stepCount: 0,
      outputCount: 0,
      validationMessage: yamlParseFailureMessage(yamlText, parsed.errors[0]),
    };
  }

  const parsedRoot = parsedDraft.root;
  if (!isRecord(parsedRoot)) {
    return {
      hasText: true,
      canImport: false,
      sectionsParsed: false,
      sourceCount: 0,
      stepCount: 0,
      outputCount: 0,
      validationMessage: "Pipeline YAML must be a mapping.",
    };
  }

  if (Object.prototype.hasOwnProperty.call(parsedRoot, "source")) {
    return {
      hasText: true,
      canImport: false,
      sectionsParsed: false,
      sourceCount: 0,
      stepCount: 0,
      outputCount: 0,
      validationMessage: IMPORT_YAML_SINGULAR_SOURCE_REMOVED_MESSAGE,
    };
  }

  const parsedSectionKeys = Object.keys(parsedRoot)
    .map(importYamlSection)
    .filter((section): section is ImportYamlSection => section !== undefined);
  if (parsedSectionKeys.length === 0) {
    return {
      hasText: true,
      canImport: false,
      sectionsParsed: false,
      sourceCount: 0,
      stepCount: 0,
      outputCount: 0,
      validationMessage: IMPORT_YAML_SECTIONS_REQUIRED_MESSAGE,
    };
  }

  let parsedSourceCount = 0;
  let parsedStepCount = 0;
  let parsedOutputCount = 0;
  for (const [key, value] of Object.entries(parsedRoot)) {
    const section = importYamlSection(key);
    if (section === undefined) continue;
    const count = countParsedSectionEntries(section, value);
    if (typeof count === "string") {
      return {
        hasText: true,
        canImport: false,
        sectionsParsed: false,
        sourceCount: 0,
        stepCount: 0,
        outputCount: 0,
        validationMessage: count,
      };
    }
    const target = IMPORT_YAML_SECTION_METADATA[section].countTarget;
    switch (target) {
      case "source":
        parsedSourceCount += count;
        break;
      case "step":
        parsedStepCount += count;
        break;
      case "output":
        parsedOutputCount += count;
        break;
      case "metadata":
        break;
      default: {
        const exhaustiveTarget: never = target;
        return exhaustiveTarget;
      }
    }
  }

  return {
    hasText: true,
    canImport: true,
    sectionsParsed: true,
    sourceCount: parsedSourceCount,
    stepCount: parsedStepCount,
    outputCount: parsedOutputCount,
    validationMessage: "Ready for server validation.",
  };
}

export function analyseImportYamlDraft(yamlText: string): ImportYamlDraftAnalysis {
  return analyseImportYamlDraftFromParsed(
    yamlText,
    parseImportYamlDraft(yamlText),
  );
}

function importYamlCountLine(analysis: ImportYamlDraftAnalysis): string {
  return [
    plural(analysis.sourceCount, "source"),
    plural(analysis.stepCount, "processing step"),
    plural(analysis.outputCount, "output"),
  ].join(", ");
}

function ImportYamlDraftPreview({
  analysis,
  id,
}: {
  analysis: ImportYamlDraftAnalysis;
  id: string;
}): JSX.Element | null {
  if (!analysis.hasText) return null;
  return (
    <section
      id={id}
      className="import-yaml-preview"
      role="status"
      aria-live="polite"
      aria-label="Import YAML preflight"
    >
      {analysis.sectionsParsed && (
        <div className="import-yaml-preview-section">
          <div className="import-yaml-preview-heading">Parsed preview</div>
          <p className="import-yaml-preview-counts">
            {importYamlCountLine(analysis)}
          </p>
        </div>
      )}
      <div className="import-yaml-preview-section">
        <div className="import-yaml-preview-heading">Validation summary</div>
        <p className={analysis.sectionsParsed ? "import-yaml-preview-ok" : "import-yaml-preview-warning"}>
          {analysis.validationMessage}
        </p>
      </div>
    </section>
  );
}

function sourceBindingDetail(source: ImportMissingSource): string {
  return source.path === null ? "This YAML does not name the file." : source.path;
}

/** The path is part of the key: a file chosen for one path does not answer for another. */
function sourceBlobBindingKey(source: ImportMissingSource): string {
  return `${source.name}\u0000${source.path ?? ""}`;
}

function countOpenOutputs(outputs: readonly ImportMissingOutput[], names: Readonly<Record<string, string>>): number {
  return outputs.filter((output) => !names[output.name]?.trim()).length;
}

/** Why Import waits, or what the saved pipeline will still lack. Empty when nothing is open. */
function missingFilesStatus(open: { sources: number; undecided: number; prompts: number; outputs: number }): string {
  if (open.sources > 0) {
    return `Choose a file for ${plural(open.sources, "more source")} before you import.`;
  }
  if (open.undecided > 0) {
    return `Choose a file or the common prompt for ${plural(open.undecided, "more query", "more queries")} before you import.`;
  }
  const later = [
    ...(open.prompts > 0 ? [`${plural(open.prompts, "prompt")} without a file`] : []),
    ...(open.outputs > 0 ? [`${plural(open.outputs, "output")} without a file name`] : []),
  ];
  return later.length === 0 ? ""
    : `Still open: ${later.join(" and ")}. You can import now, but the pipeline cannot run until these are set. To set them later, import the same YAML again.`;
}

function ImportYamlSourceBindings({
  candidates,
  readyBlobs,
  selectedBlobIds,
  selectedRowFiles,
  isLoading,
  loadError,
  uploadPending,
  uploadErrors,
  onSelectBlob,
  onUploadFile,
}: {
  candidates: ImportMissingSource[];
  readyBlobs: BlobMetadata[];
  selectedBlobIds: Record<string, string>;
  /** The files of each source that reads several, in row order. */
  selectedRowFiles: Record<string, string[]>;
  isLoading: boolean;
  loadError: string | null;
  uploadPending: Record<string, boolean>;
  uploadErrors: Record<string, React.ReactNode>;
  onSelectBlob: (candidate: ImportMissingSource, blobId: string) => void;
  onUploadFile: (
    candidate: ImportMissingSource,
    event: React.ChangeEvent<HTMLInputElement>,
  ) => void;
}): JSX.Element | null {
  if (candidates.length === 0) return null;

  return (
    <section
      className="import-yaml-source-bindings"
      aria-label="Source file bindings"
    >
      <div className="import-yaml-source-bindings-heading">
        Source file bindings
      </div>
      <p className="field-hint">{UPLOAD_READERS_NOTE}</p>
      {isLoading && (
        <p className="field-hint" role="status">
          Loading uploaded files...
        </p>
      )}
      {loadError && (
        <div role="alert" className="validation-banner validation-banner-fail">
          {loadError}
        </div>
      )}
      <div className="import-yaml-source-bindings-list">
        {candidates.map((candidate) => {
          const candidateKey = sourceBlobBindingKey(candidate);
          const selectedBlobId = selectedBlobIds[candidateKey] ?? "";
          const pending = Boolean(uploadPending[candidateKey]);
          const uploadError = uploadErrors[candidateKey];
          const several = candidate.takes === "files";
          const rowFiles = selectedRowFiles[candidateKey] ?? [];
          const rowFileNames = rowFiles.map((id) => {
            const file = readyBlobs.find((blob) => blob.id === id);
            return file ? blobLabel(file, readyBlobs) : id;
          });
          return (
            <div
              key={candidateKey}
              className="import-yaml-source-binding-row"
            >
              <div className="import-yaml-source-binding-detail">
                <div className="import-yaml-source-binding-name">
                  {candidate.name}
                </div>
                <code title={sourceBindingDetail(candidate)}>
                  {sourceBindingDetail(candidate)}
                </code>
              </div>
              {!several && (
                <select
                  className="input"
                  aria-label={`Uploaded file for source ${candidate.name}`}
                  value={selectedBlobId}
                  onChange={(event) =>
                    onSelectBlob(candidate, event.target.value)
                  }
                  disabled={isLoading || pending}
                >
                  <option value="">No uploaded file</option>
                  {readyBlobs.map((blob) => (
                    <option key={blob.id} value={blob.id}>
                      {blobLabel(blob, readyBlobs)}
                    </option>
                  ))}
                </select>
              )}
              {several && (
                <p className="field-hint">
                  {rowFiles.length === 0 ? "Choose all files at once: one row for each file." : `${plural(rowFiles.length, "file")}: ${rowFileNames.join(", ")}`}
                </p>
              )}
              <Input
                type="file"
                multiple={several}
                className="input"
                aria-label={`Upload ${several ? "files" : "file"} for source ${candidate.name}`}
                onChange={(event) => onUploadFile(candidate, event)}
                disabled={pending}
              />
              {pending && (
                <p className="field-hint" role="status">
                  Uploading...
                </p>
              )}
              {uploadError && (
                <p className="validation-banner-fail-title" role="alert">
                  {uploadError}
                </p>
              )}
            </div>
          );
        })}
      </div>
    </section>
  );
}

/**
 * Import-YAML modal: paste or load-from-file, confirm when replacing a
 * non-trivial pipeline, submit, and render the outcome. Mounted only while
 * open (by ImportYamlModalHost), so `useFocusTrap`'s `active` is always true:
 * mount IS open, matching the application's focus/Escape/backdrop idiom.
 */
export function ImportYamlModal({ onClose }: ImportYamlModalProps): JSX.Element {
  const activeSessionId = useSessionStore((s) => s.activeSessionId);
  const compositionState = useSessionStore((s) => s.compositionState);
  const compositionStateLoaded = useSessionStore((s) => s.compositionStateLoaded);
  const isComposing = useSessionStore((s) => s.isComposing);
  const selectSession = useSessionStore((s) => s.selectSession);

  const [yamlText, setYamlText] = useState(() => activeSessionId ? composerYamlDraft(activeSessionId) : "");
  const [phase, setPhase] = useState<ImportPhase>("draft");
  const [error, setError] = useState<ImportErrorInfo | null>(null);
  const [successInfo, setSuccessInfo] = useState<ImportSuccessInfo | null>(null);
  const [availableBlobs, setAvailableBlobs] = useState<BlobMetadata[]>([]);
  const [blobsLoading, setBlobsLoading] = useState(false);
  const [blobsLoadError, setBlobsLoadError] = useState<string | null>(null);
  const [sourceBlobBindings, setSourceBlobBindings] = useState<Record<string, string>>({});
  const [sourceUploadPending, setSourceUploadPending] = useState<Record<string, boolean>>({});
  const [sourceUploadErrors, setSourceUploadErrors] = useState<Record<string, React.ReactNode>>({});

  const [sourceRowFiles, setSourceRowFiles] = useState<Record<string, string[]>>({});
  const [outputNames, setOutputNames] = useState<Record<string, string>>({});
  const [checked, setChecked] = useState<{ sessionId: string; yaml: string; files: ImportMissingFiles } | null>(null);
  const [promptAnswers, setPromptAnswers] = useState<Record<string, string>>({});
  const [addedPromptFileIds, setAddedPromptFileIds] = useState<ReadonlySet<string>>(new Set());
  const [promptUploadStatus, setPromptUploadStatus] = useState<string | null>(null);
  const [promptUploadError, setPromptUploadError] = useState<React.ReactNode>(null);

  const dialogRef = useRef<HTMLDivElement>(null);
  const errorRef = useRef<HTMLDivElement>(null);
  const successCloseRef = useRef<HTMLButtonElement>(null);
  const titleId = useId();
  const textareaId = useId();
  const fileInputId = useId();
  const errorId = useId();
  const draftPreviewId = useId();

  useFocusTrap(dialogRef, true, ".import-yaml-textarea");

  useEffect(() => () => { if (activeSessionId) setComposerYamlDraft(activeSessionId, ""); }, [activeSessionId]);

  const isSubmitting = phase === "submitting";
  // Parse the deferred text once per settled draft. The preview and source
  // binding discovery both consume this shared result; submit still sends the
  // live textarea value from yamlText.
  const deferredYamlText = useDeferredValue(yamlText);
  const isDraftAnalysisPending = yamlText !== deferredYamlText;
  const parsedDraft = useMemo(
    () => parseImportYamlDraft(deferredYamlText),
    [deferredYamlText],
  );
  const draftAnalysis = useMemo(
    () => analyseImportYamlDraftFromParsed(deferredYamlText, parsedDraft),
    [deferredYamlText, parsedDraft],
  );
  // The export of this very session, imported unchanged: its files are known.
  const exportedBinding = useSessionStore((s) => s.exportedYamlBlobBinding);
  const replayedSourceIds = useMemo(
    () => exportedBinding && exportedBinding.sessionId === activeSessionId && exportedBinding.yaml.trim() === yamlText.trim()
      ? exportedBinding.sourceBlobIds ?? {}
      : {},
    [exportedBinding, activeSessionId, yamlText],
  );
  // The server's answer counts for exactly the text it was given.
  const missingFiles = checked !== null && checked.sessionId === activeSessionId && checked.yaml === yamlText ? checked.files : null;
  const missingSources = (missingFiles?.sources ?? []).filter((source) => !(source.name in replayedSourceIds));
  const missingOutputs = missingFiles?.outputs ?? [];
  const missingPrompts = missingFiles?.prompts ?? [];
  const readyBlobs = useMemo(
    () => availableBlobs.filter((blob) => blob.status === "ready"),
    [availableBlobs],
  );
  const promptSteps = promptsByStep(missingPrompts);
  const promptSummary = summarisePromptAnswers(promptSteps, promptAnswers);
  const promptFiles = useMemo(
    () => readyBlobs.filter((blob) => isPromptTextMimeType(blob.mime_type)),
    [readyBlobs],
  );
  const openSources = missingSources.filter((source) => {
    const key = sourceBlobBindingKey(source);
    return source.takes === "files" ? !sourceRowFiles[key]?.length : !sourceBlobBindings[key];
  }).length;
  const canSubmitYaml = !isDraftAnalysisPending && draftAnalysis.canImport
    && openSources === 0 && promptSummary.undecided === 0 && promptUploadStatus === null;
  const needsUploadedFiles = missingSources.length > 0 || missingPrompts.length > 0;
  const hasPendingSourceUpload = missingSources.some((source) =>
    Boolean(sourceUploadPending[sourceBlobBindingKey(source)]),
  );
  const filesStatus = missingFilesStatus({
    sources: openSources,
    undecided: promptSummary.undecided,
    prompts: promptSummary.open,
    outputs: countOpenOutputs(missingOutputs, outputNames),
  });
  // Escape/backdrop close while drafting or after a result; NOT while the
  // nested ConfirmDialog owns the keyboard (its own Escape handler applies),
  // and not mid-submit (avoid abandoning the request with no feedback).
  const canClose = phase === "draft" || phase === "success";

  useEffect(() => {
    function handleKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape" && canClose) {
        e.preventDefault();
        onClose();
      }
    }
    document.addEventListener("keydown", handleKeyDown);
    return () => document.removeEventListener("keydown", handleKeyDown);
  }, [canClose, onClose]);

  // Each refusal has a new error object, even when the message repeats.
  useEffect(() => {
    if (error) errorRef.current?.focus();
  }, [error]);

  // On the draft→success transition the draft body (and any ConfirmDialog)
  // unmounts; ConfirmDialog's focus-trap cleanup would otherwise restore focus
  // to the now-disabled Import button, dropping focus to <body>. Move focus to
  // the success Close button so keyboard/AT users land on a real control and
  // the success status is in reading order.
  useEffect(() => {
    if (phase === "success") {
      successCloseRef.current?.focus();
    }
  }, [phase]);

  useEffect(() => {
    if (!activeSessionId || !needsUploadedFiles) {
      setAvailableBlobs([]);
      setBlobsLoadError(null);
      setBlobsLoading(false);
      return;
    }

    let cancelled = false;
    setBlobsLoading(true);
    setBlobsLoadError(null);
    void api
      .listBlobs(activeSessionId)
      .then((blobs) => {
        if (!cancelled) {
          setAvailableBlobs(blobs);
        }
      })
      .catch((err: unknown) => {
        if (!cancelled) {
          const message =
            err instanceof Error ? err.message : "Could not load uploaded files.";
          setBlobsLoadError(message);
        }
      })
      .finally(() => {
        if (!cancelled) {
          setBlobsLoading(false);
        }
      });

    return () => {
      cancelled = true;
    };
  }, [activeSessionId, needsUploadedFiles]);

  function handleFileChange(event: React.ChangeEvent<HTMLInputElement>): void {
    const file = event.target.files?.[0];
    // Reset the input so re-selecting the same file still fires onChange.
    event.target.value = "";
    if (!file) return;
    // UTF-8 needs at most four bytes per admitted backend character. Refuse
    // files that cannot fit before FileReader loads their contents.
    if (file.size > 4 * MAX_IMPORT_YAML_CHARS) {
      setError({ title: "Could not import the selected file.", detail: IMPORT_YAML_422_MESSAGE });
      return;
    }
    const reader = new FileReader();
    reader.onload = () => {
      if (typeof reader.result === "string") {
        setYamlText(reader.result);
        if (activeSessionId) setComposerYamlDraft(activeSessionId, "");
        setError(null);
      }
    };
    reader.onerror = () => {
      setError({
        title: "Could not read the selected file.",
        detail: "Try choosing the file again, or paste the YAML directly.",
      });
    };
    reader.readAsText(file);
  }

  function handleSourceBlobSelect(
    candidate: ImportMissingSource,
    blobId: string,
  ): void {
    const candidateKey = sourceBlobBindingKey(candidate);
    setSourceBlobBindings((current) => {
      const next = { ...current };
      if (blobId) {
        next[candidateKey] = blobId;
      } else {
        delete next[candidateKey];
      }
      return next;
    });
  }

  async function handleSourceFileUpload(
    candidate: ImportMissingSource,
    event: React.ChangeEvent<HTMLInputElement>,
    files = Array.from(event.target.files ?? []), rowFiles: string[] = [],
  ): Promise<void> {
    event.target.value = "";
    if (files.length === 0 || !activeSessionId) return;
    const candidateKey = sourceBlobBindingKey(candidate);

    setSourceUploadPending((current) => ({ ...current, [candidateKey]: true }));
    setSourceUploadErrors((current) => {
      const next = { ...current };
      delete next[candidateKey];
      return next;
    });
    try {
      for (const file of files.slice(rowFiles.length)) {
        const blob = await api.uploadBlob(activeSessionId, file);
        setAvailableBlobs((current) => [
          blob,
          ...current.filter((candidate) => candidate.id !== blob.id),
        ]);
        if (candidate.takes === "files") rowFiles.push(blob.id);
        else setSourceBlobBindings((current) => ({ ...current, [candidateKey]: blob.id }));
      }
      // A second choice replaces the first, as a file field does.
      if (candidate.takes === "files") setSourceRowFiles((current) => ({ ...current, [candidateKey]: rowFiles }));
    } catch (err) {
      const message = <>{uploadRefusalMessage(err)} {canRetryUpload(err) && <Button onClick={() => void handleSourceFileUpload(candidate, event, files, rowFiles)}>Retry</Button>}</>;
      setSourceUploadErrors((current) => ({ ...current, [candidateKey]: message }));
    } finally {
      setSourceUploadPending((current) => {
        const next = { ...current };
        delete next[candidateKey];
        return next;
      });
    }
  }

  async function handlePromptFilesAdded(event: React.ChangeEvent<HTMLInputElement>, files = Array.from(event.target.files ?? [])) {
    event.target.value = "";
    if (files.length === 0 || !activeSessionId) return;
    setPromptUploadError(null);
    const failed: {file: File; message: string; error: unknown}[] = [];
    for (const [index, file] of files.entries()) {
      setPromptUploadStatus(`Uploading ${index + 1} of ${files.length}…`);
      try {
        const blob = await api.uploadBlob(activeSessionId, file);
        setAvailableBlobs((current) => [blob, ...current.filter((other) => other.id !== blob.id)]);
        setAddedPromptFileIds((current) => new Set([...current, blob.id]));
      } catch (err) {
        failed.push({file, error: err, message: `${file.name}: ${uploadRefusalMessage(err)}`});
      }
    }
    setPromptUploadStatus(null);
    if (failed.length > 0) {
      const retry = failed.filter(f => canRetryUpload(f.error)).map(f => f.file);
      setPromptUploadError(<>{`${plural(failed.length, "file was", "files were")} not uploaded. ${failed.map(f => f.message).join("; ")}`}
        {retry.length > 0 && <Button onClick={() => void handlePromptFilesAdded(event, retry)}>Retry</Button>}</>);
    }
  }

  function handleUseCommonForRest(step: StepPrompts): void {
    setPromptAnswers((current) => {
      const next = { ...current };
      for (const prompt of step.prompts) {
        if (prompt.role === "query" && !next[prompt.field_path]) next[prompt.field_path] = COMMON_PROMPT_ANSWER;
      }
      return next;
    });
  }

  async function doImport(): Promise<void> {
    if (useSessionStore.getState().isComposing || !activeSessionId) return setPhase("draft");
    const isCurrent = captureSessionPublicationGuard(activeSessionId);
    if (!isCurrent()) return setPhase("draft");
    setError(null);
    setPhase("submitting");
    try {
      // Re-supply the export's source_blob_ids sidecar so a blob-backed source
      // rebinds instead of 400-ing as unbound blob storage. Gate on BOTH the
      // session and an exact YAML match: blob refs are session-scoped, and a
      // sidecar naming a source absent from an edited paste would 400. On any
      // mismatch we send no sidecar and the user chooses the file in its row.
      const sourceBlobIds: Record<string, string> = { ...replayedSourceIds };
      const answers: api.ImportAnswers = {};
      for (const source of missingSources) {
        const key = sourceBlobBindingKey(source);
        if (source.takes === "files") {
          answers.source_blob_rows = { ...answers.source_blob_rows, [source.name]: { blob_ids: sourceRowFiles[key] ?? [] } };
        } else {
          sourceBlobIds[source.name] = sourceBlobBindings[key];
        }
      }
      if (Object.keys(promptSummary.inlineBlobBindings).length > 0) answers.inline_blob_bindings = promptSummary.inlineBlobBindings;
      if (promptSummary.commonPromptQueries.length > 0) answers.common_prompt_queries = promptSummary.commonPromptQueries;
      for (const output of missingOutputs) {
        const name = outputNames[output.name]?.trim();
        if (!name) continue;
        answers.sink_path_bindings = {
          ...answers.sink_path_bindings,
          [output.name]: { ...answers.sink_path_bindings?.[output.name], [output.option]: { folder: "outputs", relative_path: name } },
        };
      }
      const sourceIds = Object.keys(sourceBlobIds).length > 0 ? sourceBlobIds : undefined;
      const result = Object.keys(answers).length > 0
        ? await api.importCompositionYaml(activeSessionId, yamlText, sourceIds, answers)
        : sourceIds
          ? await api.importCompositionYaml(activeSessionId, yamlText, sourceIds)
          : await api.importCompositionYaml(activeSessionId, yamlText);
      if (!isCurrent()) return setPhase("draft");
      const findings = result.validation_errors ?? [];
      setSuccessInfo({
        version: result.version,
        isValid: result.is_valid,
        needsReview: findings.some((error) => error.error_code === "interpretation_review_pending"),
        validationErrors: findings.filter((error) => error.error_code !== "interpretation_review_pending")
          .map((error) => missingPromptMessage(error, result.nodes) ?? error.message),
        pluginPolicyFindings: result.plugin_policy_findings ?? [],
      });
      setComposerYamlDraft(activeSessionId, "");
      setPhase("success");
      // Reuse the existing session-load refetch to sync the full canonical
              // state (messages, compositionState, proposals,
      // versions) -- the same mechanism selectSession already provides for
      // any session-context change. There is no dedicated "refresh current
      // session" action to call instead; growing one was out of this
      // change's ownership (sessionStore.ts).
      //
      // Validation goes through the auto-validation queue, never a direct
      // executionStore.validate(): selectSession clears validationResult
      // (R4-H3), and publishing the imported head usually makes the
      // auto-validate subscriber POST /validate for it already — a direct
      // call beside it was a second, duplicate POST. Once the head is
      // published, requestValidateAfterImport covers the case the subscriber
      // skips (imported content equal to the previous head, verdict carried
      // forward) with a forced queue entry, so the banner always reflects
      // the post-import server verdict.
      const importedSessionId = activeSessionId;
      void selectSession(importedSessionId).then(() => {
        requestValidateAfterImport(importedSessionId);
      });
    } catch (err) {
      if (isCurrent()) setError(describeImportError(err as ApiError));
      setPhase("draft");
    }
  }

  function requestDisabledComponentRemoval(finding: PluginPolicyFinding): void {
    window.dispatchEvent(
      new CustomEvent(PREFILL_CHAT_INPUT_EVENT, {
        detail: `Remove disabled component ${finding.component_id} (${finding.plugin_id}) from this pipeline.`,
      }),
    );
    onClose();
  }

  function requestDisabledComponentReplacement(): void {
    onClose();
    window.dispatchEvent(new CustomEvent(OPEN_CATALOG_EVENT));
  }

  /**
   * The first press asks the server what this YAML lacks, and shows it. The
   * YAML leaves the browser only now, as the hint under the file field says.
   * False when there is something to fill in, or the server refused the YAML.
   */
  async function readyToImport(): Promise<boolean> {
    if (missingFiles !== null) return true;
    if (!activeSessionId) return false;
    const isCurrent = captureSessionPublicationGuard(activeSessionId);
    if (!isCurrent()) return false;
    setError(null);
    setPhase("submitting");
    try {
      const files = await api.listFilesMissingFromImport(activeSessionId, yamlText);
      if (!isCurrent()) {
        setPhase("draft");
        return false;
      }
      // Answers belong to the text they were given for. The uploaded files stay in the lists.
      setPromptAnswers({});
      setOutputNames({});
      setChecked({ sessionId: activeSessionId, yaml: yamlText, files });
      const sources = files.sources.filter((source) => !(source.name in replayedSourceIds));
      if (lacksNothing({ ...files, sources })) return true;
    } catch (err) {
      if (isCurrent()) setError(describeImportError(err as ApiError));
    }
    setPhase("draft");
    return false;
  }

  async function handleSubmitClick(): Promise<void> {
    if (!canSubmitYaml || !(await readyToImport())) return;
    // Confirm before a destructive replace when the session HAS content, and
    // also when its state is not yet known (mid-refetch, or a failed load
    // that left compositionState null): treating "unknown" as "empty" would
    // silently replace a real pipeline with no confirmation. Only a loaded,
    // confirmed-empty composition skips the confirm step.
    if (!compositionStateLoaded || hasCompositionContent(compositionState)) {
      setPhase("confirming");
    } else {
      void doImport();
    }
  }

  return (
    <>
      <div
        className="yaml-modal-backdrop"
        data-testid="import-yaml-modal-backdrop"
        onClick={() => canClose && onClose()}
        aria-hidden="true"
      />
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        className="yaml-modal"
      >
        <header className="yaml-modal-header">
          <h2 id={titleId}>Import YAML</h2>
          <Button
            variant="bare"
            className="yaml-modal-close"
            onClick={onClose}
            disabled={!canClose}
            aria-disabled={!canClose ? true : undefined}
            aria-label="Close import YAML"
          >
            ×
          </Button>
        </header>
        <div className="yaml-modal-body">
          {phase !== "success" && (
            <div className="import-yaml-body">
              {error && (
                <div
                  ref={errorRef}
                  id={errorId}
                  role="alert"
                  tabIndex={-1}
                  className="validation-banner validation-banner-fail"
                >
                  <div className="validation-banner-fail-title">{error.title}</div>
                  <div>{error.detail}</div>
                </div>
              )}
              <div>
                <label htmlFor={textareaId} className="field-label">
                  Pipeline YAML
                </label>
                <textarea
                  id={textareaId}
                  className="textarea input-mono import-yaml-textarea"
                  value={yamlText}
                  onChange={(e) => { setYamlText(e.target.value); if (activeSessionId) setComposerYamlDraft(activeSessionId, e.target.value); }}
                  aria-describedby={
                    [
                      error ? errorId : null,
                      draftAnalysis.hasText ? draftPreviewId : null,
                    ]
                      .filter((id): id is string => id !== null)
                      .join(" ") || undefined
                  }
                  disabled={isSubmitting}
                  placeholder="Paste exported pipeline YAML here"
                  rows={14}
                />
              </div>
              <div className="import-yaml-file-row">
                <label htmlFor={fileInputId} className="field-label">
                  Or choose a .yaml file
                </label>
                <Input
                  id={fileInputId}
                  type="file"
                  accept=".yaml,.yml,text/yaml,application/x-yaml"
                  className="input"
                  onChange={handleFileChange}
                  disabled={isSubmitting}
                />
                <p className="field-hint">
                  The file is read in your browser only — nothing is
                  uploaded until you click Import. If the pipeline needs
                  files, Import first lists them here.
                </p>
              </div>
              <ImportYamlDraftPreview analysis={draftAnalysis} id={draftPreviewId} />
              <ImportYamlSourceBindings
                candidates={missingSources}
                readyBlobs={readyBlobs}
                selectedBlobIds={sourceBlobBindings}
                selectedRowFiles={sourceRowFiles}
                isLoading={blobsLoading}
                loadError={blobsLoadError}
                uploadPending={sourceUploadPending}
                uploadErrors={sourceUploadErrors}
                onSelectBlob={handleSourceBlobSelect}
                onUploadFile={(candidate, event) => {
                  void handleSourceFileUpload(candidate, event);
                }}
              />
              <ImportYamlPromptBindings
                steps={promptSteps}
                files={promptFiles}
                answers={promptAnswers}
                disabled={isSubmitting || blobsLoading}
                uploadStatus={promptUploadStatus}
                uploadError={promptUploadError}
                onAnswer={(fieldPath, answer) =>
                  setPromptAnswers((current) => ({ ...current, [fieldPath]: answer }))
                }
                onUseCommonForRest={handleUseCommonForRest}
                onAddFiles={(event) => {
                  void handlePromptFilesAdded(event);
                }}
                onMatchByName={() =>
                  setPromptAnswers((current) =>
                    matchPromptFiles(missingPrompts, current, promptFiles, addedPromptFileIds),
                  )
                }
              />
              <ImportYamlOutputNames
                outputs={missingOutputs}
                names={outputNames}
                disabled={isSubmitting}
                onName={(output, name) => setOutputNames((current) => ({ ...current, [output]: name }))}
              />
              {missingFiles !== null && missingFiles.steps_without_names.length > 0 && (
                <p className="import-yaml-preview-warning">
                  {`The export does not say which files these steps read: ${missingFiles.steps_without_names.join(", ")}. Attach them in the session after the import.`}
                </p>
              )}
              {missingPrompts.filter((file) => (file.role === "other" || !file.field_path.startsWith("node:")) && !promptAnswers[file.field_path]).map((file) => (
                <p key={file.field_path} className="import-yaml-preview-warning" role="status">
                  {file.field_path.startsWith("node:")
                    ? `Step ${file.step} has no file for ${file.name}. Rows fail if its prompt uses that value. Import the same YAML again and add the file.`
                    : `No file chosen for ${file.name} in ${file.step}. Choose a file to restore this option.`}
                </p>
              ))}
              {filesStatus !== "" && <p className="import-yaml-preview-warning" role="status">{filesStatus}</p>}
              <div className="import-yaml-actions">
                <Button onClick={onClose} disabled={isSubmitting}>
                  Cancel
                </Button>
                <Button
                  variant="primary"
                  disabled={isComposing || !canSubmitYaml || isSubmitting || hasPendingSourceUpload}
                  onClick={() => void handleSubmitClick()}
                >
                  {isSubmitting ? "Importing…" : "Import"}
                </Button>
              </div>
              {isSubmitting && (
                <div role="status" aria-live="polite" className="sr-only">
                  Importing your pipeline YAML.
                </div>
              )}
            </div>
          )}
          {phase === "confirming" && (
            <ConfirmDialog
              title={IMPORT_YAML_CONFIRM_TITLE}
              message={buildImportConfirmMessage()}
              confirmLabel={IMPORT_YAML_CONFIRM_CONFIRM_LABEL}
              cancelLabel={IMPORT_YAML_CONFIRM_CANCEL_LABEL}
              onConfirm={() => void doImport()}
              onCancel={() => setPhase("draft")}
            />
          )}
          {phase === "success" && successInfo && (
            <div className="import-yaml-body">
              <div className="validation-banner validation-banner-pass" role="status">
                {buildImportSuccessMessage(successInfo.version)}
                {successInfo.needsReview && <p>Review this pipeline before running it.</p>}
              </div>
              {!successInfo.isValid && (!successInfo.needsReview || successInfo.validationErrors.length > 0) && (
                <div className="validation-banner validation-banner-fail" role="alert">
                  <div className="validation-banner-fail-title">
                    {successInfo.validationErrors.length > 0
                      ? IMPORT_YAML_NOT_RUNNABLE_INTRO
                      : IMPORT_YAML_NOT_RUNNABLE_INTRO_NO_DETAIL}
                  </div>
                  {successInfo.validationErrors.length > 0 && (
                    <ul className="validation-banner-fail-list">
                      {successInfo.validationErrors.map((message, index) => (
                        <li key={index} className="validation-banner-error-item">
                          {message}
                        </li>
                      ))}
                    </ul>
                  )}
                </div>
              )}
              {successInfo.pluginPolicyFindings.length > 0 && (
                <section
                  role="region"
                  aria-labelledby="import-disabled-components-title"
                  className="validation-banner validation-banner-fail"
                >
                  <div
                    id="import-disabled-components-title"
                    className="validation-banner-fail-title"
                  >
                    Unavailable saved components
                  </div>
                  <ul className="validation-banner-fail-list">
                    {successInfo.pluginPolicyFindings.map((finding) => (
                      <UnavailableComponentRow
                        key={`${finding.component_id}:${finding.plugin_id}`}
                        finding={finding}
                        reasonLabel={unavailableReasonLabel(finding.reason_code)}
                        actions={
                          <>
                            <Button
                              className="btn-small"
                              aria-label={`Remove disabled component ${finding.component_id} (${unavailablePluginDisplayName(finding.plugin_id)})`}
                              title={finding.plugin_id}
                              onClick={() => requestDisabledComponentRemoval(finding)}
                            >
                              Remove
                            </Button>
                            <Button
                              className="btn-small"
                              aria-label={`Replace disabled component ${finding.component_id} (${unavailablePluginDisplayName(finding.plugin_id)}) with an available ${pluginKind(finding.plugin_id)}`}
                              title={finding.plugin_id}
                              onClick={requestDisabledComponentReplacement}
                            >
                              Replace
                            </Button>
                          </>
                        }
                      />
                    ))}
                  </ul>
                </section>
              )}
              <div className="import-yaml-actions">
                <Button ref={successCloseRef} variant="primary" onClick={onClose}>
                  Close
                </Button>
              </div>
            </div>
          )}
        </div>
      </div>
    </>
  );
}

export function ImportYamlModalHost(): JSX.Element | null {
  const activeSessionId = useSessionStore((s) => s.activeSessionId);
  const recoveredYaml = useComposerDraftStore((state) => activeSessionId === null ? undefined : state.drafts.get(JSON.stringify(["yaml", activeSessionId])));
  const [isOpen, setIsOpen] = useState(false);

  useEffect(() => {
    function handleOpen() {
      if (useSessionStore.getState().activeSessionId) {
        setIsOpen(true);
      }
    }

    window.addEventListener(OPEN_IMPORT_YAML_MODAL_EVENT, handleOpen);
    return () =>
      window.removeEventListener(OPEN_IMPORT_YAML_MODAL_EVENT, handleOpen);
  }, []);

  useEffect(() => {
    setIsOpen(false);
  }, [activeSessionId]);

  useEffect(() => { if (recoveredYaml?.kind === "yaml") setIsOpen(true); }, [recoveredYaml]);

  if (!activeSessionId || !isOpen) return null;

  return <ImportYamlModal onClose={() => setIsOpen(false)} />;
}
