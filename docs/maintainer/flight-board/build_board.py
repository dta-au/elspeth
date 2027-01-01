#!/usr/bin/env python3
"""Build a flight board page from a data file and board-template.html beside this script.

build_board.py DATA.json OUT.html YYYY-MM-DD HH:MM [--private-words FILE]

Take the date and time from the `date` command just before the build. Every number on the page is counted here. The
README beside this script describes the fields. Exit 0 when the page was written, 1 when the data was refused.
"""

import argparse
import datetime
import json
import pathlib
import re
import sys

HERE = pathlib.Path(__file__).resolve().parent
STAGES = ("gnd", "cpt", "dsn", "que", "bld", "prv", "rdy", "lnd", "psh", "rel")  # the same keys as S in the template
TIMED = ("bld", "prv", "rdy", "lnd")  # these show how long a package has been in the stage
ACTIVE = ("bld", "prv", "lnd")  # these take one of the places in active development
CAN_HOLD = ("bld", "prv")
ACTIVE_LIMIT = 5
KINDS = ("core", "bugs", "fit")
PRIVATE = (re.compile(r"/(?:home|Users)/"), re.compile(r"\.claude\b"), re.compile(r"\.pt/"), re.compile(r"\bhmac\b", re.I))
DATED = re.compile(r"\b\d{1,2} (?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\b", re.I)


class Refused(Exception):
    """The data cannot become a page. The message says what to change."""


def need(condition, message):
    if not condition:
        raise Refused(message)


def texts(value, path="data"):
    """Every string in the data with the place where it stands."""
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from texts(item, f"{path}.{key}")
    elif isinstance(value, list):
        for number, item in enumerate(value, 1):
            yield from texts(item, f"{path}[{number}]")


def check_texts(data, private_words):
    for path, text in texts(data):
        need(not set(text) & set("<>&\\`${}"), f"{path}: use plain text without < > & \\ ` $ and braces")
        need(not DATED.search(text), f"{path}: a date goes stale on the page; only the stamp carries one")
        for pattern in PRIVATE:
            need(not pattern.search(text), f"{path}: private text ({pattern.pattern})")
        for word in private_words:
            need(word.lower() not in text.lower(), f"{path}: a word from the private list")


def age(since, now):
    minutes = int((now - datetime.datetime.fromisoformat(since)).total_seconds() // 60)
    need(minutes >= 0, f"{since} lies after the time of the build")
    if minutes < 60:
        return f"{minutes} m"
    return f"{minutes // 60} h" if minutes < 48 * 60 else f"{minutes // 1440} d"


def check_items(data):
    items = data["packages"] + data["repairs"]
    ids = [item["id"] for item in items]
    need(len(set(ids)) == len(ids), "two entries have the same id")
    for item in items:
        name, stage = item["id"], item["stage"]
        need(re.fullmatch(r"[A-Z0-9-]+", name), f"{name}: an id has capital letters, digits and hyphens")
        need(stage in STAGES, f"{name}: unknown stage {stage}")
        need(bool(item.get("since")) == (stage in TIMED), f"{name}: 'since' is for the stages {', '.join(TIMED)}, and they need it")
        need(not item.get("held") or stage in CAN_HOLD, f"{name}: only a package that is building or proving can hold")
    for package in data["packages"]:
        need(package["kind"] in KINDS, f"{package['id']}: unknown kind {package['kind']}")
        need(package["group"] in range(len(data["groups"])), f"{package['id']}: unknown group")
    return items


def count(data, items):
    packages = data["packages"]
    held = sum(bool(item.get("held")) for item in items)
    return {
        "planned": len(packages),
        "started": sum(p["stage"] != "gnd" for p in packages),
        "active": sum(item["stage"] in ACTIVE for item in items) - held,
        "holding": held,
        "landed": sum(p["stage"] == "psh" for p in packages),
        "released": sum(p["stage"] == "rel" for p in packages),
    }


def entry(title, text="", hot=False):
    mark = ' class="hot"' if hot else ""
    body = f"<span>{text}</span>" if text else ""
    return f"<li{mark}><b>{title}</b>{body}</li>\n"


def card(number, group, packages):
    members = [p for p in packages if p["group"] == number]
    target = f"s-{members[0]['id']}" if members else "board"
    amount = f"{len(members)} PART{'' if len(members) == 1 else 'S'}"
    return (
        f'<a href="#{target}"><small>{group["label"]} · {amount}</small><strong>{group["title"]}</strong>'
        f"<span>{group['text']}</span><em>STRIPS &nbsp; ↓</em></a>\n"
    )


def bar(item):
    done, total = item["done"], item["total"]
    need(0 <= done <= total and total > 0, f"progress: {done} of {total}")
    return f'<div class="prog"><b>{done} of {total}</b><i><u style="width:{done / total * 100:.1f}%"></u></i><span>{item["text"]}</span></div>\n'


def figure(number, text, mark=""):
    return f'<div class="fig{mark}"><b>{number}</b><span>{text}</span></div>\n'


def moved_line(moved, now):
    if not moved["at"]:
        return "<b>Last movement</b> none yet."
    return f"<b>Last movement</b> {moved['at'][-5:]}, {age(moved['at'], now).replace(' m', ' min')} before this update. {moved['what']}"


def moved_out(rows):
    if not rows:
        return ""
    body = "".join(entry(r["title"], f"{r['text']} ({', '.join(r['packages'])})" if r["packages"] else r["text"]) for r in rows)
    return f'<div class="panel">\n<h2>Moved to another release</h2>\n<ul class="wx two">\n{body}</ul>\n</div>\n'


def question(row):
    return entry(f"{row['number']} · {row['question']}", f"{row['answer']} Waiting for it: {row['waits']}.".strip())


def build(data, day, clock, private_words=()):
    check_texts(data, private_words)
    now = datetime.datetime.fromisoformat(f"{day} {clock}")
    items = check_items(data)
    n = count(data, items)
    state = ", ".join(f"{key} {value}" for key, value in n.items())
    need(
        data["written_for"] == state,
        f"the board now stands at '{state}', and its texts were written for '{data['written_for']}'. "
        "Read headline, lede, note and readout again, correct them, then set written_for.",
    )
    need(n["active"] <= ACTIVE_LIMIT, f"{n['active']} packages in active development; the limit is {ACTIVE_LIMIT}")
    packages, decisions = data["packages"], data["decisions"]
    ready = sum(item["stage"] == "rdy" for item in items)
    zone = data["timezone"]
    fill = {
        "RELEASE": data["release"],
        "STAMP": f"{now.day} {now.strftime('%b').upper()} {now.year} &nbsp; {clock} {zone}",
        "H1": data["headline"],
        "MOVED": moved_line(data["moved"], now),
        "RO": data["readout"],
        "NEEDS": " ".join(data["needs"]) or "Nothing.",
        "PROGRESS": "".join(bar(item) for item in data["progress"]),
        "LEDE": data["lede"],
        "NOTE": data["note"],
        "FIGS": figure(n["planned"], "packages planned", " d")
        + figure(f"{n['planned'] - n['started']} of {n['planned']}", "not started")
        + figure(f"{n['active']} of {ACTIVE_LIMIT}", f"places in active development taken. {ready} ready to land, {n['holding']} holding"),
        "CARDS": "".join(card(i, g, packages) for i, g in enumerate(data["groups"])),
        "WHYTITLE": "Why it is done this way",
        "WHY": "".join(entry(w["title"], w["text"], w.get("hot", False)) for w in data["why"]) or entry("Nothing to explain yet"),
        "MOVEDOUT": moved_out(data["moved_out"]),
        "DECINTRO": decisions["intro"],
        "HOLDTITLE": f"Holding something up · {len(decisions['holding'])}",
        "HOLDING": "".join(question(q) for q in decisions["holding"]) or entry("Nothing"),
        "LATERTITLE": f"Can wait · {len(decisions['later'])}",
        "LATER": "".join(entry(f"{q['number']} · {q['question']}", q["answer"]) for q in decisions["later"]) or entry("Nothing"),
        "STRIPSINTRO": "One strip for each package. Sizes are estimates: S small, M medium, L large.",
        "OFF": "".join(f"<li>{line}</li>\n" for line in data["off"]) or "<li>Nothing.</li>\n",
        "FOOTER": f"{now.day} {now.strftime('%B')} {now.year} at {clock} {zone}. Packages are counted, not weighted by effort.",
        "GROUPNAMES": json.dumps([g["title"] for g in data["groups"]], ensure_ascii=False),
    }

    def since(item):
        return age(item["since"], now) if item.get("since") else ""

    rows = {
        "P": [
            [
                p["id"],
                p["name"],
                p["stage"],
                p.get("size", ""),
                p["group"],
                p["note"],
                int(p.get("blocks_release", False)),
                p.get("held", ""),
                since(p),
                p["kind"],
            ]
            for p in packages
        ],
        "R": [
            [f"R-{r['id']}", r["name"], r["stage"], r["note"], int(r.get("blocks_release", False)), r.get("held", ""), since(r)]
            for r in data["repairs"]
        ],
    }
    page = (HERE / "board-template.html").read_text(encoding="utf-8")
    for key, value in fill.items():
        need("{{" + key + "}}" in page, f"the template has no place for {key}")
        page = page.replace("{{" + key + "}}", value)
    for tag, data_rows in rows.items():
        start, end = f"/*{tag}*/\n", f"/*{tag}-END*/"
        need(page.count(start + end) == 1, f"the template has no place for the rows {tag}")
        body = ",\n".join(json.dumps(row, ensure_ascii=False) for row in data_rows)
        page = page.replace(start + end, f"{start}{body}\n{end}")
    need("{{" not in page, "the template has a place that nothing fills")
    return page, state


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("data", type=pathlib.Path)
    parser.add_argument("out", type=pathlib.Path)
    parser.add_argument("day")
    parser.add_argument("clock")
    parser.add_argument("--private-words", type=pathlib.Path, help="a local file, one word per line, that must not reach the page")
    a = parser.parse_args()
    words = [w.strip() for w in a.private_words.read_text(encoding="utf-8").splitlines() if w.strip()] if a.private_words else []
    try:
        page, state = build(json.loads(a.data.read_text(encoding="utf-8")), a.day, a.clock, words)
    except Refused as refusal:
        sys.stderr.write(f"refused: {refusal}\n")
        return 1
    a.out.write_text(page, encoding="utf-8")
    sys.stdout.write(f"built {a.out.name}: {state}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
