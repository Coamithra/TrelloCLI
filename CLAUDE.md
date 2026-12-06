# TrelloCLI

Compact Trello CLI (`trello`) that wraps the Trello REST API with concise output formatting, plus a local file-store backend, an `http` backend that talks to a hosted server, and an optional drag-drop web board (`trello serve`). Every caller is an agent, so the CLI's `--help` text and error messages are its documentation.

## Commands

- Install for development: `pip install -e ".[dev]"` (the dev extra brings pytest and the web deps the tests use; `".[web]"` is the extra for running `trello serve`). On another machine: `pip install git+<url>`.
- Run the code under change: `.venv/Scripts/python.exe -m trello_cli ...` from the worktree, not the bare `trello` (see "Places the code misleads").
- Tests: `python -m pytest` (hermetic, in `tests/`). One test: `python -m pytest tests/test_search.py::<test_name>`. The `app.js` tests run under `node` and auto-skip when `node` is not on PATH.
- No lint, typecheck or build step.
- Web app: `trello serve` (binds 127.0.0.1:8787 by default; flags in [docs/web.md](docs/web.md)).

## Board and contributing workflow

Card work follows `~/.claude/CONTRIBUTING.md` end to end, starting with claiming the card before any code. TrelloCLI specifics:

- Board `6a353ffc` on the local backend: every board command needs `--backend local` (or `TRELLO_BACKEND=local`). Lists: To Do / Doing / Done. Pick up with `trello --backend local --board 6a353ffc grab --from "To Do" --to "Doing"` (truly atomic on the local backend, no claim wait).
- The board lives in the local store at the configured `local_root` (currently `C:\Users\coami\Dropbox\Programming\FakeTrelloData`; see `~/.trello-cli.json`), which syncs across machines via Dropbox. It was exported with ids preserved from https://trello.com/b/oa692YwN, which is now only a stale snapshot: local edits do not sync back to it. Do not re-pull it into the store: `export --to local` refuses because the board has local work, and `--discard-local` would replace the board with that snapshot, deleting every card created here since.
- Default branch `master`; solo private GitHub repo.
- Worktrees: `.trees/wt<k>` (fixed slots `wt1`..`wt8`, gitignored). Bootstrap before running anything: `python -m venv .venv`, then `.venv/Scripts/python.exe -m pip install -e ".[dev]"`.

## Verification gate

- `python -m pytest` must stay green.
- Verification is functional: run the affected commands with the worktree interpreter and read the output. Use the real board for reads (`ls`/`show`/`boards`/`labels` are side-effect-free); for writes use a scratch board (`trello --backend local board add "scratch-<branch>"`) or a throwaway card, and clean it up.
- A no-behaviour-change refactor must give identical output before and after (diff `master` against the branch).
- Check a touched read command in both `--json` and formatted modes.
- `tests/test_ax_affordances.py` is the per-change guard for agent ergonomics: it locks in past AX findings.

## Cost gate

The AX corpus (`python -m ax.runner --cases all --model haiku`, then `python -m ax.compare <before> <after>`) fans out across cold `claude -p` runs and is billed. It is an occasional ergonomics sweep, not a per-card gate: run it only when the user asks for that run. Suggest it when a change reworks the CLI's surface wholesale; a single new flag, output line or error string does not warrant it.

## Places the code misleads

- The `trello` CLI you manage the board with is this codebase. With an editable install the global `trello` runs the root checkout's source, not the worktree's, so verify changes with the worktree interpreter. Keep the editable install pointed at the root checkout.
- Mutating commands hit the shared project board for real; there is no dry-run.
- Blocks in `trello_cli/web/static/app.js` wrapped in `// >>> name >>>` / `// <<< name <<<` look like comments but are test fixtures: tests slice exactly that range, so moving or renaming a marker fails them.

## Rules for every change

- No shared mutable session state: board and backend are chosen per invocation (flags or env), never persisted, and no "active X" setting gets added. Many agents and projects run the CLI concurrently. The one persisted value that retargets other invocations, `local_root`, is written only by an explicit `local init <path> --set-default`.
- Commands call `api.<op>(...)` and never a concrete backend; every backend returns the same Trello-shaped dicts. Adding an op to the `Backend` ABC also needs one explicit delegation in `backends/multilocal.py`, which routes rather than inherits (a conformance test enforces it).
- A new mutating `LocalBackend` op goes into `_MUTATORS` at the bottom of `backends/local.py`, which wraps it in the store lock; without it concurrent writers lose updates.
- Free text joined into a value (names, descriptions, comment bodies) goes through `_free_text`; agents invent flags like `--card`/`--name`, and a `--` token must be refused rather than stored.
- A command that takes a card or board reference resolves it through `_resolve_card` / `_resolve_board_ref`, which accept ids, prefixes, names and magnet links; code that matches ids itself silently rejects magnets.
- A command that lists cards shows the `Cmts` column, through `_emit_card_listing` or the same footer, because agents read a description as current when nothing says a comment thread exists.
- Under `--json`, notices and hints go to stderr so stdout stays parseable JSON (as `card ls`'s truncation notice and comment footer do).

## Environment

- Config lives in `~/.trello-cli.json`: Trello credentials, `local_root`, extra `local_roots` (read only by `trello serve`), and the hosted server's `server_url`/`server_token`. Never print the secrets.
- Environment variables: `TRELLO_BOARD`, `TRELLO_BACKEND`, `TRELLO_LOCAL_ROOT`, `TRELLO_SERVER`, `TRELLO_SERVER_TOKEN`. Flags win over env, env over config.
- The hosted server's systemd unit, Caddyfile and runbook are in `deploy/`.

## Docs

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): package map, config, the backend seam and statelessness in full. Read it to find where something lives.
- [docs/cli.md](docs/cli.md): before changing `main.py`: conventions (dispatch, resolvers, flag guards, magnets, comment counts, board and backend scope) and the board, search, magnet, `grab` and `export` commands.
- [docs/backends.md](docs/backends.md): before changing `backends/trello.py` or `backends/http.py`: the `grab` claim handshake, native search, the RPC transport.
- [docs/local-store.md](docs/local-store.md): before changing `local.py`, `store.py` or `multilocal.py`: sort, creation time, search, locking, concurrency, multi-store routing.
- [docs/web.md](docs/web.md): before changing `trello_cli/web/`: the JSON API and its auth, live refresh, the board UI, and how `app.js` is tested.
- [DESIGN.md](DESIGN.md): design rationale (backend contract, file store, http backend, export directions, search semantics, the deferred `export --to trello --into` re-sync).
- [README.md](README.md): user-facing usage of every command.
- [ax/README.md](ax/README.md) and [ax/FINDINGS.md](ax/FINDINGS.md): the AX harness and the ergonomic fixes it produced.
- [CODE_REVIEW.md](CODE_REVIEW.md): a full code review's findings and how each was resolved.
- [CONTRIBUTING.example.md](CONTRIBUTING.example.md) and [skills/README.md](skills/README.md): the example runbook and skills shipped for users of this CLI, not this repo's own workflow.
- `plans/`: plans for open work only.
