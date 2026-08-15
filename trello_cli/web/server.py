"""FastAPI web app — a local drag-drop kanban over the Backend seam.

A thin JSON API mapping 1:1 onto the `api` facade, so it renders whichever
backend `--backend` selected (Trello or local) identically, plus a static
vanilla-JS + SortableJS frontend served from `static/`. Booted by `trello serve`.

Web deps are an optional extra (`pip install trello-cli[web]`); importing this
module requires them. See DESIGN.md.
"""

from __future__ import annotations

import asyncio
import mimetypes
import os
import secrets
import shutil
import tempfile
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .. import api, config, magnet
from ..backends import get_backend
from ..backends.base import Backend
from . import live

STATIC_DIR = Path(__file__).parent / "static"

# The ops `POST /api/rpc` will dispatch to the facade — exactly the Backend
# ABC, derived from it so a new abstract op is served the moment it exists.
# The two file-transfer ops are excluded: they take a *client-side* file path,
# which is meaningless on the server — the HTTP backend uses the dedicated
# multipart-upload and `/api/blob` routes instead. Local-only extras
# (`import_board`, `gc`, `delete_board`) are deliberately NOT reachable here;
# `delete_board` keeps its own confirm-gated REST route.
_RPC_OPS = frozenset(Backend.__abstractmethods__) - {
    "add_attachment_file", "download_attachment",
}

# The board and detail panel let the browser move/reorder cards, rename them,
# edit the description, and set/clear the due date; the board also archives a
# column (`closed`) and sets a column's persisted sort (`sort`). The API accepts
# exactly those fields — nothing that could (un)archive a card via the raw PATCH
# endpoint (card delete has its own DELETE route). Widen these only alongside a
# matching UI control.
_CARD_PATCH_FIELDS = {"idList", "pos", "name", "desc", "due", "dueComplete"}
_LIST_PATCH_FIELDS = {"pos", "closed", "sort"}
_BOARD_PATCH_FIELDS = {"name", "closed"}

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
_WILDCARD_HOSTS = {"0.0.0.0", "::", ""}
_STREAM_CHUNK = 64 * 1024  # /raw blob streaming chunk size


def _allowed_hosts(host: str, extra: tuple[str, ...] = ()) -> list[str]:
    """The Host-header allow-list for TrustedHostMiddleware (DNS-rebinding guard).

    Always allow the loopback names — a browser reaching `trello serve` uses one
    of them. A wildcard bind (`0.0.0.0`/`::`) is reached via an unknown external
    hostname/IP and is already token-gated, so accept any Host there (there's no
    single name to pin, and the token is the real gate). A specific non-loopback
    bind adds exactly that host so it keeps working while foreign Hosts (a
    DNS-rebinding attacker's domain) are rejected with a 400.

    `extra` allow-lists additional names — the reverse-proxy case (`serve
    --allow-host trellno.example.com`): the app binds loopback behind
    Caddy/nginx, which forwards the client's Host (the public domain), so that
    domain must be accepted alongside the loopback names."""
    if host in _WILDCARD_HOSTS:
        return ["*"]
    allowed = {"127.0.0.1", "localhost", "::1"}
    if host not in _LOOPBACK_HOSTS:
        # Strip IPv6 brackets: TrustedHostMiddleware matches the bracket-less,
        # port-stripped host from the Host header.
        allowed.add(host.strip("[]"))
    allowed.update(h.strip().strip("[]") for h in extra if h.strip())
    return sorted(allowed)


def _request_token(request: Request) -> str | None:
    """The token a request presents, via `Authorization: Bearer <t>` (clean for
    CLI/automation) or a `?token=<t>` query param (the only channel a browser's
    initial navigation and EventSource can use, since neither can set headers)."""
    auth = request.headers.get("authorization", "")
    if auth.startswith("Bearer "):
        return auth[len("Bearer "):].strip()
    return request.query_params.get("token")


def _guard(fields: dict[str, Any], allowed: set[str]) -> dict[str, Any]:
    # Reject (don't silently drop) any field outside the whitelist: a PATCH that
    # names an unknown/non-editable field is a client bug, and dropping it would
    # return 200 while ignoring the caller's intent (e.g. a card PATCH carrying
    # `closed` would rename and quietly discard the archive). Name the offenders.
    extra = sorted(k for k in fields if k not in allowed)
    if extra:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown or non-editable field(s): {extra}. Allowed: {sorted(allowed)}",
        )
    out = {k: v for k, v in fields.items() if k in allowed}
    if not out:
        raise HTTPException(
            status_code=400, detail=f"No updatable fields. Allowed: {sorted(allowed)}"
        )
    return out


def _card_magnet(card: dict) -> str | None:
    """The card's magnet link, or None when one can't be built.

    Built here rather than in `app.js` so `magnet.py` stays the only
    implementation of the grammar: a JS copy would have to reproduce
    `slugify`'s NFKD folding and the server percent-encoding, and stay
    byte-compatible with the Python one forever. The server also already knows
    the backend name and the upstream server URL; the browser knows neither.

    Never fatal — a card whose magnet can't be built still opens, it just has no
    link to copy."""
    board_id = card.get("idBoard")
    if not board_id or len(board_id) != 24:
        return None
    backend = config.get_backend_name()
    # http magnets carry the *server URL* (never the token, see magnet.py); with
    # no configured URL the token would be unresolvable anywhere else.
    server = config.get_server_url() if backend == "http" else None
    if backend == "http" and not server:
        return None
    try:
        token = magnet.build_card(card["id"], board_id, backend,
                                  name=card.get("name"), server=server)
        # build_card validates the backend but not the ids, so round-trip: a
        # token the parser would reject is worse than no token at all — the
        # whole point of copying one is that it resolves on the other end.
        magnet.parse(token)
        return token
    except SystemExit:
        return None


def _stream_temp_file(tmp_path: str, media: str, fname: str) -> StreamingResponse:
    """Stream a temp file inline and unlink it when the response ends.

    The finally runs on normal completion AND on client disconnect (Starlette
    closes the generator, firing the finally) — the leak-proof alternative to
    FileResponse's background task, which is skipped when send raises
    mid-download, stranding the temp file. RFC 5987 `filename*` encodes the
    (possibly non-ASCII / attacker-influenced) name so it can't break out of
    the header."""

    def _gen() -> Iterator[bytes]:
        try:
            with open(tmp_path, "rb") as blob:
                while True:
                    chunk = blob.read(_STREAM_CHUNK)
                    if not chunk:
                        break
                    yield chunk
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    return StreamingResponse(
        _gen(),
        media_type=media,
        headers={"Content-Disposition": f"inline; filename*=UTF-8''{quote(fname)}"},
    )


def _ok(fn: Any, *args: Any, **kwargs: Any) -> Any:
    """Call a backend op, translating its errors into HTTP responses.

    Backends raise SystemExit for not-found / bad input (Starlette won't catch a
    BaseException like SystemExit itself, so it would otherwise crash the
    worker); the Trello backend can also raise httpx errors for upstream
    failures, which become the upstream status (or 502) rather than an opaque
    500 with a stack trace."""
    try:
        return fn(*args, **kwargs)
    except SystemExit as e:
        # Backends raise SystemExit for BOTH "no such id" and input validation
        # (a bad sort value, a non-local-only op, …), and the Trello backend
        # also translates upstream HTTP failures into SystemExit. Map a genuine
        # missing resource to 404, a rate limit to 429, an upstream credential
        # failure to 502 (the *server's* Trello token is bad, not the client's
        # request), and everything else to 400. Heuristic on the message text:
        # every backend's not-found message contains "not found" (verified:
        # local + Trello), the Trello backend's 429/401 messages contain "rate
        # limit"/"(401)", and no validation message does — cheap and honest.
        msg = str(e)
        lower = msg.lower()
        if "not found" in lower:
            code = 404
        elif "rate limit" in lower:
            code = 429
        elif "(401)" in msg:
            code = 502
        else:
            code = 400
        raise HTTPException(status_code=code, detail=msg)
    except httpx.HTTPStatusError as e:
        raise HTTPException(
            status_code=e.response.status_code,
            detail=f"Upstream error: {e.response.text[:200]}",
        )
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"Backend request failed: {e}")


def _store_rows() -> list[dict]:
    """One row per configured store folder, for `GET /api/stores`.

    `boards` counts what each root holds on its own, so a folder that turns out
    to be a duplicate still reports its real contents (the picker drops the
    shadowed copy — see multilocal.py). A root that has gone missing or
    unreadable comes back with `error` instead of failing the whole list: the UI
    must be able to show a dead path as a row you can remove."""
    from ..backends.local import LocalBackend

    rows = []
    for i, root in enumerate(config.get_local_roots()):
        row = {
            "root": root,
            "label": os.path.basename(os.path.normpath(root)) or root,
            "primary": i == 0,
            "boards": 0,
        }
        try:
            row["boards"] = len(LocalBackend(root).get_boards(include_closed=True))
        except (OSError, SystemExit) as e:
            row["error"] = str(e) or "unreadable"
        rows.append(row)
    return rows


def create_app(token: str | None = None, host: str = "127.0.0.1",
               extra_hosts: tuple[str, ...] = (),
               allow_store_editing: bool = False) -> FastAPI:
    app = FastAPI(title="Trellno Web", docs_url=None, redoc_url=None)

    # Adding a store folder means a browser naming a server-side directory,
    # which widens this API from "board data" to "the filesystem". That is fine
    # for the personal local server the feature is for, and not fine for the
    # hosted deployment in deploy/ — so it is enabled only for a loopback bind
    # with no proxied public domain, or when explicitly forced with
    # `serve --allow-store-editing`. When off, GET /api/stores still LISTS (the
    # UI labels boards with their store either way) and the mutating routes 403.
    store_editing = allow_store_editing or (
        host in _LOOPBACK_HOSTS and not extra_hosts
    )

    # DNS-rebinding guard (applies to EVERY request — API, SSE, and the static
    # shell): reject any Host header not on the allow-list before routing. A page
    # the user visits can't rebind its hostname to 127.0.0.1 and drive this API,
    # because its forged Host won't match. Loopback binds are covered too (that's
    # exactly the rebinding target).
    app.add_middleware(
        TrustedHostMiddleware, allowed_hosts=_allowed_hosts(host, extra_hosts)
    )

    if token:
        @app.middleware("http")
        async def require_token(request: Request, call_next: Any) -> Any:
            # Gate the data plane (`/api/*`, incl. the SSE stream) only — the
            # static shell (index.html/app.js/style.css) carries no board data,
            # so leaving it public lets the browser load app.js without a token,
            # which then supplies the token on every API call.
            if request.url.path.startswith("/api"):
                supplied = _request_token(request)
                # Compare as bytes: secrets.compare_digest rejects non-ASCII str
                # with a TypeError, which a hostile `?token=` could otherwise turn
                # into a 500 instead of a clean 401.
                if not supplied or not secrets.compare_digest(
                    supplied.encode(), token.encode()
                ):
                    return JSONResponse(
                        {"detail": "Unauthorized: missing or invalid token."},
                        status_code=401,
                    )
            return await call_next(request)

    # ── JSON API (1:1 with the api facade / Backend ABC) ─────────────

    @app.post("/api/rpc")
    def rpc(body: dict[str, Any]) -> dict:
        """The Backend ABC over HTTP — the CLI's `--backend http` transport.

        Dispatches `{"op": <ABC method>, "args": [...], "kwargs": {...}}` to
        the `api` facade and returns `{"result": ...}` (wrapped so a `None`
        result — e.g. `grab_top_card` on an empty list — survives the trip
        unambiguously). The op whitelist is `_RPC_OPS`, derived from the ABC;
        anything else (local-only maintenance ops, dunder tricks) is a 400.
        The REST routes above/below remain the *browser's* contract; this one
        exists so `HttpBackend` covers every CLI command — including a truly
        atomic `grab` executed under the server's store lock — without a
        hand-mapped route per op. Token-gated like every other /api route."""
        op = body.get("op")
        if op not in _RPC_OPS:
            raise HTTPException(
                status_code=400,
                detail=f"Unknown rpc op: {op!r}. Allowed: {sorted(_RPC_OPS)}",
            )
        args = body.get("args") or []
        kwargs = body.get("kwargs") or {}
        if not isinstance(args, list) or not isinstance(kwargs, dict):
            raise HTTPException(
                status_code=400, detail="rpc args must be a list, kwargs a dict."
            )
        try:
            return {"result": _ok(getattr(api, op), *args, **kwargs)}
        except TypeError as e:
            # A signature mismatch (wrong arity, unexpected kwarg) is the
            # caller's malformed request, not a server fault.
            raise HTTPException(status_code=400, detail=f"Bad rpc arguments: {e}")

    @app.get("/api/boards")
    def list_boards(include_closed: bool = False) -> list[dict]:
        # `?include_closed=true` adds archived boards (each carries `closed`) so the
        # manage-boards panel can show the recycling bin; default stays open-only.
        return _ok(api.get_boards, include_closed=include_closed)

    @app.get("/api/boards/{board_id}")
    def get_board(board_id: str) -> dict:
        return {
            "board": _ok(api.get_board, board_id),
            "lists": _ok(api.get_lists, board_id),
            "cards": _ok(api.get_board_cards, board_id),
        }

    @app.patch("/api/boards/{board_id}")
    def patch_board(board_id: str, fields: dict[str, Any]) -> dict:
        # Rename (`name`) and archive/restore (`closed`) only — the manage-boards
        # panel's two write controls. Returns the fresh board.
        return _ok(api.update_board, board_id, **_guard(fields, _BOARD_PATCH_FIELDS))

    @app.delete("/api/boards/{board_id}")
    def delete_board(board_id: str, confirm: bool = False) -> dict:
        # Permanent delete (empty the recycling bin) — local-backend only; the
        # facade raises a clear error on Trello, which `_ok` surfaces. Gated on
        # `?confirm=true` so this irreversible wipe needs explicit intent, the
        # web echo of the CLI's `local rm --yes`.
        if not confirm:
            raise HTTPException(
                status_code=400,
                detail="Pass ?confirm=true to permanently delete a board.",
            )
        return _ok(api.delete_board, board_id, apply=True)

    @app.post("/api/boards/{board_id}/lists")
    def add_list(board_id: str, body: dict[str, Any]) -> dict:
        name = (body.get("name") or "").strip()
        if not name:
            raise HTTPException(status_code=400, detail="List name is required.")
        # New columns land at the bottom (rightmost), matching Trello's
        # "Add another list" affordance.
        return _ok(api.create_list, board_id, name, pos="bottom")

    @app.get("/api/boards/{board_id}/labels")
    def list_labels(board_id: str) -> list[dict]:
        return _ok(api.get_labels, board_id)

    @app.post("/api/boards/{board_id}/labels")
    def create_label(board_id: str, body: dict[str, Any]) -> dict:
        name = (body.get("name") or "").strip()
        color = (body.get("color") or "").strip() or None
        if not name and not color:
            raise HTTPException(
                status_code=400, detail="A label name or color is required."
            )
        return _ok(api.create_label, board_id, name, color=color)

    @app.get("/api/cards/{card_id}")
    def get_card(card_id: str) -> dict:
        card = _ok(api.get_card, card_id)
        # `_magnet` is transient, like the upload route's `_attachment`: it is
        # never stored and never part of a backend's card dict. This is a
        # browser-only route (the http backend gets `get_card` over /api/rpc),
        # so no backend contract moves.
        return {
            **card,
            "comments": _ok(api.get_comments, card_id, limit=20),
            "_magnet": _card_magnet(card),
        }

    @app.patch("/api/cards/{card_id}")
    def patch_card(card_id: str, fields: dict[str, Any]) -> dict:
        return _ok(api.update_card, card_id, **_guard(fields, _CARD_PATCH_FIELDS))

    @app.delete("/api/cards/{card_id}")
    def delete_card(card_id: str) -> dict:
        # Soft delete (archive), matching the CLI's `card archive` — the card
        # drops out of the board's visible cards but stays recoverable.
        return _ok(api.archive_card, card_id)

    @app.post("/api/cards/{card_id}/comments")
    def add_comment(card_id: str, body: dict[str, Any]) -> dict:
        text = (body.get("text") or "").strip()
        if not text:
            raise HTTPException(status_code=400, detail="Comment text is required.")
        return _ok(api.add_comment, card_id, text)

    @app.post("/api/cards/{card_id}/labels")
    def add_card_label(card_id: str, body: dict[str, Any]) -> dict:
        label_id = (body.get("idLabel") or "").strip()
        if not label_id:
            raise HTTPException(status_code=400, detail="idLabel is required.")
        _ok(api.add_label_to_card, card_id, label_id)
        return _ok(api.get_card, card_id)

    @app.delete("/api/cards/{card_id}/labels/{label_id}")
    def remove_card_label(card_id: str, label_id: str) -> dict:
        _ok(api.remove_label_from_card, card_id, label_id)
        return _ok(api.get_card, card_id)

    @app.post("/api/cards/{card_id}/attachments")
    def add_attachment_url(card_id: str, body: dict[str, Any]) -> dict:
        url = (body.get("url") or "").strip()
        if not url:
            raise HTTPException(status_code=400, detail="Attachment url is required.")
        name = (body.get("name") or "").strip() or None
        _ok(api.add_attachment_url, card_id, url, name=name)
        return _ok(api.get_card, card_id)

    @app.post("/api/cards/{card_id}/attachments/file")
    def add_attachment_file(
        card_id: str,
        file: UploadFile = File(...),
        name: str | None = Form(None),
    ) -> dict:
        # Stream the upload to a temp file under its original basename so the
        # backend stores the blob with a real filename, then hand the path to the
        # facade (the local backend copies it into the store; Trello re-uploads
        # it). The temp dir is always cleaned up. Kept a sync `def` (like the
        # other mutating routes) so FastAPI runs the blocking copy + upload in the
        # threadpool rather than stalling the event loop / SSE stream.
        tmp_dir = tempfile.mkdtemp()
        safe_name = os.path.basename(file.filename or "upload")
        tmp_path = os.path.join(tmp_dir, safe_name or "upload")
        try:
            with open(tmp_path, "wb") as out:
                shutil.copyfileobj(file.file, out)
            att_name = (name or "").strip() or file.filename or None
            att = _ok(api.add_attachment_file, card_id, tmp_path, name=att_name)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        # The fresh card (what app.js consumes), plus the created attachment
        # under a transient `_attachment` key — `HttpBackend.add_attachment_file`
        # must return the attachment dict (the ABC's contract) and would
        # otherwise have to guess it back out of the card. Optional-transient
        # per base.py's convention; the web client ignores it.
        return {**_ok(api.get_card, card_id), "_attachment": att}

    @app.get("/api/cards/{card_id}/attachments/{attachment_id}/raw")
    def attachment_raw(card_id: str, attachment_id: str) -> StreamingResponse:
        # Serve an uploaded attachment's bytes (a local blob, or a Trello-hosted
        # upload fetched with the OAuth header). External URL attachments are NOT
        # proxied — the browser links to them directly — so the server never
        # fetches an arbitrary URL on a request's behalf. Stream through the
        # facade into a temp file (uniform across backends), serve it inline so
        # images/PDFs render in-tab, and delete it once the response is sent.
        atts = _ok(api.get_attachments, card_id)
        att = next((a for a in atts if a.get("id") == attachment_id), None)
        if att is None:
            raise HTTPException(status_code=404, detail="Attachment not found.")
        if not att.get("isUpload"):
            raise HTTPException(
                status_code=404, detail="Not an uploaded attachment."
            )
        url = att.get("url")
        if not url:
            raise HTTPException(status_code=404, detail="Attachment has no content.")
        fd, tmp_path = tempfile.mkstemp()
        os.close(fd)
        try:
            _ok(api.download_attachment, url, tmp_path, authed=True)
        except BaseException:
            os.unlink(tmp_path)
            raise
        media = (
            att.get("mimeType")
            or mimetypes.guess_type(att.get("name") or "")[0]
            or "application/octet-stream"
        )
        # Serve inline so images/PDFs render in-tab. (We still copy the blob
        # into a temp per view; serving a local blob's path directly would need
        # a backend path accessor we can't add here without touching local.py.)
        return _stream_temp_file(tmp_path, media, att.get("name") or attachment_id)

    @app.delete("/api/cards/{card_id}/attachments/{attachment_id}")
    def remove_attachment(card_id: str, attachment_id: str) -> dict:
        _ok(api.delete_attachment, card_id, attachment_id)
        return _ok(api.get_card, card_id)

    @app.get("/api/blob")
    def blob(url: str) -> StreamingResponse:
        """Serve an uploaded attachment's bytes by its *stored* url — the
        `HttpBackend.download_attachment` counterpart of the browser's `/raw`
        route (which addresses by card+attachment id; the ABC's download op
        only has the url). Store-relative urls ONLY: an absolute url is
        refused, so this can never be steered into fetching an arbitrary
        remote URL (external link attachments are downloaded by the *client*
        directly), and the local backend's `_blob_path` containment check
        rejects traversal urls. Token-gated like every /api route."""
        if url.lower().startswith(("http://", "https://")) or url.startswith("//"):
            raise HTTPException(
                status_code=400,
                detail="Only store-relative attachment urls are served here.",
            )
        fd, tmp_path = tempfile.mkstemp()
        os.close(fd)
        try:
            _ok(api.download_attachment, url, tmp_path, authed=True)
        except BaseException:
            os.unlink(tmp_path)
            raise
        fname = os.path.basename(url) or "attachment"
        media = mimetypes.guess_type(fname)[0] or "application/octet-stream"
        return _stream_temp_file(tmp_path, media, fname)

    @app.patch("/api/lists/{list_id}")
    def patch_list(list_id: str, fields: dict[str, Any]) -> dict:
        return _ok(api.update_list, list_id, **_guard(fields, _LIST_PATCH_FIELDS))

    @app.post("/api/lists/{list_id}/cards")
    def add_card(list_id: str, body: dict[str, Any]) -> dict:
        name = (body.get("name") or "").strip()
        if not name:
            raise HTTPException(status_code=400, detail="Card name is required.")
        # The composer only sends a name; new cards land at the bottom.
        return _ok(api.create_card, list_id, name, pos="bottom")

    # ── store folders (local backend only) ───────────────────────────

    def _require_store_editing() -> None:
        if not store_editing:
            raise HTTPException(
                status_code=403,
                detail="Store editing is disabled on this server. It is enabled "
                       "for a personal loopback server, or with "
                       "`trello serve --allow-store-editing`.",
            )
        if config.get_backend_name() != "local":
            raise HTTPException(
                status_code=400,
                detail="Store folders only exist for the local backend "
                       f"(this server runs {config.get_backend_name()}).",
            )

    def _valid_store_path(body: dict[str, Any]) -> str:
        raw = (body.get("path") or "").strip()
        if not raw:
            raise HTTPException(status_code=400, detail="A folder path is required.")
        path = os.path.abspath(os.path.expanduser(raw))
        if not os.path.exists(path):
            raise HTTPException(status_code=400, detail=f"No such folder: {path}")
        if not os.path.isdir(path):
            raise HTTPException(status_code=400, detail=f"Not a folder: {path}")
        if not os.access(path, os.R_OK):
            raise HTTPException(status_code=400, detail=f"Folder is not readable: {path}")
        # Refuse a non-empty folder that holds no board: adding one is persisted
        # AND handed to a *recursive* watchdog watch, so a typo naming `C:\` or a
        # home directory would schedule thousands of watches and bump the change
        # counter on every unrelated file write. An empty folder is fine — that is
        # a store waiting for its first board — and so is one holding only the
        # store lock, i.e. a store whose boards have all been deleted.
        from ..backends.store import LocalStore

        try:
            has_boards = bool(LocalStore(path).board_ids())
            has_files = any(p.name != ".lock" for p in Path(path).iterdir())
        except OSError as e:
            raise HTTPException(status_code=400, detail=f"Cannot read {path}: {e}")
        if has_files and not has_boards:
            raise HTTPException(
                status_code=400,
                detail=f"{path} doesn't look like a local store (no board folders "
                       "in it). Create one with `trello local init <path>`, or "
                       "point this at an existing store's root.",
            )
        return path

    @app.get("/api/stores")
    def list_stores() -> dict:
        """The configured store folders, and whether this server lets the browser
        change them. Always listable (the UI labels each board with its store);
        empty for a non-local backend, which has no store folders at all."""
        if config.get_backend_name() != "local":
            return {"editable": False, "stores": []}
        return {"editable": store_editing, "stores": _store_rows()}

    @app.post("/api/stores")
    def add_store(body: dict[str, Any]) -> dict:
        """Add a store folder: persist it, rebuild the backend, and arm its
        watcher so a store added mid-session goes live without a reconnect (the
        SSE stream resolves its root list once per connection, on purpose)."""
        _require_store_editing()
        path = _valid_store_path(body)
        if not config.add_local_root(path):
            raise HTTPException(
                status_code=400,
                detail=f"That folder is already in use: {path}",
            )
        get_backend.cache_clear()
        live.start_watching(path)
        return {"editable": store_editing, "stores": _store_rows()}

    @app.delete("/api/stores")
    def remove_store(body: dict[str, Any]) -> dict:
        """Forget a store folder. The path only — nothing on disk is touched, so
        re-adding it brings every board back. The primary root is refused: it is
        where `create_board` writes and what every non-federated invocation on
        this machine uses, and it is set by `local init --set-default`, not
        here."""
        _require_store_editing()
        raw = (body.get("path") or "").strip()
        if not raw:
            raise HTTPException(status_code=400, detail="A folder path is required.")
        path = os.path.expanduser(raw)
        roots = config.get_local_roots()
        if roots and config.is_same_path(path, roots[0]):
            raise HTTPException(
                status_code=400,
                detail="Refusing to remove the primary store — it is this "
                       "machine's default local root (change it with "
                       "`trello local init <path> --set-default`).",
            )
        if not config.remove_local_root(path):
            raise HTTPException(
                status_code=404, detail=f"Store folder not found: {path}"
            )
        get_backend.cache_clear()
        live.stop_watching(path)
        return {"editable": store_editing, "stores": _store_rows()}

    @app.get("/api/events")
    async def events(board: str | None = None) -> StreamingResponse:
        """Server-Sent Events stream powering live refresh.

        For the local backend, watch the store root and emit `event: change`
        whenever a file under it changes (a Dropbox sync, or another
        `--backend local` CLI mutation) so the browser reloads the board.

        For the Trello backend there are no local files to watch, so the stream
        instead polls the viewed board's latest action id (the `?board=<id>` the
        client threads on) every few seconds and emits `change` when it moves —
        surfacing edits made elsewhere (other CLIs, the Trello web app). Polling
        is the cheapest possible request (one action) and only runs while a tab
        is connected. Without a board it falls back to keep-alive only.
        EventSource on the client auto-reconnects if the connection drops."""
        is_local = config.get_backend_name() == "local"
        # Resolve the store roots ONCE per stream: config.get_local_roots() reads
        # and parses the config file off disk, and the tick loop below runs every
        # second for the life of the connection — re-reading it each tick would be
        # blocking disk I/O on the event loop 60×/min per open tab. The paths are
        # stable for the connection; only their existence changes (start_watching
        # re-checks that cheaply). A store ADDED mid-session doesn't need this
        # list to move: POST /api/stores arms its watcher itself, and every
        # watcher feeds the one shared counter. A store REMOVED does — the tick
        # loop below re-arms the list it holds, which would resurrect the watcher
        # `DELETE /api/stores` just stopped — so it re-resolves (one disk read)
        # when `live.roots_epoch()` moves, which only a removal does.
        local_roots = config.get_local_roots() if is_local else []
        # Poll Trello less aggressively than the local file-watch: it's a network
        # round-trip per tick and the API is rate-limited.
        poll_every = 5

        def _latest_action_id(board_id: str) -> str | None:
            # The most recent board action; its id is monotonic, so any change to
            # the board (card add/move/comment/…) advances it. Best-effort — a
            # transient API error just leaves the last seen id and retries.
            try:
                actions = api.get_activity(board_id, limit=1)
            except Exception:
                return None
            return actions[0]["id"] if actions else None

        async def gen() -> AsyncIterator[str]:
            # Runs until the client disconnects: Starlette cancels the task, which
            # raises CancelledError at the await below and ends the generator.
            nonlocal local_roots
            yield ": connected\n\n"
            last = live.get_version()
            epoch = live.roots_epoch()
            last_action: str | None = None
            if not is_local and board:
                last_action = await asyncio.to_thread(_latest_action_id, board)
            idle = 0
            ticks = 0
            while True:
                await asyncio.sleep(1.0)
                ticks += 1
                if is_local and live.roots_epoch() != epoch:
                    epoch = live.roots_epoch()
                    local_roots = config.get_local_roots()
                # Re-arm each tick (idempotent): if a store root didn't exist at
                # connect time, its watcher starts as soon as it appears.
                if is_local and live.start_watching_all(local_roots):
                    cur = live.get_version()
                    if cur != last:
                        last = cur
                        idle = 0
                        yield "event: change\ndata: {}\n\n"
                        continue
                elif not is_local and board and ticks % poll_every == 0:
                    # Run the blocking httpx call off the event loop.
                    cur_action = await asyncio.to_thread(_latest_action_id, board)
                    if cur_action is not None and cur_action != last_action:
                        last_action = cur_action
                        idle = 0
                        yield "event: change\ndata: {}\n\n"
                        continue
                idle += 1
                if idle >= 15:  # ~15s keep-alive holds the connection open
                    idle = 0
                    yield ": keep-alive\n\n"

        return StreamingResponse(
            gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # ── Static frontend ──────────────────────────────────────────────

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/favicon.ico")
    def favicon() -> FileResponse:
        # index.html links the SVG icon directly, but browsers also probe
        # /favicon.ico unprompted; serve the same pink board glyph there so it
        # resolves instead of 404ing.
        return FileResponse(STATIC_DIR / "favicon.svg", media_type="image/svg+xml")

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    return app


def serve(host: str = "127.0.0.1", port: int = 8787, open_browser: bool = True,
          token: str | None = None, allow_hosts: tuple[str, ...] = (),
          allow_store_editing: bool = False) -> None:
    """Boot the web server (blocking).

    Single-process — no uvicorn reload/workers — so the in-process `--backend`
    selection (a module global set by `main()`) stays valid for every request.
    Opens the browser shortly after start unless disabled. Binds 127.0.0.1 by
    default. A non-loopback bind exposes the read/write API to the network, so it
    is token-gated: if no `token` is given for such a bind one is auto-generated,
    and the token is required (Bearer header or `?token=`) on every API request.
    Loopback stays token-free unless a token is passed explicitly — a hosted
    deployment behind a reverse proxy binds loopback and passes `token` plus
    `allow_hosts` (the public domain(s) the proxy forwards in the Host header).

    This is also the only entry point that federates the local stores (every
    `local_roots` folder, not just the primary). Adding/removing one from the
    browser is enabled for a personal loopback server and off for a proxied
    deployment; `allow_store_editing` forces it on."""
    import threading
    import webbrowser

    import uvicorn

    is_loopback = host in _LOOPBACK_HOSTS
    if not is_loopback and not token:
        token = secrets.token_urlsafe(16)

    # The webview — and ONLY the webview — reads every configured store folder
    # (`local_roots`), so one picker can hold boards from several stores. Set
    # here rather than in `config` itself so the CLI is single-root by
    # definition rather than by convention; see config.set_local_federation.
    config.set_local_federation(True)
    get_backend.cache_clear()

    app = create_app(token=token, host=host, extra_hosts=tuple(allow_hosts),
                     allow_store_editing=allow_store_editing)
    browse_host = "127.0.0.1" if host in _WILDCARD_HOSTS else host
    browse_url = f"http://{browse_host}:{port}/"
    if token:
        browse_url += f"?token={token}"
    if not is_loopback:
        print(
            f"Binding {host!r} exposes this board on the network — access is "
            "token-gated; the token below is required on every API request "
            "(put remote access behind a VPN / reverse proxy too). Token: "
            f"{token}"
        )
    if open_browser:
        threading.Timer(1.0, lambda: webbrowser.open(browse_url)).start()
    print(
        f"Trellno web on {browse_url}  "
        f"(backend: {config.get_backend_name()})  — Ctrl-C to stop"
    )
    if config.get_backend_name() == "local":
        roots = config.get_local_roots()
        if len(roots) > 1:
            # Which folders the picker is about to merge. Worth a line: a board
            # appearing (or not) is otherwise the only symptom of a store having
            # been added, removed, or gone missing since the last run.
            print("Local stores: " + ", ".join(
                f"{r}{' (primary)' if i == 0 else ''}"
                for i, r in enumerate(roots)))
    if config.get_backend_name() == "local" and not live.watchdog_available():
        # The SSE stream degrades to keep-alive-only without watchdog, so the
        # board silently stops auto-updating. Announce it instead of failing mute.
        print(
            "WARNING: 'watchdog' is not installed — live refresh is OFF; the board "
            "won't auto-update when cards change (you'll need to reload manually). "
            'Fix: pip install "watchdog>=4"   (or reinstall the web extra: '
            'pip install -e ".[web]")'
        )
    uvicorn.run(app, host=host, port=port, log_level="info")
