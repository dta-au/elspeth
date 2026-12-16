// ============================================================================
// HeaderSessionSwitcher
//
// Top-left header dropdown listing every session, plus a "New session" verb.
// Primary session switcher for the app header.
// ============================================================================

import {
  type JSX,
  useCallback,
  useEffect,
  useId,
  useRef,
  useState,
  type KeyboardEvent,
} from "react";
import { useSessionStore } from "@/stores/sessionStore";
import { ConfirmDialog } from "@/components/common/ConfirmDialog";
import { Button, Icon, Input } from "@/components/ui";
import { relativeTime } from "@/utils/time";
import type { Session } from "@/types/index";

const MENU_ID = "header-session-switcher-menu";

/** The failure's own message: an Error's, or an API refusal's public detail
 *  (API errors are plain `{status, detail}` objects, not Errors). */
function failureDetail(err: unknown): string | null {
  if (err instanceof Error) return err.message || null;
  if (typeof err === "object" && err !== null && "status" in err && typeof err.status === "number"
    && "detail" in err && typeof err.detail === "string" && err.detail.trim().length > 0) {
    return err.detail.trim();
  }
  return null;
}

export function HeaderSessionSwitcher(): JSX.Element {
  const sessions = useSessionStore((s) => s.sessions);
  const activeSessionId = useSessionStore((s) => s.activeSessionId);
  const selectSession = useSessionStore((s) => s.selectSession);
  const createSession = useSessionStore((s) => s.createSession);
  const renameSession = useSessionStore((s) => s.renameSession);
  const archiveSession = useSessionStore((s) => s.archiveSession);
  const [open, setOpen] = useState(false);
  const [focusIndex, setFocusIndex] = useState(0);
  const [archiveTarget, setArchiveTarget] = useState<Session | null>(null);
  const [archiveError, setArchiveError] = useState<string | null>(null);
  const [renamingSessionId, setRenamingSessionId] = useState<string | null>(null);
  const [renameText, setRenameText] = useState("");
  const [renamePending, setRenamePending] = useState(false);
  const [renameError, setRenameError] = useState<string | null>(null);
  const [filterText, setFilterText] = useState("");
  const [showArchived, setShowArchived] = useState(false);
  const wrapperRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const itemRefs = useRef<(HTMLElement | null)[]>([]);
  const renameInputRef = useRef<HTMLInputElement | null>(null);

  const activeSession = sessions.find((s) => s.id === activeSessionId);
  // One naming convention: titles are minted server-side and non-empty, so
  // the id-slice fallback is defensive only. "No session" (not a competing
  // "Untitled" default) when nothing is active — elspeth-ef8c18a6cb.
  const triggerLabel = activeSession
    ? activeSession.title || `Session ${activeSession.id.slice(0, 8)}`
    : "No session";
  const renameErrorId = useId();
  const filteredSessions = sessions.filter(
    (s) =>
      (showArchived || !s.archived) &&
      s.title.toLowerCase().includes(filterText.toLowerCase()),
  );
  const itemCount = 1 + filteredSessions.length * 3;

  const closeAndReturnFocus = useCallback(() => {
    setOpen(false);
    triggerRef.current?.focus();
  }, []);

  useEffect(() => {
    if (open) {
      setFocusIndex(0);
    }
  }, [open]);

  useEffect(() => {
    if (renamingSessionId !== null) {
      renameInputRef.current?.focus();
      renameInputRef.current?.select();
    }
  }, [renamingSessionId]);

  useEffect(() => {
    if (!open) {
      return;
    }
    itemRefs.current[focusIndex]?.focus();
  }, [open, focusIndex]);

  useEffect(() => {
    if (!open) {
      return;
    }
    function handleMouseDown(e: MouseEvent) {
      if (
        wrapperRef.current &&
        !wrapperRef.current.contains(e.target as Node)
      ) {
        setOpen(false);
      }
    }
    document.addEventListener("mousedown", handleMouseDown);
    return () => document.removeEventListener("mousedown", handleMouseDown);
  }, [open]);

  const onNewSession = useCallback(() => {
    closeAndReturnFocus();
    void createSession();
  }, [closeAndReturnFocus, createSession]);

  const onSelect = useCallback(
    (id: string) => {
      closeAndReturnFocus();
      void selectSession(id);
    },
    [closeAndReturnFocus, selectSession],
  );

  const startRename = useCallback((session: Session) => {
    setRenamingSessionId(session.id);
    setRenameText(session.title);
  }, []);

  const cancelRename = useCallback(() => {
    setRenamingSessionId(null);
    setRenameText("");
    setRenamePending(false);
    setRenameError(null);
  }, []);

  const saveRename = useCallback(async () => {
    if (renamingSessionId === null || renamePending) return;
    const trimmed = renameText.trim();
    if (!trimmed) return;
    setRenamePending(true);
    try {
      await renameSession(renamingSessionId, trimmed);
      setRenameError(null);
      setRenamingSessionId(null);
      setRenameText("");
      closeAndReturnFocus();
    } catch (err) {
      // Mirror confirmArchive: preserve the backend's diagnostic message
      // when the rejection is an Error, fall back to a friendly message
      // otherwise.  Inline rather than relying on the composer-level
      // error region so the alert is co-located with the rename form.
      const detail = failureDetail(err);
      setRenameError(
        detail !== null
          ? `Could not rename session: ${detail}`
          : "Could not rename session. Please try again.",
      );
    } finally {
      setRenamePending(false);
    }
  }, [closeAndReturnFocus, renamePending, renameSession, renameText, renamingSessionId]);

  const confirmArchive = useCallback(async () => {
    if (!archiveTarget) return;
    const targetId = archiveTarget.id;
    setArchiveTarget(null);
    closeAndReturnFocus();
    try {
      await archiveSession(targetId);
      setArchiveError(null);
    } catch (err) {
      // Preserve the backend's diagnostic message when available — an
      // auditable system shouldn't drop the actual failure reason.  Fall
      // back to a friendly message when the rejection isn't an Error
      // (e.g. a string thrown manually somewhere in the call chain).
      const detail = failureDetail(err);
      setArchiveError(detail !== null ? `Could not archive session: ${detail}` : "Could not archive session. Please try again.");
    }
  }, [archiveSession, archiveTarget, closeAndReturnFocus]);

  const activateMenuIndex = useCallback(
    (index: number) => {
      if (index === 0) {
        onNewSession();
        return;
      }
      const offset = index - 1;
      const session = filteredSessions[Math.floor(offset / 3)];
      if (!session) return;
      const action = offset % 3;
      if (action === 0) {
        onSelect(session.id);
      } else if (action === 1) {
        startRename(session);
      } else {
        setArchiveTarget(session);
      }
    },
    [onNewSession, onSelect, filteredSessions, startRename],
  );

  const onMenuKeyDown = useCallback(
    (e: KeyboardEvent<HTMLUListElement>) => {
      switch (e.key) {
        case "Escape":
          e.preventDefault();
          closeAndReturnFocus();
          break;
        case "Tab":
          // Shift+Tab must move BACKWARD into the filter controls (the filter
          // input + "Show archived" toggle sit before the menu in the DOM and
          // are natively tabbable). Previously this branch closed the menu on
          // BOTH directions, leaving those controls keyboard-unreachable
          // (WCAG 2.1.1 — elspeth-0730f27017). Let Shift+Tab flow naturally;
          // plain Tab still dismisses the menu forward.
          if (e.shiftKey) {
            break;
          }
          e.preventDefault();
          closeAndReturnFocus();
          break;
        case "ArrowDown":
          e.preventDefault();
          setFocusIndex((i) => (i + 1) % itemCount);
          break;
        case "ArrowUp":
          e.preventDefault();
          setFocusIndex((i) => (i - 1 + itemCount) % itemCount);
          break;
        case "Home":
          e.preventDefault();
          setFocusIndex(0);
          break;
        case "End":
          e.preventDefault();
          setFocusIndex(itemCount - 1);
          break;
        case "Enter":
        case " ":
          // Skip menu-level activation when the event originates inside the
          // rename form. Save/Cancel buttons don't stopPropagation themselves,
          // so without this guard their native Enter/Space activation is
          // suppressed by preventDefault here and activateMenuIndex(focusIndex)
          // fires the wrong command (typically "+ New session" at index 0).
          if ((e.target as HTMLElement).closest("form")) {
            return;
          }
          e.preventDefault();
          activateMenuIndex(focusIndex);
          break;
      }
    },
    [activateMenuIndex, closeAndReturnFocus, focusIndex, itemCount],
  );

  return (
    <>
      <div ref={wrapperRef} className="header-session-switcher">
        <Button
          ref={triggerRef}
          compact
          aria-haspopup="menu"
          aria-expanded={open}
          aria-controls={MENU_ID}
          aria-label={`Session switcher: ${triggerLabel}`}
          onClick={() => {
            setOpen((v) => {
              // Reopening the menu clears stale inline alerts (archive,
              // rename) so the user doesn't see a previous failure
              // persisting next to a fresh menu interaction.  The alerts
              // still render when their state is set; this just stops
              // them sticking around after dismiss-and-reopen.
              if (!v) {
                setArchiveError(null);
                setRenameError(null);
              }
              return !v;
            });
          }}
          className="header-session-switcher-trigger"
        >
          <span aria-hidden="true">Session:</span>{" "}
          <strong>{triggerLabel}</strong>
          <Icon name="chevron-down" width="1em" height="1em" />
        </Button>
        {archiveError !== null && (
          <div role="alert" className="header-session-switcher-archive-error">
            {archiveError}
          </div>
        )}
        {open && (
          /*
            Floating popover (elspeth-8c7ac37d49): the controls strip used to
            render IN FLOW inside the header wrapper, growing it to ~60px
            inside the 41px header (10px clipped above the viewport, 9px
            spilling below the seam) and shoving the separator + model chip
            314px right — and the menu, positioned against the wrapper,
            dropped below the STRIP rather than below its trigger. Strip and
            menu now share one absolutely-positioned surface hung off the
            trigger, so the wrapper's in-flow content is the trigger alone
            and the header keeps its height contract.
          */
          <div className="header-session-switcher-popover">
            {/*
              Filter input and show-archived toggle are NOT menu items —
              they control the menu's contents.  They previously sat
              inside ``<ul role="menu">`` and axe-core flagged this as
              ``aria-required-children`` (a menu can only contain
              menuitem/menuitemcheckbox/menuitemradio children).  Hoisted
              out into a sibling controls strip so the menu only contains
              real menuitems.  The strip carries its own
              ``role="group"`` + ``aria-label`` so screen readers
              announce it as the filter-controls group rather than as
              part of the session list.
            */}
            <div
              role="group"
              aria-label="Filter sessions"
              className="header-session-switcher-controls"
            >
              <Input
                type="text"
                aria-label="Find a session…"
                value={filterText}
                onChange={(e) => setFilterText(e.target.value)}
                onKeyDown={(e) => e.stopPropagation()}
                className="header-session-switcher-filter"
                placeholder="Find a session…"
              />
              <label className="header-session-switcher-show-archived">
                <Input
                  type="checkbox"
                  aria-label="Show archived"
                  checked={showArchived}
                  onChange={(e) => setShowArchived(e.target.checked)}
                />
                {" "}Show archived
              </label>
            </div>
            <ul
              id={MENU_ID}
              role="menu"
              aria-label="Sessions"
              className="header-session-switcher-menu"
              onKeyDown={onMenuKeyDown}
            >
            <li
              ref={(el) => {
                itemRefs.current[0] = el;
              }}
              role="menuitem"
              tabIndex={focusIndex === 0 ? 0 : -1}
              onClick={onNewSession}
              className="header-session-switcher-item header-session-switcher-item-new"
            >
              + New session
            </li>
            {/* Semantic + visual break between the create ACTION and the
                session ENTRIES, so a session whose title resembles the
                action can never be conflated with it (elspeth-ef8c18a6cb).
                Suppressed when there is nothing beneath it: a rule drawn
                under the last row read as a truncated list, and the panel
                (action, rule, void) was indistinguishable from a load
                failure (elspeth-0774112acd). */}
            {filteredSessions.length > 0 && (
              <li role="separator" className="header-session-switcher-separator" />
            )}
            {/* Zero-length branch. role="none" keeps <ul role="menu"> free of
                non-menuitem owned children — the same aria-required-children
                constraint that hoisted the filter strip out of the menu. It
                is not registered in itemRefs and not counted by itemCount, so
                it is never a roving-focus stop. .empty-state is the shared
                empty register (shared.css:475); no new class name is minted
                here, because an undefined one would ship unstyled. */}
            {filteredSessions.length === 0 && (
              <li role="none" className="empty-state">
                {sessions.length === 0
                  ? "No sessions yet."
                  : "No sessions match the current filter."}
              </li>
            )}
            {filteredSessions.map((session, idx) => {
              const title = session.title || `Session ${session.id.slice(0, 8)}`;
              const selectIndex = 1 + idx * 3;
              const renameIndex = selectIndex + 1;
              const archiveIndex = selectIndex + 2;
              const isRenaming = session.id === renamingSessionId;
              if (isRenaming) {
                const trimmedRename = renameText.trim();
                return (
                  <li key={session.id} role="none" className="header-session-switcher-row">
                    <form
                      className="header-session-switcher-rename-form"
                      onSubmit={(e) => {
                        e.preventDefault();
                        void saveRename();
                      }}
                    >
                      <Input
                        ref={renameInputRef}
                        type="text"
                        className="header-session-switcher-rename-input"
                        value={renameText}
                        onChange={(e) => setRenameText(e.target.value)}
                        onKeyDown={(e) => {
                          e.stopPropagation();
                          if (e.key === "Escape") {
                            e.preventDefault();
                            cancelRename();
                          }
                        }}
                        aria-label="Rename session"
                        aria-invalid={renameError !== null ? true : undefined}
                        aria-describedby={
                          renameError !== null ? renameErrorId : undefined
                        }
                        disabled={renamePending}
                      />
                      <Button
                        type="submit"
                        compact
                        aria-label="Save session name"
                        disabled={renamePending || !trimmedRename}
                      >
                        Save
                      </Button>
                      <Button
                        type="button"
                        compact
                        aria-label="Cancel session rename"
                        onClick={cancelRename}
                        disabled={renamePending}
                      >
                        Cancel
                      </Button>
                    </form>
                    {renameError !== null && (
                      <div
                        id={renameErrorId}
                        role="alert"
                        className="header-session-switcher-rename-error"
                      >
                        {renameError}
                      </div>
                    )}
                  </li>
                );
              }
              return (
                <li key={session.id} role="none" className="header-session-switcher-row">
                  <Button
                    ref={(el) => {
                      itemRefs.current[selectIndex] = el;
                    }}
                    variant="bare"
                    role="menuitem"
                    tabIndex={focusIndex === selectIndex ? 0 : -1}
                    aria-current={session.id === activeSessionId ? "page" : undefined}
                    onClick={() => onSelect(session.id)}
                    // Just the styled base class: a `-item-session` discriminator
                    // token used to ride along here, but nothing defined or
                    // consumed it — an undefined class name is a dangling
                    // cross-file reference (elspeth-8c7ac37d49), and
                    // headerSessionSwitcherChrome.test.ts now fails on any
                    // emitted class the barrel does not define.
                    className="header-session-switcher-item"
                    // Explicit name: the visual layout renders title and
                    // last-modified as adjacent spans whose computed accname
                    // would mush together ("First48d ago"); the label keeps
                    // the announcement legible.
                    aria-label={`${title}, last modified ${relativeTime(session.updated_at)}`}
                  >
                    <span className="header-session-switcher-item-title">
                      {title}
                    </span>
                    <span
                      className="header-session-switcher-item-time"
                      title={session.updated_at}
                    >
                      {relativeTime(session.updated_at)}
                    </span>
                  </Button>
                  <Button
                    ref={(el) => {
                      itemRefs.current[renameIndex] = el;
                    }}
                    variant="bare"
                    role="menuitem"
                    tabIndex={focusIndex === renameIndex ? 0 : -1}
                    aria-label={`Rename ${title}`}
                    onClick={() => startRename(session)}
                    className="header-session-switcher-action"
                  >
                    Rename
                  </Button>
                  <Button
                    ref={(el) => {
                      itemRefs.current[archiveIndex] = el;
                    }}
                    variant="bare"
                    role="menuitem"
                    tabIndex={focusIndex === archiveIndex ? 0 : -1}
                    aria-label={`Archive ${title}`}
                    onClick={() => setArchiveTarget(session)}
                    className="header-session-switcher-action"
                  >
                    Archive
                  </Button>
                </li>
              );
            })}
            </ul>
          </div>
        )}
      </div>
      {archiveTarget && (
        <ConfirmDialog
          title="Archive session"
          message={`Archive session "${archiveTarget.title}"? Archived sessions cannot be reopened or restored. If it has runs or other recorded history, that history is kept.`}
          confirmLabel="Archive"
          variant="danger"
          onConfirm={confirmArchive}
          onCancel={() => setArchiveTarget(null)}
        />
      )}
    </>
  );
}
