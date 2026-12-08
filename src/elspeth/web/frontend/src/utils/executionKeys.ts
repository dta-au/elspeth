import { validate as isUuid, v5 as uuid5 } from "uuid";
import type { PrincipalScope } from "@/types/composerOperations";
import type { Run } from "@/types/index";

const prefix = "elspeth_execution:";

export function executionStorageKey(scope: PrincipalScope, sessionId: string, stateId: string): string {
  return prefix + JSON.stringify([scope.authProvider, scope.principalId, sessionId, stateId]);
}

export function retainExecutionKey(storageKey: string): string {
  const stored = sessionStorage.getItem(storageKey);
  const key = stored !== null && isUuid(stored) ? stored.toLowerCase() : crypto.randomUUID();
  sessionStorage.setItem(storageKey, key);
  return key;
}

export function keyedRunId(sessionId: string, executionKey: string): string | null {
  if (!isUuid(sessionId) || !isUuid(executionKey)) return null;
  // execute_pipeline assigns this UUIDv5 in the fenced admission transaction.
  return uuid5("elspeth:execute:v1:" + executionKey.toLowerCase(), sessionId);
}

export function retireExecutionKey(storageKey: string, key: string): boolean {
  try {
    // A late reply can arrive after a newer launch acquired this slot.
    if (sessionStorage.getItem(storageKey) === key) sessionStorage.removeItem(storageKey);
    return true;
  } catch {
    return false;
  }
}

export function reconcileExecutionKeys(scope: PrincipalScope | null, sessionId: string, runs: Run[]): void {
  if (!scope || runs.length === 0) return;
  // All revisions under this principal and session, including a previously viewed revision.
  const sessionPrefix = prefix + JSON.stringify([scope.authProvider, scope.principalId, sessionId]).slice(0, -1) + ",";
  try {
    const slots = Object.keys(sessionStorage).filter(slot => slot.startsWith(sessionPrefix));
    if (slots.length === 0) return;
    const observed = new Set(runs.filter(run => run.session_id === sessionId).map(run => run.id));
    for (const slot of slots) {
      const key = sessionStorage.getItem(slot);
      if (key === null) continue;
      const runId = keyedRunId(sessionId, key);
      if (runId !== null && observed.has(runId)) retireExecutionKey(slot, key);
    }
  } catch {
    // A denied storage read cannot prevent history or live progress from loading.
  }
}

export function purgeExecutionKeys(): void {
  try {
    for (const slot of Object.keys(sessionStorage)) {
      if (slot.startsWith(prefix)) sessionStorage.removeItem(slot);
    }
  } catch {
    // Signing out must still clear the active identity if storage is unavailable.
  }
}
