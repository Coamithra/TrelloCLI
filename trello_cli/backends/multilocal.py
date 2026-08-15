"""MultiLocalBackend — several local store folders behind one `Backend`.

`LocalBackend` is rooted at exactly one folder, so a process using it can only
ever see that store's boards. This backend owns an ordered list of them (index 0
= the **primary** root, i.e. whatever `config.get_local_root()` already resolves)
and implements the ABC by delegation, so the web app can render boards from
several stores in one picker.

Nothing about `LocalBackend` changes: each store keeps its own lock, atomic
writes, blob paths and id scanning, exactly as today. This module only decides
*which* of them answers a call. Three rules, one per shape of op:

* **board-keyed** (`get_lists`, `get_board_cards`, `create_list`, …) route on the
  board id through a memoized `board id → backend` map, rebuilt on a miss so a
  board created (or a store added) after boot resolves;
* **entity-keyed** (`get_card`, `update_card`, `add_comment`, checklist ops, …)
  ask each store, in order, which one owns the entity — the same "scan every
  board, first hit wins" rule `LocalBackend._locate_card` already applies within
  a store, lifted one level up. Routing on *ownership* rather than on
  try-and-see keeps the owning store's own error text (e.g. "Destination list not
  found or archived on this board" from a cross-store move), which a
  first-that-doesn't-raise loop would swallow. The two label-by-id ops have no
  locator to borrow, so they use `_first_hit`, which discriminates a not-found
  `SystemExit` from a validation one on the same `"not found"` substring
  `web/server.py::_ok` already keys its 404 off;
* **aggregate** (`get_boards`, `get_my_cards`, a cross-board `search_cards`) fan
  out and merge.

`create_board` lands in the primary store.

Every delegation is written out — one line per op — rather than generated with
`__getattr__`: an ABC op that gains no delegation then fails loudly at import
(unimplemented abstract method) instead of silently answering from the primary
store only.

**Transient board keys.** Board dicts come back tagged with `_store` (the owning
root's path) and `_storePrimary`, the same set-on-the-way-out convention as
`_match` / `rebalanced` / `_magnet` (see `base.py`): never persisted, so no dict
contract moves, and the browser can group and label boards by store without a
second request.

**Duplicate board ids across stores** (a copied store folder, or one board
exported into two) — first store in order wins, and the shadowed board is dropped
from `get_boards` with a one-line stderr warning. Showing two identically-id'd
boards would make every id-addressed write a coin flip.

Federation is a *webview* feature: `get_backend()` only builds this when
`config.set_local_federation(True)` was called (only `serve()` does) and more
than one root is configured. The single-root server therefore runs exactly the
code it ran before. The single-root maintenance ops (`gc`, `import_board`) are
deliberately NOT federated — they are CLI-only and unambiguously per-store —
while `delete_board` is, because the manage-boards panel offers it.
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Sequence
from typing import Any

from .base import Backend
from .local import (
    _SORT_DESCENDING,
    _SORT_KEYS,
    LocalBackend,
    _parse_query_terms,
    card_created,
)


def _is_not_found(exc: SystemExit) -> bool:
    """Whether a backend `SystemExit` means "no such id" rather than "bad input".

    Same message heuristic `web/server.py::_ok` uses to pick 404 over 400: every
    local not-found message contains "not found" and no validation message does.
    Keeping the two in step matters — a validation error that leaked into the
    "try the next store" path would be retried against a store that doesn't hold
    the entity and reported as a miss."""
    return "not found" in str(exc).lower()


class MultiLocalBackend(Backend):
    def __init__(self, roots: Sequence[str]) -> None:
        if not roots:
            raise SystemExit("MultiLocalBackend needs at least one store root.")
        self.backends: list[LocalBackend] = [LocalBackend(r) for r in roots]
        self.roots: list[str] = [str(be.store.root) for be in self.backends]
        # board id → owning backend; rebuilt on a miss (see `_for_board`).
        self._board_map: dict[str, LocalBackend] = {}
        # Board ids already warned about, so a shadowed duplicate costs one line
        # per process rather than one per request. Same for a store root that
        # can't be read (see `_tolerant`).
        self._warned_shadowed: set[str] = set()
        self._warned_unreadable: set[str] = set()

    # ── routing ──────────────────────────────────────────────────────

    @property
    def primary(self) -> LocalBackend:
        """The store `create_board` writes to and `_storePrimary` marks — the one
        a non-federated CLI invocation would have used on its own."""
        return self.backends[0]

    def _searched(self) -> str:
        return "searched local stores: " + ", ".join(self.roots)

    def _tag(self, board: dict, be: LocalBackend) -> dict:
        return {
            **board,
            "_store": str(be.store.root),
            "_storePrimary": be is self.primary,
        }

    def _tolerant(self, be: LocalBackend, call: Callable[[], list]) -> list:
        """Run a per-store read, degrading an unreadable store to no rows.

        A federated board list spans folders the process does not control: a
        permission-denied directory, or a stalled network / cloud-sync mount,
        raises `OSError` from the very first `iterdir`. One such folder must not
        take the whole board list down with it — the `/api/stores` row already
        reports it (with its error), and that row is how the user removes it."""
        try:
            return call()
        except OSError as e:
            root = str(be.store.root)
            if root not in self._warned_unreadable:
                self._warned_unreadable.add(root)
                print(f"WARNING: local store {root} could not be read ({e}); "
                      "skipping it.", file=sys.stderr)
            return []

    def _index_boards(self) -> None:
        """Rebuild `board id → backend` from the stores on disk.

        Scans directories only (`board_ids()` looks for a `board.json`), so it is
        cheap enough to run on every board listing — which is what keeps a board
        created by another process, or a store added mid-session, resolvable
        without a restart."""
        index: dict[str, LocalBackend] = {}
        for be in self.backends:
            for bid in self._tolerant(be, be.store.board_ids):
                owner = index.get(bid)
                if owner is None:
                    index[bid] = be
                elif bid not in self._warned_shadowed:
                    self._warned_shadowed.add(bid)
                    print(
                        f"WARNING: board {bid} exists in more than one local "
                        f"store; using {owner.store.root} and ignoring "
                        f"{be.store.root}.",
                        file=sys.stderr,
                    )
        self._board_map = index

    def _for_board(self, board_id: str) -> LocalBackend:
        be = self._board_map.get(board_id)
        if be is None:
            self._index_boards()
            be = self._board_map.get(board_id)
        if be is None:
            raise SystemExit(f"Board not found: {board_id} ({self._searched()})")
        return be

    def _owns(self, board_id: str, be: LocalBackend) -> bool:
        """Whether `be` is the store this board id routes to — i.e. not a copy
        shadowed by an earlier store. Applied to every aggregate result so a
        duplicated store folder can't contribute the same board twice."""
        return self._board_map.get(board_id) is be

    def _for_card(self, card_id: str) -> LocalBackend:
        for be in self.backends:
            try:
                be._locate_card(card_id)
                return be
            except SystemExit:
                continue
        raise SystemExit(f"Card not found: {card_id} ({self._searched()})")

    def _for_list(self, list_id: str) -> LocalBackend:
        for be in self.backends:
            try:
                be._locate_list(list_id)
                return be
            except SystemExit:
                continue
        raise SystemExit(f"List not found: {list_id} ({self._searched()})")

    def _for_comment(self, action_id: str) -> LocalBackend:
        for be in self.backends:
            try:
                be._locate_comment(action_id)
                return be
            except SystemExit:
                continue
        raise SystemExit(f"Comment not found: {action_id} ({self._searched()})")

    def _for_checklist(self, checklist_id: str) -> LocalBackend:
        for be in self.backends:
            try:
                be._locate_checklist(checklist_id)
                return be
            except SystemExit:
                continue
        raise SystemExit(
            f"Checklist not found: {checklist_id} ({self._searched()})"
        )

    def _first_hit(self, what: str, ident: str,
                   call: Callable[[LocalBackend], Any]) -> Any:
        """Run `call` against each store until one doesn't report a miss.

        For the ops with no locator to route on (labels are addressed by id and
        live in a board's `labels.json`). A non-not-found `SystemExit` — bad
        input — propagates from the first store that raises it instead of being
        retried against stores that don't hold the entity at all."""
        for be in self.backends:
            try:
                return call(be)
            except SystemExit as e:
                if not _is_not_found(e):
                    raise
        raise SystemExit(f"{what} not found: {ident} ({self._searched()})")

    # ── Boards ───────────────────────────────────────────────────────

    def get_boards(self, include_closed: bool = False) -> list[dict]:
        # Re-index first: this is the browser's board list, so it is exactly the
        # moment a store added (or a board created) since the last call must show
        # up, and it is what `_owns` below filters shadowed duplicates against.
        self._index_boards()
        out: list[dict] = []
        for be in self.backends:
            rows = self._tolerant(
                be, lambda be=be: be.get_boards(include_closed=include_closed))
            for b in rows:
                if self._owns(b["id"], be):
                    out.append(self._tag(b, be))
        return out

    def get_board(self, board_id: str) -> dict:
        be = self._for_board(board_id)
        return self._tag(be.get_board(board_id), be)

    def create_board(self, name: str, desc: str | None = None,
                     default_lists: bool = True) -> dict:
        # New boards land in the primary store — the one a plain `--backend
        # local` invocation on this machine would have written to.
        board = self.primary.create_board(name, desc=desc,
                                          default_lists=default_lists)
        self._board_map[board["id"]] = self.primary
        return self._tag(board, self.primary)

    def update_board(self, board_id: str, name: str | None = None,
                     closed: bool | None = None) -> dict:
        be = self._for_board(board_id)
        return self._tag(be.update_board(board_id, name=name, closed=closed), be)

    def delete_board(self, board_id: str, apply: bool = False) -> dict:
        """Permanent board delete — local-only and not on the ABC, but federated
        because the manage-boards panel exposes it (`DELETE /api/boards/{id}`)."""
        be = self._for_board(board_id)
        report = be.delete_board(board_id, apply=apply)
        if apply:
            self._board_map.pop(board_id, None)
        return report

    # ── Lists ────────────────────────────────────────────────────────

    def get_lists(self, board_id: str) -> list[dict]:
        return self._for_board(board_id).get_lists(board_id)

    def create_list(self, board_id: str, name: str, pos: str | None = None) -> dict:
        return self._for_board(board_id).create_list(board_id, name, pos=pos)

    def archive_list(self, list_id: str) -> dict:
        return self._for_list(list_id).archive_list(list_id)

    def update_list(self, list_id: str, **fields: Any) -> dict:
        return self._for_list(list_id).update_list(list_id, **fields)

    def rename_list(self, list_id: str, name: str) -> dict:
        return self._for_list(list_id).rename_list(list_id, name)

    # ── Cards ────────────────────────────────────────────────────────

    def get_board_cards(self, board_id: str,
                        card_filter: str = "visible") -> list[dict]:
        return self._for_board(board_id).get_board_cards(
            board_id, card_filter=card_filter)

    def get_cards_in_list(self, list_id: str,
                          with_latest_comment: bool = False) -> list[dict]:
        return self._for_list(list_id).get_cards_in_list(
            list_id, with_latest_comment=with_latest_comment)

    def search_cards(self, board_id: str | None, query: str, *,
                     list_id: str | None = None, include_closed: bool = False,
                     partial: bool = False,
                     substring: bool = False) -> list[dict]:
        """One board routes normally; `board_id=None` fans out across every store.

        The merge re-applies any `sort:` key across the combined hits — each
        store sorted only its own, and concatenating two sorted runs is not a
        sorted list. Board order within a store, and store order between them,
        is otherwise preserved (the same "board order beats an invisible
        relevance score" call `LocalBackend.search_cards` documents)."""
        if board_id is not None:
            return self._for_board(board_id).search_cards(
                board_id, query, list_id=list_id, include_closed=include_closed,
                partial=partial, substring=substring)
        self._index_boards()
        out: list[dict] = []
        for be in self.backends:
            hits = self._tolerant(be, lambda be=be: be.search_cards(
                None, query, list_id=list_id, include_closed=include_closed,
                partial=partial, substring=substring))
            out.extend(c for c in hits if self._owns(c.get("idBoard", ""), be))
        q = _parse_query_terms(query)
        if out and q.sort:
            out = self._sorted(out, q.sort)
        return out

    def _sorted(self, cards: list[dict], sort: str) -> list[dict]:
        """`search_cards`' `sort:` applied across stores, by the same rules
        `LocalBackend.search_cards` applies within one: cards with no such date
        go last either way, and `created` reads through the per-board log
        indexes (merged here, since ids are unique across the stores whose
        boards this backend routes)."""
        key = _SORT_KEYS[sort]
        if sort == "created":
            merged: dict[str, str] = {}
            for be in self.backends:
                for bid in be.store.board_ids():
                    merged.update(be._created_index(bid))
            key = lambda c: card_created(c, merged)  # noqa: E731
        present = [c for c in cards if key(c)]
        missing = [c for c in cards if not key(c)]
        present.sort(key=key, reverse=sort in _SORT_DESCENDING)
        return present + missing

    def get_card(self, card_id: str) -> dict:
        return self._for_card(card_id).get_card(card_id)

    def get_my_cards(self) -> list[dict]:
        self._index_boards()
        out: list[dict] = []
        for be in self.backends:
            out.extend(c for c in self._tolerant(be, be.get_my_cards)
                       if self._owns(c.get("idBoard", ""), be))
        return out

    def create_card(self, list_id: str, name: str, desc: str | None = None,
                    due: str | None = None, labels: list[str] | None = None,
                    pos: str = "top") -> dict:
        return self._for_list(list_id).create_card(
            list_id, name, desc=desc, due=due, labels=labels, pos=pos)

    def move_card(self, card_id: str, list_id: str) -> dict:
        # Routed on the CARD: the destination list must be on the card's own
        # board anyway, so the owning store's "Destination list not found or
        # archived on this board" is the right answer for a cross-store move.
        return self._for_card(card_id).move_card(card_id, list_id)

    def archive_card(self, card_id: str) -> dict:
        return self._for_card(card_id).archive_card(card_id)

    def unarchive_card(self, card_id: str) -> dict:
        return self._for_card(card_id).unarchive_card(card_id)

    def update_card(self, card_id: str, **fields: Any) -> dict:
        return self._for_card(card_id).update_card(card_id, **fields)

    def grab_top_card(self, source_list_id: str,
                      dest_list_id: str) -> dict | None:
        # Still atomic: the whole claim runs under the owning store's lock, the
        # same as an unfederated grab. Two lists in two different stores is not a
        # grab at all — the store that owns the source raises for the dest.
        return self._for_list(source_list_id).grab_top_card(
            source_list_id, dest_list_id)

    # ── Comments ─────────────────────────────────────────────────────

    def add_comment(self, card_id: str, text: str) -> dict:
        return self._for_card(card_id).add_comment(card_id, text)

    def get_comments(self, card_id: str, limit: int = 10) -> list[dict]:
        return self._for_card(card_id).get_comments(card_id, limit=limit)

    def update_comment(self, action_id: str, text: str) -> dict:
        return self._for_comment(action_id).update_comment(action_id, text)

    def delete_comment(self, action_id: str) -> None:
        self._for_comment(action_id).delete_comment(action_id)

    # ── Labels ───────────────────────────────────────────────────────

    def get_labels(self, board_id: str) -> list[dict]:
        return self._for_board(board_id).get_labels(board_id)

    def create_label(self, board_id: str, name: str,
                     color: str | None = None) -> dict:
        return self._for_board(board_id).create_label(board_id, name, color=color)

    def update_label(self, label_id: str, **fields: Any) -> dict:
        return self._first_hit("Label", label_id,
                               lambda be: be.update_label(label_id, **fields))

    def delete_label(self, label_id: str) -> None:
        self._first_hit("Label", label_id, lambda be: be.delete_label(label_id))

    def add_label_to_card(self, card_id: str, label_id: str) -> None:
        self._for_card(card_id).add_label_to_card(card_id, label_id)

    def remove_label_from_card(self, card_id: str, label_id: str) -> None:
        self._for_card(card_id).remove_label_from_card(card_id, label_id)

    # ── Members ──────────────────────────────────────────────────────

    def get_members(self, board_id: str) -> list[dict]:
        return self._for_board(board_id).get_members(board_id)

    # ── Activity ─────────────────────────────────────────────────────

    def get_activity(self, board_id: str, limit: int = 10) -> list[dict]:
        return self._for_board(board_id).get_activity(board_id, limit=limit)

    def get_actions_since(self, board_id: str, since: str,
                          action_types: str | None = None,
                          page: int = 1000) -> list[dict]:
        return self._for_board(board_id).get_actions_since(
            board_id, since, action_types=action_types, page=page)

    # ── Checklists ───────────────────────────────────────────────────

    def get_checklists(self, card_id: str) -> list[dict]:
        return self._for_card(card_id).get_checklists(card_id)

    def create_checklist(self, card_id: str, name: str) -> dict:
        return self._for_card(card_id).create_checklist(card_id, name)

    def delete_checklist(self, checklist_id: str) -> None:
        self._for_checklist(checklist_id).delete_checklist(checklist_id)

    def rename_checklist(self, checklist_id: str, name: str) -> dict:
        return self._for_checklist(checklist_id).rename_checklist(
            checklist_id, name)

    def add_checkitem(self, checklist_id: str, name: str) -> dict:
        return self._for_checklist(checklist_id).add_checkitem(checklist_id, name)

    def delete_checkitem(self, checklist_id: str, item_id: str) -> None:
        self._for_checklist(checklist_id).delete_checkitem(checklist_id, item_id)

    def update_checkitem(self, card_id: str, item_id: str,
                         **fields: Any) -> dict:
        return self._for_card(card_id).update_checkitem(
            card_id, item_id, **fields)

    # ── Attachments ──────────────────────────────────────────────────

    def get_attachments(self, card_id: str) -> list[dict]:
        return self._for_card(card_id).get_attachments(card_id)

    def add_attachment_url(self, card_id: str, url: str,
                           name: str | None = None) -> dict:
        return self._for_card(card_id).add_attachment_url(card_id, url, name=name)

    def add_attachment_file(self, card_id: str, file_path: str,
                            name: str | None = None) -> dict:
        return self._for_card(card_id).add_attachment_file(
            card_id, file_path, name=name)

    def delete_attachment(self, card_id: str, attachment_id: str) -> None:
        self._for_card(card_id).delete_attachment(card_id, attachment_id)

    def download_attachment(self, url: str, dest: str,
                            authed: bool = True) -> None:
        """The one op addressed by neither a board nor an entity id: an uploaded
        blob's `url` is a path relative to *some* store root. Try each in order
        and take the first that produces the bytes; if none does, report the
        first store's error — every store gives the same answer for a remote or
        traversal url, so that message is the honest one."""
        first: SystemExit | None = None
        for be in self.backends:
            try:
                be.download_attachment(url, dest, authed=authed)
                return
            except SystemExit as e:
                if first is None:
                    first = e
        # `first` is always set here: __init__ refuses an empty root list, so the
        # loop ran at least once and every iteration either returned or raised.
        raise first  # type: ignore[misc]
