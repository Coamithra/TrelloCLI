"""LocalBackend — a self-hosted file store behind the Backend contract.

Boards, lists, and cards CRUD + move / pos / archive / unarchive / rename / desc
/ due (Phase 1), plus labels, checklists, comments, attachments, members,
`card mine`, and activity / updates reads (Phase 2) — returning the same
Trello-shaped dicts as TrelloBackend so every command and `fmt.py` work untouched
against `--backend local`. See DESIGN.md.

Label storage follows Trello's model: a card keeps `idLabels` (ids); the full
label dicts are resolved from `labels.json` at read time, so `label edit` /
`label delete` reflect on cards without rewriting every card. Comments,
checklists, and attachments live inline in the card JSON (one file per card keeps
Dropbox conflict scope tiny). The single-user model derives one local member from
the OS username; `card mine` therefore returns every open card.
"""

from __future__ import annotations

import functools
import getpass
import hashlib
import mimetypes
import re
import shlex
import shutil
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, TypeVar

from .base import Backend
from .store import (
    POS_STEP,
    LocalStore,
    atomic_write_json,
    even_positions,
    get_store_lock,
    needs_rebalance,
    new_id,
    now_iso,
    pos_below,
    read_json,
    read_json_tolerant,
    resolve_pos,
)

DEFAULT_LISTS = ("To Do", "Doing", "Done")

# Per-list persisted sort (the web "auto-sort" feature). "manual" keeps explicit
# positions (the default / classic behavior); the others re-sort existing cards
# and auto-place every card that lands in the list — on create, and on a move or
# unarchive that didn't name an explicit `pos`. Local-backend only — Trello has
# no native per-list sort field (see docs/local-store.md / DESIGN.md).
#
# "created" and "activity" are two different clocks and users mean both by
# "newest": `created-*` orders by when the card was made, `activity-*` by when it
# was last touched. The store only ever recorded the latter, so `newest`/`oldest`
# were really `activity-*`; they stay accepted forever as aliases (see
# _SORT_ALIASES) so stores and clients written before the split keep working.
LIST_SORTS = ("manual", "created-newest", "created-oldest",
              "activity-newest", "activity-oldest", "name")
DEFAULT_SORT = "manual"

# Pre-split spellings → their canonical equivalent. Accepted on write (persisted
# canonically) and normalized on read, so an old `lists.json` never has to be
# migrated.
_SORT_ALIASES = {"newest": "activity-newest", "oldest": "activity-oldest"}

# A Trello card id encodes its creation time in the first 8 hex chars (unix
# seconds); a local `store.new_id()` is random, so decoding one is meaningless.
# `_card_created` only decodes when the card carries Trello provenance, and only
# accepts a result inside this window — belt and braces against a random id that
# happens to look Trello-shaped.
_TRELLO_EPOCH_FLOOR = 1293840000  # 2011-01-01, before Trello existed


def normalize_sort(sort: Any) -> str:
    """A stored/requested sort value in its canonical spelling, or `manual` for
    anything unrecognized (a store written by a newer build, say) — an unknown
    sort must degrade to "leave the positions alone", never crash a read."""
    s = _SORT_ALIASES.get(str(sort or "").strip().lower(), str(sort or "").strip().lower())
    return s if s in LIST_SORTS else DEFAULT_SORT


def card_created(card: dict, created_index: dict[str, str] | None = None) -> str:
    """A card's creation time, ISO-8601, best-effort.

    Four steps, most authoritative first:

    1. `dateCreated`, stamped by `_new_card` and resolved once at import — so
       anything written since the field existed answers straight away.
    2. The Trello id's own encoded timestamp (first 8 hex chars), for a card with
       Trello provenance. The provenance gate — `shortLink`/`shortUrl`, which a
       locally-created card never has — is what makes the decode safe:
       `store.new_id()` is `secrets.token_hex(12)`, so a local id's leading hex
       is random and would decode to a plausible-looking but meaningless date.
    3. The board's `activity.log` `createCard` entry, via `created_index` (an
       id→date map; `LocalBackend._created_index` builds and memoizes one per
       board). This is what dates the pre-`dateCreated` cards the store actually
       holds: on a real 5-board store it covered 308 of the 308 cards steps 1-2
       can't answer.
    4. `dateLastActivity` — a last resort, not an estimate anyone should rely on:
       it moves every time the card is touched, so it reads as "created" when it
       means "last edited". With the log present it fires for no real card; it
       exists for the one case that removes the log, `local gc --trim-activity`,
       which can trim a `createCard` entry away.

    Everything after step 1 is resolved at READ time — no migration write, so no
    Dropbox churn."""
    created = card.get("dateCreated")
    if created:
        return str(created)
    if card.get("shortLink") or card.get("shortUrl"):
        try:
            stamp = int(str(card.get("id", ""))[:8], 16)
        except ValueError:
            stamp = 0
        # Bounded: a random id that sneaks past the provenance check (a fork
        # remints ids but keeps the source's stale shortLink) can't file a card
        # under 1974 or 2093.
        if _TRELLO_EPOCH_FLOOR <= stamp <= int(time.time()) + 86400:
            return datetime.fromtimestamp(
                stamp, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    if created_index:
        logged = created_index.get(str(card.get("id", "")))
        if logged:
            return str(logged)
    return card.get("dateLastActivity", "") or ""


def _is_auto_sort(sort: Any) -> bool:
    """True for a sort that actually orders cards — i.e. anything but `manual`
    (and anything unrecognized, which normalizes to it)."""
    return normalize_sort(sort) != DEFAULT_SORT


_F = TypeVar("_F", bound=Callable[..., Any])


def _locked(method: _F) -> _F:
    """Run a mutator under the backend's store lock, so its whole
    load→modify→save is serialized against other processes and threads — no
    concurrent writer can clobber it (lost update) or land a colliding `pos`.
    The lock is re-entrant, so mutators that delegate to other mutators
    (`archive_card` → `update_card`) just nest harmlessly."""
    @functools.wraps(method)
    def wrapper(self: "LocalBackend", *args: Any, **kwargs: Any) -> Any:
        with self._lock:
            return method(self, *args, **kwargs)
    return wrapper  # type: ignore[return-value]


# --- Search (mirrors Trello's native /1/search; see LocalBackend.search_cards) ---

# Word split for whole-word / prefix matching. Splitting on non-alphanumerics
# (underscore included) is what makes Trello's observed behaviour fall out: it
# matches `drop` inside `drag-drop`, and `trello` inside `trello_cli/__main__.py`.
_WORD_RE = re.compile(r"[\W_]+", re.UNICODE)

# A hit's context line is capped so one pathological description (or a pasted
# log in a comment) can't dump a screenful per result.
_MATCH_LINE_MAX = 160


# Trello's documented search operators, split by how they act on a card.
#
# Implemented here because the local store holds the data they need. The
# deliberate omissions, so nobody re-derives them:
#   has:cover, has:stickers — no such concept in the local store.
#   member:/@name — single-user store; every card is "mine" (see `card mine`).
#   is:starred — a board property, and web stars are localStorage-only.
# Anything not listed stays a literal text term, so a query is never rejected
# for using an operator we don't know.
#
# `created:` / `sort:created` used to be on that omission list — the store
# genuinely had no creation timestamp, and answering from a guess is worse than
# not answering. It has one now: `dateCreated` on every card written since the
# field shipped, and for older cards the backfill chain `card_created`
# documents — the Trello id's encoded timestamp for imported cards, else the
# board's `activity.log` `createCard` entry. Between them they answer for every
# card on a real store rather than most of one — the survey that justified
# building this (2026-07-29, the author's 5-board 553-card store, a snapshot and
# not a promise) found 245 cards answered by the field or the id, and the log
# accounted for all 308 that weren't. So the operator answers from a recorded
# creation time, not an inference.
#   The one exception, and the reason `created:` is a best-effort filter rather
#   than an exact one: `local gc --trim-activity` can trim `createCard` entries
#   away, and a pre-`dateCreated` local card whose entry is gone falls back to
#   `dateLastActivity` — i.e. it is filtered and sorted as though last-edited
#   meant created. That population is empty on an untrimmed store; nothing warns
#   when it isn't, which is the cost of the trim.
_FIELD_OPS = ("name", "description", "comment", "checklist")
_FILTER_OPS = ("list", "label", "board", "is", "has", "due", "edited", "created")
# key → the value to order a card by. Callables, not card keys, because
# `created` is `card_created`'s whole backfill chain rather than a stored field.
# A falsy result means "this card has no such date" and sorts last either way.
# `created`'s entry is the INDEX-FREE form: `search_cards` replaces it with a
# closure bound to the searched boards' log indexes, so editing this one alone
# would change nothing (it is still what decides `sort:created` is a valid key).
_SORT_KEYS: dict[str, Callable[[dict], Any]] = {
    "due": lambda c: c.get("due") or "",
    "edited": lambda c: c.get("dateLastActivity") or "",
    "created": card_created,
}
# Direction is per-key, matching Trello: `sort:edited` and `sort:created` are
# most-recent-first, while `sort:due` is soonest-due first.
_SORT_DESCENDING = frozenset({"edited", "created"})

# Match granularity as a per-term operator, symmetric with the whole-query
# --word/--partial/--substring flags: `scrollbar substring:crollba` mixes a
# strict term with a loose one. `substring:` (and per-term granularity generally)
# is local-only — Trello's index has no per-term knob at all, and no substring
# matching even query-wide — so TrelloBackend refuses these rather than
# quietly returning results for a query that meant something else.
_GRAN_OPS = ("word", "partial", "substring")

# Documented Trello operators with no local equivalent. They are kept as literal
# text (so the query narrows to nothing rather than silently widening) and the
# CLI hints about them; main._TRELLO_ONLY_OPS mirrors this list for that hint.
_TRELLO_ONLY_OPS = ("member",)

# Relative windows shared by `due:` and `edited:`.
_TIME_WINDOWS = {"day": 1, "week": 7, "month": 31}

# `description:` is the query spelling; `desc` is the card key / _card_fields tag.
_FIELD_OP_TO_FIELD = {"name": "name", "description": "desc",
                      "comment": "comment", "checklist": "checklist"}


class _Term:
    """One query term: the text, whether it's negated, which field it's scoped
    to (None = all), and its match granularity (None = the query default)."""

    __slots__ = ("text", "negated", "field", "gran")

    def __init__(self, text: str, negated: bool = False,
                 field: str | None = None, gran: str | None = None) -> None:
        self.text = text
        self.negated = negated
        self.field = field
        self.gran = gran


class _Query:
    """A parsed search query: text terms, filter operators, and a sort key."""

    def __init__(self) -> None:
        self.terms: list[_Term] = []
        # (op, value, negated)
        self.filters: list[tuple[str, str, bool]] = []
        self.sort: str | None = None
        # Trello-only operators the query used. They are ALSO kept as literal
        # terms (see _parse_query_terms), so this is purely a record of what was
        # seen; main.py detects the same set itself for its hint, since commands
        # don't reach into a backend.
        self.unsupported: list[str] = []

    def __bool__(self) -> bool:
        return bool(self.terms or self.filters)


def _split_query(query: str) -> list[str]:
    """Split a query into tokens, honouring quotes like Trello does.

    `list:"To Do"` has to survive as one token — this board's default columns are
    literally "To Do"/"Doing"/"Done", so a plain `.split()` turned the commonest
    possible scoped search into a silent empty result. Unbalanced quotes fall
    back to whitespace splitting rather than raising: a query is user text, and
    a stray quote should search, not crash."""
    try:
        return shlex.split(query)
    except ValueError:
        return query.split()


def _parse_query_terms(query: str) -> _Query:
    """Parse a query into terms, filters and a sort key.

    Whitespace-separated and AND-ed (as probed). `-foo` negates — Trello's
    documented `-` operator, and the one operator that behaved correctly when
    probed against the live API. `key:value` is an operator when `key` is one we
    implement; anything else stays literal text, so an unknown operator degrades
    to a text search instead of an error."""
    q = _Query()
    for raw in _split_query(query):
        negated = raw.startswith("-") and len(raw) > 1
        token = raw[1:] if negated else raw
        if not token:
            continue
        key, sep, value = token.partition(":")
        key = key.lower()
        if sep and value:
            if key in _FIELD_OPS:
                q.terms.append(_Term(value.lower(), negated,
                                     field=_FIELD_OP_TO_FIELD[key]))
                continue
            if key in _GRAN_OPS:
                q.terms.append(_Term(value.lower(), negated, gran=key))
                continue
            if key in _FILTER_OPS:
                q.filters.append((key, value.lower(), negated))
                continue
            if key == "sort":
                # `-sort:` is meaningless; drop the operator rather than
                # silently applying it as though it weren't negated.
                if value.lower() in _SORT_KEYS and not negated:
                    q.sort = value.lower()
                else:
                    q.unsupported.append(token)
                continue
            if key in _TRELLO_ONLY_OPS:
                # Recorded for the record AND kept as a literal term (falling
                # through below). Dropping it would silently WIDEN the result
                # set — the caller asked to narrow and would get more, which is
                # the one failure mode worse than returning nothing.
                q.unsupported.append(token)
        q.terms.append(_Term(token.lower(), negated))
    return q


def _parse_iso(raw: object) -> datetime | None:
    """A stored ISO timestamp as an aware UTC datetime, or None if absent or
    malformed (a hand-edited store shouldn't crash a search)."""
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _card_due_state(card: dict, value: str) -> bool:
    """`due:` — day/week/month, overdue, complete, incomplete.

    The window values are FORWARD-looking (now .. now+window), so they exclude
    already-overdue cards; `due:overdue` is the separate value for those. An
    undated card matches none of them."""
    if not card.get("due"):
        return False
    complete = bool(card.get("dueComplete"))
    if value == "complete":
        return complete
    if value == "incomplete":
        return not complete
    due = _parse_iso(card.get("due"))
    if due is None:
        return False
    now = datetime.now(timezone.utc)
    if value == "overdue":
        return due < now and not complete
    days = _TIME_WINDOWS.get(value)
    if days is None:
        return False
    return now <= due <= now + timedelta(days=days)


def _card_edited_within(card: dict, value: str) -> bool:
    """`edited:` — day/week/month, against `dateLastActivity`."""
    days = _TIME_WINDOWS.get(value)
    if days is None:
        return False
    edited = _parse_iso(card.get("dateLastActivity"))
    if edited is None:
        return False
    return edited >= datetime.now(timezone.utc) - timedelta(days=days)


def _card_created_within(card: dict, value: str,
                         created_index: dict[str, str] | None = None) -> bool:
    """`created:` — day/week/month, against `card_created` (see its backfill
    chain, and the trimmed-log caveat in the operator table above)."""
    days = _TIME_WINDOWS.get(value)
    if days is None:
        return False
    created = _parse_iso(card_created(card, created_index))
    if created is None:
        return False
    return created >= datetime.now(timezone.utc) - timedelta(days=days)


def _card_has(card: dict, value: str) -> bool:
    """`has:` — description / attachments / members.

    `cover` and `stickers` are valid Trello values with no local equivalent, so
    they match nothing here (the store has no such concept). They are NOT in
    _TRELLO_ONLY_OPS, which keys on the operator name, so no hint fires for
    them — see the operator table at the top of the module."""
    if value in ("description", "desc"):
        return bool((card.get("desc") or "").strip())
    if value in ("attachment", "attachments"):
        return bool(card.get("attachments"))
    if value in ("member", "members"):
        return bool(card.get("idMembers"))
    return False


def _card_matches_filter(card: dict, op: str, value: str, *,
                         list_names: dict, label_names: dict,
                         board: tuple[str, str],
                         created_index: dict[str, str] | None = None) -> bool:
    """Evaluate one filter operator against a stored card (before negation).

    `board` is the (id, name) of the board the card lives on — required rather
    than defaulted, because a missing name would make `board:` quietly match
    nothing instead of raising."""
    if op == "list":
        name = (list_names.get(card.get("idList")) or "").lower()
        return name == value or name.startswith(value)
    if op == "board":
        # Equality-or-prefix on the NAME, the `list:` rule — plus the id, since
        # every table prints ids and `board:<id>` is the spelling a caller who
        # copied one will reach for. Matching only the name would answer that
        # with a confident empty result.
        bid, name = board[0].lower(), board[1].lower()
        return (name == value or name.startswith(value)
                or bid == value or bid.startswith(value))
    if op == "label":
        names = [label_names.get(i, "").lower() for i in card.get("idLabels", [])]
        return any(n == value or n.startswith(value) for n in names if n)
    if op == "is":
        if value in ("archived", "closed"):
            return bool(card.get("closed"))
        if value == "open":
            return not card.get("closed")
        return False
    if op == "has":
        return _card_has(card, value)
    if op == "due":
        return _card_due_state(card, value)
    if op == "edited":
        return _card_edited_within(card, value)
    if op == "created":
        return _card_created_within(card, value, created_index)
    return False


def _term_in(term: str, text: str, gran: str) -> bool:
    """Does `term` match `text` at granularity `gran`?

    word      — the whole word, as Trello's index behaves by default
    partial   — a word *starting* with the term (Trello's `partial=true`)
    substring — anywhere, mid-word included (local-only; a word index can't)

    The TERM is tokenised too, not just the text: Trello splits both sides, so
    searching `drag-drop` finds a card containing "drag-drop". Comparing a raw
    term against split words would fail on every punctuated term — `file.py`,
    `foo_bar`, `trello_cli/__main__.py` — which look like exactly the strings
    someone pastes into a search."""
    low = text.lower()
    if gran == "substring":
        return term in low
    words = [w for w in _WORD_RE.split(low) if w]
    parts = [p for p in _WORD_RE.split(term) if p]
    if not parts:
        return False
    if gran == "partial":
        # Every part but the last must match whole; only the trailing fragment
        # is a prefix, so `drag-dro` matches "drag-drop" but `dr-drop` doesn't.
        *head, last = parts
        return any(
            words[i:i + len(head)] == head and words[i + len(head)].startswith(last)
            for i in range(len(words) - len(parts) + 1)
        )
    return any(words[i:i + len(parts)] == parts
               for i in range(len(words) - len(parts) + 1))


def _card_fields(card: dict) -> list[tuple[str, str]]:
    """The searchable (field, text) pairs of a stored card, in the order a hit
    should be reported. Reads the RAW stored card, so inline comments and
    checklists are still present (`_enrich_card` strips comments)."""
    fields = [("name", card.get("name") or ""), ("desc", card.get("desc") or "")]
    for comment in card.get("comments", []):
        fields.append(("comment", (comment.get("data") or {}).get("text") or ""))
    for checklist in card.get("checklists", []):
        fields.append(("checklist", checklist.get("name") or ""))
        for item in checklist.get("checkItems", []):
            fields.append(("checklist", item.get("name") or ""))
    return fields


def _match_card(card: dict, terms: list[_Term], default_gran: str) -> dict | None:
    """Match a stored card against parsed query terms (AND; `-term` negates).

    Returns None if it doesn't match. Otherwise a `_match` dict describing the
    first hit outside the name (`{"field": …, "line": …}`) for the CLI's context
    block, or `{}` for a name-only hit — a name hit is already visible in the
    table, so there is nothing extra to show."""
    fields = _card_fields(card)
    context: dict = {}
    for term in terms:
        gran = term.gran or default_gran
        scope = ([(f, t) for f, t in fields if f == term.field]
                 if term.field else fields)
        hit: tuple[str, str] | None = None
        for field, text in scope:
            if text and _term_in(term.text, text, gran):
                hit = (field, text)
                break
        if term.negated:
            if hit is not None:
                return None
            continue
        if hit is None:
            return None
        # Report the first non-name hit: that's the one the table doesn't show.
        if not context and hit[0] != "name":
            context = {"field": hit[0],
                       "line": _match_line(term.text, hit[1], gran)}
    return context


def _match_line(term: str, text: str, gran: str) -> str:
    """The single line of `text` containing `term`, trimmed and capped."""
    for line in text.splitlines():
        if _term_in(term, line, gran):
            stripped = line.strip()
            if len(stripped) > _MATCH_LINE_MAX:
                return stripped[:_MATCH_LINE_MAX - 1] + "…"
            return stripped
    return ""


def _as_bool(value: Any) -> bool:
    """Coerce a closed-flag (bool or Trello's 'true'/'false' string) to bool."""
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() == "true"


def _dir_size(path: Path) -> int:
    """Total size in bytes of every file under `path` (0 if it doesn't exist).
    A file that vanishes mid-scan (a concurrent gc / Dropbox sync) is skipped
    rather than raising."""
    if not path.exists():
        return 0
    total = 0
    for f in path.rglob("*"):
        try:
            if f.is_file():
                total += f.stat().st_size
        except OSError:
            continue
    return total


def _safe_component(name: str) -> str:
    """Sanitize a filename to a single safe path component: strip any directory
    parts and replace path-hostile characters, so an attachment's stored blob
    can never escape the card's own `attachments/<cardId>/` directory."""
    name = Path(name).name  # drop any directory components
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
    return name or "file"


class LocalChangesError(SystemExit):
    """`import_board` refused to overwrite a board that holds local work.

    `report` is `LocalBackend.local_changes`'s answer, so the `export` command
    can say exactly what would have been lost; the plain message is only a
    fallback for a caller that doesn't catch it."""

    def __init__(self, report: dict) -> None:
        super().__init__(
            "Refusing to overwrite a local board that has local changes "
            "(pass discard_local=True to import_board to replace it anyway)."
        )
        self.report = report


class LocalBackend(Backend):
    def __init__(self, root: str) -> None:
        self.store = LocalStore(root)
        # One lock per store root serializes every mutator across processes and
        # threads (see StoreLock). Shared per-path so two backends on the same
        # root in one process (e.g. export) don't self-collide. Reads stay
        # lock-free — atomic writes already give each file a consistent view.
        self._lock = get_store_lock(self.store.root / ".lock")
        # board id → {card id: ISO date} from the log's createCard entries; see
        # _created_index.
        self._created_indexes: dict[str, dict[str, str]] = {}

    # ── internal helpers ────────────────────────────────────────────

    def _created_index(self, board_id: str) -> dict[str, str]:
        """A board's `card id → creation date` map, from its `activity.log`
        `createCard` entries — step 3 of `card_created`'s backfill chain.

        Built once per board per backend instance and cached. Caching can't go
        stale in a way that matters: a card created after this was built carries
        its own `dateCreated`, so it never consults the index at all, and the
        entries it does hold are immutable history. Only the FIRST entry for an
        id counts — a re-imported board can log a second `createCard` for a card
        that already existed, and the earliest is the true one.

        Lock-free, like every read here; a partially-synced log just yields
        fewer entries (`read_activity` skips unparseable lines), which degrades
        to the `dateLastActivity` last resort rather than failing a search."""
        cached = self._created_indexes.get(board_id)
        if cached is not None:
            return cached
        index: dict[str, str] = {}
        for entry in self.store.read_activity(board_id):
            if entry.get("type") != "createCard":
                continue
            card_id = ((entry.get("data") or {}).get("card") or {}).get("id")
            date = entry.get("date")
            if card_id and date and card_id not in index:
                index[str(card_id)] = str(date)
        self._created_indexes[board_id] = index
        return index

    def _load_board(self, board_id: str) -> dict:
        board = read_json(self.store.board_file(board_id))
        if board is None:
            # Name the store: a "missing" board is usually a retargeted
            # local_root, and the path appears nowhere else in the output. No
            # provenance here — a LocalBackend can be built with an explicit
            # root (export, `local gc`), so only the caller knows who chose it.
            raise SystemExit(
                f"Board not found: {board_id} (in local store {self.store.root})"
            )
        return board

    def _load_lists(self, board_id: str) -> list[dict]:
        return read_json(self.store.lists_file(board_id), []) or []

    def _save_lists(self, board_id: str, lists: list[dict]) -> None:
        atomic_write_json(self.store.lists_file(board_id), lists)

    def _locate_list(self, list_id: str) -> tuple[str, dict]:
        for bid in self.store.board_ids():
            for lst in self._load_lists(bid):
                if lst["id"] == list_id:
                    return bid, lst
        raise SystemExit(f"List not found: {list_id}")

    def _locate_card(self, card_id: str) -> str:
        for bid in self.store.board_ids():
            if self.store.card_file(bid, card_id).exists():
                return bid
        raise SystemExit(f"Card not found: {card_id}")

    def _load_card(self, card_id: str) -> tuple[str, dict]:
        bid = self._locate_card(card_id)
        return bid, read_json(self.store.card_file(bid, card_id))

    def _save_card(self, board_id: str, card: dict) -> None:
        atomic_write_json(self.store.card_file(board_id, card["id"]), card)

    def _list_positions(self, board_id: str, list_id: str, exclude: str | None = None) -> list[float]:
        """Open cards' positions in a list (optionally excluding one card)."""
        return [
            c.get("pos", 0) for c in self.store.cards(board_id)
            if c.get("idList") == list_id and not c.get("closed") and c["id"] != exclude
        ]

    def _rebalance_cards(self, board_id: str, list_id: str) -> bool:
        """Respread the open cards of a list to even POS_STEP spacing when their
        positions have crept too close (see `needs_rebalance`). Preserves current
        order and rewrites only the cards whose `pos` actually changed, so a
        Dropbox-synced folder sees the minimum churn. Returns True if it
        rebalanced (so a caller holding a stale card dict knows to reload)."""
        open_cards = sorted(
            (c for c in self.store.cards(board_id)
             if c.get("idList") == list_id and not c.get("closed")),
            key=lambda c: c.get("pos", 0),
        )
        if not needs_rebalance([c.get("pos", 0) for c in open_cards]):
            return False
        for card, pos in zip(open_cards, even_positions(len(open_cards))):
            if card.get("pos", 0) != pos:
                card["pos"] = pos
                self._save_card(board_id, card)
        return True

    def _sort_key(self, sort: str, board_id: str) -> tuple[Callable[[dict], Any], bool]:
        """`(key, reverse)` for a non-manual list sort.

        `name` is case-insensitive alphabetical; `created-*` orders by
        `card_created`, `activity-*` by `dateLastActivity` (a just-touched card's
        is `now`, so it is the most recent — top for `*-newest`, bottom for
        `*-oldest`).

        `board_id` is what lets a `created-*` sort reach that board's log index,
        so a pre-`dateCreated` card is ordered by when it was really made rather
        than when it was last touched."""
        sort = normalize_sort(sort)
        if sort == "name":
            return lambda c: (c.get("name", "") or "").lower(), False
        if sort.startswith("created-"):
            index = self._created_index(board_id)
            key: Callable[[dict], Any] = lambda c: card_created(c, index)  # noqa: E731
        else:
            key = lambda c: c.get("dateLastActivity", "") or ""  # noqa: E731
        return key, sort.endswith("-newest")

    def _list_is_sorted(self, board_id: str, list_id: str, sort: str) -> bool:
        """True if the list's open cards are already in `sort` order when read in
        `pos` order — i.e. `_auto_place_pos` can midpoint safely without a
        resort first. Always True for `manual`/unknown."""
        if not _is_auto_sort(sort):
            return True
        by_pos = sorted(
            (c for c in self.store.cards(board_id)
             if c.get("idList") == list_id and not c.get("closed")),
            key=lambda c: c.get("pos", 0),
        )
        key, reverse = self._sort_key(sort, board_id)
        keys = [key(c) for c in by_pos]
        return keys == sorted(keys, reverse=reverse)

    def _resort_list_cards(self, board_id: str, list_id: str, sort: str) -> None:
        """Respread a list's open cards into the order its `sort` dictates,
        rewriting only the cards whose `pos` actually changes (minimal Dropbox
        churn). No-op for `manual`. Runs under the store lock via its caller."""
        if not _is_auto_sort(sort):
            return
        open_cards = [
            c for c in self.store.cards(board_id)
            if c.get("idList") == list_id and not c.get("closed")
        ]
        key, reverse = self._sort_key(sort, board_id)
        ordered = sorted(open_cards, key=key, reverse=reverse)
        for card, pos in zip(ordered, even_positions(len(ordered))):
            if card.get("pos") != pos:
                card["pos"] = pos
                self._save_card(board_id, card)

    def _auto_place_pos(self, board_id: str, list_id: str, sort: str,
                        new_card: dict) -> float:
        """The `pos` an arriving card should take to land in its sorted slot among
        the list's existing open cards: the float midpoint between the `pos` of
        the two cards it sorts between. Arriving = created here, moved in, or
        unarchived. Neighbours are found in *sort* order, not `pos` order, so it
        places correctly even if the list's `pos` order has drifted from its sort
        order (e.g. a CLI `card pos` reordered a sorted column without clearing
        its sort).

        The arriving card is excluded by id, since a re-move into the list it is
        already in would otherwise midpoint against its own stale position."""
        key, reverse = self._sort_key(sort, board_id)
        existing = [
            c for c in self.store.cards(board_id)
            if c.get("idList") == list_id and not c.get("closed")
            and c.get("id") != new_card.get("id")
        ]
        if not existing:
            return POS_STEP
        ordered = sorted(existing, key=key, reverse=reverse)
        nk = key(new_card)

        def sorts_before(a_key: Any, b_key: Any) -> bool:
            return a_key > b_key if reverse else a_key < b_key

        # Find the first existing card the new one sorts before; its sort-order
        # neighbour above (if any) is the other midpoint bound.
        for i, c in enumerate(ordered):
            if sorts_before(nk, key(c)):
                cp = c.get("pos", 0)
                if i == 0:  # lands at the top — go strictly below the current min
                    return pos_below(cp)
                return (ordered[i - 1].get("pos", 0) + cp) / 2
        # Sorts at/after every existing card — land below the current maximum.
        return max(c.get("pos", 0) for c in existing) + POS_STEP

    def _place_in_sorted_list(self, board_id: str, list_id: str, sort: str,
                              card: dict) -> float:
        """The `pos` for a card arriving in an auto-sorted list — created there,
        moved in, or unarchived. Respreads the list first if its `pos` order has
        drifted out of sort order, because `_auto_place_pos` midpoints against
        the existing `pos` values and only places correctly when the two agree.
        The normal path never drifts (every arrival is auto-placed), so the
        common case stays a single write — minimal Dropbox churn."""
        if not self._list_is_sorted(board_id, list_id, sort):
            self._resort_list_cards(board_id, list_id, sort)
        return self._auto_place_pos(board_id, list_id, sort, card)

    def _log(self, board_id: str, action_type: str, data: dict) -> None:
        user = self._local_user()
        self.store.append_activity(board_id, {
            "id": new_id(),
            "type": action_type,
            "date": now_iso(),
            "idMemberCreator": user["id"],
            "memberCreator": user,  # stamped at write time so synced logs attribute correctly
            "data": data,
        })

    def _local_user(self) -> dict:
        """The single local member, derived from the OS username. The id is a
        stable 24-hex hash so it looks like (and resolves like) a Trello id."""
        name = getpass.getuser() or "local"
        uid = hashlib.sha1(f"trello-cli-local:{name}".encode()).hexdigest()[:24]
        return {"id": uid, "username": name, "fullName": name}

    def _load_labels(self, board_id: str) -> list[dict]:
        return read_json(self.store.labels_file(board_id), []) or []

    def _save_labels(self, board_id: str, labels: list[dict]) -> None:
        atomic_write_json(self.store.labels_file(board_id), labels)

    def _enrich_card(self, board_id: str, card: dict,
                     labels_by_id: dict | None = None) -> dict:
        """Return a Trello-shaped copy of a stored card: resolve `idLabels` to
        full label dicts and drop the store-only `idLabels` / inline `comments`
        keys (comments are delivered as actions via get_comments). Pass
        `labels_by_id` (an id→label map) to enrich a whole board's cards off one
        `labels.json` read instead of re-reading it per card."""
        by_id = (labels_by_id if labels_by_id is not None
                 else {lb["id"]: lb for lb in self._load_labels(board_id)})
        out = dict(card)
        out["labels"] = [by_id[i] for i in card.get("idLabels", []) if i in by_id]
        out.pop("idLabels", None)
        # The count survives the strip, under Trello's own key for it, so a
        # listing can say a card has a thread without carrying the thread.
        out["badges"] = {"comments": len(card.get("comments") or [])}
        out.pop("comments", None)
        return out

    def _locate_comment(self, action_id: str) -> tuple[str, dict, dict]:
        """Find the (board_id, card, comment) holding an inline comment by id."""
        for bid in self.store.board_ids():
            for card in self.store.cards(bid):
                for c in card.get("comments", []):
                    if c["id"] == action_id:
                        return bid, card, c
        raise SystemExit(f"Comment not found: {action_id}")

    def _locate_checklist(self, checklist_id: str) -> tuple[str, dict, dict]:
        """Find the (board_id, card, checklist) holding a checklist by id."""
        for bid in self.store.board_ids():
            for card in self.store.cards(bid):
                for cl in card.get("checklists", []):
                    if cl["id"] == checklist_id:
                        return bid, card, cl
        raise SystemExit(f"Checklist not found: {checklist_id}")

    # ── Boards ───────────────────────────────────────────────────────

    def get_boards(self, include_closed: bool = False) -> list[dict]:
        out = []
        for bid in self.store.board_ids():
            b = read_json(self.store.board_file(bid))
            if b and (include_closed or not b.get("closed")):
                out.append({
                    "id": b["id"],
                    "name": b["name"],
                    "shortUrl": b.get("shortUrl", ""),
                    "closed": b.get("closed", False),
                })
        return out

    def get_board(self, board_id: str) -> dict:
        b = self._load_board(board_id)
        return {
            "id": b["id"],
            "name": b["name"],
            "shortUrl": b.get("shortUrl", ""),
            "desc": b.get("desc", ""),
        }

    def create_board(self, name: str, desc: str | None = None,
                     default_lists: bool = True) -> dict:
        bid = new_id()
        board = {"id": bid, "name": name, "desc": desc or "", "closed": False, "shortUrl": ""}
        atomic_write_json(self.store.board_file(bid), board)
        lists = []
        if default_lists:
            for i, lname in enumerate(DEFAULT_LISTS, start=1):
                lists.append({"id": new_id(), "name": lname, "pos": POS_STEP * i,
                              "closed": False, "sort": DEFAULT_SORT})
        self._save_lists(bid, lists)
        self._log(bid, "createBoard", {"board": {"id": bid, "name": name}})
        return {"id": bid, "name": name, "shortUrl": "", "desc": desc or ""}

    def update_board(self, board_id: str, name: str | None = None,
                     closed: bool | None = None) -> dict:
        """Rename and/or (un)archive a board. Archiving is a soft delete — it sets
        `closed: true` so the board drops out of `get_boards()` (unless asked for),
        but the folder and every file stay on disk, so `restore` (`closed: false`)
        brings it back intact. The hard delete is still `delete_board`."""
        board = self._load_board(board_id)
        if name is not None:
            board["name"] = name
        if closed is not None:
            board["closed"] = bool(closed)
        atomic_write_json(self.store.board_file(board_id), board)
        self._log(board_id, "updateBoard",
                  {"board": {"id": board_id, "name": board["name"],
                             "closed": board.get("closed", False)}})
        return {
            "id": board["id"],
            "name": board["name"],
            "shortUrl": board.get("shortUrl", ""),
            "desc": board.get("desc", ""),
            "closed": board.get("closed", False),
        }

    # ── Import (local-only; target of `trello export`) ───────────────

    def _to_store_card(self, board_id: str, card: dict) -> dict:
        """Map a source backend's Trello-shaped card to the on-disk store shape.

        Full `labels` collapse to `idLabels` (resolved back from labels.json on
        read); comments / checklists / attachments stay inline. Mirrors the field
        set `_new_card` writes so every read path (`_enrich_card`, commands) finds
        what it expects rather than `KeyError`-ing on a missing key."""
        label_ids = card.get("idLabels")
        if label_ids is None:
            label_ids = [lb["id"] for lb in card.get("labels", []) if lb.get("id")]
        return {
            "id": card["id"],
            "idBoard": board_id,
            "idList": card.get("idList", ""),
            "name": card.get("name", ""),
            "desc": card.get("desc", "") or "",
            "pos": card.get("pos", 0),
            "due": card.get("due"),
            "dueComplete": _as_bool(card.get("dueComplete", False)),
            "idLabels": list(label_ids),
            "idMembers": list(card.get("idMembers", [])),
            "checklists": card.get("checklists", []) or [],
            "attachments": card.get("attachments", []) or [],
            "comments": card.get("comments", []) or [],
            "closed": _as_bool(card.get("closed", False)),
            "shortUrl": card.get("shortUrl", ""),
            "shortLink": card.get("shortLink", ""),
            # Resolved once, here, rather than left to every read: an import is
            # the last moment a Trello-sourced card is guaranteed to still carry
            # the id its creation time is encoded in (a fork remints ids).
            #
            # Steps 1-2 of the chain only, deliberately: step 3 reads the
            # SOURCE board's activity.log, which an import can't see (the source
            # is a remote backend, and its log never crosses the wire). A
            # pre-`dateCreated` card from such a source therefore freezes the
            # step-4 fallback here, and step 1 wins on every later read — the
            # local log can't correct it either, since a card imported into this
            # store has no `createCard` entry in it.
            "dateCreated": card_created(card),
            "dateLastActivity": card.get("dateLastActivity") or now_iso(),
        }

    def local_changes(self, board_id: str, card_ids: set[str]) -> dict:
        """The local work that importing a snapshot holding exactly `card_ids`
        onto `board_id` would destroy. Read-only.

        The activity log is the record: every local card mutation logs the card's
        id, and every import logs `importBoard`. A card is local work if it was
        touched in the log after the board's last `importBoard` entry, and then it
        is either `localOnly` (not in the snapshot: the prune would delete it,
        with its comments, checklists and attachment blobs) or `modified` (in the
        snapshot: the source's version would overwrite it). A card that is
        missing from the snapshot but untouched since the last import was deleted
        at the source, and pruning it is what a mirror refresh is for.

        With no `importBoard` entry (a board made locally, or a log trimmed past
        its last import by `local gc --activity-keep`) nothing is known to have
        come from the source, so every card the snapshot lacks counts as
        `localOnly`, and every card the whole log touched as `modified`. A board
        that does not exist yet (a first export, or a fork's fresh id) has
        nothing to lose."""
        report: dict = {"board": None, "since": None,
                        "localOnly": [], "modified": []}
        board_file = self.store.board_file(board_id)
        if not board_file.exists():
            return report
        meta = read_json(board_file, {}) or {}
        report["board"] = {"id": board_id, "name": meta.get("name", "")}
        entries = self.store.read_activity(board_id)
        start = 0
        for i, entry in enumerate(entries):
            if entry.get("type") == "importBoard":
                start = i + 1
                report["since"] = entry.get("date")
        touched: set[str] = set()
        for entry in entries[start:]:
            card = (entry.get("data") or {}).get("card")
            if isinstance(card, dict) and card.get("id"):
                touched.add(card["id"])
        for card in self.store.cards(board_id):
            cid = card["id"]
            if cid not in card_ids:
                if report["since"] is None or cid in touched:
                    report["localOnly"].append({
                        "id": cid,
                        "name": card.get("name", ""),
                        "closed": _as_bool(card.get("closed", False)),
                        "comments": len(card.get("comments") or []),
                        "checkItems": sum(len(cl.get("checkItems") or [])
                                          for cl in card.get("checklists") or []),
                        "attachments": len(card.get("attachments") or []),
                    })
            elif cid in touched:
                report["modified"].append({"id": cid, "name": card.get("name", "")})
        for key in ("localOnly", "modified"):
            report[key].sort(key=lambda c: (c["name"].lower(), c["id"]))
        return report

    def import_board(self, board: dict, lists: list[dict], labels: list[dict],
                     cards: list[dict], *, board_id: str | None = None,
                     discard_local: bool = False) -> dict:
        """Write a board pulled from another backend into the local store.

        Local-only — not part of the `Backend` ABC; the `export` command targets
        the file store explicitly. Source ids are preserved (both backends use
        24-hex ids), so a re-export overwrites the same board in place and every
        cross-reference (label / comment / checklist id) stays valid. Stale card
        files from a prior export of this board — and the blob dirs of any cards
        dropped upstream — are pruned, so the result is a clean snapshot. Cards are
        written as-is: the `export` command downloads uploaded attachment blobs and
        rewrites their urls root-relative *before* calling this, so those local urls
        get persisted here. Returns counts for the caller to print.

        `board_id` overrides where the snapshot lands — `export --to local --fork`
        passes a fresh `new_id()` so the copy becomes a board in its own right
        instead of the source's mirror. Only the BOARD id changes here; list / card /
        label / comment / checklist ids are written as given (the `export` command
        re-ids them first, in `_fork_snapshot`), so the snapshot's internal
        cross-references keep resolving. Because the id is fresh there is
        nothing to overwrite or prune, and no future export will ever find this
        board again — the fork is permanently orphaned from its source. The caller
        must mint the id *before* downloading attachment blobs: the board id is a
        path component (`<root>/<bid>/attachments/<cardId>/`), so minting it here
        would strand every blob under the source id.

        Overwriting a board that has local work (see `local_changes`) raises
        `LocalChangesError` before anything is written, unless `discard_local`.
        The check runs here, under the store lock, so a write that lands between
        the `export` command's own early check and this call is still caught.
        The result's `discarded` counts what a `discard_local` import destroyed."""
        bid = board_id or board["id"]
        lost = self.local_changes(bid, {c["id"] for c in cards})
        if (lost["localOnly"] or lost["modified"]) and not discard_local:
            raise LocalChangesError(lost)
        # Preserve any local-only per-list `sort` set on a prior import of this
        # board — a Trello re-pull has no `sort` field and would otherwise reset
        # every column back to manual, silently losing local state.
        prev_sort = {l["id"]: l.get("sort", DEFAULT_SORT)
                     for l in self._load_lists(bid)}
        atomic_write_json(self.store.board_file(bid), {
            "id": bid,
            "name": board.get("name", ""),
            "desc": board.get("desc", "") or "",
            "closed": _as_bool(board.get("closed", False)),
            "shortUrl": board.get("shortUrl", ""),
        })
        self._save_lists(bid, [
            {
                "id": l["id"],
                "name": l.get("name", ""),
                "pos": l.get("pos", 0),
                "closed": _as_bool(l.get("closed", False)),
                # A local source carries its own `sort`; a source without one
                # (Trello) keeps this list's previously-imported sort, else manual.
                "sort": l.get("sort") or prev_sort.get(l["id"], DEFAULT_SORT),
            }
            for l in lists
        ])
        self._save_labels(bid, [
            {"id": lb["id"], "name": lb.get("name", ""), "color": lb.get("color", "")}
            for lb in labels
        ])
        kept: set[str] = set()
        n_comments = 0
        for card in cards:
            stored = self._to_store_card(bid, card)
            kept.add(stored["id"])
            n_comments += len(stored["comments"])
            self._save_card(bid, stored)
        cdir = self.store.cards_dir(bid)
        if cdir.exists():
            for p in cdir.glob("*.json"):
                if p.stem not in kept:
                    p.unlink()
        # Drop blob dirs for cards pruned above, so a deleted-upstream card doesn't
        # leave its downloaded attachments orphaned in the snapshot.
        adir = self.store.attachments_root(bid)
        if adir.exists():
            for d in adir.iterdir():
                if d.is_dir() and d.name not in kept:
                    shutil.rmtree(d, ignore_errors=True)
        self._log(bid, "importBoard",
                  {"board": {"id": bid, "name": board.get("name", "")}})
        return {
            "id": bid,
            "name": board.get("name", ""),
            "lists": len(lists),
            "labels": len(labels),
            "cards": len(cards),
            "comments": n_comments,
            "discarded": {"localOnly": len(lost["localOnly"]),
                          "modified": len(lost["modified"])},
        }

    # ── Lists ────────────────────────────────────────────────────────

    def get_lists(self, board_id: str) -> list[dict]:
        self._load_board(board_id)  # 404 if the board is missing
        lists = [l for l in self._load_lists(board_id) if not l.get("closed")]
        lists.sort(key=lambda l: l.get("pos", 0))
        for l in lists:
            # Pre-`sort` stores default to manual; a pre-split store's
            # `newest`/`oldest` is reported in its canonical `activity-*`
            # spelling, so the web's Sort-by menu can mark the right entry
            # without knowing the alias table.
            l["sort"] = normalize_sort(l.get("sort", DEFAULT_SORT))
        return lists

    def _rebalance_lists_inplace(self, lists: list[dict]) -> bool:
        """Respread open columns to even POS_STEP spacing in place when their
        positions have crept too close — same float-collapse guard as cards (see
        `needs_rebalance`). Mutates the given dicts; the caller saves once. Returns
        True if it respread, so a caller can signal that other columns moved too."""
        open_lists = sorted(
            (l for l in lists if not l.get("closed")),
            key=lambda l: l.get("pos", 0),
        )
        if not needs_rebalance([l.get("pos", 0) for l in open_lists]):
            return False
        for lst, pos in zip(open_lists, even_positions(len(open_lists))):
            lst["pos"] = pos
        return True

    def create_list(self, board_id: str, name: str, pos: str | None = None) -> dict:
        self._load_board(board_id)
        lists = self._load_lists(board_id)
        existing = [l["pos"] for l in lists if not l.get("closed")]
        new = {
            "id": new_id(),
            "name": name,
            "pos": resolve_pos(existing, pos if pos is not None else "top"),
            "closed": False,
            "sort": DEFAULT_SORT,
        }
        lists.append(new)
        self._rebalance_lists_inplace(lists)
        self._save_lists(board_id, lists)
        self._log(board_id, "createList", {"list": {"id": new["id"], "name": name}})
        return new

    def archive_list(self, list_id: str) -> dict:
        return self.update_list(list_id, closed=True)

    def update_list(self, list_id: str, **fields: Any) -> dict:
        board_id, _ = self._locate_list(list_id)
        lists = self._load_lists(board_id)
        target = next(l for l in lists if l["id"] == list_id)
        if "name" in fields:
            target["name"] = fields["name"]
        rebalanced = False
        if "pos" in fields:
            existing = [l.get("pos", 0) for l in lists if l["id"] != list_id and not l.get("closed")]
            target["pos"] = resolve_pos(existing, fields["pos"])
            rebalanced = self._rebalance_lists_inplace(lists)  # respread if the gap collapsed
        if "closed" in fields:
            target["closed"] = _as_bool(fields["closed"])
        resort_to = None
        if "sort" in fields:
            sort = str(fields["sort"]).strip().lower()
            sort = _SORT_ALIASES.get(sort, sort)  # accept the pre-split spellings
            if sort not in LIST_SORTS:
                raise SystemExit(
                    f"Invalid list sort: {fields['sort']!r}. "
                    f"Choose one of {', '.join(LIST_SORTS)}."
                )
            target["sort"] = sort
            resort_to = sort  # one-shot reorder of existing cards after the save
        self._save_lists(board_id, lists)
        # Persist the setting first, then re-sort existing cards into the new
        # order (a separate per-card save loop) so the column reflects the choice
        # immediately — future adds stay sorted via create_card's auto-place.
        if resort_to is not None:
            self._resort_list_cards(board_id, list_id, resort_to)
        log_list = {"id": list_id, "name": target["name"]}
        if "sort" in fields:
            log_list["sort"] = target["sort"]  # record the headline sort change
        self._log(board_id, "updateList", {"list": log_list})
        if rebalanced:
            # Transient signal, set after the save so it is never persisted: a
            # respread moved the *other* columns too, so the web client must
            # reload to refresh their now-stale data-pos. CLI callers ignore it.
            target = {**target, "rebalanced": True}
        return target

    def rename_list(self, list_id: str, name: str) -> dict:
        return self.update_list(list_id, name=name)

    # ── Cards ────────────────────────────────────────────────────────

    def _new_card(self, board_id: str, list_id: str, name: str, desc: str | None,
                  due: str | None, pos: Any, labels: list[str] | None = None) -> dict:
        existing = self._list_positions(board_id, list_id)
        return {
            "id": new_id(),
            "idBoard": board_id,
            "idList": list_id,
            "name": name,
            "desc": desc or "",
            "pos": resolve_pos(existing, pos),
            "due": due,
            "dueComplete": False,
            "idLabels": list(labels or []),
            "idMembers": [],
            "checklists": [],
            "attachments": [],
            "comments": [],
            "closed": False,
            "shortUrl": "",
            "shortLink": "",
            "dateCreated": now_iso(),
            "dateLastActivity": now_iso(),
        }

    def get_board_cards(self, board_id: str, card_filter: str = "visible") -> list[dict]:
        self._load_board(board_id)
        cards = self.store.cards(board_id)
        if card_filter == "visible":
            # A card whose list is archived is invisible on Trello (the whole
            # column is gone), so exclude it here too — otherwise it renders in
            # no column yet still shows up in board-card counts.
            open_lists = {l["id"] for l in self._load_lists(board_id)
                          if not l.get("closed")}
            cards = [c for c in cards
                     if not c.get("closed") and c.get("idList") in open_lists]
        elif card_filter == "closed":
            cards = [c for c in cards if c.get("closed")]
        cards.sort(key=lambda c: c.get("pos", 0))
        by_id = {lb["id"]: lb for lb in self._load_labels(board_id)}
        return [self._enrich_card(board_id, c, by_id) for c in cards]

    def search_cards(self, board_id: str | None, query: str, *,
                     list_id: str | None = None, include_closed: bool = False,
                     partial: bool = False,
                     substring: bool = False) -> list[dict]:
        """Find cards by text, mirroring Trello's native search.

        Deliberately an *approximation* of `GET /1/search`, not a reimplementation
        (see DESIGN.md). Duplicated because it has observable rules: the field
        coverage (name, desc, comments, checklist item names) and the match
        granularity (whole word by default, word prefix under `partial`). NOT
        duplicated because it is undocumented and unknowable from outside: the
        relevance ranking, stemming, and whatever fuzzy expansion makes Trello
        return cards that don't visibly contain the term. Results therefore keep
        board order (list, then pos), which beats a score a caller can't see.

        `substring` is the local store's own extension — mid-word matching, which
        a word index physically cannot do, so TrelloBackend refuses it.

        Each whitespace-separated term must match (AND, as probed); a term
        written `-foo` must NOT match. Trello's documented operators are honoured
        where the store holds the data for them — `name:`/`description:`/
        `comment:`/`checklist:` scope a term to one field, `list:`/`label:`/`is:`/
        `board:`/`has:`/`due:`/`edited:`/`created:` filter, `sort:` orders (by
        `due`, `edited` or `created`) — plus the
        local-only per-term granularity operators (`word:`/`partial:`/
        `substring:`). See the operator table above for what is deliberately NOT
        supported and why.

        `board_id=None` searches EVERY board in the store instead of one, in
        `store.board_ids()` order (sorted, so it's stable run to run) and board
        order within each. Archived boards join in only under `include_closed`,
        which is the same "show me the hidden things" the flag already means for
        cards — note the asymmetry with `is:archived`, which reaches archived
        CARDS without `include_closed` but never widens the set of BOARDS,
        because it is a filter over cards and boards are the enumeration. A
        `sort:` key still orders the whole merged result, not each board
        separately.

        Matched cards carry a transient `_match` key describing the hit (field +
        the matching line) for the CLI's context block. Set after the read, never
        persisted — same pattern as `rebalanced` in store.py.
        """
        q = _parse_query_terms(query)
        if not q:
            return []
        default_gran = ("substring" if substring
                        else "partial" if partial else "word")

        # (id, name) pairs, so `board:` costs no second read of board.json.
        if board_id is None:
            boards = [(b["id"], b.get("name", "")) for b in
                      self.get_boards(include_closed=include_closed)]
        else:
            boards = [(board_id, self._load_board(board_id).get("name", ""))]

        out: list[dict] = []
        for board in boards:
            out.extend(self._search_one_board(
                board, q, default_gran, list_id=list_id,
                include_closed=include_closed))

        # `out and` because sorting nothing is free but BUILDING the key isn't:
        # `created` reads every searched board's activity.log.
        if out and q.sort:
            key = _SORT_KEYS[q.sort]
            if q.sort == "created":
                # One index merged across every board searched, since the hits
                # are already merged by here. Ids are unique store-wide (a fork
                # remints every one, exactly so cross-board lookups can't
                # collide), so one flat map is safe.
                merged: dict[str, str] = {}
                for bid, _ in boards:
                    merged.update(self._created_index(bid))
                key = lambda c: card_created(c, merged)  # noqa: E731
            reverse = q.sort in _SORT_DESCENDING
            # Cards missing the sort field go last EITHER WAY, so `reverse`
            # can't float them to the top; sort the present ones separately.
            missing = [c for c in out if not key(c)]
            present = [c for c in out if key(c)]
            present.sort(key=key, reverse=reverse)
            out = present + missing
        return out

    def _search_one_board(self, board: tuple[str, str], q: "_Query",
                          default_gran: str, *, list_id: str | None,
                          include_closed: bool) -> list[dict]:
        """One board's hits for an already-parsed query, in board order (list,
        then pos). `board` is its (id, name) — the caller has both already, and
        re-reading board.json here would cost one extra read per board on a
        cross-board search. `search_cards` applies any `sort:` across every
        board's hits afterwards, so this never sorts by the query's key."""
        board_id = board[0]
        lists = self._load_lists(board_id)
        open_lists = {l["id"] for l in lists if not l.get("closed")}
        list_names = {l["id"]: l.get("name", "") for l in lists}
        order = {l["id"]: i for i, l in enumerate(lists)}
        labels = self._load_labels(board_id)
        by_id = {lb["id"]: lb for lb in labels}
        label_names = {lb["id"]: lb.get("name", "") for lb in labels}
        # Only paid for by a query that actually asks when a card was made.
        created_index = (self._created_index(board_id)
                         if any(op == "created" for op, _, _ in q.filters)
                         else None)

        # An explicit `is:archived`/`is:open` decides the CARD's closed state on
        # its own; otherwise --all (include_closed) does. A card in an ARCHIVED
        # COLUMN stays hidden either way unless --all — the whole column is gone
        # on Trello, so `is:open` must not resurrect it (get_board_cards excludes
        # those for the same reason).
        has_is_filter = any(op == "is" for op, _, _ in q.filters)

        hits: list[tuple[dict, dict]] = []
        for card in self.store.cards(board_id):
            if not include_closed:
                if card.get("idList") not in open_lists:
                    continue
                if card.get("closed") and not has_is_filter:
                    continue
            if list_id is not None and card.get("idList") != list_id:
                continue
            if not all(
                _card_matches_filter(card, op, value,
                                     list_names=list_names,
                                     label_names=label_names,
                                     board=board,
                                     created_index=created_index) != negated
                for op, value, negated in q.filters
            ):
                continue
            match = _match_card(card, q.terms, default_gran)
            if match is not None:
                hits.append((card, match))

        hits.sort(key=lambda h: (order.get(h[0].get("idList"), len(order)),
                                 h[0].get("pos", 0)))
        out = []
        for card, match in hits:
            enriched = self._enrich_card(board_id, card, by_id)
            if match:
                enriched["_match"] = match
            out.append(enriched)
        return out

    def get_cards_in_list(self, list_id: str) -> list[dict]:
        board_id, _ = self._locate_list(list_id)
        cards = [
            c for c in self.store.cards(board_id)
            if c.get("idList") == list_id and not c.get("closed")
        ]
        cards.sort(key=lambda c: c.get("pos", 0))
        by_id = {lb["id"]: lb for lb in self._load_labels(board_id)}
        return [self._enrich_card(board_id, c, by_id) for c in cards]

    def get_card(self, card_id: str) -> dict:
        board_id, card = self._load_card(card_id)
        return self._enrich_card(board_id, card)

    def get_my_cards(self) -> list[dict]:
        # Single-user store: every open card is "mine". get_my_cards has no board
        # scope (Trello's is cross-board), so gather from every local board.
        out = []
        for bid in self.store.board_ids():
            open_lists = {l["id"] for l in self._load_lists(bid)
                          if not l.get("closed")}
            by_id = {lb["id"]: lb for lb in self._load_labels(bid)}
            for c in self.store.cards(bid):
                # Skip archived cards and cards stranded in an archived list
                # (invisible on Trello, so not "mine" either).
                if not c.get("closed") and c.get("idList") in open_lists:
                    out.append(self._enrich_card(bid, c, by_id))
        out.sort(key=lambda c: c.get("dateLastActivity") or "", reverse=True)
        return out

    def create_card(self, list_id: str, name: str, desc: str | None = None,
                    due: str | None = None, labels: list[str] | None = None,
                    pos: str = "top") -> dict:
        board_id, lst = self._locate_list(list_id)
        card = self._new_card(board_id, list_id, name, desc, due, pos, labels)
        # Auto-place per the list's persisted sort, overriding the requested pos
        # so a sorted column stays sorted on every add (the feature that beats
        # Trello). Manual lists keep the requested pos.
        list_sort = normalize_sort(lst.get("sort", DEFAULT_SORT))
        if _is_auto_sort(list_sort):
            card["pos"] = self._place_in_sorted_list(board_id, list_id,
                                                     list_sort, card)
        self._save_card(board_id, card)
        if self._rebalance_cards(board_id, list_id):
            _, card = self._load_card(card["id"])
        self._log(board_id, "createCard",
                  {"card": {"id": card["id"], "name": name}, "list": {"id": list_id}})
        return self._enrich_card(board_id, card)

    def move_card(self, card_id: str, list_id: str) -> dict:
        return self.update_card(card_id, idList=list_id)

    def grab_top_card(self, source_list_id: str,
                      dest_list_id: str) -> dict | None:
        # Runs under the store lock (it's in _MUTATORS), so reading the source
        # list's top card and moving it out is one atomic step: a second racing
        # caller blocks until we're done, then sees the card already gone and
        # grabs the next one. No two callers can claim the same card. This is the
        # native version of CONTRIBUTING.md's claim handshake — no comment dance.
        cards = self.get_cards_in_list(source_list_id)  # open, pos-sorted
        if not cards:
            return None
        return self.move_card(cards[0]["id"], dest_list_id)

    def archive_card(self, card_id: str) -> dict:
        return self.update_card(card_id, closed=True)

    def unarchive_card(self, card_id: str) -> dict:
        # Re-derive a fresh bottom pos: the stored pos is stale (the list may have
        # rebalanced while the card was archived) and could now exactly equal a
        # sibling's, making order ambiguous. Land it at the bottom of its list —
        # unless the list auto-sorts, in which case update_card places it in its
        # sorted slot and an explicit `pos` here would override that.
        board_id, card = self._load_card(card_id)
        lst = next((l for l in self._load_lists(board_id)
                    if l["id"] == card.get("idList")), None)
        if _is_auto_sort((lst or {}).get("sort")):
            return self.update_card(card_id, closed=False)
        return self.update_card(card_id, closed=False, pos="bottom")

    def update_card(self, card_id: str, **fields: Any) -> dict:
        board_id, card = self._load_card(card_id)
        if "name" in fields:
            card["name"] = fields["name"]
        if "desc" in fields:
            card["desc"] = fields["desc"] or ""
        if "due" in fields:
            card["due"] = fields["due"] or None  # "" clears the due date
        if "dueComplete" in fields:
            card["dueComplete"] = _as_bool(fields["dueComplete"])
        # Stamped before placement, not after: an `activity-*` sort orders by this
        # value, so the card has to carry the fresh one to land in the right slot.
        card["dateLastActivity"] = now_iso()
        pos_touched = False
        if "idList" in fields:
            # The destination must be a real, open list on THIS card's board —
            # `_list_positions` returns [] for an unknown/foreign/archived id, so
            # without this guard the card would save with an idList that maps to
            # no column: invisible yet still counted. Fail cleanly instead.
            dest = next((l for l in self._load_lists(board_id)
                         if l["id"] == fields["idList"]), None)
            if dest is None or dest.get("closed"):
                raise SystemExit(
                    f"Destination list not found or archived on this board: "
                    f"{fields['idList']}"
                )
            card["idList"] = fields["idList"]
            # Land at the bottom of the destination list; reorder with `card pos`.
            # (An auto-sorted destination overrides this below.)
            existing = self._list_positions(board_id, card["idList"], exclude=card_id)
            card["pos"] = resolve_pos(existing, "bottom")
            pos_touched = True
        if "pos" in fields:
            existing = self._list_positions(board_id, card["idList"], exclude=card_id)
            card["pos"] = resolve_pos(existing, fields["pos"])
            pos_touched = True
        if "closed" in fields:
            card["closed"] = _as_bool(fields["closed"])
        # Honour the destination list's persisted sort for a card ARRIVING in it —
        # moved in, or unarchived back into it. Without this a "newest first" Done
        # column still took every moved card at the bottom, since only create_card
        # consulted the sort.
        #
        # An explicit `pos` wins: the web drag sends {idList, pos} and the card
        # must land where the user dropped it (that drop clears the column's sort
        # straight after). A bare `pos` change is likewise left alone — a hand
        # reorder inside a sorted list drifts it, and the next arrival respreads.
        arriving = "idList" in fields or ("closed" in fields and not card["closed"])
        if arriving and "pos" not in fields and not card["closed"]:
            dest = next((l for l in self._load_lists(board_id)
                         if l["id"] == card["idList"]), None)
            dest_sort = normalize_sort((dest or {}).get("sort"))
            if _is_auto_sort(dest_sort):
                card["pos"] = self._place_in_sorted_list(
                    board_id, card["idList"], dest_sort, card)
                pos_touched = True
        self._save_card(board_id, card)
        # A reorder can squeeze the gap below the float-collapse floor; respread
        # the destination list and reload so the returned `pos` is the new one.
        rebalanced = pos_touched and not card.get("closed") \
            and self._rebalance_cards(board_id, card["idList"])
        if rebalanced:
            _, card = self._load_card(card_id)
        self._log(board_id, "updateCard", {"card": {"id": card_id, "name": card["name"]}})
        out = self._enrich_card(board_id, card)
        if rebalanced:
            # Transient signal, re-attached AFTER enrichment so it is never
            # persisted: the respread rewrote the *other* cards' pos too, so the
            # web client must reload to refresh their now-stale data-pos. CLI
            # callers ignore it.
            out = {**out, "rebalanced": True}
        return out

    # ── Comments (inline in the card JSON, action-shaped) ────────────

    def _comment_action(self, card: dict, text: str) -> dict:
        user = self._local_user()
        return {
            "id": new_id(),
            "type": "commentCard",
            "date": now_iso(),
            "idMemberCreator": user["id"],
            "memberCreator": user,
            "data": {"text": text, "card": {"id": card["id"], "name": card["name"]}},
        }

    def add_comment(self, card_id: str, text: str) -> dict:
        board_id, card = self._load_card(card_id)
        action = self._comment_action(card, text)
        card.setdefault("comments", []).append(action)
        card["dateLastActivity"] = now_iso()
        self._save_card(board_id, card)
        self._log(board_id, "commentCard",
                  {"text": text, "card": {"id": card_id, "name": card["name"]}})
        return action

    def get_comments(self, card_id: str, limit: int = 10) -> list[dict]:
        _, card = self._load_card(card_id)
        comments = sorted(card.get("comments", []),
                          key=lambda c: c.get("date", ""), reverse=True)
        return comments[:limit]

    def update_comment(self, action_id: str, text: str) -> dict:
        board_id, card, comment = self._locate_comment(action_id)
        comment.setdefault("data", {})["text"] = text
        card["dateLastActivity"] = now_iso()
        self._save_card(board_id, card)
        self._log(board_id, "updateComment",
                  {"text": text, "card": {"id": card["id"], "name": card["name"]}})
        return comment

    def delete_comment(self, action_id: str) -> None:
        board_id, card, _ = self._locate_comment(action_id)
        card["comments"] = [c for c in card["comments"] if c["id"] != action_id]
        card["dateLastActivity"] = now_iso()
        self._save_card(board_id, card)
        self._log(board_id, "deleteComment",
                  {"card": {"id": card["id"], "name": card["name"]}})

    # ── Labels (labels.json; cards reference them by id in idLabels) ──

    def get_labels(self, board_id: str) -> list[dict]:
        self._load_board(board_id)
        return self._load_labels(board_id)

    def create_label(self, board_id: str, name: str, color: str | None = None) -> dict:
        self._load_board(board_id)
        labels = self._load_labels(board_id)
        label = {"id": new_id(), "name": name, "color": color or ""}
        labels.append(label)
        self._save_labels(board_id, labels)
        self._log(board_id, "createLabel", {"label": {"id": label["id"], "name": name}})
        return label

    def update_label(self, label_id: str, **fields: Any) -> dict:
        for bid in self.store.board_ids():
            labels = self._load_labels(bid)
            target = next((lb for lb in labels if lb["id"] == label_id), None)
            if target is None:
                continue
            if "name" in fields:
                target["name"] = fields["name"]
            if "color" in fields:
                target["color"] = fields["color"] or ""
            self._save_labels(bid, labels)
            self._log(bid, "updateLabel",
                      {"label": {"id": label_id, "name": target["name"]}})
            return target
        raise SystemExit(f"Label not found: {label_id}")

    def delete_label(self, label_id: str) -> None:
        for bid in self.store.board_ids():
            labels = self._load_labels(bid)
            if not any(lb["id"] == label_id for lb in labels):
                continue
            self._save_labels(bid, [lb for lb in labels if lb["id"] != label_id])
            # Drop the now-dangling id from every card that referenced it.
            for card in self.store.cards(bid):
                if label_id in card.get("idLabels", []):
                    card["idLabels"] = [i for i in card["idLabels"] if i != label_id]
                    self._save_card(bid, card)
            self._log(bid, "deleteLabel", {"label": {"id": label_id}})
            return
        raise SystemExit(f"Label not found: {label_id}")

    def add_label_to_card(self, card_id: str, label_id: str) -> None:
        board_id, card = self._load_card(card_id)
        ids = card.setdefault("idLabels", [])
        if label_id not in ids:
            ids.append(label_id)
            self._save_card(board_id, card)
            self._log(board_id, "addLabelToCard",
                      {"card": {"id": card_id, "name": card["name"]},
                       "label": {"id": label_id}})

    def remove_label_from_card(self, card_id: str, label_id: str) -> None:
        board_id, card = self._load_card(card_id)
        if label_id in card.get("idLabels", []):
            card["idLabels"] = [i for i in card["idLabels"] if i != label_id]
            card["dateLastActivity"] = now_iso()
            self._save_card(board_id, card)
            self._log(board_id, "removeLabelFromCard",
                      {"card": {"id": card_id, "name": card["name"]},
                       "label": {"id": label_id}})

    # ── Members (single local user from the OS username) ─────────────

    def get_members(self, board_id: str) -> list[dict]:
        self._load_board(board_id)
        return [self._local_user()]

    # ── Activity / updates (read the append-only JSONL log) ──────────

    @staticmethod
    def _parse_iso(value: str) -> datetime | None:
        try:
            # fromisoformat only learned to parse a trailing "Z" in 3.11; the
            # project supports 3.10, so normalize it first.
            if isinstance(value, str) and value.endswith("Z"):
                value = value[:-1] + "+00:00"
            return datetime.fromisoformat(value)
        except (ValueError, TypeError):
            return None

    def get_activity(self, board_id: str, limit: int = 10) -> list[dict]:
        self._load_board(board_id)
        actions = self.store.read_activity(board_id)
        # Entries carry the `memberCreator` stamped at write time; a legacy/foreign
        # entry that lacks one is left as-is (render-side falls back to "?") rather
        # than mis-attributed to whoever happens to run this command.
        actions.reverse()  # log is oldest-first; show newest first
        return actions[:limit]

    def get_actions_since(self, board_id: str, since: str,
                          action_types: str | None = None,
                          page: int = 1000) -> list[dict]:
        self._load_board(board_id)
        wanted = set(action_types.split(",")) if action_types else None
        cutoff = self._parse_iso(since)
        out = []
        for a in self.store.read_activity(board_id):
            if wanted is not None and a.get("type") not in wanted:
                continue
            when = self._parse_iso(a.get("date", ""))
            if cutoff is not None and when is not None:
                try:
                    if when < cutoff:
                        continue
                except TypeError:  # naive/aware mismatch — keep rather than drop
                    pass
            out.append(a)
        out.reverse()  # newest first
        return out

    # ── Checklists (inline in the card JSON) ─────────────────────────

    def get_checklists(self, card_id: str) -> list[dict]:
        _, card = self._load_card(card_id)
        return card.get("checklists", [])

    def create_checklist(self, card_id: str, name: str) -> dict:
        board_id, card = self._load_card(card_id)
        checklists = card.setdefault("checklists", [])
        cl = {
            "id": new_id(),
            "idCard": card_id,
            "name": name,
            "pos": POS_STEP * (len(checklists) + 1),
            "checkItems": [],
        }
        checklists.append(cl)
        self._save_card(board_id, card)
        self._log(board_id, "addChecklistToCard",
                  {"card": {"id": card_id, "name": card["name"]},
                   "checklist": {"id": cl["id"], "name": name}})
        return cl

    def delete_checklist(self, checklist_id: str) -> None:
        board_id, card, _ = self._locate_checklist(checklist_id)
        card["checklists"] = [cl for cl in card["checklists"] if cl["id"] != checklist_id]
        card["dateLastActivity"] = now_iso()
        self._save_card(board_id, card)
        self._log(board_id, "removeChecklistFromCard",
                  {"card": {"id": card["id"], "name": card["name"]},
                   "checklist": {"id": checklist_id}})

    def rename_checklist(self, checklist_id: str, name: str) -> dict:
        board_id, card, cl = self._locate_checklist(checklist_id)
        cl["name"] = name
        card["dateLastActivity"] = now_iso()
        self._save_card(board_id, card)
        self._log(board_id, "updateChecklist",
                  {"card": {"id": card["id"], "name": card["name"]},
                   "checklist": {"id": checklist_id, "name": name}})
        return cl

    def add_checkitem(self, checklist_id: str, name: str) -> dict:
        board_id, card, cl = self._locate_checklist(checklist_id)
        items = cl.setdefault("checkItems", [])
        item = {
            "id": new_id(),
            "idChecklist": checklist_id,
            "name": name,
            "state": "incomplete",
            "pos": POS_STEP * (len(items) + 1),
        }
        items.append(item)
        card["dateLastActivity"] = now_iso()
        self._save_card(board_id, card)
        self._log(board_id, "createCheckItem",
                  {"card": {"id": card["id"], "name": card["name"]},
                   "checkItem": {"id": item["id"], "name": name}})
        return item

    def delete_checkitem(self, checklist_id: str, item_id: str) -> None:
        board_id, card, cl = self._locate_checklist(checklist_id)
        cl["checkItems"] = [it for it in cl.get("checkItems", []) if it["id"] != item_id]
        card["dateLastActivity"] = now_iso()
        self._save_card(board_id, card)
        self._log(board_id, "deleteCheckItem",
                  {"card": {"id": card["id"], "name": card["name"]},
                   "checkItem": {"id": item_id}})

    def update_checkitem(self, card_id: str, item_id: str, **fields: Any) -> dict:
        board_id, card = self._load_card(card_id)
        for cl in card.get("checklists", []):
            for it in cl.get("checkItems", []):
                if it["id"] == item_id:
                    if "name" in fields:
                        it["name"] = fields["name"]
                    if "state" in fields:
                        it["state"] = fields["state"]
                    card["dateLastActivity"] = now_iso()
                    self._save_card(board_id, card)
                    self._log(board_id, "updateCheckItemStateOnCard",
                              {"card": {"id": card["id"], "name": card["name"]},
                               "checkItem": {"id": item_id,
                                             "state": it.get("state", "")}})
                    return it
        raise SystemExit(f"Check item not found: {item_id}")

    # ── Attachments (inline metadata; uploaded blobs under attachments/) ──

    def _blob_path(self, url: str) -> Path:
        """Resolved absolute path of an uploaded blob, **guaranteed to stay under
        the store root**. New stores keep `url` relative to the root (so the folder
        is portable across machines / Dropbox); older stores may carry an absolute
        path. Either way the resolved path must be inside the store — a card JSON is
        untrusted input (Dropbox-shared, or written by `import_board`), so a `url`
        of `../../etc/hostname` (or an absolute path elsewhere) must not let a
        consumer (the web `/raw` read, `delete_attachment`, `gc`) reach outside the
        store. On violation raise SystemExit; every consumer inherits the check."""
        root = self.store.root.resolve()
        p = Path(url)
        dest = (p if p.is_absolute() else root / p).resolve()
        if dest != root and root not in dest.parents:
            raise SystemExit(
                f"Refusing attachment path outside the store: {url!r}"
            )
        return dest

    def get_attachments(self, card_id: str) -> list[dict]:
        _, card = self._load_card(card_id)
        return card.get("attachments", [])

    def _add_attachment(self, card_id: str, att: dict) -> dict:
        board_id, card = self._load_card(card_id)
        card.setdefault("attachments", []).append(att)
        card["dateLastActivity"] = now_iso()
        self._save_card(board_id, card)
        self._log(board_id, "addAttachmentToCard",
                  {"card": {"id": card_id, "name": card["name"]},
                   "attachment": {"id": att["id"], "name": att.get("name")}})
        return att

    def add_attachment_url(self, card_id: str, url: str, name: str | None = None) -> dict:
        return self._add_attachment(card_id, {
            "id": new_id(),
            "name": name or url,
            "url": url,
            "mimeType": "",
            "bytes": None,
            "isUpload": False,
            "date": now_iso(),
        })

    def add_attachment_file(self, card_id: str, file_path: str,
                            name: str | None = None) -> dict:
        board_id = self._locate_card(card_id)
        src = Path(file_path)
        if not src.is_file():
            raise SystemExit(f"File not found: {file_path}")
        att_id = new_id()
        dest_dir = self.store.attachments_dir(board_id, card_id)
        dest_dir.mkdir(parents=True, exist_ok=True)
        # Sanitize the filename to a single safe component so the blob is pinned to
        # the card's own attachments dir (no traversal via a crafted source name).
        dest = dest_dir / f"{att_id}-{_safe_component(src.name)}"
        shutil.copyfile(src, dest)
        return self._add_attachment(card_id, {
            "id": att_id,
            "name": name or src.name,
            "url": dest.relative_to(self.store.root).as_posix(),  # portable, root-relative
            "mimeType": mimetypes.guess_type(src.name)[0] or "",
            "bytes": dest.stat().st_size,
            "isUpload": True,
            "date": now_iso(),
        })

    def delete_attachment(self, card_id: str, attachment_id: str) -> None:
        board_id, card = self._load_card(card_id)
        removed = None
        keep = []
        for a in card.get("attachments", []):
            if a["id"] == attachment_id:
                removed = a
            else:
                keep.append(a)
        if removed is None:
            raise SystemExit(f"Attachment not found: {attachment_id}")
        # Resolve the blob path *before* mutating the card, so a traversal url
        # (`_blob_path` raises) refuses the whole delete rather than leaving the
        # metadata half-removed. A remote url on an isUpload attachment has no
        # local blob to remove — skip it.
        blob = None
        if removed.get("isUpload"):
            url = removed.get("url", "")
            if not url.lower().startswith(("http://", "https://")):
                blob = self._blob_path(url)
        card["attachments"] = keep
        card["dateLastActivity"] = now_iso()
        self._save_card(board_id, card)
        self._log(board_id, "deleteAttachmentFromCard",
                  {"card": {"id": card_id, "name": card["name"]},
                   "attachment": {"id": attachment_id}})
        if blob is not None:
            try:
                if blob.is_file():
                    blob.unlink()
                blob.parent.rmdir()  # drop the card's attachment dir if now empty
            except OSError:
                pass

    def download_attachment(self, url: str, dest: str, authed: bool = True) -> None:
        """Fetch an external URL attachment over http, or copy an uploaded blob
        (its `url` is a root-relative path under the store) to `dest`.

        `authed` doubles as the "this is an uploaded attachment" signal: the web
        `/raw` route and the CLI pass `authed=att.isUpload`. An *upload* whose
        stored url is remote http (e.g. left behind by `export --to local
        --no-attachments`) is NOT fetched server-side — the local store has no
        OAuth and must never fetch an arbitrary URL on a caller's behalf; raise a
        clean SystemExit so the web `/raw` route 404s. Genuine external URL
        attachments (`authed` False) are still fetched for the CLI view/open."""
        if url.lower().startswith(("http://", "https://")):
            if authed:
                raise SystemExit(
                    "attachment blob is not stored locally; re-export with "
                    "attachments to fetch it"
                )
            import httpx

            with httpx.stream("GET", url, timeout=60, follow_redirects=True) as r:
                r.raise_for_status()
                with open(dest, "wb") as fh:
                    for chunk in r.iter_bytes():
                        fh.write(chunk)
            return
        src = self._blob_path(url)  # containment-checked; raises on a traversal url
        if src.is_file():
            shutil.copyfile(src, dest)
            return
        raise SystemExit(f"Cannot download attachment (no local blob or URL): {url}")

    # ── Maintenance (local-only; not on the Backend ABC) ─────────────

    def _gc_board_attachments(self, board_id: str, apply: bool,
                              orphan_dirs: list[str], orphan_files: list[str]) -> int:
        """Find (and, if `apply`, delete) orphaned attachment data on one board:
        whole `attachments/<cardId>/` dirs whose card is gone, plus blob files a
        live card no longer references. Appends absolute paths to the given lists
        and returns bytes reclaimed; prunes emptied dirs when `apply`."""
        aroot = self.store.attachments_root(board_id)
        if not aroot.is_dir():
            return 0
        freed = 0
        for cdir in sorted(aroot.iterdir()):
            if not cdir.is_dir():
                continue
            # Orphan = the card *file* is gone. Keyed on file existence, not a
            # loaded-cards set, so a present-but-unreadable card (empty/partial
            # sync, a `{}`/`null` conflict copy) never gets its blobs wiped.
            if not self.store.card_file(board_id, cdir.name).exists():
                freed += _dir_size(cdir)
                orphan_dirs.append(str(cdir))
                if apply:
                    shutil.rmtree(cdir, ignore_errors=True)
                continue
            # Tolerant read: a present-but-unreadable card (empty/partial sync,
            # a `{}`/`null` conflict copy) must not abort the sweep mid-way after
            # some dirs are already deleted — skip it and keep its blobs.
            card = read_json_tolerant(self.store.card_file(board_id, cdir.name))
            if not card:  # file exists but unreadable/empty — don't risk its blobs
                continue
            referenced = set()
            for a in card.get("attachments", []):
                if not a.get("isUpload"):
                    continue
                try:
                    referenced.add(self._blob_path(a.get("url", "")).name)
                except SystemExit:
                    # A traversal/remote url has no legit in-store blob to keep;
                    # don't let it crash the sweep.
                    continue
            for f in sorted(cdir.iterdir()):
                if f.is_file() and f.name not in referenced:
                    freed += f.stat().st_size
                    orphan_files.append(str(f))
                    if apply:
                        f.unlink(missing_ok=True)
            if apply and not any(cdir.iterdir()):
                cdir.rmdir()
        if apply and aroot.is_dir() and not any(aroot.iterdir()):
            aroot.rmdir()
        return freed

    def _gc_board_tmp(self, board_id: str, apply: bool,
                      orphan_files: list[str]) -> int:
        """Find (and, if `apply`, delete) stray `.<name>.<hex>.tmp` files under a
        board — atomic-write temp files a hard crash left behind before its
        `os.replace` (the normal path cleans them up itself). Returns bytes freed."""
        bdir = self.store.board_dir(board_id)
        if not bdir.is_dir():
            return 0
        freed = 0
        for f in sorted(bdir.rglob(".*.tmp")):
            if not f.is_file():
                continue
            try:
                freed += f.stat().st_size
            except OSError:
                continue
            orphan_files.append(str(f))
            if apply:
                f.unlink(missing_ok=True)
        return freed

    def gc(self, board_id: str | None = None, apply: bool = False,
           activity_keep: int | None = None) -> dict:
        """Sweep stale data from the store; report what is (or would be) removed,
        deleting only when `apply`. Cleans orphaned attachment blob dirs (no
        owning card), orphaned blob files (not referenced by a live card's
        attachment metadata), resulting empty dirs, and stray `.*.tmp` atomic-write
        leftovers from a hard crash; trims each board's
        activity.log to its newest `activity_keep` lines when that is given.
        Scoped to `board_id` if set, else every board. Local-only."""
        if board_id is not None:
            self._load_board(board_id)  # 404 if missing
            boards = [board_id]
        else:
            boards = self.store.board_ids()
        orphan_dirs: list[str] = []
        orphan_files: list[str] = []
        freed = 0
        activity_trimmed = 0
        for bid in boards:
            freed += self._gc_board_attachments(bid, apply, orphan_dirs, orphan_files)
            freed += self._gc_board_tmp(bid, apply, orphan_files)
            if activity_keep is not None:
                drop = max(0, self.store.activity_line_count(bid) - activity_keep)
                activity_trimmed += drop
                if apply and drop:
                    self.store.tail_activity(bid, activity_keep)
        return {
            "orphan_dirs": orphan_dirs,
            "orphan_files": orphan_files,
            "bytes": freed,
            "activity_trimmed": activity_trimmed,
            "applied": apply,
        }

    def delete_board(self, board_id: str, apply: bool = False) -> dict:
        """Delete a whole board's folder — board.json, lists, labels, every card,
        attachment blobs, and activity.log. Reports the board + counts; removes
        the folder only when `apply`. Local-only (Trello has no board delete)."""
        board = self._load_board(board_id)  # 404 if missing
        bdir = self.store.board_dir(board_id)
        cards = self.store.cards(board_id)
        report = {
            "id": board_id,
            "name": board.get("name", ""),
            "cards": len(cards),
            "attachments": sum(len(c.get("attachments", [])) for c in cards),
            "bytes": _dir_size(bdir),
            "applied": apply,
        }
        if apply:
            shutil.rmtree(bdir, ignore_errors=True)
        return report


# Every mutating operation runs under the store lock (see `_locked` / StoreLock):
# this single list is the authoritative set of writers, wrapped once here rather
# than scattering a decorator across ~30 methods. Reads are deliberately absent —
# they stay lock-free (atomic writes already give each file a consistent view).
# Delegating mutators (e.g. move_card → update_card) nest harmlessly because the
# lock is re-entrant.
_MUTATORS = (
    "create_board", "update_board", "import_board",
    "create_list", "update_list", "archive_list", "rename_list",
    "create_card", "move_card", "grab_top_card",
    "archive_card", "unarchive_card", "update_card",
    "add_comment", "update_comment", "delete_comment",
    "create_label", "update_label", "delete_label",
    "add_label_to_card", "remove_label_from_card",
    "create_checklist", "delete_checklist", "rename_checklist",
    "add_checkitem", "delete_checkitem", "update_checkitem",
    "add_attachment_url", "add_attachment_file", "delete_attachment",
    "gc", "delete_board",
)
for _name in _MUTATORS:
    setattr(LocalBackend, _name, _locked(getattr(LocalBackend, _name)))
