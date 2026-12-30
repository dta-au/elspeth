// ============================================================================
// interpretationEventsStore — per-session view of interpretation review events.
//
// Phase 5b Task 3 of 18b-phase-5b-frontend.md.  Holds the local projection
// of interpretation-event state for the LLM-interpretation review surface.
// Wraps the API client (api/client.ts Phase 5b.18b.2 methods) and updates
// store state atomically on success. Failed loads report their status
// separately and leave the current cards and counts in place.
//
// Three slices of state per session:
//
//  1. pendingBySession[sid][eventId] — InterpretationEvent
//     Active "review me" affordances.  Cleared on resolve/opt-out.
//
//  2. resolvedBySession holds the session history, including policy markers.
//     resolvedCountBySession counts human decisions and automatic settlements.
//     NarrativeResults additionally filters approvals to the run window.
//
//  3. optedOutBySession[sid] — boolean
//     Mirror of sessions.interpretation_review_disabled.  Opting out
//     clears the cards on the page. The server settles most reviews of
//     such a session itself; a card it still lists as pending waits for
//     the user and blocks the run, so a later refresh shows it.
//
// Wire validation belongs at the API boundary; TypeScript annotations
// alone do not validate responses. This store consumes the declared event
// contract and owns projection ordering, not wire parsing.
//
// Telemetry: NONE.  The backend Landscape is the canonical record for
// every interpretation-event mutation; emitting client-side telemetry
// would be redundant duplication of audit truth.
// ============================================================================

import { create, type StoreApi } from "zustand";
import * as api from "@/api/client";
import { fetchInterpretationHistory } from "@/api/interpretationHistory";
import type { CompositionState } from "@/types/api";
import type {
  InterpretationEvent,
  InterpretationResolveRequest,
} from "@/types/interpretation";

// ── Types ────────────────────────────────────────────────────────────────────

/**
 * Per-session counters for resolved interpretation events.  Mirrors the
 * three terminal-from-the-store-perspective `InterpretationChoice` values
 * the audit-readiness panel cares about.  `pending` is not a count here
 * (it's derivable from `pendingBySession[sid]` size); `abandoned` is a
 * Phase-11 orphan-cleanup outcome the readiness panel surfaces separately
 * if needed and is not yet wired into this store.
 */
export interface ResolvedCounts {
  accepted_as_drafted: number;
  amended: number;
  opted_out: number;
}

const EMPTY_COUNTS: ResolvedCounts = {
  accepted_as_drafted: 0,
  amended: 0,
  opted_out: 0,
};

function isApproval(event: InterpretationEvent) {
  return event.interpretation_source === "user_approved" && event.kind !== null &&
    (event.choice === "accepted_as_drafted" || event.choice === "amended");
}

/** History needs the recorded value and time in addition to the decision identity. */
export function interpretationHistory(events: readonly InterpretationEvent[]) {
  const approved: InterpretationEvent[] = [];
  const automatic: InterpretationEvent[] = [];
  const counts = { ...EMPTY_COUNTS };
  let damaged = 0;
  let optedOut = false;
  for (const event of events) {
    const choice = event.choice;
    if (choice === "pending" || choice === "superseded" || choice === "abandoned") continue;
    const source = event.interpretation_source;
    if (choice === "opted_out" && source === "auto_interpreted_opt_out" && event.kind === null) {
      optedOut = true;
      continue;
    }
    const noSurface = source === "auto_interpreted_no_surfaces";
    const human = isApproval(event);
    const auto = choice === "opted_out" && (source === "auto_interpreted_opt_out" || noSurface);
    const validValue = noSurface
      ? event.user_term === null && event.accepted_value === null
      : typeof event.user_term === "string" && typeof event.accepted_value === "string";
    if ((!human && !auto) || event.kind === null || !event.resolved_at || !Number.isFinite(Date.parse(event.resolved_at)) || !validValue) {
      damaged++;
      continue;
    }
    counts[choice]++;
    (human ? approved : automatic).push(event);
  }
  return { approved, automatic, counts, damaged, optedOut };
}

export function selectApprovedInterpretations(events: readonly InterpretationEvent[]) {
  return events.filter(isApproval);
}

interface RefreshOrder {
  started: number;
  applied: number;
  history?: { request: number; result: "loading" | "failed" | number };
  lastOmitted?: number; // Follows the displayed history even while a newer request is loading.
}

interface InterpretationEventsState {
  /** Both snapshot endpoints share a session lifetime and request order. */
  refreshRequestBySession: Record<string, symbol>;
  refreshOrderBySession: Record<string, RefreshOrder>;
  refreshFailedBySession: Record<string, boolean>;
  /** Every terminal choice suppresses cards, including uncounted retirements. */
  terminalIdsBySession: Record<string, ReadonlySet<string>>;
  /**
   * Outstanding writes belong to this store lifetime, never a later login.
   * Keyed request → session id so a Run control can tell whether a resolve /
   * opt-out POST for ITS session is still in flight: the server holds that
   * session's COMPOSE fence until the POST returns, and a refreshAll serviced
   * in the post-commit window can drop the card from `pendingBySession`
   * before then (#352). See `interpretationMutationInFlight`.
   */
  mutationRequests: ReadonlyMap<symbol, string>;
  // ── Primary projections ──────────────────────────────────────────────────
  pendingBySession: Record<string, Record<string, InterpretationEvent>>;
  resolvedCountBySession: Record<string, ResolvedCounts>;
  /**
   * Resolved interpretation events keyed by session_id, populated by
   * `refreshAll` (and incrementally by `resolveEvent`). Used by Phase 6B
   * NarrativeResults to filter events by run wall-clock window for
   * overlay rendering — see 19b-phase-6b-frontend.md Task 6.
   *
   * Events arrive in the API's order (chronological by `created_at` /
   * `resolved_at`). The component performs the wall-clock filter; the
   * store does not — keeping ordering responsibilities at the read site
   * means a future schema change (e.g. adding `run_id` to events) only
   * touches the consumer.
   *
   * WRITE-MONOTONIC (elspeth-292505e1c3): `refreshAll` union-merges its
   * snapshot with rows already held locally (by event id) instead of
   * replacing, and `resolveEvent` dedups its append — resolution is
   * terminal server-side, so under any GET/POST response interleaving a
   * row may only ever be added once, never removed or doubled. Rows a
   * snapshot merges in keep API order; local-only rows (resolved after
   * the snapshot's GET) follow them. Explicit omissions are separate
   * from races and withdraw the unreadable value from display.
   */
  resolvedBySession: Record<string, InterpretationEvent[]>;
  optedOutBySession: Record<string, boolean>;

  // ── Actions ──────────────────────────────────────────────────────────────

  /**
   * Refresh the pending-event projection for a session.
   *
   * Calls GET /interpretations?status=pending and overwrites
   * pendingBySession[sessionId] with the result.  Does NOT touch the
   * resolved counts or opt-out flag — use `refreshAll` if those need
   * rehydrating too.
   */
  refreshPending: (sessionId: string) => Promise<void>;

  /**
   * Refresh pending events, resolved counts, and opt-out state for a session.
   *
   * Calls GET /interpretations?status=all and partitions the result:
   *   - pending rows → pendingBySession[sessionId]
   *   - approvals and automatic decisions → resolvedCountBySession[sessionId]
   *   - session opt-out marker → optedOutBySession[sessionId] = true
   *
   * Used on session load to bootstrap the per-session view in one round-trip.
   */
  refreshAll: (sessionId: string) => Promise<void>;
  refreshInBackground: (sessionId: string) => void;

  /**
   * Resolve an interpretation event.
   *
   * On success: removes the event from pendingBySession[sessionId],
   * increments the matching counter in resolvedCountBySession[sessionId],
   * returns the new composition state so the caller can update its
   * own composition-state view atomically.
   *
   * On error: throws (rejection propagated); event projections are untouched
   * (atomicity — if the wire write didn't happen, the projection must
   * not pretend it did).
   */
  resolveEvent: (
    sessionId: string,
    eventId: string,
    body: InterpretationResolveRequest,
  ) => Promise<{ new_state: CompositionState }>;

  /**
   * Record the per-session opt-out decision.
   *
   * Record the preference and refresh outstanding cards. Only subsequent
   * settlements count as automatic decisions, available via /opt_out_summary.
   *
   * On error: throws; event projections are untouched.
   */
  optOut: (sessionId: string) => Promise<void>;

  /**
   * Add a single pending event to the store.
   *
   * Used when a fresh interpretation event arrives via the compose-loop
   * response (the backend creates it inline and we'd rather not round-trip
   * GET /interpretations to surface it).  Idempotent — re-adding the same
   * event ID overwrites the previous entry.
   */
  addPendingEvent: (sessionId: string, event: InterpretationEvent) => void;
}

// ── Helpers ──────────────────────────────────────────────────────────────────

function incrementApproval(prev: Record<string, ResolvedCounts>, sessionId: string, event: InterpretationEvent) {
  const choice = event.choice;
  if ((choice !== "accepted_as_drafted" && choice !== "amended") || !isApproval(event)) {
    throw new Error("Invalid interpretation approval");
  }
  const counts = prev[sessionId] ?? EMPTY_COUNTS;
  return { ...prev, [sessionId]: { ...counts, [choice]: counts[choice] + 1 } };
}

function withMutationRequest(
  requests: ReadonlyMap<symbol, string>,
  request: symbol,
  sessionId: string,
): ReadonlyMap<symbol, string> {
  const next = new Map(requests);
  next.set(request, sessionId);
  return next;
}

function withoutMutationRequest(
  requests: ReadonlyMap<symbol, string>,
  request: symbol,
): ReadonlyMap<symbol, string> {
  const next = new Map(requests);
  next.delete(request);
  return next;
}

/**
 * True while a resolve or opt-out POST for `sessionId` is outstanding. Both
 * hold the session's COMPOSE fence server-side until they return, so a Run
 * dispatched meanwhile is refused with 409 "Session operation is already
 * active" (#352). Read through a selector so callers re-render on change.
 */
export function interpretationMutationInFlight(
  state: Pick<InterpretationEventsState, "mutationRequests">,
  sessionId: string,
): boolean {
  for (const owner of state.mutationRequests.values()) {
    if (owner === sessionId) return true;
  }
  return false;
}

// A pending card received inline during a read survives that read. Cards
// delivered by another read are covered by the newer successful snapshot.
const inlineCards = new WeakSet<InterpretationEvent>();

async function loadSnapshot(
  set: StoreApi<InterpretationEventsState>["setState"],
  get: StoreApi<InterpretationEventsState>["getState"],
  sessionId: string,
  status: "all" | "pending",
) {
  const start = get();
  const pendingAtStart = start.pendingBySession[sessionId] ?? {};
  const lifetime = start.refreshRequestBySession[sessionId] ?? Symbol();
  const prior = start.refreshOrderBySession[sessionId];
  const request = (prior?.started ?? 0) + 1;
  set({
    refreshRequestBySession: { ...start.refreshRequestBySession, [sessionId]: lifetime },
    refreshOrderBySession: {
      ...start.refreshOrderBySession,
      [sessionId]: {
        started: request, applied: prior?.applied ?? 0,
        history: status === "all" ? { request, result: "loading" } : prior?.history,
        lastOmitted: prior?.lastOmitted,
      },
    },
  });
  let events: InterpretationEvent[];
  let omitted: string[] = [];
  try {
    if (status === "pending") events = await api.listInterpretationEvents(sessionId, status);
    else ({ events, omitted_ids: omitted } = await fetchInterpretationHistory(sessionId));
  } catch (error) {
    const state = get();
    if (state.refreshRequestBySession[sessionId] === lifetime) {
      const order = state.refreshOrderBySession[sessionId];
      if (order.history?.request === request) {
        set({ refreshOrderBySession: {
          ...state.refreshOrderBySession, [sessionId]: { ...order, history: { request, result: "failed" } },
        } });
      }
      if (order.started === request) set({ refreshFailedBySession: { ...state.refreshFailedBySession, [sessionId]: true } });
    }
    throw error;
  }

  // Only a successful response retires earlier reads. A store reset
  // invalidates all outstanding requests, even for the same session.
  function accept(state: InterpretationEventsState) {
    if (state.refreshRequestBySession[sessionId] !== lifetime) return null;
    const order = state.refreshOrderBySession[sessionId];
    const latestHistory = order.history?.request === request;
    if (order.applied >= request && !latestHistory) return null;
    return {
      refreshOrderBySession: { ...state.refreshOrderBySession, [sessionId]: {
        ...order, applied: Math.max(request, order.applied),
        history: latestHistory ? { request, result: omitted.length } : order.history,
        lastOmitted: status === "all" ? omitted.length : order.lastOmitted,
      } },
      // An earlier list may lack the card the failed newest request was for,
      // so only the newest request takes the notice away.
      refreshFailedBySession: order.started === request
        ? { ...state.refreshFailedBySession, [sessionId]: false }
        : state.refreshFailedBySession,
    };
  }
  return { events, accept, pendingAtStart, omitted, request };
}

// ── Store ────────────────────────────────────────────────────────────────────

export const useInterpretationEventsStore = create<InterpretationEventsState>(
  (set, get) => ({
    pendingBySession: {},
    resolvedCountBySession: {},
    resolvedBySession: {},
    optedOutBySession: {},
    refreshRequestBySession: {},
    refreshOrderBySession: {},
    refreshFailedBySession: {},
    terminalIdsBySession: {},
    mutationRequests: new Map(),

    async refreshPending(sessionId: string) {
      // The API client returns InterpretationEvent[] (envelope already
      // unwrapped).  Project into the {eventId: event} map.
      const { events, accept, pendingAtStart } = await loadSnapshot(set, get, sessionId, "pending");
      const map: Record<string, InterpretationEvent> = {};
      for (const event of events) {
        map[event.id] = event;
      }
      set((state) => {
        const refresh = accept(state);
        if (!refresh) return state;
        for (const [id, event] of Object.entries(state.pendingBySession[sessionId] ?? {})) {
          if (pendingAtStart[id] !== event && inlineCards.has(event)) map[id] = event;
        }
        const terminalIds = state.terminalIdsBySession[sessionId];
        for (const id of Object.keys(map)) {
          if (terminalIds?.has(id)) delete map[id];
        }
        return {
          ...refresh,
          pendingBySession: {
            ...state.pendingBySession,
            [sessionId]: map,
          },
        };
      });
    },

    refreshInBackground(sessionId) {
      // loadSnapshot reports the failure on the page. Awaited calls still reject.
      void get().refreshAll(sessionId).catch(() => undefined);
    },

    async refreshAll(sessionId: string) {
      const { events, accept, pendingAtStart, omitted, request } = await loadSnapshot(set, get, sessionId, "all");
      const pendingMap: Record<string, InterpretationEvent> = {};
      // Resolved-event list for the Phase 6B NarrativeResults overlay.
      // Preserves API order (chronological); the consumer (NarrativeResults)
      // owns the wall-clock filter. We include every non-pending choice
      // that the counts surface tracks; 'abandoned' rows are skipped here
      // for the same reason they're skipped from counts.
      const resolvedList: InterpretationEvent[] = [];
      for (const event of events) {
        if (event.choice === "pending") {
          pendingMap[event.id] = event;
        } else if (
          event.choice === "accepted_as_drafted" ||
          event.choice === "amended" ||
          event.choice === "opted_out"
        ) {
          resolvedList.push(event);
        }
        // 'abandoned' and 'superseded' rows are not counted in this store;
        // the audit-readiness panel surfaces them via a separate code path
        // if needed.
      }
      set((state) => {
        const refresh = accept(state);
        if (!refresh) return state;
        const terminalIds = new Set(state.terminalIdsBySession[sessionId]);
        for (const id of omitted) terminalIds.add(id);
        for (const event of events) {
          if (event.choice !== "pending") terminalIds.add(event.id);
        }
        // Preserve concurrent POSTs, but retire any explicitly unreadable row.
        const snapshotIds = new Set([...omitted, ...resolvedList.map(event => event.id)]);
        const localOnly = (state.resolvedBySession[sessionId] ?? []).filter(event => !snapshotIds.has(event.id));
        const mergedResolved = [...resolvedList, ...localOnly];
        const { counts, optedOut: optedOutFromHistory } = interpretationHistory(mergedResolved);
        const nextPending: Record<string, InterpretationEvent> = {};
        // Inline compose receipts received after the GET began are absent
        // from its snapshot. Preserve them, unless a terminal row retires them.
        for (const [id, event] of Object.entries(state.pendingBySession[sessionId] ?? {})) {
          if (pendingAtStart[id] !== event && inlineCards.has(event)) pendingMap[id] = event;
        }
        const current = state.refreshOrderBySession[sessionId].applied > request ? state.pendingBySession[sessionId] : pendingMap;
        for (const [id, event] of Object.entries(current ?? {})) {
          if (!terminalIds.has(id)) {
            nextPending[id] = event;
          }
        }

        const optedOut =
          optedOutFromHistory || state.optedOutBySession[sessionId] === true;
        return {
          ...refresh,
          terminalIdsBySession: {
            ...state.terminalIdsBySession,
            [sessionId]: terminalIds,
          },
          pendingBySession: {
            ...state.pendingBySession,
            [sessionId]: nextPending,
          },
          resolvedCountBySession: {
            ...state.resolvedCountBySession,
            [sessionId]: counts,
          },
          resolvedBySession: {
            ...state.resolvedBySession,
            [sessionId]: mergedResolved,
          },
          optedOutBySession: optedOut
            ? { ...state.optedOutBySession, [sessionId]: true }
            : state.optedOutBySession,
        };
      });
    },

    async resolveEvent(
      sessionId: string,
      eventId: string,
      body: InterpretationResolveRequest,
    ) {
      // Register request custody, then call the API. Errors propagate without
      // changing the event projections (atomicity invariant).
      const request = Symbol();
      set((state) => ({
        mutationRequests: withMutationRequest(state.mutationRequests, request, sessionId),
      }));
      let response;
      try {
        response = await api.resolveInterpretation(sessionId, eventId, body);
      } catch (error) {
        set((state) => ({
          mutationRequests: withoutMutationRequest(state.mutationRequests, request),
        }));
        throw error;
      }
      const resolvedEvent = response.event;

      set((state) => {
        if (!state.mutationRequests.has(request)) return state;
        // Remove the event from pending.  Use a fresh inner map rather
        // than mutating the existing one (Zustand selectors compare by
        // reference identity).
        const sessionPending = state.pendingBySession[sessionId];
        const nextSessionPending: Record<string, InterpretationEvent> = {};
        if (sessionPending) {
          for (const [id, evt] of Object.entries(sessionPending)) {
            if (id !== eventId) {
              nextSessionPending[id] = evt;
            }
          }
        }

        // Append the newly resolved event into the resolved-list slice
        // so NarrativeResults (Phase 6B Task 6) can render it without
        // forcing a refreshAll round-trip after every resolve.
        //
        // Dedup by id (elspeth-292505e1c3): a refreshAll whose unlocked
        // GET was serviced in the post-commit window may have delivered
        // this row before our POST response landed. If it did, the
        // snapshot pass already holds the row AND already counted it —
        // appending or bumping again doubles the "Got it" bubble and
        // collides React keys (tail confirmations key on event.id).
        const priorResolved = state.resolvedBySession[sessionId] ?? [];
        const alreadyDelivered = priorResolved.some(
          (event) => event.id === resolvedEvent.id,
        );
        const nextResolved = alreadyDelivered
          ? priorResolved
          : [...priorResolved, resolvedEvent];

        return {
          mutationRequests: withoutMutationRequest(state.mutationRequests, request),
          terminalIdsBySession: {
            ...state.terminalIdsBySession,
            [sessionId]: new Set([
              ...(state.terminalIdsBySession[sessionId] ?? []), eventId,
            ]),
          },
          pendingBySession: {
            ...state.pendingBySession,
            [sessionId]: nextSessionPending,
          },
          resolvedCountBySession: alreadyDelivered
            ? state.resolvedCountBySession
            : incrementApproval(state.resolvedCountBySession, sessionId, resolvedEvent),
          resolvedBySession: {
            ...state.resolvedBySession,
            [sessionId]: nextResolved,
          },
        };
      });

      return { new_state: response.new_state };
    },

    async optOut(sessionId: string) {
      if (get().optedOutBySession[sessionId]) return;
      // Register request custody; API errors leave event projections untouched.
      const request = Symbol();
      set((state) => ({
        mutationRequests: withMutationRequest(state.mutationRequests, request, sessionId),
      }));
      try {
        await api.optOutOfInterpretations(sessionId);
      } catch (error) {
        set((state) => ({
          mutationRequests: withoutMutationRequest(state.mutationRequests, request),
        }));
        throw error;
      }

      // Opt-out changes the policy. Only a server snapshot can retire a card.
      if (get().mutationRequests.has(request) && !get().optedOutBySession[sessionId] &&
          Object.keys(get().pendingBySession[sessionId] ?? {}).length > 0) {
        // A failed read leaves the cards and the retry notice in place.
        await get().refreshPending(sessionId).catch(() => undefined);
      }
      set((state) => {
        if (!state.mutationRequests.has(request)) return state;
        const mutationRequests = withoutMutationRequest(state.mutationRequests, request);
        if (state.optedOutBySession[sessionId]) return { mutationRequests };
        return {
          mutationRequests,
          optedOutBySession: { ...state.optedOutBySession, [sessionId]: true },
        };
      });
    },

    addPendingEvent(sessionId: string, event: InterpretationEvent) {
      // Defensive note: this entry point exists for inline-add from the
      // compose-loop response path.  The caller is responsible for only
      // dispatching pending events here; counts are not touched.
      set((state) => {
        if (state.terminalIdsBySession[sessionId]?.has(event.id)) {
          return state;
        }
        const sessionPending = state.pendingBySession[sessionId] ?? {};
        inlineCards.add(event);
        return {
          pendingBySession: {
            ...state.pendingBySession,
            [sessionId]: { ...sessionPending, [event.id]: event },
          },
        };
      });
    },
  }),
);
