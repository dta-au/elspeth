import type { SetStateAction } from "react";
import { create } from "zustand";
import { canonicalUuid, exactRecord, text } from "@/api/composerOperationDecoder";
import type { PrincipalScope, SubmittedCustody } from "@/types/composerOperations";
import { samePrincipal } from "./composerOperationCustody";
import { promptDraftKey, usePromptDraftStore, type PromptDraft } from "./promptDraftStore";

export const COMPOSER_DRAFT_KEY = "elspeth_expired_composer_drafts_v1";
export const COMPOSER_DRAFT_LIMIT = 4 * 1024 * 1024;
export const COMPOSER_DRAFT_LIFETIME_MS = 30 * 60 * 1000;
export const COMPOSER_DRAFT_STORAGE_WARNING =
  "This tab could not save all unfinished Composer text. Keep this page open and sign in here; leaving may lose that text.";

export type ComposerDraft =
  | Readonly<{ kind: "message"; sessionId: string; text: string }>
  | Readonly<{ kind: "refused_message"; sessionId: string; operationId: string; createdAt: number; text: string }>
  | Readonly<{ kind: "returned_text"; sessionId: string; draftId: string; text: string }>
  | Readonly<{ kind: "file_wiring"; sessionId: string; blobId: string; text: string }>
  | Readonly<{ kind: "yaml"; sessionId: string; text: string }>
  | Readonly<{ kind: "prompt_file" } & PromptDraft>
  | Readonly<{ kind: "message_edit"; sessionId: string; messageId: string; text: string }>
  | Readonly<{ kind: "card_answer"; sessionId: string; eventId: string; text: string }>;

interface DraftEnvelope {
  schema: "expired-composer-drafts.v1";
  scope: PrincipalScope;
  entries: ReadonlyArray<{ expiresAt: number; draft: ComposerDraft }>;
}

interface DraftState {
  drafts: ReadonlyMap<string, ComposerDraft>;
  storageWarning: boolean;
}

const encoder = new TextEncoder();
let activeScope: PrincipalScope | null = null;
let pending: DraftEnvelope | null = null;
let pendingStored = false;
let expiryTimer: ReturnType<typeof setTimeout> | null = null;

export const useComposerDraftStore = create<DraftState>(() => ({
  drafts: new Map(),
  storageWarning: false,
}));

function draftKey(draft: ComposerDraft): string {
  if (draft.kind === "returned_text") return JSON.stringify([draft.kind, draft.sessionId, draft.draftId]);
  if (draft.kind === "file_wiring") return composerBoundDraftKey(draft.kind, draft.sessionId, draft.blobId);
  if (draft.kind === "refused_message") return JSON.stringify([draft.kind, draft.sessionId, draft.operationId]);
  if (draft.kind === "prompt_file") return JSON.stringify([draft.kind, draft.sessionId, draft.nodeId, draft.fieldPath]);
  if (draft.kind === "message_edit") return composerBoundDraftKey(draft.kind, draft.sessionId, draft.messageId);
  if (draft.kind === "card_answer") return composerBoundDraftKey(draft.kind, draft.sessionId, draft.eventId);
  return JSON.stringify([draft.kind, draft.sessionId]);
}

export function composerBoundDraftKey(kind: "message_edit" | "card_answer" | "file_wiring", sessionId: string, objectId: string): string {
  return JSON.stringify([kind, sessionId, objectId]);
}

export function setComposerBoundDraft(kind: "message_edit" | "card_answer" | "file_wiring", sessionId: string, objectId: string, value: string): void {
  const key = composerBoundDraftKey(kind, sessionId, objectId);
  if (kind === "file_wiring") return replaceDraft(value === "" ? null : { kind, sessionId, blobId: objectId, text: value }, key);
  replaceDraft(value === "" ? null : kind === "message_edit" ? { kind, sessionId, messageId: objectId, text: value } : { kind, sessionId, eventId: objectId, text: value }, key);
}

function replaceDraft(draft: ComposerDraft | null, key: string): void {
  useComposerDraftStore.setState((state) => {
    const drafts = new Map(state.drafts);
    if (draft === null) drafts.delete(key);
    else drafts.set(key, draft);
    return { drafts };
  });
}

export function composerMessageDraft(sessionId: string): string {
  const value = useComposerDraftStore.getState().drafts.get(JSON.stringify(["message", sessionId]));
  return value?.kind === "message" ? value.text : "";
}

export function setComposerMessageDraft(sessionId: string, action: SetStateAction<string>): void {
  const key = JSON.stringify(["message", sessionId]);
  const current = composerMessageDraft(sessionId);
  const value = typeof action === "function" ? action(current) : action;
  if (value !== current) replaceDraft(value === "" ? null : { kind: "message", sessionId, text: value }, key);
}

export function composerYamlDraft(sessionId: string): string {
  const value = useComposerDraftStore.getState().drafts.get(JSON.stringify(["yaml", sessionId]));
  return value?.kind === "yaml" ? value.text : "";
}

export function setComposerYamlDraft(sessionId: string, value: string): void {
  replaceDraft(value === "" ? null : { kind: "yaml", sessionId, text: value }, JSON.stringify(["yaml", sessionId]));
}

export function discardComposerDraft(draft: ComposerDraft): void {
  replaceDraft(null, draftKey(draft));
}

function putRefusedMessage(descriptor: SubmittedCustody): void {
  if (descriptor.kind !== "compose_message") return;
  const draft: ComposerDraft = {
    kind: "refused_message",
    sessionId: descriptor.sessionId,
    operationId: descriptor.operationId,
    createdAt: descriptor.createdAt,
    text: descriptor.body.content,
  };
  replaceDraft(draft, draftKey(draft));
}

export function holdRefusedComposerMessage(descriptor: SubmittedCustody): void {
  putRefusedMessage(descriptor);
}

export function restoreRefusedComposerMessage(descriptor: SubmittedCustody): void {
  if (descriptor.kind !== "compose_message") return;
  if (composerMessageDraft(descriptor.sessionId) === "") {
    setComposerMessageDraft(descriptor.sessionId, descriptor.body.content);
  } else {
    putRefusedMessage(descriptor);
  }
}

function decodeDraft(value: unknown): ComposerDraft {
  const kind = exactRecord(value, ["kind", "sessionId", "operationId", "createdAt", "nodeId", "fieldPath", "blobId", "baseSha256", "baseText", "messageId", "eventId", "draftId", "text"], ["kind"]).kind;
  if (kind === "returned_text") {
    const record = exactRecord(value, ["kind", "sessionId", "draftId", "text"]);
    return { kind, sessionId: canonicalUuid(record.sessionId), draftId: canonicalUuid(record.draftId), text: text(record.text) };
  }
  if (kind === "file_wiring") {
    const record = exactRecord(value, ["kind", "sessionId", "blobId", "text"]);
    const draftText = text(record.text);
    if (draftText === "") throw new Error("Empty wiring instructions");
    return { kind, sessionId: canonicalUuid(record.sessionId), blobId: canonicalUuid(record.blobId), text: draftText };
  }
  if (kind === "message" || kind === "yaml") {
    const record = exactRecord(value, ["kind", "sessionId", "text"]);
    const draftText = text(record.text);
    if (draftText === "") throw new Error("Empty composer draft");
    return { kind, sessionId: canonicalUuid(record.sessionId), text: draftText };
  }
  if (kind === "prompt_file") {
    const record = exactRecord(value, ["kind", "sessionId", "nodeId", "fieldPath", "blobId", "baseSha256", "baseText", "text"]);
    const field = (name: "nodeId" | "fieldPath" | "blobId") => { const result = text(record[name]); if (result === "") throw new Error("Empty prompt identity"); return result; };
    const baseSha256 = text(record.baseSha256);
    if (!/^[0-9a-f]{64}$/.test(baseSha256)) throw new Error("Invalid prompt base hash");
    return { kind, sessionId: canonicalUuid(record.sessionId), nodeId: field("nodeId"), fieldPath: field("fieldPath"), blobId: field("blobId"), baseSha256, baseText: text(record.baseText), text: text(record.text) };
  }
  if (kind === "message_edit" || kind === "card_answer") {
    const identity = kind === "message_edit" ? "messageId" : "eventId";
    const record = exactRecord(value, ["kind", "sessionId", identity, "text"]);
    const draftText = text(record.text);
    if (draftText === "") throw new Error("Empty bound composer draft");
    return kind === "message_edit"
      ? { kind, sessionId: canonicalUuid(record.sessionId), messageId: canonicalUuid(record.messageId), text: draftText }
      : { kind, sessionId: canonicalUuid(record.sessionId), eventId: canonicalUuid(record.eventId), text: draftText };
  }
  if (kind !== "refused_message") throw new Error("Unknown composer draft kind");
  const record = exactRecord(value, ["kind", "sessionId", "operationId", "createdAt", "text"]);
  if (typeof record.createdAt !== "number" || !Number.isSafeInteger(record.createdAt) || record.createdAt < 0) throw new Error("Invalid composer draft time");
  const draftText = text(record.text);
  if (draftText === "") throw new Error("Empty composer draft");
  return { kind, sessionId: canonicalUuid(record.sessionId), operationId: canonicalUuid(record.operationId), createdAt: record.createdAt, text: draftText };
}

function decodeEnvelope(raw: string): DraftEnvelope {
  if (encoder.encode(raw).byteLength > COMPOSER_DRAFT_LIMIT) throw new Error("Oversized composer drafts");
  const root = exactRecord(JSON.parse(raw), ["schema", "scope", "entries"]);
  if (root.schema !== "expired-composer-drafts.v1") throw new Error("Unknown composer draft schema");
  const scope = exactRecord(root.scope, ["principalId", "authProvider"]);
  if (typeof scope.principalId !== "string" || scope.principalId === "" ||
      !["local", "oidc", "entra", "vanguard", "google"].includes(String(scope.authProvider))) throw new Error("Invalid composer draft principal");
  if (!Array.isArray(root.entries)) throw new Error("Invalid composer draft entries");
  const entries = root.entries.map((value) => {
    const entry = exactRecord(value, ["expiresAt", "draft"]);
    if (typeof entry.expiresAt !== "number" || !Number.isSafeInteger(entry.expiresAt) || entry.expiresAt < 0) throw new Error("Invalid composer draft expiry");
    return { expiresAt: entry.expiresAt, draft: decodeDraft(entry.draft) };
  });
  if (new Set(entries.map((entry) => draftKey(entry.draft))).size !== entries.length) throw new Error("Duplicate composer draft");
  return { schema: "expired-composer-drafts.v1", scope: { principalId: scope.principalId, authProvider: String(scope.authProvider) }, entries };
}

function clearTimer(): void {
  if (expiryTimer !== null) clearTimeout(expiryTimer);
  expiryTimer = null;
}

function removeStored(): boolean {
  try { sessionStorage.removeItem(COMPOSER_DRAFT_KEY); return true; }
  catch { useComposerDraftStore.setState({ storageWarning: true }); return false; }
}

function dropPending(): void {
  pending = null;
  pendingStored = false;
  clearTimer();
  if (removeStored()) useComposerDraftStore.setState({ storageWarning: false });
}

function scheduleExpiry(): void {
  clearTimer();
  if (pending === null) return;
  const next = Math.min(...pending.entries.map((entry) => entry.expiresAt));
  expiryTimer = setTimeout(sweepExpiredComposerDrafts, Math.max(0, next - Date.now()));
}

export function sweepExpiredComposerDrafts(): void {
  if (pending !== null) {
    const entries = pending.entries.filter((entry) => Date.now() < entry.expiresAt);
    if (entries.length === 0) dropPending();
    else if (entries.length !== pending.entries.length && storePending(entries)) scheduleExpiry();
    return;
  }
  try {
    const raw = sessionStorage.getItem(COMPOSER_DRAFT_KEY);
    if (raw !== null) {
      pending = decodeEnvelope(raw);
      pendingStored = true;
      sweepExpiredComposerDrafts();
    }
  } catch { removeStored(); }
}

function returnedText({ sessionId, text }: ComposerDraft): ComposerDraft {
  return { kind: "returned_text", sessionId, draftId: crypto.randomUUID(), text };
}

export function captureExpiredComposerDrafts(scope: PrincipalScope): void {
  const now = Date.now();
  const entries = new Map((pending?.entries ?? []).map((entry) => [draftKey(entry.draft), entry]));
  const capture = (draft: ComposerDraft) => {
    const key = draftKey(draft);
    const earlier = entries.get(key);
    if (earlier && earlier.draft.text !== draft.text) {
      const returned = returnedText(earlier.draft);
      entries.set(draftKey(returned), { expiresAt: earlier.expiresAt, draft: returned });
    }
    entries.set(key, { expiresAt: now + COMPOSER_DRAFT_LIFETIME_MS, draft });
  };
  for (const draft of useComposerDraftStore.getState().drafts.values()) capture(draft);
  for (const draft of Object.values(usePromptDraftStore.getState().drafts)) {
    capture({ kind: "prompt_file", ...draft });
  }
  activeScope = Object.freeze({ ...scope });
  useComposerDraftStore.setState({ drafts: new Map(), storageWarning: false });
  if (entries.size === 0) return;
  pending = { schema: "expired-composer-drafts.v1", scope: activeScope, entries: [...entries.values()] };
  const raw = JSON.stringify(pending);
  try {
    if (encoder.encode(raw).byteLength > COMPOSER_DRAFT_LIMIT) throw new Error("Composer drafts exceed storage limit");
    sessionStorage.setItem(COMPOSER_DRAFT_KEY, raw);
    pendingStored = true;
  } catch {
    useComposerDraftStore.setState({ storageWarning: true });
  }
  scheduleExpiry();
}

export function authenticateComposerDrafts(scope: PrincipalScope): void {
  sweepExpiredComposerDrafts();
  if (activeScope !== null && !samePrincipal(activeScope, scope)) { purgeComposerDrafts(); activeScope = Object.freeze({ ...scope }); return; }
  activeScope = Object.freeze({ ...scope });
  if (pending === null) {
    try {
      const raw = sessionStorage.getItem(COMPOSER_DRAFT_KEY);
      if (raw !== null) { pending = decodeEnvelope(raw); pendingStored = true; }
    } catch { dropPending(); }
  }
  if (pending !== null && !samePrincipal(pending.scope, scope)) { purgeComposerDrafts(); activeScope = Object.freeze({ ...scope }); return; }
  scheduleExpiry();
}

function storePending(entries: DraftEnvelope["entries"]): boolean {
  if (pending === null) return true;
  if (!pendingStored) { pending = entries.length === 0 ? null : { ...pending, entries }; return true; }
  try {
    if (entries.length === 0) sessionStorage.removeItem(COMPOSER_DRAFT_KEY);
    else sessionStorage.setItem(COMPOSER_DRAFT_KEY, JSON.stringify({ ...pending, entries }));
    pending = entries.length === 0 ? null : { ...pending, entries };
    pendingStored = entries.length > 0;
    return true;
  } catch { useComposerDraftStore.setState({ storageWarning: true }); return false; }
}

export function releaseComposerDrafts(sessionId: string): void {
  sweepExpiredComposerDrafts();
  if (pending === null || activeScope === null || !samePrincipal(pending.scope, activeScope)) return;
  const released = pending.entries.filter((entry) => entry.draft.sessionId === sessionId).map((entry) => entry.draft);
  if (released.length === 0 || !storePending(pending.entries.filter((entry) => entry.draft.sessionId !== sessionId))) return;
  const drafts = new Map(useComposerDraftStore.getState().drafts);
  const messageKey = JSON.stringify(["message", sessionId]);
  if (!drafts.has(messageKey)) {
    const first = released.filter((draft): draft is Extract<ComposerDraft, { kind: "refused_message" }> => draft.kind === "refused_message")
      .sort((a, b) => a.createdAt - b.createdAt)[0];
    if (first !== undefined && !released.some((draft) => draft.kind === "message")) {
      drafts.set(messageKey, { kind: "message", sessionId, text: first.text });
      released.splice(released.indexOf(first), 1);
    }
  }
  for (const draft of released) {
    const current = draft.kind === "prompt_file"
      ? usePromptDraftStore.getState().drafts[promptDraftKey(draft)]
      : drafts.get(draftKey(draft));
    if (current) {
      if (current.text !== draft.text) {
        const returned = returnedText(draft);
        drafts.set(draftKey(returned), returned);
      }
      continue;
    }
    if (draft.kind === "prompt_file") {
      const prompt: PromptDraft = { sessionId: draft.sessionId, nodeId: draft.nodeId, fieldPath: draft.fieldPath, blobId: draft.blobId, baseSha256: draft.baseSha256, baseText: draft.baseText, text: draft.text };
      usePromptDraftStore.setState((state) => ({ drafts: { ...state.drafts, [promptDraftKey(prompt)]: prompt } }));
    } else drafts.set(draftKey(draft), draft);
  }
  useComposerDraftStore.setState({ drafts, storageWarning: pending === null ? false : useComposerDraftStore.getState().storageWarning });
  if (pending === null) clearTimer();
}

export function discardComposerSessionDrafts(sessionId: string): void {
  const visible = new Map(useComposerDraftStore.getState().drafts);
  for (const [key, draft] of visible) if (draft.sessionId === sessionId) visible.delete(key);
  useComposerDraftStore.setState({ drafts: visible });
  usePromptDraftStore.setState((state) => ({ drafts: Object.fromEntries(Object.entries(state.drafts).filter(([, draft]) => draft.sessionId !== sessionId)) }));
  if (pending !== null && storePending(pending.entries.filter((entry) => entry.draft.sessionId !== sessionId)) && pending === null) clearTimer();
}

export function purgeComposerDrafts(): void {
  pending = null;
  pendingStored = false;
  activeScope = null;
  clearTimer();
  try { sessionStorage.removeItem(COMPOSER_DRAFT_KEY); } catch { /* Browser storage is unavailable. */ }
  useComposerDraftStore.setState({ drafts: new Map(), storageWarning: false });
}

export function installComposerDraftExpiryCleanup(): () => void {
  const sweep = () => sweepExpiredComposerDrafts();
  sweep();
  window.addEventListener("pageshow", sweep);
  document.addEventListener("visibilitychange", sweep);
  return () => {
    window.removeEventListener("pageshow", sweep);
    document.removeEventListener("visibilitychange", sweep);
  };
}
