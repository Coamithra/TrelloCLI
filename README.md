# Trello CLI

A compact Trello CLI that doesn't flood your context. Designed for use inside Claude Code via `! trello <command>`.

## Install on a new machine

```bash
pip install git+https://github.com/CoamIthra/TrelloCLI.git
```

Or with pipx (isolated from other Python projects):

```bash
pipx install git+https://github.com/CoamIthra/TrelloCLI.git
```

Then configure your credentials:

```bash
trello configure <api_key> <token>
```

Get your API key and token from https://trello.com/power-ups/admin.

## How to use with Claude (or any other harness)

This CLI is built to be driven by an agent, not memorized by a human. Tell your project's
CLAUDE.md where the board lives (id, backend, list names) and then just talk to Claude in
plain language. For the full workflow this enables — a generic card-to-PR runbook plus
`/grab`, `/review`, and `/farm` skills for solo cards and supervised parallel agent
fleets — see [`CONTRIBUTING.example.md`](CONTRIBUTING.example.md) and
[`skills/`](skills/). Real phrasings that come up all the time, pulled from actual
sessions (lightly edited for clarity):

### Setting up a project

> "create a board for this project, my key is in .env"

> "Create a local trello board using the CLI to track this project. Move the plan over
> (most will be in Done of course). Add the information of the board to claude.md."

One-time setup per project: Claude runs `board add`, seeds lists/cards, and records the
board id + backend in CLAUDE.md so every future session knows where the board is. After
that you never mention ids again.

> "can you move this board into a local trello project? the CLI has an export function for that, right?"

Migrating an existing Trello board into the local file store — `trello export --to local` pulls it in with ids preserved, so it's also a repeatable refresh, and it refuses to refresh over cards you have since created or changed in the local copy.

### Picking up work

> "grab the top to do ticket!"

> "atomically grab the top ticket from the backlog and implement it using contributing"

> "grab a random card" / "grab the 2nd ticket" / "take the BOTTOM card from the backlog
> and implement it using @CONTRIBUTING.md!"

The killer feature for agent workflows: `trello grab` atomically claims the top card of a
list and moves it to Doing, so you can say this to **several agents at once** and each gets
a distinct card — no two agents ever land on the same ticket.

The "contributing" in those quotes is a runbook file the user keeps (any
CONTRIBUTING.md-style instructions file the agent can read) that says what to do with a
card once grabbed — roughly: claim the card with `trello grab`, branch off in a git
worktree, implement, verify, open a PR and merge it, then move the card to Done with a
closing comment. Write one of those for your own projects and "grab the top ticket and
implement it using contributing" becomes a complete, self-serve work order. A full
example ships in this repo — [CONTRIBUTING.example.md](CONTRIBUTING.example.md) — copy
it next to your project and adapt the specifics.

> "start the server, then spin up subagents to do all of the tasks on the to do list"

> "I added two more tickets btw, let's get some more agents up in this"

The scaled-up version: you watch the board live in the web UI while a fleet of subagents
grabs and burns down the To Do column, and you feed it by dropping new cards on the board.

> "Manage opus subagents to tackle the top 4 cards of to do. There is some overlap in
> these so decide how much can be parallelized, or if tasks need to be combined. Act as
> advisor to the subagents if they have questions or run into tough choices. For design
> questions that need a human, forward those to me."

> "split the work and direct Opus and Sonnet agents (based on complexity) to implement
> the items using the CONTRIBUTING workflow. You act as orchestrator and director,
> checking their work. Inform them that if they hit difficult problems or need guidance
> they shall ask you."

A refinement that works well in practice: run the *session* on your smartest model and
have it act as orchestrator and resident expert — it decides what can run in parallel,
farms the cards out to cheaper/faster agents, reviews their work, and answers their
questions. Escalation flows agent -> orchestrator -> you, so you only get pinged for
genuine design decisions. The board is what makes this safe: `grab` hands each agent its
own card, and comments/moves let the orchestrator track everyone's progress.

### Creating cards mid-conversation

> "create a card to track this"

> "make a trello about it"

> "Feel free to card that up in trello actually."

> "Create trellno tickets for these phases so I can tackle them one by one."

The most common use by far: something comes up mid-session — a bug you don't want to fix
right now, a follow-up, a whole plan that needs splitting into phases — and instead of
losing it, Claude files a card with a real title and description. `card add`, `card desc`,
`comment add`, `checklist` all take plain arguments, so Claude can write rich cards
without you dictating syntax.

> "put a card in Later to revisit that module, my hunch is it can be refactored away."

Columns are addressed by name, so "later", "for me", "backlog" all just work.
(And the inverse request exists too: "don't card it - just implement it for me now :)")

### Cards as handoff notes between sessions

> "ask the agent to wrap up with a status report, and add that to the card so we can
> continue where it left off"

> "Continue the model-spritesheet-pipeline card: check the review agent's findings,
> triage, fix, merge, move card to Done."

> "Let us continue the multiplayer implementation, card 11.2 has detailed handoff notes
> in the comments!"

Cards outlive context windows. When a session ends mid-task, Claude writes a status
comment on the card; the next session (or a different agent entirely) reads the card and
picks up exactly where things stopped. The board becomes shared memory across sessions,
agents, and machines.

### Closing out and checking status

> "close all the trello cards this branch completed"

> "so we all good, everything's on main, trello up to date, nothing for me here?"

Claude reads the board (`card ls`, `card show`), moves finished cards to Done, comments
outcomes on cards, and answers status questions by diffing the board against reality.

### The web UI and a hosted server

> "hey can you show me the local fake trello website? :)"

`trello serve` boots the drag-drop kanban over whatever backend you pick and opens your
browser. Live-refresh means the page updates as agents mutate the board from the CLI.

> "set it up so the trellno server boots when my PC starts"

Also a one-liner to Claude: it registers `trello serve` as a startup task (Task Scheduler
on Windows, launchd/systemd elsewhere) pointed at your local store, so the board is just
always there. For the always-on, reachable-from-anywhere version — including agents in
cloud sandboxes that can't see your disk — see [Hosted server](#hosted-server---backend-http)
and the full runbook in [`deploy/`](deploy/README.md).

### Why this works well for agents

- **Compact output** — tables sized for a context window, `--json` when the agent needs
  structure. No API pagination, no auth dance per call.
- **Stateless** — board and backend are per-invocation flags, so concurrent agents and
  sessions never fight over an "active board".
- **Atomic `grab`** — the coordination primitive that makes "everyone take a ticket" safe.
- **Name/prefix resolution** — agents can say `--board myproj` or `card show 3fa2` without
  exact ids.

## Usage

Commands are organized into noun groups (`card`, `list`, `label`, `checklist`, `comment`, `attachment`). Bare nouns default to `ls`, so `trello list` ≡ `trello list ls` and `trello card <list>` ≡ `trello card ls <list>`.

### Global options

```
--board <name_or_id>   Board for this command, required (also: TRELLO_BOARD env var)
--backend <trello|local|http>  Data source (default: trello; also: TRELLO_BACKEND env var)
--local-root <path>    Local store folder (also: TRELLO_LOCAL_ROOT env var)
--server <url>         Hosted trellno server for --backend http (also: TRELLO_SERVER
                       env var; token via TRELLO_SERVER_TOKEN)
--json                 Emit raw JSON instead of formatted text (read commands)
```

There is no stored "active board" — pass `--board` (or set `TRELLO_BOARD`) on board-scoped
commands. The CLI keeps no shared session state so concurrent invocations never conflict.

### Global

```
trello configure <key> <token>     Save API credentials
trello configure-http <url> [<tok>]  Save a hosted trellno server + its API token
                                   for --backend http (see "Hosted server" below)
trello boards [--archived|--all]   List boards (open by default; --archived =
                                   only archived, --all = both with a State column)
trello local init [path]           Create a local file-backend store folder.
      [--set-default]              Persists it as this machine's default only
                                   with --set-default; otherwise nothing global
                                   changes (use --local-root per command)
trello local root                  Show the local store in use and who chose it
trello local gc [--apply]          Clean stale local data (orphaned blobs,
                                   temp cache; --activity-keep <n>, --cache-days
                                   <n>). Dry run unless --apply
trello local rm <board> --yes      Delete a local board folder + blobs (no undo)
trello board                       Show board info (needs --board)
trello board add <name> [desc]     Create a board (--no-default-lists)
trello board rename <new name>     Rename the --board board
trello board archive               Archive the --board board (soft delete; restorable)
trello board restore               Restore (unarchive) the --board board
trello labels                      Show board labels
trello members                     Show board members
trello activity [n]                Show recent activity
trello export [--to local] [--no-attachments] [--discard-local]  Pull --board into the local file
                                   store (source backend = --backend, default
                                   trello; uploaded blobs downloaded by default).
                                   Refuses to overwrite local work on the copy;
                                   --discard-local overwrites it anyway
trello export --fork [--name <name>]  Same pull, but under a NEW board id, so the
                                   copy is a separate board instead of the
                                   source's mirror (permanent; --to local only)
trello export --to trello [--name <name>] [--no-attachments]  Push a local --board
                                   up to Trello as a new board (source = --backend
                                   local; create-new-each-time)
```

### Workflow

```
trello grab [--from "To Do"] [--to "Doing"]  Atomically claim the top card of
                                   a list and move it to another, returning the
                                   card it got you (--json for the full dict;
                                   exit 1 if there's nothing to grab)
```

Made for "tell several agents to grab the top To Do ticket" without them racing
onto the **same** card. On the **local** backend it's truly atomic — the move
runs under the store lock, so concurrent grabbers each get a distinct card. On
the **Trello** backend (no atomic primitive) it fakes a comment-based claim
handshake instead: grab, post a claim
comment, wait ~10-30s, and let the earliest claim win (retrying the next card on
a loss) — so a `trello grab` blocks for that wait. Cross-machine Dropbox
concurrency is out of scope (OS locks don't cross machines).

### Card

```
trello card show <id> [--no-comments]  Show card detail and its newest 20 comments
trello card ls <list> [--with-comment] Show cards in a list
trello card add <list> <name> [desc]   Create a card
trello card move <id> <list>           Move a card to a list
trello card archive <id>               Archive a card
trello card unarchive <id>             Restore an archived card
trello card rename <id> <name>         Rename a card
trello card desc <id> <text>           Update card description
trello card due <id> <date>            Set/clear due date (ISO, 1d/2w/1m/1y,
                                       'today', 'tomorrow', 'clear')
trello card pos <id> <pos>             Reorder card (top, bottom, number,
                                       'after <id>', 'before <id>')
trello card mine                       Show cards assigned to me
```

### List

```
trello list ls                     Show lists on the board
trello list add <name> [--top|--bottom|--pos <n>]  Create a new list
                                   (defaults to top, like `card add`)
trello list archive <list>         Archive a list
trello list rename <list> <name>   Rename a list
trello list pos <id> <pos>         Reorder list (top, bottom, number,
                                   'after <id>', 'before <id>')
```

### Label

```
trello label ls                          Show board labels
trello label add <name> <color>          Create a board label
trello label edit <label> [name] [color] Update a label
trello label delete <label>              Delete a board label
trello label set <card> <label>          Add a label to a card
trello label unset <card> <label>        Remove a label from a card
```

### Checklist

```
trello checklist ls <card>                       List checklists on a card
trello checklist add <card> <name>               Create a checklist
trello checklist delete <card> <checklist>       Delete a checklist
trello checklist rename <card> <checklist> <new> Rename a checklist
trello checklist item add <card> <cl> <text>     Add an item
trello checklist item delete <card> <cl> <item>  Delete an item
trello checklist item rename <card> <cl> <item> <text>  Rename an item
trello checklist item check <card> <cl> <item>   Mark item complete
trello checklist item uncheck <card> <cl> <item> Mark item incomplete
```

### Comment

```
trello comment ls <card> [--limit <n>]    Show card comments, newest first (50; 0 = all)
trello comment add <card> <text>          Add a comment
trello comment edit <card> <id> <text>    Edit a comment
trello comment delete <card> <id>         Delete a comment
```

### Attachment

```
trello attachment ls <card>                      List attachments (images flagged IMG)
trello attachment add <card> <file_or_url> [name] Attach a local file or a URL
trello attachment view <card> [attachment]       Download image(s) to local paths and
                                                 print them (defaults to all images)
trello attachment open <card> <attachment>       Open an attachment (image in your
                                                 viewer; URL link in browser)
trello attachment download <card> <attachment> [dest]  Save an attachment to disk
trello attachment rm <card> <attachment>         Remove an attachment
```

`card show` lists a card's attachments and flags images, so you'll notice when there's something to look at.

`attachment view` is the one to reach for when something (a person, or an agent) needs to actually *see* an image: it downloads each image to a local cache and prints the file paths, one per line, ready to open or read. Uploaded images are fetched through the authenticated Trello endpoint; URL attachments are fetched directly.

Names accept case-insensitive prefix matches; IDs accept short prefixes.

## Local file backend

Besides Trello, the CLI can drive a self-hosted **file store** — JSON files on disk (e.g. in a
Dropbox-synced folder) — through the same commands and formatting. Select it per-invocation with
`--backend local` or `TRELLO_BACKEND=local`.

```bash
trello local init --set-default           # one-time setup: root at ~/Dropbox/trello-cli
                                          # (or: local init <path> --set-default)
trello --backend local board add "Home"   # prints the new board id
trello --backend local --board <id> card add "To Do" "Buy milk"
trello --backend local --board <id> card ls "To Do"
```

### Where the store lives

The root resolves as `--local-root <path>` > `TRELLO_LOCAL_ROOT` > the persisted `local_root` in
`~/.trello-cli.json` > `~/Dropbox/trello-cli`. `trello local root` prints the effective path *and
which of those four chose it* — the first thing to check if a board seems to have vanished.

Only `local init --set-default` writes the persisted value, and it says so loudly (old → new, plus
the undo command), because that value is machine-wide: it retargets **every** `--backend local`
invocation, including sessions already running. For a throwaway store, create it without the flag
and address it per command:

```bash
trello local init /tmp/scratch-store                        # creates the folder, persists nothing
trello --backend local --local-root /tmp/scratch-store boards
```

Layout: `<root>/<boardId>/{board.json, lists.json, labels.json, cards/<cardId>.json,
attachments/<cardId>/…, activity.log}`, with atomic writes (so a sync never sees a half-written
file), 24-hex ids, and float positions — identical in shape to Trello, so every command and `--json`
output works the same. **Every CLI command** now works on the local backend: boards, lists, cards,
labels, checklists, comments, attachments, members, and `card mine`, plus `activity` / `updates`
derived from the append-only `activity.log`.

Local specifics: labels, checklists, comments, and attachments live inline in the card JSON (a card
references labels by id; the full label is resolved from `labels.json`, so `label edit`/`delete`
reflect everywhere). Uploaded attachment blobs are copied under `attachments/<cardId>/`; URL
attachments just store the URL. Members are a single local user (your OS username), so `card mine`
returns every open card across your local boards.

### Cleaning up local data

`attachment rm` deletes its own blob, but a few paths can leave stale files behind — a card pruned by
re-`export`, a `local rm`'d board, the append-only `activity.log`, or the `attachment view/open`
temp cache. `trello local gc` sweeps them up:

```bash
trello local gc                          # dry run — report orphaned blobs + old cache, delete nothing
trello local gc --apply                  # actually delete them
trello local gc --board <id> --apply     # scope the store sweep to one board
trello local gc --activity-keep 500 --apply   # also trim each log to its newest 500 lines
trello local gc --cache-days 0 --apply         # also clear the whole temp cache (default: older than 7 days)
```

It removes attachment blob dirs whose card no longer exists and blob files a live card no longer
references, prunes the temp download cache by age, and — only when you pass `--activity-keep` — trims
the activity log (it's an audit trail, so retention is opt-in). Everything is a **dry run unless
`--apply`**, printing exactly what would go.

To remove a whole local board (folder, cards, blobs, log — there's no undo):

```bash
trello local rm <board>          # dry run — show what would be deleted
trello local rm <board> --yes    # delete it
```

### Pulling a Trello board into files

`trello --board <board> export` snapshots a board from the selected `--backend` (default Trello) into the local file store — lists, cards (description, due, position, labels, closed state), comments, checklists, and attachments — under `<local-root>/<boardId>/`. Source ids are preserved, so re-running `export` is an idempotent refresh (cards deleted upstream are pruned from the snapshot), until the local copy has work of its own (see below). Then browse it offline with `--backend local`, or render it in the web app:

```bash
trello --board "My Board" export                 # Trello -> local files (+ blobs)
trello --board "My Board" export --no-attachments  # metadata only, skip blob download
trello --backend local --board "My Board" list ls
trello --backend local serve                     # drag-drop kanban over the files
```

Uploaded-attachment **blobs are downloaded by default** into `<boardId>/attachments/<cardId>/`
and the stored URL is rewritten root-relative, so the snapshot is usable offline. Pass
`--no-attachments` to export metadata only (the blob then keeps its auth-required Trello URL).
Already-downloaded blobs are reused on re-export, and a per-blob download failure is non-fatal —
it warns and keeps the remote URL. URL attachments are already portable and exported as-is. Only
open lists are pulled (the API exposes open lists only).

#### Re-exporting onto a board you have worked on locally

A re-export overwrites the local board in place: it deletes every card the source no longer has and replaces every other card with the source's version. Once the local copy has been worked on, that would destroy the work, so `export` checks first and refuses, listing what would be lost. Local work is any card created, edited, commented on or otherwise changed in the local store since the board's last export, as recorded in the board's `activity.log`. A card deleted at the source and never touched locally is still pruned without asking, so a pure mirror keeps refreshing. The guard covers cards only: lists, labels and the board's own name and state are replaced by the source's without a check, so a list or label made locally and its renames are lost, though any card in such a list is caught as local work.

```bash
trello --board "My Board" export                    # refuses: N card(s) exist only in the local store ...
trello --board "My Board" export --fork --name "My Board (Trello)"  # keep the local board, pull the source next to it
trello --board "My Board" export --discard-local    # replace the local board with the source, losing that work
```

If the board's log holds no record of an earlier export (a log that `local gc --activity-keep` trimmed past it, for one), every card the source lacks counts as local work. `--discard-local` applies to `--to local` without `--fork` only: a fork lands on a new board and `--to trello` creates one, so neither overwrites anything.

#### Forking instead of mirroring — `--fork`

Preserving the id is what makes a re-export a refresh, but it also means the Trello board and
its local copy are **the same board id** — handy while the local copy is just a snapshot,
confusing once you start editing both. `--fork` writes the copy under a **new board id**, so
you get two boards that happen to share a history: one on Trello, one local.

```bash
trello --board "My Board" export --fork                        # -> a NEW local board
trello --board "My Board" export --fork --name "My Board (local)"  # ...under its own name
```

This is **permanent and create-new-each-time** — the same contract as `export --to trello`:

- Nothing tracks a forked board. No later `export` will find or refresh it; to pull fresh
  changes from Trello you re-export the *mirror*, not the fork.
- Running `--fork` twice gives you two forks, not one updated one.
- `--name` is available here (and only here for `--to local`) — without it both boards carry
  the same name, which is most of the confusion you were trying to escape. A plain mirror
  refuses `--name`, since the next re-export would overwrite it with the source's name.
- Combining `--fork` with `--no-attachments` is one-way: a mirror can fill its blobs in on a
  later re-export, a fork never gets another chance, so its attachments keep pointing at the
  source. The command warns when you do it.

**Every id is reminted**, not just the board's — lists, cards, labels, comments, checklists and
attachments all get fresh ones, with the internal references rewritten to match. That is what
lets a fork and a mirror of the same source coexist in one store: the file store looks entities
up by id across *all* boards, so two boards sharing a card id would send `card rename`,
`comment add` and friends to whichever board sorted first, ignoring `--board`. The fork's cards
do keep the source's Trello `shortUrl`, so those links still point at cards it no longer tracks.

### Pushing a local board up to Trello

`trello --backend local --board <board> export --to trello` does the reverse: it pushes a board
from the local file store **up to Trello as a brand-new board**, re-creating lists, cards
(description, due, due-complete, position, labels, archived state), comments, checklists (with
item completion), and attachments (uploaded blobs are re-uploaded; URL attachments re-linked).

```bash
trello --backend local --board "My Board" export --to trello                 # local -> a new Trello board
trello --backend local --board "My Board" export --to trello --name "Copy"   # override the new board's name
trello --backend local --board "My Board" export --to trello --no-attachments  # skip uploading blobs
```

Because Trello mints its own ids, ids **cannot** be preserved, so this is **create-new-each-time**:
every run creates a fresh board (it never updates a previously-pushed one) — the command prints the
new board's id and URL. A few things change in the cloud copy by necessity:

- **Comments** are re-posted as *you* (the API token's user) with a current timestamp — Trello has
  no way to set a comment's author or date — so each is prefixed with an `_originally <author>,
  <date>_` line to preserve the original attribution in the body.
- **Board members** are not mapped (the new board has different membership), so card member
  assignments are dropped.
- Only **open lists** are pushed (same as `--to local`); a card whose list wasn't exported is
  skipped with a warning. Per-attachment failures warn and continue.

The source must be the local store, so run it with `--backend local`. (A tracked re-sync that
updates an existing board in place — `export --to trello --into <board>` — is **designed but not
yet built**: see the `--into` section in `DESIGN.md` for the id-map sidecar, the reconcile
algorithm, conflict handling, and why the build is deferred pending a conflict-policy decision.)

## Web app

An optional local **web UI** — a drag-drop kanban that renders whichever backend you
select, served by FastAPI over the same `Backend` interface (no build step; vanilla JS +
SortableJS). Install the extra and launch:

```bash
pip install -e ".[web]"                 # or: pip install "trello-cli[web]"
trello --backend local serve            # or --backend trello; opens the browser
trello serve --port 8787 --host 127.0.0.1 --token <t> --no-browser
```

`serve` boots a local server and opens your browser. It binds **127.0.0.1 by default**
(local-only, no auth needed). A non-loopback `--host` opts into network exposure and is
**token-gated**: pass `--token <t>` or let `serve` mint one for you, and that token is then
required on every API request (the browser is opened on a `?token=…` URL automatically). Even
so, keep remote access behind a VPN or reverse proxy. In the UI:
pick a board from the dropdown, drag cards within/between columns and drag columns to
reorder (both write straight through the backend, using the same float-`pos` midpoint rule
as `card pos`), add a card from the composer at the bottom of a column, and click a card to
open an **editable** detail panel: rename the card, edit the description, set labels and a due
date, manage attachments (see below), and add comments (checklists render read-only).

**Attachments:** the detail panel's **📎 Attach** button opens a popover to either upload a file
from your computer or paste a URL. Attachments list below with image thumbnails, a name link,
and size; a `📎 N` badge also shows on the card face. Uploaded files are served back through a
small token-gated endpoint (a local blob, or a Trello-hosted upload fetched with your token);
external URL attachments link straight to their source. Remove one with the × on its row. This
mirrors the CLI's `attachment add <file_or_url>` — anything attached here is visible to
`attachment ls` and vice-versa.

**Starred quick-swap boards:** click the ★ toggle (top-right, just before the board dropdown)
to **star** the current board — it gets a one-click button in the top bar and drops out of the
dropdown; the dropdown holds the rest. Click a button to jump straight to that board (the active
one is highlighted). Stars are a **per-browser preference** (stored in `localStorage`), so they
persist across reloads on that machine but don't sync to other browsers. When the bar fills up
the buttons squish (truncating with an ellipsis) rather than overflowing.

**Managing boards:** the **⚙** button (top-right) opens a **Manage boards** panel. Under
*Active boards*, click a board's name to rename it inline, or **Archive** it — a soft delete that
hides the board but keeps all its files (it drops off the board picker and quick-swap bar). Under
*Archived*, **Restore** brings an archived board back, or **Delete** permanently removes it (folder,
cards, and blobs — no undo, behind a confirm; the same wipe as `trello local rm`). These map to the
CLI's `board rename` / `board archive` / `board restore` and `boards --archived`, so changes made
either way are visible in both. (Permanent delete is local-backend only.)

**Managing columns:** an **"Add another list"** affordance sits after the last column, and
each column header has a `⋯` menu with **Delete list** (an archive — the column and its
cards are hidden, not destroyed) and a **Sort by** section in that same menu: Manual, Newest /
Oldest first **(created)**, Newest / Oldest first **(updated)**, Card name.

**Persisted per-column auto-sort (local backend — beats Trello):** picking a sort other than
Manual doesn't just re-order the column once — it is **saved on the list**, and every card that
lands in the column is auto-placed into its sorted slot: created there, **moved in from another
column**, or unarchived. The setting survives reloads. "Created" and "updated" are two
different clocks — a card you edited today is newest by update but not by creation. Manually
dragging a card into an auto-sorted column **clears that column's sort back to Manual** (so your
hand-placement isn't immediately overridden by the next add). This is a **local-backend
feature**: Trello's API has no per-list sort field, so on a `--backend trello` board the Sort by
menu is a no-op.

Creation time is recorded on every card written since the split shipped. Older cards fall back
to their Trello id (which encodes its own creation time) if they came from Trello, and to their
last-activity date otherwise — so a `created` sort is exact going forward and best-effort
backwards.

**Live refresh:** when serving a `--backend local` board, the page reloads itself
as the store changes on disk — a Dropbox sync from another machine, or another `--backend local`
CLI command — via a file-watch (`watchdog`) and a Server-Sent-Events stream. No polling, no manual
refresh; a reload that lands mid-drag is skipped (the next change re-syncs), so a drag is never
yanked out from under you. The Trello backend has no local files to watch, so it instead polls the viewed board's latest
activity every few seconds and reloads when it advances, surfacing edits made from other CLIs or
the Trello web app.

### Remote access

On loopback `serve` runs with **no authentication** (it's local-only). The moment you bind a
non-loopback `--host`, the API is **token-gated**: supply `--token <t>` or `serve` auto-generates
one and prints it. The token must accompany every API request, either as `?token=<t>` (how the
browser is launched) or an `Authorization: Bearer <t>` header (handy for scripts/automation); the
static page shell loads without it but shows nothing until an API call succeeds. A bad or missing
token gets a `401`.

The token gates the port, but it is **not** TLS and **not** an identity system — so still front
remote access with something stronger:

- **Tailscale (recommended):** keep `serve` on `127.0.0.1` and reach it over your private tailnet —
  no port is published to the public internet.
- **Reverse proxy + auth:** run `serve` on loopback and front it with caddy/nginx terminating TLS
  and enforcing auth, proxying to `127.0.0.1:8787`.

Binding a non-loopback `--host` is safe-by-default (token required) but is best used *inside* one of
the above — the token alone publishes a read/write board, in cleartext, to anyone who has it.

## Hosted server (`--backend http`)

Run trellno on a server and make it the **canonical home** of your boards: the web UI is
reachable from anywhere, and the CLI works against it from any machine — every command,
including a truly atomic `grab` (the claim runs under the *server's* store lock, so concurrent
grabbers on different machines get distinct cards). This is how agents that can't see your
Dropbox (CI jobs, Claude cloud sessions) share the same board.

Server side (full runbook, systemd unit, and Caddyfile in [`deploy/`](deploy/README.md)):

```bash
TRELLO_BACKEND=local TRELLO_LOCAL_ROOT=/srv/trellno/data \
  trello serve --host 127.0.0.1 --port 8787 --no-browser \
               --token <secret> --allow-host trellno.example.com
```

behind Caddy/nginx terminating HTTPS for `trellno.example.com` → `127.0.0.1:8787`
(`--allow-host` admits the proxied domain through the Host-header guard). Client side:

```bash
trello configure-http https://trellno.example.com <secret>   # persist once
trello --backend http --board myboard list ls                # then use normally
# or per-session: TRELLO_BACKEND=http TRELLO_SERVER=... TRELLO_SERVER_TOKEN=...
```

Remote errors surface as normal CLI errors, name/prefix resolvers work unchanged, and
attachments upload/download through the server (external URL attachments are fetched
directly). The browser UI for the same server is `https://trellno.example.com/?token=<secret>`.

## Updating

```bash
pip install --upgrade git+https://github.com/CoamIthra/TrelloCLI.git
```
