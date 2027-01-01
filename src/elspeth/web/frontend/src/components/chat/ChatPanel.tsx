// src/components/chat/ChatPanel.tsx
import {
  Fragment,
  useEffect,
  useMemo,
  useRef,
  useCallback,
  useState,
  type SetStateAction,
} from "react";
import { AlertBanner, Button, Icon } from "@/components/ui";
import {
  createInterpretationResolutionHandler,
  useSessionStore,
} from "@/stores/sessionStore";
import {
  selectApprovedInterpretations,
  useInterpretationEventsStore,
} from "@/stores/interpretationEventsStore";
import type { InterpretationEvent } from "@/types/interpretation";
import type { ValidationEntryDTO } from "@/types/index";
import {
  projectInlineSourceSummary,
  useInlineSourceStore,
} from "@/stores/inlineSourceStore";
import { useComposer } from "@/hooks/useComposer";
import {
  getBlobMetadata,
  downloadBlobContent,
  toInlineSourceProvenance,
} from "@/api/client";
import { MessageBubble } from "./MessageBubble";
import { ComposerOperationOutcomeNotice } from "./ComposerOperationOutcomeNotice";
import { groupIntoTurns, turnRepresentativeMessage, type ChatTurn } from "./turns";
import { ComposingIndicator } from "./ComposingIndicator";
import {
  ChatInput,
  uploadedBlobPromptSentence,
} from "./ChatInput";
import { FreeformIntroduction } from "./FreeformIntroduction";
import { BlobManager } from "@/components/blobs/BlobManager";
import { useBlobStore } from "@/stores/blobStore";
import { actionableProposals } from "./actionableProposals";
import { useCompletionOutcome } from "./completionOutcome";
import { makePhraseFor } from "@/lib/validationHumaniser";
import {
  AcknowledgementStack,
  usePendingAcknowledgements,
} from "./AcknowledgementStack";
import { stepLabelForNodeId } from "./interpretationStepLabel";
import { ApprovalReadinessRow } from "@/components/workflow/ApprovalReadinessRow";
import { DecisionPanel, DecisionPanelLiveRegion } from "./DecisionPanel";
import { projectDecisionRows } from "./decisionPanelRows";
import { useExecutionStore } from "@/stores/executionStore";
import { applySuggestionPrompt, askAboutBlockerDraft, editInlineSourcePrompt, repairGraphPrompt } from "@/lib/suggestionPrompts";
import { dispatchArtifactViewIntent } from "@/lib/composer-events";
import {
  COMPOSE_LOADING_SESSION_MESSAGE,
  COMPOSE_RECOVERY_REQUIRED,
} from "@/config/composer";
import { InlineSourceCreatedTurn } from "./InlineSourceCreatedTurn";
import { sortedSourceEntries } from "@/utils/compositionState";
import { preferredScrollBehavior } from "@/utils/motion";
import type {
  BlobMetadata,
  ChatMessage,
  CompositionState,
  InlineSourceSummary,
  ToolCall,
} from "@/types/api";
import { discardComposerDraft, setComposerMessageDraft, useComposerDraftStore } from "@/stores/composerDraftStore";
import type { ComposerDraft } from "@/stores/composerDraftStore";
import { PromptCopyButton } from "@/components/inspector/PromptCopyButton";

const FOLLOW_THRESHOLD_PX = 40;

function transcriptPosition(container: HTMLElement) {
  return {
    top: container.scrollTop,
    end: container.scrollHeight - container.clientHeight,
  };
}

function isTerminalComposerPhase(
  phase: string | null | undefined,
): boolean {
  return phase === "complete" || phase === "failed" || phase === "cancelled";
}

// Stable empty slice for the resolved-interpretations selector. A selector
// that returns a fresh `[]` on every call compares unequal to itself under
// zustand's referential check and re-renders ChatPanel on every store write,
// so the miss path has to hand back ONE array.
const NO_RESOLVED_INTERPRETATIONS: readonly InterpretationEvent[] = [];

/**
 * "Got it — using your interpretation of <term>." — the human-readable echo
 * of an interpretation the operator approved.
 *
 * The canonical record is the interpretation_event row in the audit trail;
 * this is the nudge that tells the operator, in the conversation, which
 * assumption they just signed off when no graph approval table is available.
 * One component because it now renders from
 * TWO places — anchored beside the turn that raised the term, and after the
 * stream for rows that carry no usable anchor — and the two must stay the
 * same bubble.
 *
 * The node clause is what keeps two approvals of the SAME term apart
 * (elspeth-52be5924d7): the staging dedup is per (kind, user_term,
 * affected_node_id), and pipeline_decision terms are fixed constants
 * ('drop_raw_html_fields' on every raw-HTML cleanup), so one turn can
 * legitimately raise the same term against two nodes. Without the node the
 * two echoes are pixel-identical and the operator cannot tell which
 * approval bound to which review.
 *
 * REGISTER (elspeth-3574f87208, operator ruling 2026-09-01): this is a
 * SYSTEM attestation, not assistant speech — the assistant never uttered
 * it; the backend wrote it on the operator's own action. It therefore must
 * NOT compose `message-row--assistant` + `bubble-assistant` (which assert
 * an assistant reply, and made unanchorable confirmations at the tail read
 * as replies to the newest message). It renders in its own approval
 * register instead — the same third-register move as `.bubble-system` /
 * `.trusted-system-notice`. The `resolved_at` timestamp is temporal
 * honesty: the POSITION of an anchored echo is causal attribution (which
 * turn raised the term), while the operator may have approved it many
 * turns later — the visible time keeps an old-turn-anchored echo from
 * implying the decision happened back then.
 */
const APPROVAL_TIME_FORMATTER = new Intl.DateTimeFormat(undefined, {
  month: "short",
  day: "numeric",
  hour: "numeric",
  minute: "2-digit",
});

function InterpretationConfirmation({
  userTerm,
  kind,
  affectedNodeId,
  resolvedAt,
  promptFileNames,
}: {
  userTerm: string;
  kind: InterpretationEvent["kind"];
  affectedNodeId: string | null;
  resolvedAt: string | null;
  promptFileNames: readonly string[];
}) {
  // Validate BEFORE formatting: Intl.DateTimeFormat.format() THROWS
  // RangeError on an invalid Date, so an unparseable resolved_at must drop
  // the timestamp rather than crash the transcript.
  const resolvedStamp = resolvedAt === null ? null : new Date(resolvedAt);
  const resolvedLabel =
    resolvedStamp !== null && !Number.isNaN(resolvedStamp.getTime())
      ? APPROVAL_TIME_FORMATTER.format(resolvedStamp)
      : null;
  const approvalLabel = kind === null || kind === "vague_term" ? null : {
    invented_source: "Approved the generated data",
    llm_prompt_template: "Approved the prompts",
    pipeline_decision: "Approved the pipeline decision",
    llm_model_choice: "Approved the model selection",
    source_data_contract: "Approved the input data requirements",
  }[kind];
  return (
    <div
      className="message-row message-row--interpretation-approval interpretation-review-confirmation"
      data-testid="interpretation-review-confirmation"
      role="status"
    >
      <div className="interpretation-approval-note">
        <Icon className="interpretation-approval-check" name="status-ready" width="1em" height="1em" />{" "}
        {approvalLabel ?? <>
          Got it — using your interpretation of{" "}
          <em className="interpretation-review-confirmation-user-term">
            {userTerm}
          </em>
        </>}
        {affectedNodeId !== null && (
          <>
            {" "}
            for{" "}
            <em className="interpretation-review-confirmation-node">
              {affectedNodeId}
            </em>
          </>
        )}
        {promptFileNames.length > 0 && <> from {promptFileNames.join(", ")}</>}
        .
        {resolvedAt !== null && resolvedLabel !== null && (
          <>
            {" "}
            <time
              className="interpretation-approval-time"
              dateTime={resolvedAt}
            >
              {resolvedLabel}
            </time>
          </>
        )}
      </div>
    </div>
  );
}





/** Narrow `source.options["blob_ref"]` (which is `unknown`) to a string. */
function readSourceBlobRef(source: { options: Record<string, unknown> } | null): string | null {
  if (source === null) return null;
  const raw = source.options["blob_ref"];
  return typeof raw === "string" && raw !== "" ? raw : null;
}

function readBlobRefs(state: CompositionState | null): string[] {
  if (state === null) return [];
  return [...new Set(sortedSourceEntries(state).flatMap(([, source]) => {
    const ref = readSourceBlobRef(source);
    return ref === null ? [] : [ref];
  }))];
}

function isInlineSourceBlob(metadata: BlobMetadata): boolean {
  return (
    metadata.created_by === "assistant" &&
    metadata.created_from_message_id !== null
  );
}




interface ChatPanelProps {
  onOpenSecrets?: () => void;
  /** Embedded flows may need to keep their current session binding. */
  allowFork?: boolean;
  /** Scripted flows expose decisions and cancellation without freeform authoring. */
  scriptMode?: boolean;
}








/**
 * Main chat panel combining the message list, composing indicator, and input.
 *
 * Auto-scrolls to the bottom on new messages unless the user has scrolled up.
 * Focus returns to the ChatInput textarea after the assistant response arrives.
 */
export function ChatPanel(props: ChatPanelProps) {
  const composer = useComposer();
  return <ChatPanelContent {...props} composer={composer} />;
}

/** Chat controls sharing the caller's compose and cancellation owner. */
export function ChatPanelContent({
  onOpenSecrets,
  allowFork = true,
  scriptMode = false,
  composer,
}: ChatPanelProps & { composer: ReturnType<typeof useComposer> }) {
  const messages = useSessionStore((s) => s.messages);
  // Project audit-grade message rows onto user-visible turns. One bubble per
  // turn — see ./turns.ts for the grouping rules. Memoised on the messages
  // reference because the store updates the array on append, not in place.
  const chatTurns = useMemo(
    () => groupIntoTurns(messages),
    [messages],
  );
  // Last complete agent turn id — the inline-source summary attaches to this
  // turn's bubble. null when no complete agent turn exists yet (e.g. fresh
  // session, mid-flight first turn, or session-restore before any chat); the
  // standalone fallback widget further down handles those cases. Recomputed
  // on every chatTurns change since the value rolls forward across turns.
  const inlineSourceTargetTurnId = useMemo<string | null>(() => {
    for (let i = chatTurns.length - 1; i >= 0; i--) {
      const t = chatTurns[i];
      if (t.kind === "agent" && t.isComplete) return t.id;
    }
    return null;
  }, [chatTurns]);
  const activeSessionId = useSessionStore((s) => s.activeSessionId);
  const allFailureOutcomes = useSessionStore((s) => s.composerFailureOutcomes);
  const failureNextCursor = useSessionStore((s) => s.composerFailureNextCursor);
  const failureHistoryLoading = useSessionStore((s) => s.composerFailureHistoryLoading);
  const failureHistoryRefreshing = useSessionStore((s) => s.composerFailureHistoryRefreshing);
  const failureHistoryError = useSessionStore((s) => s.composerFailureHistoryError);
  const loadFailureOutcomes = useSessionStore((s) => s.loadComposerFailureOutcomes);
  const failureOutcomes = useMemo(() => allFailureOutcomes.filter((item) => item.session_id === activeSessionId), [allFailureOutcomes, activeSessionId]);
  const standaloneFailureOutcomes = useMemo(() => failureOutcomes.filter((item) => !messages.some((message) => message.role === "user" && (message.id === item.user_message_id || message.operation_id === item.operation_id))), [failureOutcomes, messages]);
  const compositionState = useSessionStore((s) => s.compositionState);
  const compositionProposals = useSessionStore((s) => s.compositionProposals);
  const rowsUnavailable = useSessionStore((s) => s.messagesUnavailable || s.proposalsUnavailable);
  const staleProposalIds = useSessionStore((s) => s.staleProposalIds);
  const proposalActionPendingIds = useSessionStore(
    (s) => s.proposalActionPendingIds,
  );
  const acceptProposal = useSessionStore((s) => s.acceptProposal);
  const rejectProposal = useSessionStore((s) => s.rejectProposal);
  const composerProgress = useSessionStore((s) => s.composerProgress);
  const clearError = useSessionStore((s) => s.clearError);
  const forkFromMessage = useSessionStore((s) => s.forkFromMessage);
  // Honest completion labels (elspeth-bf9c296ee5), derived from the run
  // gate's own signals rather than the generic terminal phase.
  const lastComposeChangedPipeline = useSessionStore(
    (s) => s.lastComposeChangedPipeline,
  );
  const freeformCompletionOutcome = useCompletionOutcome(
    activeSessionId,
    lastComposeChangedPipeline ?? true,
  );
  // Bootstrap-race gate shared with composer sends.
  const needsRecovery = useSessionStore((s) => s.unavailableCompositionHead !== null);
  const composeTimeoutReady = useSessionStore((s) => s.compositionStateLoaded) && !needsRecovery;
  // The same pending cards rendered by AcknowledgementStack feed the decision panel.
  const pendingAcknowledgementEvents = usePendingAcknowledgements(
    activeSessionId ?? "",
  );
  // A persisted handoff notice is actionable only while its review events
  // remain pending. Keep the notice's projection tied to loaded review state.
  const reviewEventsLoaded = useInterpretationEventsStore((state) =>
    activeSessionId !== null && state.pendingBySession[activeSessionId] !== undefined,
  );
  const draftRefreshFailed = useSessionStore((state) => state.draftRefreshFailed && !state.compositionStateLoaded);
  const retryDraftRefresh = useSessionStore((state) => state.retryDraftRefresh);
  const decisionsFailed = useInterpretationEventsStore((state) =>
    activeSessionId !== null && state.refreshFailedBySession[activeSessionId],
  );
  const retryDecisions = useInterpretationEventsStore((state) => state.refreshInBackground);
  const pendingReviewCreatedAt = useMemo(
    () => reviewEventsLoaded
      ? pendingAcknowledgementEvents.map((event) => event.created_at)
      : undefined,
    [reviewEventsLoaded, pendingAcknowledgementEvents],
  );
  // Unsent drafts are keyed by session id (elspeth-ca38667856): ChatPanel
  // stays mounted across session switches, so a bare useState draft typed on
  // session A would still be sitting in session B's composer. Each session
  // owns a slot — switching away hides the draft, switching back restores it.
  // Clearing on switch instead would destroy typed content, which the
  // retention doctrine below forbids. The "" key carries the draft typed
  // while no session is active.
  const draftSessionKey = activeSessionId ?? "";

  const {
    sendMessage,
    retryMessage,
    cancelComposition,
    isComposing,
    error,
    errorDetails,
  } = composer;

  const scrollContainerRef = useRef<HTMLDivElement>(null);
  const lastFollowPositionRef = useRef<ReturnType<typeof transcriptPosition> | null>(null);
  const previousScrollSessionIdRef = useRef(activeSessionId);
  const instantFollowPendingRef = useRef(false);
  const inputRef = useRef<HTMLTextAreaElement>(null);
  // The docked chrome's scroll container (.chat-panel-dock) — named so the
  // proposal-arrival reveal can scroll IT, and only it. Mutable (| null)
  // because attachDock assigns it from a callback ref.
  const dockRef = useRef<HTMLDivElement | null>(null);
  const [showScrollButton, setShowScrollButton] = useState(false);
  const showBlobManager = useBlobStore((state) => state.fileManagerOpen);
  const setFileManagerOpen = useBlobStore((state) => state.setFileManagerOpen);
  // Register as a file-manager host whenever this panel can render
  // BlobManager (the same condition as the drawer below). Show in files is
  // offered only while some host is mounted, so a surface with no file
  // manager never offers a reveal that cannot land.
  useEffect(() => {
    if (scriptMode) return undefined;
    return useBlobStore.getState().registerFileManagerHost();
  }, [scriptMode]);
  const inputText = useComposerDraftStore((state) => {
    const draft = state.drafts.get(JSON.stringify(["message", draftSessionKey]));
    return draft?.kind === "message" ? draft.text : "";
  });
  const composerDrafts = useComposerDraftStore((state) => state.drafts);
  const refusedDrafts = useMemo(() => [...composerDrafts.values()].filter(
    (draft): draft is Extract<ComposerDraft, { kind: "refused_message" | "returned_text" }> =>
      (draft.kind === "refused_message" || draft.kind === "returned_text") && draft.sessionId === draftSessionKey,
  ), [composerDrafts, draftSessionKey]);
  const setInputText = useCallback(
    (action: SetStateAction<string>) => setComposerMessageDraft(draftSessionKey, action),
    [draftSessionKey],
  );
  // Freeform upload ownership fence (elspeth-341a3e2fc4): a slow upload
  // started in session A may complete after the user switches to session B.
  // Without the fence ChatInput appends the LIVE (B) text plus the upload
  // sentence through its session-A-bound onChange closure — mixing B's
  // typed draft into A's slot. Accepting (true) keeps ChatInput's normal
  // live append (still on A); refusing (false) suppresses it, and the
  // slot-targeted append below carries the retention duty into the
  // originating session's draft instead — the same doctrine as the
  // failed-send restore (elspeth-49b467d91a).
  const handleFreeformBlobUploadCompleted = useCallback(
    (_requestId: string, sessionId: string, blob: BlobMetadata): boolean => {
      if (blob.session_id !== sessionId) {
        // Custody mismatch — never surface the blob anywhere.
        return false;
      }
      const liveSessionId = useSessionStore.getState().activeSessionId ?? "";
      if (liveSessionId === sessionId) {
        return true;
      }
      setComposerMessageDraft(sessionId, (current) => current +
        (current ? "\n" : "") + uploadedBlobPromptSentence(blob.filename));
      return false;
    },
    [],
  );
  // A late failure belongs to the originating session too: suppress the
  // in-composer alert when another session is active (the blob manager
  // retains the failure detail for the owning session).
  const handleFreeformBlobUploadRejected = useCallback(
    (_requestId: string, sessionId: string): boolean =>
      (useSessionStore.getState().activeSessionId ?? "") === sessionId,
    [],
  );
  const activeComposerMessage = findActiveComposerMessage(messages);
  const proposalsByToolCallId = useMemo(
    () =>
      new Map(
        compositionProposals.map((proposal) => [
          proposal.tool_call_id,
          proposal,
        ]),
      ),
    [compositionProposals],
  );
  // Mid-flight tool activity for the ComposingIndicator's live tool log
  // (elspeth-3c2caf56a7). The atomic-reveal gate below hides the incomplete
  // tail agent turn's bubble, but its aggregatedToolCalls already carry the
  // per-call rows the inflight-messages poll delivers mid-turn — a read-only
  // projection; turn completeness semantics stay untouched. Empty once the
  // genuine reply lands or a new user row becomes the tail (fresh request).
  const liveToolCalls = useMemo(() => {
    const tail = chatTurns[chatTurns.length - 1];
    return isComposing && tail !== undefined && tail.kind === "agent" && !tail.isComplete
      ? tail.aggregatedToolCalls
      : [];
  }, [chatTurns, isComposing]);

  const scrollTranscriptToEnd = useCallback((behavior: ScrollBehavior) => {
    const container = scrollContainerRef.current;
    if (container === null) return;
    container.scrollTo({
      top: container.scrollHeight,
      behavior,
    });
    // A smooth scroll can still be at its starting position.
    lastFollowPositionRef.current = messages.length > 0 ? transcriptPosition(container) : null;
  }, [messages.length]);

  function scrollToBottom() {
    scrollTranscriptToEnd(preferredScrollBehavior());
    setShowScrollButton(false);
  }

  // Track whether the user has scrolled up from the bottom
  function handleScroll() {
    const container = scrollContainerRef.current;
    if (!container || messages.length === 0) return;
    const position = transcriptPosition(container);
    const atBottom = position.end - position.top < FOLLOW_THRESHOLD_PX;
    if (atBottom) lastFollowPositionRef.current = position;
    setShowScrollButton(!atBottom);
  }

  // The terminal snapshot is deliberately retained after a turn settles so
  // this indicator bridges the gap until the reply renders (sessionStore:
  // "composerProgress as the live visible affordance until the final
  // assistant text lands"). That contract has a second half that was never
  // implemented — it must RETIRE once the text lands. Nothing else clears
  // composerProgress until the NEXT compose calls
  // startComposerProgressPolling, so a bare `|| isTerminal` kept the
  // indicator mounted indefinitely; docked as a sibling of the messages log
  // inside the composer's flex column, it held its full completed-turn
  // height in the input's space until the user sent again. A failed or
  // cancelled turn lands no complete agent reply, so its outcome still shows.
  const terminalComposerProgressRetired = useMemo(() => {
    const requestId = composerProgress?.request_id;
    if (requestId !== null && requestId !== undefined) {
      // Freeform progress.request_id is the persisted user-message id. Bind
      // retirement to that request rather than to whichever row happens to be
      // the absolute tail: validation can append a standalone system notice
      // after the reply, while an older assistant must not retire a newer
      // failed/cancelled request that produced no reply.
      const requestTurnIndex = chatTurns.findIndex(
        (turn) => turn.kind === "user" && turn.id === requestId,
      );
      if (requestTurnIndex !== -1) {
        for (let i = requestTurnIndex + 1; i < chatTurns.length; i++) {
          const turn = chatTurns[i];
          // A later user turn supersedes this snapshot. This can happen when a
          // new request fails before publishing progress and its final
          // one-shot load sees the previous request's terminal snapshot.
          if (turn.kind === "user") return true;
          if (turn.kind === "agent" && turn.isComplete) return true;
        }
        return false;
      }

      const tail = chatTurns[chatTurns.length - 1];
      return !(
        tail !== undefined &&
        tail.kind === "user" &&
        (tail.primaryMessage.local_status === "pending" ||
          tail.primaryMessage.local_status === "failed")
      );
    }
    // request_id is nullable for the idle snapshot and for failures before a
    // user row is persisted. Preserve the original tail-derived fallback for
    // those uncorrelatable states.
    const tail = chatTurns[chatTurns.length - 1];
    return tail !== undefined && tail.kind === "agent" && tail.isComplete;
  }, [chatTurns, composerProgress?.request_id]);
  const shouldShowComposerProgress =
    isComposing ||
    (isTerminalComposerPhase(composerProgress?.phase) &&
      !terminalComposerProgressRetired);
  const interruptedRequest =
    !isComposing &&
    !terminalComposerProgressRetired &&
    composerProgress?.phase === "cancelled" &&
    composerProgress.session_id === activeSessionId &&
    composerProgress.inflight_requests === 0
      ? messages.find((message) =>
          message.role === "user" && message.id === composerProgress.request_id,
        )
      : undefined;
  const lastComposerRejection = useMemo(() => {
    if (
      composerProgress === null ||
      composerProgress.session_id !== activeSessionId ||
      terminalComposerProgressRetired
    ) return undefined;
    const requestIndex = messages.findIndex((message) =>
      message.role === "user" && message.id === composerProgress.request_id,
    );
    if (requestIndex === -1) return undefined;
    let rejection: ToolCall["rejection"];
    for (const message of messages.slice(requestIndex + 1)) {
      if (message.role === "user") break;
      for (const call of message.tool_calls ?? []) {
        if (call.outcome === "rejected") {
          rejection = call.rejection;
        }
      }
    }
    return rejection;
  }, [activeSessionId, composerProgress, messages, terminalComposerProgressRetired]);

  // Reset the reused scroll container before following the new transcript.
  useEffect(() => {
    if (previousScrollSessionIdRef.current !== activeSessionId) {
      previousScrollSessionIdRef.current = activeSessionId;
      instantFollowPendingRef.current = true;
    }
    const container = scrollContainerRef.current;
    if (container) container.scrollTop = 0;
    lastFollowPositionRef.current = null;
    setShowScrollButton(false);
  }, [activeSessionId]);

  // A refresh can clear the transcript without changing the active session.
  // The reloaded one is jumped to: the in-between offsets of a smooth scroll
  // read as "scrolled up" and would show the button meanwhile.
  useEffect(() => {
    if (messages.length === 0) {
      instantFollowPendingRef.current = true;
      lastFollowPositionRef.current = null;
      setShowScrollButton(false);
    }
  }, [messages.length]);

  // Follow messages unless the user scrolled up. Empty sessions render
  // template cards above the sentinel; scrolling to the bottom on first paint
  // clips the top row of cards under the header, so an idle empty transcript
  // stays at the top. A turn in progress is still followed.
  useEffect(() => {
    if (messages.length === 0 && !isComposing) return;
    if (showScrollButton) return;
    // The viewport can move before the browser delivers its scroll event.
    // Check for upward movement outside the old and current follow zones so
    // extra content or a smaller viewport alone cannot interrupt following.
    const container = scrollContainerRef.current;
    const previous = lastFollowPositionRef.current;
    if (container && previous) {
      const { top, end } = transcriptPosition(container);
      if (top < previous.top && Math.min(previous.end, end) - top >= FOLLOW_THRESHOLD_PX) {
        setShowScrollButton(true);
        return;
      }
    }
    // Jump on the first follow so scroll events never see an in-between offset.
    // A switch to a session with a turn in progress publishes an empty transcript
    // before its messages load, so only a follow with messages ends the jump.
    scrollTranscriptToEnd(instantFollowPendingRef.current ? "auto" : preferredScrollBehavior());
    if (messages.length > 0) instantFollowPendingRef.current = false;
  }, [activeSessionId, messages, isComposing, showScrollButton, scrollTranscriptToEnd]);

  // Return focus to input when composing ends only if focus stayed in the
  // composer. Do not steal focus from proposal buttons, recovery actions, or
  // side-rail controls the user reached for while the request was running.
  useEffect(() => {
    const active = document.activeElement;
    const safeToRestore =
      active === null ||
      active === document.body ||
      active === inputRef.current;
    if (!isComposing && safeToRestore) {
      inputRef.current?.focus();
    }
  }, [isComposing]);













  // ── Inline-source projection (Phase 5a Task 3) ─────────────────────────────
  //
  // When active source blob refs resolve to assistant-created blobs with
  // chat-message provenance, project each blob's metadata and
  // a bounded content preview into the inlineSourceStore. The summary is rendered
  // inside the agent bubble (MessageBubble's "Sources created" disclosure
  // group) — the store is the projection layer for downstream consumers
  // (Task 4 disambiguation widget, Task 7 audit-readiness row, and the
  // bubble's sources-created group).
  //
  // The effect is cancelled via a `cancelled` flag set in the cleanup so that
  // a session-switch or composition-replace mid-fetch does not race the
  // older response into the newer summary slot.
  //
  // Do not use creation_modality alone as the predicate: ordinary uploaded
  // files and assistant-created inline blobs may both be `verbatim`. The
  // backend distinguishes chat-created inline blobs by `created_by=assistant`
  // plus a non-null `created_from_message_id`; browser uploads and pipeline
  // outputs do not carry that pair. Checking metadata before preview fetch
  // keeps large uploaded sources out of the chat-created-source projection.
  const blobRefsKey = JSON.stringify(readBlobRefs(compositionState));
  const blobRefs = useMemo<string[]>(() => JSON.parse(blobRefsKey), [blobRefsKey]);
  const [sourceProjectionFailure, setSourceProjectionFailure] = useState<{
    sessionId: string; blobRefsKey: string;
  } | null>(null);
  const [sourceProjectionAttempt, setSourceProjectionAttempt] = useState(0);
  const setInlineSourceSummary = useInlineSourceStore((s) => s.setSummary);
  const retainInlineSourceSummaries = useInlineSourceStore((s) => s.retainSummaries);
  const storedInlineSources = useInlineSourceStore((s) => s.summariesBySession);
  const inlineSourceSummaries = activeSessionId === null ? [] :
    blobRefs.flatMap((blobId) =>
      (storedInlineSources[activeSessionId] ?? []).filter((summary) => summary.blobId === blobId),
    );


  // ── Interpretation review resolve-success confirmation (Phase 5b.18b.8) ──
  //
  // The interpretation-review widget (InterpretationReviewInlineMessage)
  // unmounts on successful resolve because the parent re-renders with the
  // event removed from `pendingBySession`. The widget's onResolved callback
  // is therefore the only signal we can use to push a confirmation line
  // back into the chat after dismissal — by the time the next render runs,
  // `event.user_term` is no longer reachable.
  //
  // Spec lines 768-774: "Got it — using your interpretation of *<user_term>*."
  // We render this as an assistant-styled chat bubble inside the
  // message-stream region so the user sees a natural continuation of the
  // conversation. The confirmations are LOCAL UI state — NOT pushed to
  // sessionStore.messages and NOT written to the audit trail (the audit
  // trail's interpretation_event row is the canonical record; this is the
  // human-readable echo, an explicit UI nudge per spec line 772).
  //
  // Each confirmation carries a local id so React reconciliation keeps
  // confirmation bubbles stable when new events resolve while older
  // confirmations are still visible. Confirmations persist for the
  // lifetime of the ChatPanel mount; switching sessions or reloading clears
  // them, which matches the "ephemeral UI nudge" intent.
  // Confirmations are DERIVED from the resolved interpretation events, not
  // accumulated in component state (elspeth-51ed4fd8d5). They used to be a
  // local useState list appended on each resolve and rendered after the whole
  // turn stream, which produced two defects at once:
  //
  //   Position — append order IS the position, so a confirmation was
  //   permanently last. Resolve a card, send another message, and the "Got
  //   it" sat below that message reading as a reply to it; three resolutions
  //   piled up as a block at the tail no matter which turns raised them.
  //
  //   Persistence — the list was seeded [] and reset on session switch, never
  //   hydrated, so a reload erased every confirmation. In an audit-first
  //   product the transcript then shows the assumptions being surfaced and
  //   never shows the operator approving them.
  //
  // interpretationEventsStore.resolvedBySession fixes both: refreshAll
  // populates it from the wire on session load and resolveEvent appends to it
  // live, so one source serves both paths, and every row carries the
  // tool_call_id that anchors it to the turn that raised the term.
  const resolvedInterpretations = useInterpretationEventsStore((state) =>
    activeSessionId === null
      ? NO_RESOLVED_INTERPRETATIONS
      : (state.resolvedBySession[activeSessionId] ??
        NO_RESOLVED_INTERPRETATIONS),
  );

  // Only operator approvals may render a "Got it" — classified by `choice`
  // via the store's exported selector, NOT by user_term presence: the
  // surface-specific auto_interpreted_opt_out shape is CHECK-required to
  // carry a user_term and tool_call_id, so field presence marks a declined
  // review as readily as an approval (elspeth-3a8a843c47).
  const approvedInterpretations = useMemo(
    () => selectApprovedInterpretations(resolvedInterpretations),
    [resolvedInterpretations],
  );

  // toolCallId -> the approvals resolved against that call, in resolution
  // order. Each entry keeps the event id and affected node
  // (elspeth-52be5924d7): the same user_term can be approved twice under one
  // turn (per-node staging dedup + fixed pipeline_decision constants), and
  // the backend's pending-uniqueness index puts those approvals on distinct
  // tool_call_ids — so the term alone can neither key the bubbles nor tell
  // them apart. The event id is the render key; the node is the visible
  // differentiator.
  //
  // Approved rows always carry a user_term (the backend CHECK on
  // user_approved rows guarantees it); the null/empty guard is wire-type
  // narrowing, not classification. Rows with a term but no tool_call_id
  // cannot be anchored and fall through to `unanchoredConfirmations` below
  // rather than being dropped — an approval the operator gave is not
  // something to discard because we cannot place it.
  const confirmationsByToolCallId = useMemo(() => {
    const byToolCall = new Map<
      string,
      {
        id: string;
        userTerm: string;
        kind: InterpretationEvent["kind"];
        affectedNodeId: string | null;
        resolvedAt: string | null;
        promptFileNames: readonly string[];
      }[]
    >();
    for (const event of approvedInterpretations) {
      const userTerm = event.user_term;
      if (userTerm === null || userTerm === "") continue;
      const toolCallId = event.tool_call_id;
      if (toolCallId === null) continue;
      const approval = {
        id: event.id,
        userTerm,
        kind: event.kind,
        affectedNodeId: event.affected_node_id,
        resolvedAt: event.resolved_at,
        promptFileNames: event.prompt_file_names ?? [],
      };
      const approvals = byToolCall.get(toolCallId);
      if (approvals === undefined) byToolCall.set(toolCallId, [approval]);
      else approvals.push(approval);
    }
    return byToolCall;
  }, [approvedInterpretations]);

  // The turns that actually reach the DOM. Hoisted out of the JSX because the
  // confirmation anchoring has to know which tool calls are on screen: the
  // atomic-reveal gate hides a mid-flight tail turn, and a confirmation whose
  // anchor is hidden must fall to the tail rather than silently vanish.
  const renderedTurns = useMemo(
    () =>
      chatTurns.filter(
        (turn: ChatTurn, index: number) =>
          turn.isComplete || !isComposing || index < chatTurns.length - 1,
      ),
    [chatTurns, isComposing],
  );

  const tailConfirmations = useMemo(() => {
    const onScreen = new Set<string>();
    for (const turn of renderedTurns) {
      for (const call of turn.aggregatedToolCalls) onScreen.add(call.id);
    }
    const tail: {
      id: string;
      userTerm: string;
      kind: InterpretationEvent["kind"];
      affectedNodeId: string | null;
      resolvedAt: string | null;
      promptFileNames: readonly string[];
    }[] = [];
    for (const event of approvedInterpretations) {
      const userTerm = event.user_term;
      if (userTerm === null || userTerm === "") continue;
      const toolCallId = event.tool_call_id;
      if (toolCallId !== null && onScreen.has(toolCallId)) continue;
      tail.push({
        id: event.id,
        userTerm,
        kind: event.kind,
        affectedNodeId: event.affected_node_id,
        resolvedAt: event.resolved_at,
        promptFileNames: event.prompt_file_names ?? [],
      });
    }
    return tail;
  }, [approvedInterpretations, renderedTurns]);

  useEffect(() => {
    if (activeSessionId === null) return;
    retainInlineSourceSummaries(activeSessionId, blobRefs);
    setSourceProjectionFailure(null);
    let cancelled = false;
    const sessionId = activeSessionId;
    void Promise.all(blobRefs.map(async (targetBlobId) => {
      try {
        const meta = await getBlobMetadata(sessionId, targetBlobId);
        if (cancelled || !isInlineSourceBlob(meta)) return;
        const { data } = await downloadBlobContent(sessionId, targetBlobId);
        const contentBytes = await data.arrayBuffer();
        if (cancelled) return;
        const summary = await projectInlineSourceSummary({
          metadata: meta,
          contentBytes,
          toProvenance: toInlineSourceProvenance,
        });
        if (!cancelled) setInlineSourceSummary(sessionId, summary);
      } catch (err) {
        if (!cancelled) {
          console.error("[inline-source] projection failed:", err);
          setSourceProjectionFailure({ sessionId, blobRefsKey });
        }
      }
    }));
    return () => { cancelled = true; };
  }, [
    activeSessionId, blobRefs, blobRefsKey, sourceProjectionAttempt,
    setInlineSourceSummary, retainInlineSourceSummaries,
  ]);

  const actionableBannerProposalIds = useMemo(
    () => actionableProposals(compositionProposals).map((p) => p.id),
    [compositionProposals],
  );
  const seenActionableBannerIdsRef = useRef<ReadonlySet<string>>(new Set());
  const revealActionableProposals = useCallback(
    (revealAlreadySeen: boolean) => {
      const dock = dockRef.current;
      // A loading surface may not yet have attached its decision dock.
      if (dock === null) return;
      const seen = seenActionableBannerIdsRef.current;
      seenActionableBannerIdsRef.current = new Set(actionableBannerProposalIds);
      const shouldReveal = revealAlreadySeen
        ? actionableBannerProposalIds.length > 0
        : actionableBannerProposalIds.some((id) => !seen.has(id));
      if (!shouldReveal) return;
      const banner = dock.querySelector<HTMLElement>(".decision-panel-item--pending_proposal");
      if (banner === null) return;
      const bannerTop =
        banner.getBoundingClientRect().top -
        dock.getBoundingClientRect().top +
        dock.scrollTop;
      dock.scrollTo({ top: bannerTop, behavior: preferredScrollBehavior() });
    },
    [actionableBannerProposalIds],
  );
  useEffect(() => {
    revealActionableProposals(false);
  }, [revealActionableProposals]);
  const revealActionableProposalsRef = useRef(revealActionableProposals);
  revealActionableProposalsRef.current = revealActionableProposals;
  const attachDock = useCallback((node: HTMLDivElement | null) => {
    dockRef.current = node;
    if (node === null) return;
    revealActionableProposalsRef.current(true);
  }, []);

  // ── Decision panel (elspeth-cb0d4b8dba) ──────────────────────────────────
  // The one "Awaiting your decision" surface above the input. Every input is
  // an existing store fact: the durable readiness gate the server re-emits on
  // each validate, the composition's validator suggestions, the pending
  // review cards, and the proposals the banner already showed here. The
  // projection is pure (decisionPanelRows.ts); the panel is a dumb render;
  // suggestion handlers send provider chat; proposal and interpretation
  // decisions use their existing approval APIs.
  //
  // There is no inline-source "Create source" row: offering a user message
  // back as source data resent whole instructions whenever they contained a
  // URL (the tutorial brief did, 2026-10-08). Creating a source from typed
  // input is the composer's job (set_pipeline with an inline_blob source,
  // surfaced through InlineSourceCreatedTurn).
  const validationResult = useExecutionStore((s) => s.validationResult);
  const pendingApproval = useExecutionStore((s) => s.pendingApproval);
  const decisionRows = useMemo(
    () =>
      projectDecisionRows({
        validationResult,
        compositionState,
        pendingInterpretations: pendingAcknowledgementEvents,
        proposals: compositionProposals,
      }),
    [
      validationResult,
      compositionState,
      pendingAcknowledgementEvents,
      compositionProposals,
    ],
  );
  const decisionPhraseFor = useMemo(
    () => makePhraseFor(compositionState),
    [compositionState],
  );
  const decisionStepLabelFor = useCallback(
    (componentId: string): string | null =>
      stepLabelForNodeId(compositionState, componentId),
    [compositionState],
  );
  const decisionApplyDisabled = isComposing || !composeTimeoutReady;
  const decisionApplyDisabledReason = needsRecovery ? COMPOSE_RECOVERY_REQUIRED : COMPOSE_LOADING_SESSION_MESSAGE;
  const handleApplySuggestion = useCallback(
    (suggestion: ValidationEntryDTO) => {
      void sendMessage(applySuggestionPrompt(suggestion));
    },
    [sendMessage],
  );
  const handleRepairGraph = useCallback(() => {
    if (decisionApplyDisabled || validationResult === null) return;
    void sendMessage(repairGraphPrompt(validationResult.errors));
  }, [decisionApplyDisabled, sendMessage, validationResult]);
  const handleAskAboutBlocker = useCallback(
    (detail: string, componentId: string | null, note: string | null) => {
      const stepPhrase = componentId === null ? null : decisionPhraseFor(componentId);
      setInputText(askAboutBlockerDraft(detail, stepPhrase, note));
      queueMicrotask(() => inputRef.current?.focus());
    },
    [decisionPhraseFor, setInputText],
  );
  const decisionAskDisabledReason =
    inputText.trim() === "" ? null : "Send or clear your draft before asking about a blocker.";
  const handleOpenChecks = useCallback(() => {
    dispatchArtifactViewIntent({
      tab: "checks",
      focusMode: false,
      sessionId: activeSessionId,
    });
  }, [activeSessionId]);

  /**
   * "Edit the list" handler (Phase 5a Task 3 v1).
   *
   * v1 emits a conversational instruction to the composer LLM, pre-loaded
   * with the current preview so the user can amend in the chat textarea. The
   * LLM writes the whole file anew, so the message says when the preview is
   * only a part and asks for the file to be read to its end first.
   * This is the minimal viable path: the composer's `set_pipeline` tool
   * accepts an `inline_blob.content` re-write, so an LLM-mediated edit goes
   * through the existing proposal-approval pipeline (same audit-event
   * lineage as the original creation).
   *
   * A direct in-browser textarea modal is the natural Task 6+ follow-up —
   * but it requires a `setPipeline` action surface in `sessionStore`, which
   * does not exist today (all pipeline mutations flow through the LLM
   * tool-use loop). Shipping the textarea modal here would mean adding that
   * surface, which is out of scope for Task 3. The chat-mediated handler
   * lets Task 6's integration test exercise the click path; the modal
   * upgrade is tracked separately.
   */
  const handleEditInlineSource = useCallback(
    (summary: InlineSourceSummary) => {
      const sourceNames = compositionState === null ? [] : sortedSourceEntries(compositionState)
        .filter(([, source]) => readSourceBlobRef(source) === summary.blobId)
        .map(([name]) => name);
      if (sourceNames.length === 0) return;
      sendMessage(editInlineSourcePrompt(summary, sourceNames));
    },
    [sendMessage, compositionState],
  );




  const handleSend = useCallback(
    (content: string) => {
      sendMessage(content, () => setInputText((current) => current ? `${content}\n\n${current}` : content));
      // Explicit send means user has returned to live conversation —
      // force-scroll to bottom and resume auto-scroll.
      setShowScrollButton(false);
      scrollTranscriptToEnd(preferredScrollBehavior());
    },
    [sendMessage, scrollTranscriptToEnd, setInputText],
  );

  const handleFork = useCallback(
    (messageId: string, newContent: string) => {
      forkFromMessage(messageId, newContent);
    },
    [forkFromMessage],
  );

  const handleUseAsInput = useCallback(
    (blob: BlobMetadata) => {
      // Insert a helper message referencing the blob by filename.
      // The assistant/composer will use blob tools to wire it as source.
      const prompt = `Please use the file "${blob.filename}" as the pipeline input.`;
      sendMessage(prompt);
      setFileManagerOpen(false);
    },
    [sendMessage, setFileManagerOpen],
  );

  // No active session: show prompt to select or create one
  if (!activeSessionId) {
    return (
      <div
        id="chat-main"
        className="chat-panel chat-panel--empty"
        role="region"
        aria-label="Chat panel"
      >
        Use the session switcher to select a session or create a new one.
      </div>
    );
  }

  // One persistent announcer owns every pending decision across modes.
  const decisionLiveRegion = (
    <DecisionPanelLiveRegion
      count={decisionRows.count}
      decisionIds={decisionRows.rows.map((row) => row.id)}
    />
  );
  // A pending approval withholds execution, so it is a blocking state and belongs
  // at the top level beside the decision panel — never behind the Checks sub-tab
  // (operator placement ruling). It is rendered separately rather than as a
  // DecisionPanel row because that panel returns null with nothing to decide,
  // which is exactly when a clean composition is ready to be sent for approval.
  // The row self-hides unless workflow governance is on.
  const approvalReadiness =
    activeSessionId !== null && compositionState !== null ? (
      <ApprovalReadinessRow
        sessionId={activeSessionId}
        stateId={compositionState.id}
        pendingApproval={pendingApproval}
      />
    ) : null;
  const decisionPanel = (
    <>
      {rowsUnavailable && <AlertBanner>Some saved items in this session could not be read and are not shown.</AlertBanner>}
      {draftRefreshFailed && (
        <AlertBanner action={<Button onClick={() => void retryDraftRefresh()}>Reload draft</Button>}>
          We couldn't reload your draft. Reload it before sending another message.
        </AlertBanner>
      )}
      {decisionsFailed && (
        <AlertBanner action={
          <Button onClick={() => retryDecisions(activeSessionId)}>Retry loading decisions</Button>
        }>
          We couldn't load your open decisions.
        </AlertBanner>
      )}
      <DecisionPanel
        rows={decisionRows.rows}
        blockedVerbs={decisionRows.blockedVerbs}
        count={decisionRows.count}
        proposals={compositionProposals}
        staleProposalIds={staleProposalIds}
        proposalActionPendingIds={proposalActionPendingIds}
        isComposing={isComposing}
        applyDisabled={decisionApplyDisabled}
        applyDisabledReason={decisionApplyDisabledReason}
        phraseFor={decisionPhraseFor}
        stepLabelFor={decisionStepLabelFor}
        scriptMode={scriptMode}
        onApplySuggestion={scriptMode ? undefined : handleApplySuggestion}
        onAskAboutBlocker={scriptMode ? undefined : handleAskAboutBlocker}
        onRepairGraph={scriptMode ? undefined : handleRepairGraph}
        askDisabledReason={decisionAskDisabledReason}
        onOpenChecks={handleOpenChecks}
        onAcceptProposal={acceptProposal}
        onRejectProposal={rejectProposal}
        onEmptyFocus={() => inputRef.current?.focus()}
        interpretationContent={
          <AcknowledgementStack
            sessionId={activeSessionId}
            allowAmend={!scriptMode}
            onFocusFallback={() => inputRef.current?.focus()}
            onResolved={createInterpretationResolutionHandler(activeSessionId)}
          />
        }
      />
    </>
  );








  return (
    // role="region" so the aria-label is exposed as a named landmark —
    // aria-label on a role-less div is ignored by AT (WCAG 1.3.1,
    // elspeth-37293a3b7c). Applies to every id="chat-main" branch above too.
    <div
      id="chat-main"
      className="chat-panel"
      role="region"
      aria-label="Chat panel"
      // data-composing surfaces the "agent is thinking" state to CSS so the
      // textarea and send-button cursors flip to `progress` while the compose
      // request is in-flight. The ComposingIndicator block below is the
      // primary affordance; the cursor change reinforces "system is busy"
      // for users whose pointer is hovering the input area. See
      // components/chat/chat.css [data-composing="true"] rules.
      data-composing={isComposing ? "true" : undefined}
    >
      {decisionLiveRegion}
      {/* No header row: the conversation starts at the top of the pane. The
          row used to hold only the composer-authority chip, which could only
          ever read "Auto-apply on" — no UI sets another trust mode
          (updateComposerPreferences has no caller) and auto_commit is the
          default — so it was 53px of chrome stating a constant. The
          transcript already labels each change the composer applies. */}

      {/* Error banner. Renders the primary error message plus, when
          present, a bulleted list of structured `errorDetails` (currently
          populated from `validation_errors` on a proposal-accept failure).
          Without the bullets the toast collapses Pydantic's flattened
          error string into one unreadable line. */}
      {error && (
        <div role="alert" className="chat-panel-error">
          <div className="chat-panel-error-body">
            <p className="chat-panel-error-message">{error}</p>
            {errorDetails && errorDetails.length > 0 && (
              <ul className="chat-panel-error-details">
                {errorDetails.map((detail, idx) => (
                  <li key={idx}>{detail}</li>
                ))}
              </ul>
            )}
          </div>
          <Button
            variant="bare"
            onClick={clearError}
            className="chat-panel-error-dismiss"
            aria-label="Dismiss error"
          >
            {"\u00D7"}
          </Button>
        </div>
      )}

      {/* Messages region (elspeth-4ad68a3769): the positioning containing
          block for the jump-to-latest pill. The pill lives INSIDE this
          region (so its bottom edge tracks the messages area, clearing the
          indicator/banners/ChatInput at every pane width) but OUTSIDE the
          scrolling element (so it floats instead of scrolling away). */}
      <div className="chat-panel-messages-region">
        {/* Message list.
            tabIndex=0 (elspeth-5e43a0c8b2, WCAG 2.1.1): the scroll container
            must be keyboard-focusable so keyboard-only users can arrow-scroll
            a long conversation instead of tabbing through every interactive
            child. The focus ring is the app's :focus-visible idiom, drawn
            inset in chat.css because .chat-panel clips overflow. role="log"
            aria-live semantics are unchanged. */}
        <div
          ref={scrollContainerRef}
          onScroll={handleScroll}
          className="chat-panel-messages"
          role="log"
          aria-label="Conversation"
          aria-live="polite"
          aria-relevant="additions"
          tabIndex={0}
        >
          {messages.length === 0 ? (
            <FreeformIntroduction />
          ) : (
            // Render one bubble per *turn*, not one per audit row. The compose
            // loop persists every LLM round-trip as its own assistant row
            // (Tier-1 audit doctrine); grouping projects the audit stream onto
            // user-visible turns so a single user prompt becomes one user
            // bubble + one agent bubble that aggregates every tool call and the
            // final answer. See ./turns.ts.
            //
            // Atomic-reveal gate: agent turns that are mid-flight (only
            // tool-call rows landed, no LLM text reply yet) are hidden from the
            // timeline. The ComposingIndicator (rendered further down while
            // `isComposing` is true) is the visible affordance for "the agent
            // is thinking" — leaking a half-assembled bubble on top of it
            // creates a confusing race between tool calls and the eventual
            // answer. User and system turns are always complete, so the gate
            // is a no-op for them. See turns.ts → ChatTurn.isComplete.
            //
            // `|| !isComposing` is the terminal escape (elspeth-e074575b6e).
            // A turn is only "mid-flight" while the composer is still running;
            // once isComposing goes false nothing more is coming, so an
            // incomplete turn is one that ENDED without a reply (convergence /
            // timeout — the backend persists partial state and the tool audit,
            // then raises 422, and never writes a reply row). A later turn also
            // proves an incomplete agent turn is historical, even while a new
            // composition is running. Those historical turns must still render
            // so their tool calls stay visible; only the current tail turn stays
            // behind the atomic-reveal gate.
            renderedTurns.map((turn: ChatTurn) => {
                const repr = turnRepresentativeMessage(turn);
                // Attach the inline-source summary to the most recent complete
                // agent turn. The summaries follow named-source order,
                // independent of the order their metadata requests finish.
                // When no agent turn is present (e.g.
                // session-restore loaded a composition before any chat), the
                // summary falls through to the standalone widget rendered
                // below the message stream.
                const sourcesForThisTurn =
                  inlineSourceSummaries.length > 0 && turn.id === inlineSourceTargetTurnId
                    ? inlineSourceSummaries
                    : undefined;
                // Interpretation confirmations raised BY this turn, emitted
                // straight after its bubble (elspeth-51ed4fd8d5). The anchor
                // is the tool call that surfaced the term, so the echo stays
                // beside the exchange it belongs to however long the operator
                // takes to resolve the card, and however many turns land in
                // between.
                const confirmedApprovals = turn.aggregatedToolCalls.flatMap(
                  (call) => confirmationsByToolCallId.get(call.id) ?? [],
                );
                return (
                  <Fragment key={turn.id}>
                    <MessageBubble
                      message={repr}
                      isComposing={isComposing}
                      retryDisabled={!composeTimeoutReady}
                      onRetry={turn.kind === "user" ? retryMessage : undefined}
                      onFork={!scriptMode && allowFork && turn.kind === "user" ? handleFork : undefined}
                      proposalsByToolCallId={proposalsByToolCallId}
                      compositionState={compositionState}
                      staleProposalIds={staleProposalIds}
                      sourcesCreated={sourcesForThisTurn}
                      onEditInlineSource={scriptMode ? undefined : handleEditInlineSource}
                      pendingReviewCreatedAt={pendingReviewCreatedAt}
                    />
                    {turn.kind === "user" && failureOutcomes.filter((item) => item.user_message_id === repr.id || item.operation_id === repr.operation_id).map((outcome) => (
                      <ComposerOperationOutcomeNotice key={`${outcome.session_id}:${outcome.operation_id}`} outcome={outcome} />
                    ))}
                    {/* The graph's Approvals table owns resolved history once
                        a composition exists; keep the chat echo only while no
                        graph table can render it. */}
                    {compositionState === null && confirmedApprovals.map((conf) => (
                      <InterpretationConfirmation
                        key={conf.id}
                        userTerm={conf.userTerm}
                        kind={conf.kind}
                        affectedNodeId={conf.affectedNodeId}
                        resolvedAt={conf.resolvedAt}
                        promptFileNames={conf.promptFileNames}
                      />
                    ))}
                  </Fragment>
                );
              })
          )}
          {standaloneFailureOutcomes.length > 0 && (
            <section aria-label="Operation outcomes">
              <h3>Operation outcomes</h3>
              {standaloneFailureOutcomes.map((outcome) => <ComposerOperationOutcomeNotice key={`${outcome.session_id}:${outcome.operation_id}`} outcome={outcome} />)}
            </section>
          )}
          {(failureHistoryLoading || failureHistoryError !== null || failureNextCursor !== null) && (
            <div className="chat-panel-history-controls">
              {failureHistoryLoading && <p role="status">Loading saved operation outcomes…</p>}
              {failureHistoryError !== null && <div role="status"><p>{failureHistoryError}</p><Button onClick={() => void loadFailureOutcomes()}>Retry outcomes</Button></div>}
              {failureNextCursor !== null && <Button disabled={failureHistoryLoading || failureHistoryRefreshing} onClick={() => void loadFailureOutcomes(true)}>Load earlier outcomes</Button>}
            </div>
          )}
          {/* Standalone fallback for the inline-source summary: only painted
              when no complete agent turn exists to absorb it into the bubble
              (e.g. session-restore where a composition was loaded before any
              chat turn happened). The hybrid keeps the operator's stated UX —
              sources-created appears inside the bubble like tool calls do —
              while not silently dropping the summary in pre-chat states. */}
          {inlineSourceTargetTurnId === null && inlineSourceSummaries.map((summary) => (
            <InlineSourceCreatedTurn
              key={summary.blobId}
              summary={summary}
              onEdit={scriptMode ? undefined : handleEditInlineSource}
            />
          ))}
          {sourceProjectionFailure?.sessionId === activeSessionId &&
            sourceProjectionFailure?.blobRefsKey === blobRefsKey && (
            <div role="alert">
              <p>Could not load some source details.</p>
              <Button onClick={() => setSourceProjectionAttempt((attempt) => attempt + 1)}>
                Retry source details
              </Button>
            </div>
          )}
          {/*
            Unanchorable resolve confirmations (Phase 5b.18b.8).

            The anchored ones render beside the turn that raised them, up in
            the turn map. These are the residue: rows carrying no tool_call_id,
            or whose call is not on screen. When no composition is available,
            rendering them here keeps the approval visible despite the
            missing graph table and turn anchor.

            role="status" inside the role="log" region so an arriving bubble is
            announced (aria-live="polite" on the parent).

            The residue renders inside a LABELED SECTION, not as bare rows
            (elspeth-3574f87208, operator ruling 2026-09-01): three structural
            classes can never anchor — (A) backend-auto-surfaced events whose
            sentinel tool_call_id matches no provider call by construction,
            (B) revert/import/seed events bound to states no chat row
            references. Unsectioned, those rows read as assistant replies to the
            newest message and grow without bound (one per resolution,
            rehydrated on every load). The header carries the count — the
            per-row node clause stays (elspeth-52be5924d7), so no collapse.
          */}
          {compositionState === null && tailConfirmations.length > 0 && (
            <section
              className="interpretation-approvals-section"
              data-testid="interpretation-approvals-section"
              aria-label={`Interpretation approvals (${tailConfirmations.length})`}
            >
              <h3 className="interpretation-approvals-heading">
                Interpretation approvals ({tailConfirmations.length})
              </h3>
              {tailConfirmations.map((conf) => (
                <InterpretationConfirmation
                  key={conf.id}
                  userTerm={conf.userTerm}
                  kind={conf.kind}
                  affectedNodeId={conf.affectedNodeId}
                  resolvedAt={conf.resolvedAt}
                  promptFileNames={conf.promptFileNames}
                />
              ))}
            </section>
          )}
        </div>

        {/* Scroll-to-bottom button — sibling of the scrolling element, so it
            floats over the messages instead of scrolling away with them. */}
        {showScrollButton && (
          <Button
            onClick={scrollToBottom}
            aria-label="Scroll to bottom"
            className="scroll-to-bottom-btn"
          >
            {"\u2193"} Jump to latest
          </Button>
        )}
      </div>

      {/* Docked chrome: everything that sits between the transcript and the
          composer. It is ONE box (elspeth-ecf973fb9f) because the panel's
          vertical budget has to be settled between two claimants, not four:
          the transcript region above yields to zero (flex:1 with a 0 basis
          contributes nothing to shrinking), so before this wrapper existed a
          tall dock had nowhere to take space FROM and pushed .chat-input past
          the panel's own bottom edge — measured 130px below it, clipped away
          by the panel's clip, with the whole transcript gone as well. The
          composer is the panel's primary control and is never the thing that
          yields; the dock is. See .chat-panel-dock in chat.css.

          Grouping is layout-only: each child keeps the DOM position, order and
          live-region semantics it had as a direct panel child. */}
      {/* tabIndex=0 (WCAG 2.1.1): the dock is a scroll container whose hidden
          content need not contain anything focusable — measured 67px below
          the last focusable control, reachable by wheel or drag alone. Same
          ruling and same idiom as the transcript scroller above. The cost is
          one extra tab stop on the transcript-to-composer path; it is the
          smaller loss. Focus ring in chat.css (.chat-panel-dock:focus-visible). */}
      <div className="chat-panel-dock" tabIndex={0} ref={attachDock}>
        {/* Composing indicator — deliberately a SIBLING of the role="log"
            messages container, not a child (elspeth-76a0cc485e, WCAG 4.1.3):
            its role="status" is itself a polite live region, and nesting it
            inside the aria-live log risks double announcements on AT that
            honours both regions. Docked here it also stays visible while the
            user scrolls back through history mid-compose. */}
        {shouldShowComposerProgress && (
          <ComposingIndicator
            latestRequest={activeComposerMessage?.content ?? null}
            compositionState={compositionState}
            composerProgress={composerProgress}
            completionOutcome={freeformCompletionOutcome}
            liveToolCalls={liveToolCalls}
            lastRejection={lastComposerRejection}
            onRetryInterruptedRequest={interruptedRequest === undefined
              ? undefined
              : () => { void retryMessage(interruptedRequest.id); }}
            retryDisabledReason={composeTimeoutReady ? null : decisionApplyDisabledReason}
          />
        )}

        {/* Blob manager drawer */}
        {!scriptMode && showBlobManager && <BlobManager onUseAsInput={handleUseAsInput} />}

        {decisionPanel}
          {approvalReadiness}
      </div>

      {/* Input */}
      {refusedDrafts.map((draft) => <div role="status" key={draft.kind === "refused_message" ? draft.operationId : draft.draftId}>
        <p>This text was not sent.</p>
        <p>{draft.text}</p>
        <PromptCopyButton value={draft.text} label="unsent message" />
        <Button onClick={() => discardComposerDraft(draft)}>Discard</Button>
      </div>)}
      {scriptMode ? (
        isComposing && (
          <div className="chat-input">
            <Button onClick={cancelComposition} aria-label="Stop composing">Cancel</Button>
          </div>
        )
      ) : <ChatInput
        onSend={handleSend}
        disabled={isComposing}
        onCancel={isComposing ? cancelComposition : undefined}
        inputRef={inputRef}
        onToggleBlobManager={() => setFileManagerOpen(!showBlobManager)}
        showBlobManager={showBlobManager}
        onOpenSecrets={onOpenSecrets}
        value={inputText}
        onChange={setInputText}
        onBlobUploadCompleted={handleFreeformBlobUploadCompleted}
        onBlobUploadRejected={handleFreeformBlobUploadRejected}
      />}
    </div>
  );
}

function findActiveComposerMessage(messages: ChatMessage[]): ChatMessage | null {
  for (let index = messages.length - 1; index >= 0; index -= 1) {
    const message = messages[index];
    if (message.role === "user" && message.local_status === "pending") {
      return message;
    }
  }
  for (let index = messages.length - 1; index >= 0; index -= 1) {
    const message = messages[index];
    if (message.role === "user") {
      return message;
    }
  }
  return null;
}
