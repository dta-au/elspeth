# Flight board: template and guide

The flight board is the one page on which the maintainer sees where a release
stands. Each package is an aircraft, placed by its stage: parked, taking off,
cruising, descending, landed, released. The branch lead keeps one board for
its release line.

| File | What it is |
|---|---|
| `board.json` | The empty data file. Copy it; never fill it in here |
| `board-template.html` | The page. It holds no data |
| `build_board.py` | Builds the page from the data and refuses data that would be wrong |
| `check-board.js` | Opens the built page at two widths, counts, and saves pictures |

## Starting a board

1. Copy `board.json` into your lane folder, which is private and not tracked.
2. Set `release`, and `timezone` as `date +%Z` prints it.
3. Write the groups. The first one holds the packages that must go in, as the
   maintainer named them.
4. Add one entry to `packages` for each package that lands on its own.
5. Build, check, and look at the pictures.

## Building and checking

```bash
date '+%Y-%m-%d %H:%M'
python3 -I docs/maintainer/flight-board/build_board.py <lane>/board.json <lane>/board.html 2027-01-31 14:05
NODE_PATH=$PWD/node_modules node docs/maintainer/flight-board/check-board.js <absolute path>/board.html <folder>/board
```

Take the time from `date` just before the build. Then open
`board-wide-header.png`: a page can pass the check and still say something
odd. Edit the data and build again; never edit the built page.

`--private-words FILE` names a local file with one word per line that must not
reach the page, for example names of installations or sessions. Keep that file
in the lane folder. Home folders and lane paths are refused without it.

## The fields

| Field | Content |
|---|---|
| `headline` | The state of the release in one short sentence |
| `moved` | `at`, as `2027-01-31 13:10`, and `what`: the last landing or other real movement |
| `needs` | What the maintainer has to decide now, one sentence each. Empty when nothing is needed |
| `lede` | What the release is for |
| `note` | How far it is and what is left. Measured figures only |
| `readout` | The line under the picture until somebody selects an aircraft |
| `progress` | Bars with `done`, `total` and `text`, for counts that the release is judged by |
| `groups` | Cards with `label`, `title` and `text`. Packages refer to them by position, from 0 |
| `packages` | See below |
| `repairs` | Serious repairs beside the packages: `id`, `name`, `stage`, `note`. They are counted apart |
| `why` | `title` and `text`: why the order or the scope is as it is. `hot` marks one in red |
| `moved_out` | `title`, `text` and `packages`: what went to another release |
| `decisions` | `intro`, `holding` (`number`, `question`, `answer`, `waits`) and `later` (`number`, `question`, `answer`). A question keeps its number |
| `off` | What the board does not show, and why |
| `written_for` | See "When something moves" |

**A package**

```json
{"id": "EXAMPLE", "name": "What is different for a user afterwards", "group": 0,
 "kind": "core", "stage": "bld", "since": "2027-01-31 09:00", "size": "S",
 "note": "What it does, how far it is, and what is left.", "held": ""}
```

| `kind` | Colour | Use |
|---|---|---|
| `core` | Yellow | The core intent of the release |
| `bugs` | Coral | A package of faults. Never mark it as optional |
| `fit` | Violet | A larger package that is taken along only if it fits |

| `stage` | Name | Means |
|---|---|---|
| `gnd` | Grounded | Planned, not started |
| `cpt` | Concept | The scope is still open |
| `dsn` | Design | The design or the cause is still open |
| `que` | Queued | Briefed, waiting for a builder |
| `bld` | Building | In work. Takes one of the five places |
| `prv` | Proving | Tests, reviews and repairs. Takes one of the five places |
| `rdy` | Ready | Finished, waiting to land. Takes no place |
| `lnd` | Landing | Being joined and tested. Takes one of the five places |
| `psh` | Landed | On the integration branch at the remote |
| `rel` | Released | In the published release |

`since` is the time at which a package reached its stage. The stages from
`bld` to `lnd` need it, and the others must not have it. `held` says why a
package that is building or proving stands still. A held package is magenta and
takes no place. `blocks_release` marks one that stops the release.

## When something moves

1. Change the stage and `since`, and set `moved`.
2. Build. The builder refuses, because the headline and the other texts were
   written for the earlier state, and it prints the new state.
3. Read `headline`, `lede`, `note` and `readout` again, and correct what is no
   longer true.
4. Copy the printed state into `written_for`, build, check and look.

A stage moves only on evidence. `psh` needs the commit at the remote, `rel` the
published version.

Update the board when something landed, moved or changed, and not otherwise. A
page that is rebuilt without news trains its reader to skip it.

## Writing for the board

- The reader has a phone and has not seen the work. Say what a user notices.
  Use no internal numbers, file names or names of sessions.
- Every figure is counted or measured. The builder counts packages; a figure in
  a text is yours to check.
- No dates in the texts, because they go stale. The builder refuses them.
- No private fault, and no hint of its subject. Write in `off` that something
  is not shown.
- An open question stands once, with the suggested answer and what waits for
  it. Remove it when it is answered.
- Plain characters only: the builder refuses angle brackets, ampersands,
  backticks, backslashes, dollar signs and braces.

## Showing it

The built page is one file without outside resources. Show it where the
maintainer reads it, as a page that only they can open. It is never committed.
