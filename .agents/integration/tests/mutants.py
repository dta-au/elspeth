#!/usr/bin/env python3
"""Mutants of scheduler.py, branch-drift.sh, checkins.py, register_edit.py, verbatim_scan.py and rolecheck.py, each with a control case.
  mutants.py [--tool TOOL] [--scheduler PATH] [--drift PATH] [--checkins PATH] [--register-edit PATH] [--verbatim-scan PATH] [--rolecheck PATH] [--work DIR] [--only MUTANT]
  mutants.py --list
Give the paths for the tools under test (all six by default). Scheduler mutants also need --drift.
Supply --work unless listing mutants or running --tool rolecheck alone, which can use a temporary directory.
A mutant whose anchor is not found exactly once counts as NOT killed (BAD-MUTANT), and so does a kill where the tool
crashed (KILLED-BY-CRASH): only a wrong answer is a kill. A crash is read from the harness's "tool crashed:" line,
which the harness takes from the WHOLE output of every run in the case (a Python traceback, a compile error or the
tool's crash-handler line), never from the printed tail; a harness error is a crash too. Exit 0 only when every
mutant run is killed."""

import argparse
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
CRASH = ("tool crashed:", "harness error")  # printed by the control harnesses; see the module docstring

# (name, control case in scheduler_controls.py, anchor in scheduler.py, replacement)
MUT = [
    (
        "M61 the cross-check looks up full refs as branches",
        "K98-full-ref-row-present-agrees-with-drift",
        "cur = other_refs.get(n) if full_ref else heads.get(n)",
        "cur = heads.get(n)",
    ),
    (
        "M59 the worktree register is not passed to drift",
        "K96-registered-worktrees-give-no-W-alert",
        '        shutil.copyfile(wreg, os.path.join(d, "WORKTREE-REGISTER.md"))',
        "        pass",
    ),
    ("M60 drift section W is not folded", "K95-drift-W-entry-folds-as-an-alert", 'for s in "ABCDEFGWO":', 'for s in "ABCDEFG":'),
    (
        "M01 pair() merges raw tips (line pollution)",
        "K14-conflict-with-line-and-line-to-be",
        'verdict, conf = g.pair(ltb or line, per[x]["tip"], per[y]["tip"])',
        'c_, conf, _t = g.merge(per[x]["tip"], per[y]["tip"]); verdict = "clean" if c_ else "conflict"',
    ),
    ("M02 no unknown carry-over", "K32-unknown-carry-over-never-cleared", 'cur[k] = dict(v, state="unknown")', "pass"),
    ("M03 acks ignored", "K30-ack-hides-then-expires", 'st = "acked" if acks[k]["until_t"] > now else "open (ack expired)"', 'st = "open"'),
    (
        "M04 cell count not checked",
        "K04-damaged-s2-row-exit3-names-line",
        "    if len(cells) != len(head):\n        msg =",
        "    if False:\n        msg =",
    ),
    (
        "M05 foreign status accepted",
        "K08-foreign-status-exit3",
        'if check_owner and (own is None or own.replace(" ", "-") != lane):',
        "if False:",
    ),
    ("M06 moved inputs ignored", "K34-inputs-moving-during-run-exit3", "moved = snapshot(a) != before", "moved = False"),
    (
        "M07 edges never order a pair",
        "K02-ordered-conflict-is-info-not-alert",
        'is_ord = frozenset((per[x]["wp"], per[y]["wp"])) in ordered or',
        "is_ord = False and",
    ),
    ("M08 stale threshold 178 min", "K23-status-stale-negative-179min", "STALE_MIN = 180", "STALE_MIN = 178"),
    (
        "M09 transitions on every run",
        "K31-transitions-only-on-change-and-cleared",
        'elif ((p["sig"], p["state"], p["severity"]) != (c["sig"], c["state"], c["severity"]) and p["state"] != "unknown") or (',
        'elif (p["state"] != "unknown") or (',
    ),
    ("M10 shared object store written", "K35-shared-object-store-untouched-and-check-writes-nothing", "GIT_OBJECT_DIRECTORY=odb,", ""),
    (
        "M11 landing in flight not a violation",
        "K17-edge-violated-by-landing-in-flight",
        'if ltb and per[b].get("landed_ltb"):',
        "if False:",
    ),
    (
        "M12 pair instrument broken: runtime control must stop every run",
        "K01-clean-fixture-exit0",
        '        if not (cx and cy):\n            return "unmeasurable"',
        '        if False:\n            return "unmeasurable"',
    ),
    (
        "M13 ownership judged on an unreadable register",
        "K04-damaged-s2-row-exit3-names-line",
        'check_owner="register" not in failed',
        "check_owner=True",
    ),
    ("M14 stale signature carries the clock", "K37-no-churn-on-the-clock", "sig=f\"stale since {r['updated']}\",", "sig=None,"),
    (
        "M15 drift keyed by a hash of its text",
        "K38-drift-key-stable-across-register-edits",
        'k = f"DRIFT-{s}:{nm.group(1) if nm else',
        'k = f"DRIFT-{s}:{hashlib.sha1(x.encode()).hexdigest()[:10] if True else',
    ),
    (
        "M16 a gone package is never landed",
        "K39-edge-satisfied-by-landed-package-whose-branch-is-gone",
        'return "landed" if wpstate.get(wp) == "LANDED" else "absent"',
        'return "absent"',
    ),
    ("M17 own drift measure ignores section 3", "K40-no-false-disagree-on-section3-row", "for r in s2 + s3:", "for r in s2:"),
    (
        "M18 a tip move on a flying row alerts",
        "K41-tip-move-on-flying-row-is-info",
        'severity="info" if moving else "alert"',
        'severity="alert"',
    ),
    ("M19 broad pins fire inputs with inputs", "K45-pins-broad-inputs-on-both-not-soft", 'p["kind"] == "soft" and xi and yi', "xi and yi"),
    (
        "M20 running judged by the wall clock",
        "K48-windows-statistics-labels-and-running-by-now",
        "now.timestamp() - os.path.getmtime(f)",
        "dt.datetime.now().timestamp() - os.path.getmtime(f)",
    ),
    ("M21 hold signature carries the hours", "K37-no-churn-on-the-clock", 'sig=f"band {band}",', "sig=None,"),
    ("M22 holding-row line conflict alerts", "K42-holding-row-line-conflict-is-info", 'holding = r["sub"] == "1c"', "holding = False"),
    (
        "M24 unknown hold package accepted",
        "K50-hold-with-unknown-package-exit3",
        'bad = [k for k in ([] if r["wp"] == "-" else [r["wp"]]) + blocks if k not in wpkeys]',
        "bad = []",
    ),
    (
        "M25 a re-put resets the ageing clock",
        "K25-hold-ageing-and-band-change",
        'age = (now - h["asked"]).total_seconds()',
        'age = (now - (dt.datetime.fromisoformat(h["last_put_at"]) if h["last_put_at"] != "-" else h["asked"])).total_seconds()',
    ),
    (
        "M28 capacity kind refused",
        "K54-capacity-edge-violated-when-after-lands-first",
        '("file", "behaviour", "capacity")',
        '("file", "behaviour")',
    ),
    (
        "M29 capacity edges dropped from ordering and violations",
        "K55-capacity-edge-orders-a-conflict-info",
        "        for e in edges:\n            ordered.add(",
        '        for e in [x for x in edges if x["kind"] != "capacity"]:\n            ordered.add(',
    ),
    (
        "M30 stood-down parsed as a time",
        "K57-stood-down-suppresses-stale-and-eta-and-records-info",
        'if r["eta_ready"] in ("unknown", "stood-down")',
        'if r["eta_ready"] in ("unknown",)',
    ),
    (
        "M31 no STOOD-DOWN record",
        "K57-stood-down-suppresses-stale-and-eta-and-records-info",
        '                if r["eta_ready"] == "stood-down":\n                    alert(',
        "                if False:\n                    alert(",
    ),
    (
        "M32 STOOD-DOWN signature churns on every refresh",
        "K59-stood-down-transitions-only-at-start-and-end",
        'sig="stood-down",',
        'sig=r["updated"],',
    ),
    (
        "M33 stale on every ETA kind",
        "K60-timed-eta-row-is-never-stale",
        'if r["eta_ready"] == "unknown" and age > STALE_MIN and not landed:',
        "if age > STALE_MIN and not landed:",
    ),
    (
        "M34 stood-down skips the tip check",
        "K58-stood-down-still-checks-the-tip",
        'if not heads[b].startswith(r["tip"]):',
        'if not heads[b].startswith(r["tip"]) and r["eta_ready"] != "stood-down":',
    ),
    (
        "M35 eta_ready '-' accepted as no ETA",
        "K61-status-eta-dash-is-refused-not-a-silent-no-eta",
        'else parse_time(r["eta_ready"], w + " eta_ready", P, allow_unknown=False)',
        'else parse_time(r["eta_ready"], w + " eta_ready", P)',
    ),
    (
        "M26 orphan rows ignored",
        "K51-orphan-row-after-table-exit3",
        '            if sect in scope:\n                P.append(("register", f"{where}: a table row outside a table',
        '            if False:\n                P.append(("register", f"{where}: a table row outside a table',
    ),
    (
        "M27 an unnumbered heading does not end the section",
        "K53-table-under-other-heading-not-read-as-register",
        'sect = m.group(1) if m else ("Register" if re.match(r"^## Register\\b", ln) else "other:" + ln[3:].strip())',
        'sect = m.group(1) if m else ("Register" if re.match(r"^## Register\\b", ln) else sect)',
    ),
    (
        "M23 status scope back to every active branch: missing row not raised",
        "K43-status-missing-row",
        "for b in sorted(set(brs) - rowed):",
        "for b in []:",
    ),
    (
        "M36 landed = bare ancestry again",
        "K62-zero-commit-branch-at-the-line-is-not-landed",
        'return g.is_anc(tip, ref) and (tip not in chain or word == "LANDED")',
        "return g.is_anc(tip, ref)",
    ),
    (
        "M37 the LANDED record is ignored",
        "K70-fast-forward-landing-counts-only-when-recorded",
        'return g.is_anc(tip, ref) and (tip not in chain or word == "LANDED")',
        "return g.is_anc(tip, ref) and tip not in chain",
    ),
    (
        "M38 the record alone is enough (no ancestry)",
        "K72-a-landed-record-never-overrides-git-when-the-tip-is-not-on-the-line",
        'return g.is_anc(tip, ref) and (tip not in chain or word == "LANDED")',
        'return (g.is_anc(tip, ref) and tip not in chain) or word == "LANDED"',
    ),
    (
        "M39 the line's first-parent chain is empty",
        "K62-zero-commit-branch-at-the-line-is-not-landed",
        'line_fp = set(g.out("rev-list", "--first-parent", line).split())',
        "line_fp = set()",
    ),
    (
        "M40 the landing's first-parent chain is empty",
        "K66-zero-commit-branch-at-the-landing-in-flight-is-not-landing",
        'ltb_fp = set(g.out("rev-list", "--first-parent", ltb).split()) if ltb else set()',
        "ltb_fp = set()",
    ),
    (
        "M41 the STATUS loop uses bare ancestry",
        "K64-zero-commit-branch-stale-status-is-not-suppressed",
        'landed = landed_on(g, heads[b], line, line_fp, s2by.get(b, {}).get("word"))',
        "landed = g.is_anc(heads[b], line)",
    ),
    (
        "M42 WT-LOCKED uses bare ancestry",
        "K67-locked-worktree-on-a-zero-commit-branch-is-not-wt-locked",
        'and landed_on(g, heads[cur["branch"]], line, line_fp, s2by.get(cur["branch"], {}).get("word"))\n',
        'and g.is_anc(heads[cur["branch"]], line)\n',
    ),
    (
        "M43 WT-LOCKED ignores the record",
        "K29-wt-locked-on-landed-branch",
        'and landed_on(g, heads[cur["branch"]], line, line_fp, s2by.get(cur["branch"], {}).get("word"))\n',
        'and landed_on(g, heads[cur["branch"]], line, line_fp)\n',
    ),
    (
        "M44 the per-branch measure ignores the record",
        "K70-fast-forward-landing-counts-only-when-recorded",
        '"landed": landed_on(g, tip, line, line_fp, s2by.get(b, {}).get("word")),',
        '"landed": landed_on(g, tip, line, line_fp),',
    ),
    (
        "M45 the landing-in-flight measure uses bare ancestry",
        "K66-zero-commit-branch-at-the-landing-in-flight-is-not-landing",
        'm["landed_ltb"] = landed_on(g, tip, ltb, ltb_fp)',
        'm["landed_ltb"] = g.is_anc(tip, ltb)',
    ),
    (
        "M46 worktree alerts do not depend on the register",
        "K71-wt-locked-resting-on-the-record-carries-over-when-the-register-is-unreadable",
        '"worktrees": {"git", "register"},',
        '"worktrees": {"git"},',
    ),
    (
        "M47 a passed ETA never raises ETA-PASSED",
        "K24-eta-passed",
        'if r["eta_t"] and r["eta_t"] < now and st != "APPROACH" and not landed:',
        'if r["eta_t"] and False and st != "APPROACH" and not landed:',
    ),
    (
        "M48 a --landing-wt that is no worktree is accepted",
        "K83-landing-wt-plain-directory-exit2",
        "if a.landing_wt is not None and not worktree_top(a.landing_wt):",
        "if False:",
    ),
    (
        "M49 a directory inside a checkout passes as the landing worktree",
        "K84-landing-wt-directory-inside-a-checkout-exit2",
        "return os.path.realpath(top.stdout.strip()) == os.path.realpath(path)",
        "return True",
    ),
    (
        "M50 a drift exit 0 or 1 with no report is read as no drift",
        "K85-drift-empty-script-exit0-no-report-is-exit3",
        "if not os.path.isfile(out):",
        "if False:",
    ),
    (
        "M51 a drift report with no section header is read as no drift",
        "K87-drift-report-without-a-section-header-is-exit3",
        "elif missing:",
        "elif sections and missing:",
    ),
    (
        "M52 an empty flag value is read as the default",
        "K88-empty-flag-value-exit2",
        "if isinstance(v, str) and not v.strip():",
        "if False:",
    ),
    (
        "M53 the external booking kind is refused",
        "K90-booking-kinds-in-the-header-are-accepted-and-others-exit3",
        'if r["kind"] not in ("landing", "run", "evidence", "external"):',
        'if r["kind"] not in ("landing", "run", "evidence"):',
    ),
    (
        "M54 a full run writes no stub at its start",
        "K91-a-run-that-crashes-leaves-the-stub-not-the-last-report",
        "if not a.check and os.path.isdir(sched):",
        "if False:",
    ),
    (
        "M55 section G is not folded into alerts",
        "K93-drift-g-entry-folds-into-alert",
        'for s in "ABCDEFGWO":',
        'for s in "ABCDEFWO":',
    ),
    (
        "M56 a drift report without section G is accepted",
        "K94-drift-report-missing-only-g-exit3",
        'missing = [s for s in "PABCDEFGMI" if s not in sections]',
        'missing = [s for s in "PABCDEFMI" if s not in sections]',
    ),
    (
        "M57 own drift measure counts a pre-registered row with no sha",
        "K40a-pre-registered-row-with-no-sha-and-no-branch-is-not-drift",
        'if r["word"] != "DELETED" and not (r["word"] == "PRE-REGISTERED" and r["sha"] is None):',
        'if r["word"] != "DELETED":',
    ),
    (
        "M58 own drift measure skips a pre-registered row that records a sha",
        "K40b-pre-registered-row-with-a-sha-and-no-branch-is-B-only",
        'if r["word"] != "DELETED" and not (r["word"] == "PRE-REGISTERED" and r["sha"] is None):',
        'if r["word"] != "DELETED" and not (r["word"] == "PRE-REGISTERED"):',
    ),
]

# (name, control case in drift_controls.py, anchor in branch-drift.sh, replacement). landed_on()'s "recorded LANDED"
# clause has no mutant: both call sites only see rows whose state is not LANDED, so removing it changes no output.
DRIFT_MUT = [
    (
        "DM29 missing owner flags even a deleted row",
        "D61-owner-missing-on-deleted-row",
        'if row.get("Owner") in ("", "-", "—") and word not in LANDED_OK:',
        'if row.get("Owner") in ("", "-", "—"):',
    ),
    (
        "DM30 Owner column is optional",
        "D62-no-owner-column",
        '("Branch", "sha", STATE_COL[sect], "Owner")',
        '("Branch", "sha", STATE_COL[sect])',
    ),
    (
        "DM31 full refs are looked up as local branches",
        "D63-full-ref-row-present",
        'full_ref = n.startswith("refs/") and not n.startswith("refs/heads/")',
        "full_ref = False",
    ),
    (
        "DM32 full refs skip the recorded sha comparison",
        "D64-full-ref-row-moved",
        "if not actual.startswith(s):",
        "if not full_ref and not actual.startswith(s):",
    ),
    (
        "DM33 unnamed origin branches are omitted",
        "D66-origin-unnamed-info",
        "if unnamed:",
        "if False:",
    ),
    (
        "DM34 other refs holding commits are omitted",
        "D67-other-ref-info",
        'I.append(f"ref `{ref}` holds {count} commit(s) on no branch, remote or tag ({status})")',
        "pass",
    ),
    (
        "DM28 an accurate HOLDS 0 note is called stale",
        "D54b-accurate-holds-zero-note-is-silent",
        "if count == 0 and holds and int(holds.group(1)) > 0:",
        "if count == 0 and holds:",
    ),
    (
        "DM27 the old-HEAD count ignores worktree HEADs",
        "D53d-detached-tree-that-committed-on-still-holds-its-old-head",
        "count = unreferenced_count(old, label, P, held)",
        "count = unreferenced_count(old, label, P)",
    ),
    (
        "DM0 a name in prose registers a branch that holds commits off the line",
        "D02b-branch-named-only-in-prose-with-commits-off-the-line-in-A",
        "if not named(n) or prose_only:",
        "if not named(n):",
    ),
    (
        "DM1 the delete-candidate site uses bare ancestry",
        "D22-backup-at-a-line-commit-is-not-a-delete-candidate",
        'if st in ("SUPERSEDED", "BACKUP") and landed:',
        'if st in ("SUPERSEDED", "BACKUP"):',
    ),
    (
        "DM2 other states' drift uses bare ancestry",
        "D05-orphan-row-on-the-line-chain-is-information-not-drift",
        "        if not landed:\n            I.append(",
        "        if st in ACTIVE and sha in firstparent:\n            I.append(",
    ),
    (
        "DM3 landed_on() drops the first-parent clause",
        "D00d-superseded-branch-on-the-line-chain-is-not-a-delete-candidate",
        'return is_anc(sha) and (sha not in firstparent or word == "LANDED")',
        "return is_anc(sha)",
    ),
    (
        "DM4 landed_on() never sees a merge",
        "D21-orphan-row-merged-into-the-line-is-drift",
        'return is_anc(sha) and (sha not in firstparent or word == "LANDED")',
        'return is_anc(sha) and word == "LANDED"',
    ),
    (
        "DM5 a flag with no value or an empty value is not refused",
        "D23-flag-with-no-value-or-an-empty-value-exit2",
        'if [ -z "$2" ]; then',
        "if false; then",
    ),
    (
        "DM6 a known name prefix covers a dirty detached worktree",
        "D33-known-name-prefix-does-not-cover-dirty-detached-worktree",
        "elif name not in known6:",
        "elif not any(name.startswith(known) for known in known6):",
    ),
    (
        "DM7 a malformed known line is accepted",
        "D29-malformed-known-line-exit3-names-line",
        """P.append(f'line {i} (§6): a Known: line not of the form "Known: <worktree> DETACHED …": {l[:60]!r}')""",
        "pass",
    ),
    (
        "DM8 failed git status is treated as clean",
        "D42-present-detached-worktree-status-failure-exit3-names-path",
        'P.append(f"detached worktree {path}: git status failed (exit {status.returncode}): {status.stderr.strip()[:120]}")',
        "pass",
    ),
    (
        "DM9 the main checkout is checked for dirty detached drift",
        "D34-dirty-detached-main-checkout-is-silent",
        "for path, wt_head, detached, prunable in worktrees[1:] if detached",
        "for path, wt_head, detached, prunable in worktrees if detached",
    ),
    (
        "DM10 untracked status follows git config",
        "D35-untracked-file-counts-with-status-config-disabled",
        ', "--untracked-files=all"',
        "",
    ),
    (
        "DM11 only a numbered heading ends the section",
        "D36-known-line-under-unnumbered-heading-does-not-cover-worktree",
        '        if l.startswith("## "):\n            m = re.match(r"^## (\\d+)\\.", l)\n            sect = int(m.group(1)) if m else None',
        '        m = re.match(r"^## (\\d+)\\.", l)\n        if m:\n            sect = int(m.group(1))',
    ),
    (
        "DM12 known lines count outside section 6",
        "D37-known-line-under-later-numbered-heading-does-not-cover-worktree",
        'if sect == 6 and l.startswith("Known:"):',
        'if l.startswith("Known:"):',
    ),
    (
        "DM13 every worktree is treated as detached",
        "D38-dirty-worktree-on-registered-branch-is-silent",
        '"detached" in fields',
        "True",
    ),
    (
        "DM14 detached marker accepts a suffix",
        "D39-known-line-without-detached-terminator-exit3-names-line",
        "(?=[ ,]|$)",
        "",
    ),
    (
        "DM15 known worktree names are not validated",
        "D40-known-line-with-invalid-name-exit3-names-line",
        "if not known or not NAME.fullmatch(known.group(1)):",
        "if not known:",
    ),
    (
        "DM16 shared detached worktree names are accepted",
        "D41-shared-detached-name-reports-both-dirty-worktrees",
        "if k > 1:",
        "if False:",
    ),
    (
        "DM17 prunable worktrees are sent to git status",
        "D31-removed-detached-worktree-exit1-reports-prune",
        'prunable = any(field == "prunable" or field.startswith("prunable ") for field in fields)',
        "prunable = False",
    ),
    (
        "DM18 git status ignores untracked paths",
        "D35-untracked-file-counts-with-status-config-disabled",
        '"--untracked-files=all"',
        '"--untracked-files=no"',
    ),
    (
        "DM19 a pre-registered row with no branch is drift",
        "D03a-pre-registered-row-with-no-sha-and-no-branch-is-information",
        'if word == "PRE-REGISTERED" and s is None:',
        "if False:",
    ),
    (
        "DM20 a pre-registered row with a sha and no branch is information",
        "D03b-pre-registered-row-with-a-sha-and-no-branch-is-in-B",
        'if word == "PRE-REGISTERED" and s is None:',
        'if word == "PRE-REGISTERED":',
    ),
    (
        "DM21 missing row ignored",
        "D51-no-row",
        'W.append(f"{label} has no WORKTREE-REGISTER row")',
        "pass",
    ),
    (
        "DM22 missing tree ignored",
        "D52-no-tree",
        "for path, (i, row) in rows.items():",
        "for path, (i, row) in ():",
    ),
    (
        "DM23 detached moves ignored",
        "D53-clean-detached-moved",
        "elif detached and not sha.startswith(recorded.lower()):",
        "elif False:",
    ),
    (
        "DM24 unreferenced commits ignored",
        "D54-unreferenced-commit",
        "elif count and (not holds or int(holds.group(1)) != count):",
        "elif False:",
    ),
    (
        "DM25 missing register ignored",
        "D56-missing-worktree-register",
        'P.append(f"WORKTREE-REGISTER.md is missing ({register})")',
        "pass",
    ),
    (
        "DM26 old detached HEAD not measured",
        "D53b-detached-move-leaves-commit",
        " + old_head_note(recorded, label, P, held)",
        "",
    ),
]

# (name, control case in checkins_controls.py, anchor in checkins.py, replacement)
CHECKINS_MUT = [
    (
        "CM1 exclusive lock is a no-op",
        "C10-lock-preserves-both-writers",
        "fcntl.flock(lock, fcntl.LOCK_EX)",
        "pass",
    ),
    (
        "CM2 last check-in uses a fixed column",
        "C02-wrong-column-refused",
        "header.index(name) if name in header else None",
        "4 if name == LAST else (header.index(name) if name in header else None)",
    ),
    (
        "CM3 short rows are accepted",
        "C03-dropped-cell-refused",
        "if len(cells) != len(header):",
        "if False:",
    ),
    (
        "CM4 row delimiters and line breaks are accepted as text",
        "C06-pipe-in-doing-refused",
        'if not value or any(char in value for char in "|\\n\\r"):',
        "if not value:",
    ),
    (
        "CM5 first match wins for duplicate agents",
        "C05-duplicate-agent-refused",
        "if agent in rows:",
        "if False:",
    ),
    (
        "CM6 stand-downs count as overdue",
        "C11-overdue-future-and-stood-down",
        "stood_down += 1",
        "overdue += 1",
    ),
    (
        "CM7 unreadable deadlines are skipped silently",
        "C13-unreadable-deadline",
        '            unreadable += 1\n            print(f"UNREADABLE {agent}: {value}")\n',
        "",
    ),
    (
        "CM8 a note after the deadline makes it unreadable",
        "C15-note-after-the-deadline-is-read",
        "(?: .*)?",
        "",
    ),
    (
        "CM9 offline rows are always reported",
        "C16-offline-before-until",
        "if is_offline and due > now:",
        "if False:",
    ),
    (
        "CM10 offline rows never expire",
        "C17-offline-at-and-after-until",
        "if is_offline and due > now:",
        "if is_offline:",
    ),
    (
        "CM11 offline periods can exceed 24 hours",
        "C18-invalid-offline-until-refused",
        "if due - now > timedelta(hours=24):",
        "if False:",
    ),
    (
        "CM12 offline reasons can contain a pipe",
        "C20-delimiters-in-offline-reason-refused",
        'if not args.reason or any(char in args.reason for char in "|\\n\\r"):',
        'if not args.reason or any(char in args.reason for char in "\\n\\r"):',
    ),
]


# (name, control case in register_edit_controls.py, anchor in register_edit.py, replacement)
REGISTER_EDIT_MUT = [
    (
        "REM01 write leaves pipes unescaped",
        "RE11-escape-round-trip",
        r'cell.replace("|", r"\|")',
        "cell",
    ),
    (
        "REM02 read splits escaped pipes",
        "RE11-escape-round-trip",
        r'PIPE = re.compile(r"(?<!\\)\|")',
        r'PIPE = re.compile(r"\|")',
    ),
    (
        "REM03 key column is always first",
        "RE04-named-key-column-and-section",
        "key_column = 0 if args.key_column is None else column_index(table.header, args.key_column)",
        "key_column = 0",
    ),
    (
        "REM04 token match accepts substrings",
        "RE05-token-boundaries-and-decorated-keys",
        "key in cell.split() if token else key == cell",
        "key in cell if token else key == cell",
    ),
    (
        "REM05 first match wins",
        "RE06-ambiguous-token",
        "if len(matches) > 1:",
        "if False:",
    ),
    (
        "REM06 set accepts wrong cell count",
        "RE09-dropped-cell",
        "if len(cells) != len(table.header):",
        "if False:",
    ),
    (
        "REM07 writes normalize the whole table",
        "RE10-leave-other-bad-rows-alone",
        "        replace_file(path, lines, output)",
        "        for index in table.rows:\n"
        "            cells = row_cells(lines[index])\n"
        "            if cells is not None:\n"
        "                lines[index] = format_row(cells) + line_ending(lines[index])\n"
        "        replace_file(path, lines, output)",
    ),
    (
        "REM08 add inserts at the end of the table",
        "RE13-add-directly-after-anchor",
        "lines.insert(index + 1, after + ending)",
        "lines.insert(table.rows.stop, after + ending)",
    ),
    (
        "REM09 add allows a duplicate key",
        "RE14-add-refuses-columns-and-duplicate-key",
        "require_new_key(lines, table.rows, key_column, cells[key_column].strip())",
        "pass",
    ),
    (
        "REM10 rewrite ignores the old row prefix",
        "RE17-rewrite-refusals",
        'if not lines[index].startswith(f"| {args.key} |"):',
        "if False:",
    ),
    (
        "REM11 rewrite skips required column checks",
        "RE17-rewrite-refusals",
        "cells = cells_for_header(table.header, args.cell)\n    key = cells[key_column].strip()",
        "cells = [value for _, value in args.cell]\n    key = cells[key_column].strip()",
    ),
    (
        "REM12 replace accepts multiple occurrences",
        "RE03-replace-occurrences",
        "if count != 1:",
        "if count == 0:",
    ),
    (
        "REM13 section always selects the first table",
        "RE04-named-key-column-and-section",
        "if section is not None:",
        "if section is not None:\n        return find_tables(lines, 0, len(lines))[0]",
    ),
    (
        "REM14 exclusive lock is a no-op",
        "RE18-lock-preserves-both-writers",
        "fcntl.flock(lock, fcntl.LOCK_EX)",
        "pass",
    ),
    (
        "REM15 table includes rows after a blank line",
        "RE19-stop-at-blank-line",
        'while end < stop and lines[end].startswith("|"):',
        'while end < stop and (lines[end].startswith("|") or not lines[end].strip()):',
    ),
    (
        "REM16 caller text may contain a pipe",
        "RE20-pipe-in-caller-text",
        'if "|" in value:',
        "if False:",
    ),
    (
        "REM17 symlink file is followed",
        "RE21-symlink-file-refused",
        "if path.is_symlink():",
        "if False:",
    ),
    (
        "REM18 rows need no outer pipes",
        "RE23-row-without-closing-pipe",
        "if len(parts) < 3 or parts[0] or parts[-1]:",
        "if len(parts) < 3:",
    ),
    (
        "REM19 separator accepts one dash",
        "RE24-short-separator-is-not-a-table",
        'SEPARATOR = re.compile(r":?-{3,}:?")',
        'SEPARATOR = re.compile(r":?-+:?")',
    ),
    (
        "REM20 rewrite prefix has no closing pipe",
        "RE25-rewrite-prefix-needs-closing-pipe",
        'startswith(f"| {args.key} |")',
        'startswith(f"| {args.key}")',
    ),
    (
        "REM21 rows printed before the replace",
        "RE26-no-output-when-replace-fails",
        "            os.replace(temp_path, path)\n"
        "        except BaseException:\n"
        "            temp_path.unlink(missing_ok=True)\n"
        "            raise\n"
        "    # printed only once the replace has happened, so a caller's log never shows a change that was not written\n"
        '    print(*output, sep="\\n")',
        '            print(*output, sep="\\n")\n'
        "            os.replace(temp_path, path)\n"
        "        except BaseException:\n"
        "            temp_path.unlink(missing_ok=True)\n"
        "            raise",
    ),
    (
        "REM27 ledger without the read-back comparison",
        "RE28-read-back-mismatch-is-not-ledgered",
        'if written != "".join(lines):',
        "if False:",
    ),
    (
        "REM28 sha shape unchecked",
        "RE29-decorated-sha-refused",
        "        if not SHA_LIST.fullmatch(value):",
        "        if False:",
    ),
    (
        "REM29 sha count unchecked",
        "RE32-sha-count-matches-branch-names",
        '            if names != len(value.split(",")):',
        "            if False:",
    ),
    (
        "REM30 ledger file checked only after the write",
        "RE31-ledger-refusals-before-the-write",
        "if args.ledger_file is not None and (",
        "if False and (",
    ),
    (
        "REM31 rewrite checks unchanged cells too",
        "RE30-plain-sha-and-dash-accepted",
        "[n for n, cell in enumerate(cells) if n >= len(old) or old[n] != cell]",
        "range(len(cells))",
    ),
]

# (name, control case in verbatim_scan_controls.py, anchor in verbatim_scan.py, replacement)
VERBATIM_SCAN_MUT = [
    (
        "VSM01 headers counted as quotes",
        "VS03-header-is-not-a-quote",
        'if line.startswith("## ")',
        "if False",
    ),
    (
        "VSM02 log windows reset at line breaks",
        "VS05-wrapped-log",
        "for key, start in windows(block, n):",
        "for key, start in (pair for row in block for pair in windows([row], n)):",
    ),
    (
        "VSM03 case folding dropped",
        "VS06-normalisation",
        "line.lower().translate(APOSTROPHES)",
        "line.translate(APOSTROPHES)",
    ),
    (
        "VSM04 apostrophes left unfolded",
        "VS06-normalisation",
        "line.lower().translate(APOSTROPHES)",
        "line.lower()",
    ),
    (
        "VSM05 fail threshold one word too low",
        "VS07-tiers",
        "type=int, default=10",
        "type=int, default=9",
    ),
    (
        "VSM06 working copy read in place of the committed blob",
        "VS08-revision",
        "data = read_blob(batch, oid, size)",
        "data = (Path(repo) / path).read_bytes()",
    ),
    (
        "VSM07 one run per window",
        "VS09-merge-windows",
        "active.length += 1",
        "yield active\n            active = Run(line, n, source)",
    ),
    (
        "VSM08 missing log passes",
        "VS10-fail-closed",
        "    args = parser.parse_args()",
        "    args = parser.parse_args()\n    if not args.log.exists():\n        return 0",
    ),
    (
        "VSM09 empty log passes",
        "VS10-fail-closed",
        'raise ScanError("no body lines in quote log")',
        "return {}, 0, {}, 0",
    ),
    (
        "VSM10 matches exit cleanly",
        "VS01-planted-quote",
        "return 1 if failures else 0",
        "return 0",
    ),
    (
        "VSM11 matching words echoed",
        "VS11-no-leak",
        "elif active is None:",
        'elif active is None:\n            print(*key, end=" ", file=sys.stderr)',
    ),
    (
        "VSM12 binary blobs scanned",
        "VS12-binary",
        r'if b"\0" in data[:8000]:',
        "if False:",
    ),
    (
        "VSM13 earlier file date suppresses a match",
        "VS13-informational-dates",
        "output.append((tier, report(repo, commit, path, run)))",
        (
            "if author_date(repo, commit, path, run.line) >= run.source.date[:10]:\n"
            "                    output.append((tier, report(repo, commit, path, run)))"
        ),
    ),
    (
        "VSM14 an excluded path loses every entry",
        "VS14-path-exclusion",
        "if s.header not in excluded",
        "if not excluded",
    ),
    (
        "VSM15 non-header exclusion accepted",
        "VS15-invalid-exclusions",
        "if entry not in headers:",
        'if entry not in headers and target == "*":',
    ),
    (
        "VSM16 blank lines join adjacent log blocks",
        "VS05-wrapped-log",
        "if number in headers or not line.strip():",
        "if number in headers or number == len(lines):",
    ),
    (
        "VSM17 unquoted body lines dropped",
        "VS05b-other-body-lines",
        "        total += 1",
        '        if not line.startswith("> "):\n            continue\n        total += 1',
    ),
    (
        "VSM18 file windows reset at line breaks",
        "VS04-wrapped-file",
        "for key, line in windows(lines, n):",
        "for key, line in (pair for row in lines for pair in windows([row], n)):",
    ),
    (
        "VSM19 duplicate pairs ignored",
        "VS15-invalid-exclusions",
        "if entry in entries:",
        "if False:",
    ),
    (
        "VSM20 batch exit status ignored",
        "VS18-git-failures",
        "if batch.stdout.read(1) or batch.wait():",
        "if batch.stdout.read(1):",
    ),
    (
        "VSM21 failing blame trusted",
        "VS18-git-failures",
        "if result.returncode:",
        'if result.returncode and args[0] != "blame":',
    ),
    (
        "VSM22 four-word warning threshold accepted",
        "VS07-tiers",
        "if warn < 5 or warn > fail:",
        "if warn < 4 or warn > fail:",
    ),
    (
        "VSM23 malformed exclusions ignored",
        "VS15-invalid-exclusions",
        'raise ScanError(f"malformed exclusion at line {number}")',
        "continue",
    ),
    (
        "VSM24 binary check extends past byte 8000",
        "VS17-tree-entries",
        "data[:8000]",
        "data[:8001]",
    ),
    (
        "VSM25 named exclusions applied to every path",
        "VS14-path-exclusion",
        "blocked = global_entries | excluded.get(path, set())",
        "blocked = set().union(*excluded.values())",
    ),
    (
        "VSM26 shared window lost when the first source is excluded",
        "VS14b-shared-window",
        "for s in sources if s.header not in excluded",
        "for s in sources[:1] if s.header not in excluded",
    ),
    (
        "VSM27 global exclusion ignored",
        "VS14c-global-exclusion",
        "blocked = global_entries | excluded.get(path, set())",
        "blocked = excluded.get(path, set())",
    ),
    (
        "VSM28 global exclusion accepted without a reason",
        "VS15b-invalid-global-exclusions",
        'if target == "*" and not reason.strip():',
        "if False:",
    ),
    (
        "VSM29 global exclusion accepted for a non-header",
        "VS15b-invalid-global-exclusions",
        "if entry not in headers:",
        'if entry not in headers and target != "*":',
    ),
    (
        "VSM30 tier decided by window count",
        "VS07-tiers",
        "run.length >= fail",
        "run.length - warn + 1 >= fail",
    ),
    (
        "VSM31 unknown exclusion path accepted",
        "VS15-invalid-exclusions",
        'if excluded.keys() - {"*"} - blobs.keys():',
        "if False:",
    ),
    (
        "VSM32 warning threshold above fail accepted",
        "VS07-tiers",
        "if warn < 5 or warn > fail:",
        "if warn < 5:",
    ),
    (
        "VSM33 warning alone exits one",
        "VS07-tiers",
        "return 1 if failures else 0",
        "return 1 if output else 0",
    ),
    (
        "VSM34 warning threshold one word too low",
        "VS07-tiers",
        "type=int, default=7",
        "type=int, default=6",
    ),
]


# (name, control case in rolecheck_controls.py, anchor in rolecheck.py, replacement)
ROLECHECK_MUT = [
    (
        "RCM01 first shape wins",
        "RC05-newest-wins",
        'if isinstance(record, dict) and record.get("type") == "api-request-shape":',
        'if system is None and isinstance(record, dict) and record.get("type") == "api-request-shape":',
    ),
    ("RCM02 any line suffices", "RC05-newest-wins", "ok = all(present)", "ok = any(present)"),
    ("RCM03 new-only check skipped", "RC03-stale-session", "if old is not None:", "if False:"),
    ("RCM04 new-only verdict inverted", "RC01-positive", "hits == len(new_only)", "hits != len(new_only)"),
    ("RCM05 shared lines counted as additions", "RC03-stale-session", "if line not in old", "if line in old"),
    ("RCM06 additions alone suffice", "RC10-privacy", "ok = ok and hits", "ok = hits"),
    ("RCM07 threshold too high", "RC12-threshold", "len(text) >= 20", "len(text) > 20"),
    ("RCM08 threshold too low", "RC12-threshold", "len(text) >= 20", "len(text) >= 19"),
    ("RCM09 system whitespace left intact", "RC11-whitespace", r'flat = re.sub(r"\s+", " ", system)', "flat = system"),
    ("RCM10 role whitespace left intact", "RC11-whitespace", 'text = " ".join(raw.split())', "text = raw"),
    ("RCM11 current exits one", "RC01-positive", "return 0 if ok else 1", "return 1"),
    ("RCM12 missing lines exit zero", "RC02-negative", "return 0 if ok else 1", "return 0"),
    ("RCM13 bad input exits one", "RC06-no-shape", "return 2\n    flat =", "return 1\n    flat ="),
    (
        "RCM14 malformed middle line skipped",
        "RC08-malformed-middle",
        'raise ValueError(f"malformed JSON at line {number}") from None',
        "continue",
    ),
    ("RCM15 incomplete final line rejected", "RC09-malformed-last", "if next(stream, None) is not None:", "if True:"),
    ("RCM16 missing text disclosed", "RC10-privacy", "if missing:", "if missing:\n        print(role[missing[0] - 1], file=sys.stderr)"),
]


def run_one(name, case, anchor, repl, src, suffix, harness, tool_flag, other, work):
    """Mutate one copy of the tool, run its one control case, and report KILLED / SURVIVED / BAD-MUTANT."""
    tag = name.split()[0]
    n = src.count(anchor)
    if n != 1:
        return f"BAD-MUTANT {name}: pattern found {n} times", False
    mp = os.path.join(work, f"mut-{tag}{suffix}")
    with open(mp, "w") as f:
        f.write(src.replace(anchor, repl))
    cmd = [sys.executable, "-I", os.path.join(HERE, harness), tool_flag, mp, *other]
    r = subprocess.run([*cmd, "--work", os.path.join(work, f"w-{tag}"), "--only", case], capture_output=True, text=True)
    out = r.stdout + r.stderr
    if r.returncode == 0 or f"FAIL {case}" not in r.stdout:
        return f"SURVIVED {name} -> {case}", False
    crash = [c for c in CRASH if c in out]
    if crash:
        return f"KILLED-BY-CRASH {name} -> {case}: {crash} (a crash is not a wrong answer)", False
    return f"KILLED {name} -> {case}", True


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scheduler")
    ap.add_argument("--drift")
    ap.add_argument("--checkins")
    ap.add_argument("--register-edit")
    ap.add_argument("--verbatim-scan")
    ap.add_argument("--rolecheck")
    ap.add_argument("--work")
    ap.add_argument("--only", default=None)
    ap.add_argument(
        "--tool",
        choices=("scheduler", "drift", "checkins", "register-edit", "verbatim-scan", "rolecheck"),
        default=None,
        help="only this tool's mutants",
    )
    ap.add_argument("--list", action="store_true")
    a = ap.parse_args()
    tools = {
        "scheduler": (MUT, a.scheduler, ".py", "scheduler_controls.py", ["--drift", a.drift]),
        "drift": (DRIFT_MUT, a.drift, ".sh", "drift_controls.py", []),
        "checkins": (CHECKINS_MUT, a.checkins, ".py", "checkins_controls.py", []),
        "register-edit": (REGISTER_EDIT_MUT, a.register_edit, ".py", "register_edit_controls.py", []),
        "verbatim-scan": (VERBATIM_SCAN_MUT, a.verbatim_scan, ".py", "verbatim_scan_controls.py", []),
        "rolecheck": (ROLECHECK_MUT, a.rolecheck, ".py", "rolecheck_controls.py", []),
    }
    chosen = (a.tool,) if a.tool else tuple(tools)
    if a.list:
        for tool in chosen:
            for m in tools[tool][0]:
                print(m[0].split()[0])
        return 0
    if a.tool == "rolecheck" and a.work is None:
        with tempfile.TemporaryDirectory(prefix="rolecheck-", dir=os.environ.get("TMPDIR") or ".") as work:
            a.work = work
            return run_selected(ap, a, tools, chosen)
    return run_selected(ap, a, tools, chosen)


def run_selected(ap, a, tools, chosen):
    if not a.work:
        ap.error("--work is required unless --list")
    for tool in chosen:
        if not tools[tool][1]:
            ap.error(f"--{tool} is required for {tool} mutants")
    if "scheduler" in chosen and not a.drift:
        ap.error("--drift is also required for scheduler mutants")
    work = os.path.abspath(a.work)
    os.makedirs(work, exist_ok=True)
    if "register-edit" in chosen:
        # register_edit.py --ledger runs records.py from its own folder, so a mutant copy in work needs it beside it
        shutil.copy2(os.path.join(os.path.dirname(os.path.abspath(a.register_edit)), "records.py"), work)
    plan = []
    for tool in chosen:
        mutants, path, suffix, harness, other = tools[tool]
        with open(path) as f:
            src = f.read()
        plan.extend((m, src, suffix, harness, f"--{tool}", other) for m in mutants)
    red = total = 0
    for (name, case, anchor, repl), src, suffix, harness, flag, other in plan:
        if a.only and a.only != name.split()[0]:
            continue
        total += 1
        line, killed = run_one(name, case, anchor, repl, src, suffix, harness, flag, other, work)
        red += killed
        print(line)
    print(f"{red}/{total} mutants killed")
    return 0 if total and red == total else 1


if __name__ == "__main__":
    sys.exit(main())
