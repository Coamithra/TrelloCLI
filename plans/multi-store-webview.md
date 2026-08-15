# Webview: boards from multiple local store folders

Card: `ab0ea21e` — "Webview: boards from multiple local store folders"

## Context

The web app renders whatever `get_backend()` returns, and for `--backend local` that is one `LocalBackend` rooted at one folder (`config.get_local_root()`, resolved once per process). So the board picker can only ever show boards from a single store directory: a second store (a work store on another drive, a project-specific store, an archive folder) is reachable only by restarting `trello serve` with a different `--local-root`, and then the first store's boards vanish.

The ask is to **add** boards from another store folder to the webview — both stores visible at once, in one picker, addable from the UI.

## Decisions (settled with the user)

1. **Stores are added from the webview UI** — the ⚙ manage-boards panel gains a store-folders section; the path is persisted to `~/.trello-cli.json` so it survives a restart.
2. **Webview only.** The CLI keeps its existing answer — one `--local-root` per invocation. No CLI command's output changes, and `local gc` / `local rm` / `export` stay unambiguously single-root.

## Design

### 1. `MultiLocalBackend` — a routing `Backend` (new file `trello_cli/backends/multilocal.py`)

Owns an ordered list of `LocalBackend`s, one per root (index 0 = the **primary** root, i.e. whatever `get_local_root()` already resolves), and implements the ABC by delegation. No change to `LocalBackend`: its store lock, atomic writes, blob paths and id-scanning all keep working per-root exactly as today.

Three routing rules, one per shape of op:

- **Board-keyed ops** (`get_board`, `get_lists`, `get_board_cards`, `get_labels`, `get_activity`, `create_list`, `update_board`, …) — route on the board id through a memoized `board id → backend` map, rebuilt on a miss so a board created (or a store added) after boot resolves. A real miss raises the usual `Board not found: <id>`, extended with the roots that were searched.
- **Entity-keyed ops** (`get_card`, `update_card`, `add_comment`, checklist/label/attachment ops, `create_card(list_id)`, `grab_top_card(list_id)`, …) — try each backend in order and take the first that doesn't raise a *not-found* `SystemExit`; any other `SystemExit` (validation) propagates immediately. This is the same "scan every board, first hit wins" rule `LocalBackend._locate_card` already uses, lifted one level up, and the same `"not found" in message` discrimination `server.py::_ok` already relies on.
- **Aggregate ops** — `get_boards` and `get_my_cards` concatenate across stores; `search_cards(board_id=None)` fans out and merges (a board-scoped search routes normally).
- `create_board` lands in the **primary** store.

Delegations are written out explicitly (one line per op) rather than generated: an ABC op that gains no delegation then fails loudly at import as an unimplemented abstract method, instead of silently falling through to the primary store.

**Board dicts get a transient `_store` key** (the owning root's path) — the same transient-key convention as `_match` / `rebalanced` / `_magnet`: set on the way out, never persisted, so no dict contract moves and the browser can label a board with its store without a second request.

**Duplicate board ids across stores** (a copied store folder, or the same board exported twice) — first store in order wins; the shadowed board is dropped from `get_boards` with a one-line stderr warning. Silently showing two identically-id'd boards would make every id-addressed write a coin flip.

### 2. Config (`config.py`)

- `local_roots` — a new persisted list of **extra** store paths in `~/.trello-cli.json`, additive only. Unlike `local_root` it retargets nothing: no existing invocation changes behaviour because of it (which is why it doesn't need `local init --set-default`'s ceremony).
- `get_local_roots()` → `[primary] + extras`, expanded, deduped by real path, order preserved.
- `add_local_root(path)` / `remove_local_root(path)` — persist; removing only forgets the path, it never touches files on disk.
- `set_local_federation(True)` — a **process-local** opt-in (not persisted, not an env var). Only `serve()` sets it; `get_backend()` consults it, so the CLI is untouched by definition rather than by convention.

### 3. Factory (`backends/__init__.py`)

`get_backend()` for `local` returns `MultiLocalBackend(get_local_roots())` when federation is on **and** there is more than one root, else today's `LocalBackend`. A single-store server therefore runs exactly the code it runs now. `get_backend.cache_clear()` is called after a store is added/removed so the next request sees the new set.

### 4. Live refresh (`web/live.py`)

`start_watching` becomes multi-root: a `root → observer` dict (still idempotent, still with the dead-observer recovery), and the shared monotonic counter stays global — a change in *any* store bumps it, and the client's existing `lastBoardSig` payload compare makes a bump for a board you aren't looking at a no-op render. The SSE stream keeps resolving its root list once per connection (the per-tick disk read this deliberately avoids); the add-store endpoint arms the new watcher itself, so a store added mid-session goes live without a reconnect.

### 5. Web API (`web/server.py`)

- `GET /api/stores` → `{editable: bool, stores: [{root, label, primary, boards, error?}]}` (`error` for a root that has gone missing/unreadable, so a dead path shows as a row rather than breaking the board list).
- `POST /api/stores {path}` → validate the path (exists, is a directory, readable), persist, `cache_clear()`, arm the watcher, return the fresh store list.
- `DELETE /api/stores {path}` → forget the path (no file deletion). Refuses the primary root.
- **Gate:** a browser naming a server-side folder widens this API from "board data" to "the filesystem", which matters for the hosted deployment in `deploy/`. Store editing is therefore enabled only for a personal local server — a loopback bind with no `--allow-host` — and can be forced on with `trello serve --allow-store-editing`. When disabled, `GET /api/stores` still lists (so the UI can label boards) with `editable: false`, and the two mutating routes 403.

### 6. UI (`web/static/`)

- **Manage-boards panel** gains a **Store folders** section above the board sections: one row per store (folder label + full path, board count, `primary` badge, Remove ×) and an "Add store folder…" input + button. Hidden controls when `editable` is false. After a mutation: `reloadBoardsNav()` + re-render, the same path the archive/restore controls already take.
- **Board picker**: `<optgroup>` per store — but only when more than one store is configured, so a single-store install's dropdown is byte-identical to today's. Starred quick-swap buttons and manage-panel board rows carry the store label in their `title`.
- The board list is fetched once (`/api/boards`) and carries `_store`, so no extra round-trip.

### 7. Known wart (documented, not fixed)

A `local` magnet carries backend + board + card, never a store root, so a magnet for a board in a **secondary** store resolves on another machine (or in the CLI) only if that board is in the reader's own `local_root`. That is already true today for any non-default root; multi-store just makes it easier to hit. Fixing it would mean changing the magnet grammar — out of scope. The link popover gains a one-line hint naming the store when the card's board is not in the primary store.

## Verification

- **Unit** (`python -m pytest`, must stay green):
  - `tests/test_multilocal.py` (new): two temp stores — merged `get_boards` with `_store` tags, board-keyed routing, entity-keyed routing (a card op lands in the owning store, and the *other* store is not written), a cross-store miss raising the normal not-found, duplicate-id shadowing + warning, `create_board` landing in the primary, `search_cards(None)` fanning out, and a conformance check that every ABC op is implemented.
  - `tests/test_web_api.py` (extend): `/api/stores` list/add/remove happy paths, the primary-root removal refusal, the 403s when store editing is disabled, and boards from a second store appearing in `GET /api/boards`.
  - `tests/test_local_root.py` (extend): `get_local_roots` ordering/dedup, add/remove persistence, and that federation stays **off** for a plain CLI invocation.
- **Functional**: run `trello serve` from the worktree interpreter (`.venv/Scripts/python.exe -m trello_cli --backend local serve`) against the real store plus a throwaway second store built with `local init`; add the second store from the UI, confirm its boards join the picker, open/drag/edit a card in each store, confirm live refresh fires for a CLI write in either, then remove the store and confirm the boards leave and nothing on disk was touched.
- **No AX run** — this changes the web surface, not the CLI's (per CLAUDE.md, a corpus sweep is not a per-card gate).

## Out of scope

- CLI federation (repeatable `--local-root`, `TRELLO_LOCAL_ROOTS`) — explicitly deferred; the CLI keeps one root per invocation.
- Moving/copying a board between stores from the UI (`trello export` already does this).
- Federating the `trello` or `http` backends, or mixing backends in one webview.
- Store roots in magnet links.
