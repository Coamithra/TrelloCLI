"""Area 5 — web API (FastAPI TestClient over a local tmp store)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from trello_cli import config, magnet
from trello_cli.backends import get_backend
from trello_cli.backends.local import LocalBackend
from trello_cli.web import server as server_mod
from trello_cli.web.server import create_app
from tests.conftest import use_local_cli


@pytest.fixture
def web(store_root):
    """(client, card_id, list_id, board_id) — a local board wired into the app.

    The TestClient uses a 127.0.0.1 base_url so the Host header passes the
    default TrustedHostMiddleware allow-list.
    """
    be = use_local_cli(store_root)
    b = be.create_board("Web Board")
    bid = b["id"]
    lists = be.get_lists(bid)
    card = be.create_card(lists[0]["id"], "Card")
    app = create_app(host="127.0.0.1")
    client = TestClient(app, base_url="http://127.0.0.1")
    return client, card["id"], lists[0]["id"], bid


# ── _guard ────────────────────────────────────────────────────────────

def test_guard_rejects_unknown_field(web):
    client, cid, *_ = web
    r = client.patch(f"/api/cards/{cid}", json={"bogus": 1})
    assert r.status_code == 400
    assert "bogus" in r.json()["detail"]


def test_guard_no_updatable_fields(web):
    client, _, lid, _ = web
    # `sort` is allowed for lists but an empty body has nothing to update.
    r = client.patch(f"/api/lists/{lid}", json={})
    assert r.status_code == 400


# ── validation vs not-found mapping ───────────────────────────────────

def test_bad_sort_is_400(web):
    client, _, lid, _ = web
    r = client.patch(f"/api/lists/{lid}", json={"sort": "weird"})
    assert r.status_code == 400


def test_missing_card_is_404(web):
    client, *_ = web
    r = client.get("/api/cards/ffffffffffffffffffffffff")
    assert r.status_code == 404


# ── card magnet (the web UI's 🔗 Link control) ────────────────────────

def test_card_detail_carries_a_magnet(web):
    """The detail response is where the web client gets the string it copies —
    built server-side so `magnet.py` stays the only implementation of the
    grammar."""
    client, cid, _, bid = web
    body = client.get(f"/api/cards/{cid}").json()
    parsed = magnet.parse(body["_magnet"])
    assert parsed == {
        "type": "card", "id": cid, "board": bid,
        "backend": "local", "server": None, "slug": "card",
    }


def test_the_magnet_is_transient_and_never_stored(web, store_root):
    """Same contract as the upload route's `_attachment`: a response-only key. A
    stored one would end up in an export and outlive the backend it names."""
    client, cid, *_ = web
    assert "_magnet" in client.get(f"/api/cards/{cid}").json()
    assert "_magnet" not in use_local_cli(store_root).get_card(cid)


# The remaining cases are on `_card_magnet` directly: they turn on the backend
# name, and monkeypatching THAT through the route would also re-point
# `get_backend()`, i.e. test a different server than the one being described.

@pytest.mark.parametrize("card", [
    {"id": "a" * 24, "name": "No board"},                    # no idBoard at all
    {"id": "a" * 24, "idBoard": "short", "name": "Truncated"},  # not a 24-hex id
])
def test_a_card_with_no_usable_board_id_gets_no_magnet(card):
    assert server_mod._card_magnet(card) is None


def test_an_http_server_with_no_upstream_url_gets_no_magnet(monkeypatch):
    """`trello://card/http/…` needs the server segment to resolve anywhere else,
    so half a token is worse than none. The card still opens; the panel just
    shows no link (see openLinkPopover)."""
    monkeypatch.setattr(server_mod.config, "get_backend_name", lambda: "http")
    monkeypatch.setattr(server_mod.config, "get_server_url", lambda: None)
    assert server_mod._card_magnet({"id": "a" * 24, "idBoard": "b" * 24}) is None


def test_an_http_magnet_carries_the_server_url_and_never_the_token(monkeypatch):
    monkeypatch.setattr(server_mod.config, "get_backend_name", lambda: "http")
    monkeypatch.setattr(server_mod.config, "get_server_url",
                        lambda: "https://trellno.example.com")
    monkeypatch.setattr(server_mod.config, "get_server_token", lambda: "s3cret")
    token = server_mod._card_magnet({"id": "a" * 24, "idBoard": "b" * 24})
    assert magnet.parse(token)["server"] == "https://trellno.example.com"
    assert "s3cret" not in token


def test_valid_card_patch_ok(web):
    client, cid, *_ = web
    r = client.patch(f"/api/cards/{cid}", json={"name": "Renamed"})
    assert r.status_code == 200
    assert r.json()["name"] == "Renamed"
    # response is the enriched shape, not leaking store-only keys
    assert "idLabels" not in r.json()


# ── Host-header (DNS-rebinding) guard ─────────────────────────────────

def test_evil_host_rejected(store_root):
    use_local_cli(store_root)
    app = create_app(host="127.0.0.1")
    client = TestClient(app, base_url="http://evil.example")
    r = client.get("/api/boards")
    assert r.status_code == 400


def test_loopback_host_ok(web):
    client, *_ = web
    r = client.get("/api/boards")
    assert r.status_code == 200


def test_allow_host_accepts_proxy_domain(store_root):
    # The hosted deployment: loopback bind behind a reverse proxy forwarding
    # the public domain in Host — allowed via extra_hosts, others still 400.
    use_local_cli(store_root)
    app = create_app(host="127.0.0.1", extra_hosts=("trellno.example.com",))
    ok = TestClient(app, base_url="http://trellno.example.com")
    assert ok.get("/api/boards").status_code == 200
    evil = TestClient(app, base_url="http://evil.example")
    assert evil.get("/api/boards").status_code == 400


# ── token gate ────────────────────────────────────────────────────────

@pytest.fixture
def token_web(store_root):
    be = use_local_cli(store_root)
    be.create_board("Tok")
    app = create_app(token="s3cret", host="127.0.0.1")
    return TestClient(app, base_url="http://127.0.0.1")


def test_token_missing_rejected(token_web):
    assert token_web.get("/api/boards").status_code == 401


def test_token_bearer_accepted(token_web):
    r = token_web.get("/api/boards", headers={"Authorization": "Bearer s3cret"})
    assert r.status_code == 200


def test_token_query_param_accepted(token_web):
    r = token_web.get("/api/boards?token=s3cret")
    assert r.status_code == 200


def test_token_static_shell_public(token_web):
    # The static shell must stay reachable without a token so app.js can load.
    assert token_web.get("/").status_code == 200


# ── store folders (the webview's multi-store federation) ──────────────

@pytest.fixture
def multi_web(tmp_path):
    """(client, primary_root, extra_root) — a federated server over two stores.

    Wired the way `serve()` does it: the primary is the resolved `local_root`,
    the extra is persisted in `local_roots`, and federation is switched on for
    this process only.
    """
    primary = str(tmp_path / "primary")
    extra = str(tmp_path / "work")
    home = use_local_cli(primary)
    home.create_board("Home")
    LocalBackend(extra).create_board("Work")
    config.add_local_root(extra)
    config.set_local_federation(True)
    get_backend.cache_clear()
    app = create_app(host="127.0.0.1")
    return TestClient(app, base_url="http://127.0.0.1"), primary, extra


def client_of(multi_web):
    return multi_web[0]


def test_boards_come_from_every_store(multi_web):
    client, primary, extra = multi_web
    boards = client.get("/api/boards").json()
    assert [b["name"] for b in boards] == ["Home", "Work"]
    assert [b["_store"] for b in boards] == [primary, extra]
    assert [b["_storePrimary"] for b in boards] == [True, False]


def test_a_card_in_the_second_store_is_editable(multi_web):
    """End to end through the routing backend: the board's list, a card created
    in it, and a PATCH — all in the non-primary store."""
    client, _, extra = multi_web
    board = client.get("/api/boards").json()[1]
    lists = client.get(f"/api/boards/{board['id']}").json()["lists"]
    made = client.post(f"/api/lists/{lists[0]['id']}/cards", json={"name": "Task"})
    assert made.status_code == 200
    r = client.patch(f"/api/cards/{made.json()['id']}", json={"name": "Done"})
    assert r.status_code == 200
    assert LocalBackend(extra).get_card(made.json()["id"])["name"] == "Done"


def test_stores_are_listed_primary_first(multi_web):
    client, primary, extra = multi_web
    body = client.get("/api/stores").json()
    assert body["editable"] is True
    assert [s["root"] for s in body["stores"]] == [primary, extra]
    assert [s["primary"] for s in body["stores"]] == [True, False]
    assert [s["boards"] for s in body["stores"]] == [1, 1]
    assert body["stores"][1]["label"] == "work"


def test_a_store_that_went_missing_is_still_a_row(multi_web, tmp_path):
    """A root that has gone away (an unmounted drive, a renamed folder) shows as
    a row you can remove, rather than taking the store list down with it. It is
    listed by path, so the row survives; only its board count can't be read."""
    import shutil

    client, primary, extra = multi_web
    shutil.rmtree(extra)
    body = client.get("/api/stores").json()
    assert [s["root"] for s in body["stores"]] == [primary, extra]
    # An empty/absent root reads as zero boards rather than an error — the error
    # field is for a root that exists but can't be read.
    assert body["stores"][1]["boards"] == 0


def test_adding_a_store_brings_its_boards_in(multi_web, tmp_path):
    client, *_ = multi_web
    third = str(tmp_path / "archive")
    LocalBackend(third).create_board("Archive")
    r = client.post("/api/stores", json={"path": third})
    assert r.status_code == 200
    assert [s["root"] for s in r.json()["stores"]][-1] == third
    assert "Archive" in [b["name"] for b in client.get("/api/boards").json()]


def test_adding_a_nonexistent_folder_is_refused(multi_web, tmp_path):
    client, *_ = multi_web
    r = client.post("/api/stores", json={"path": str(tmp_path / "nope")})
    assert r.status_code == 400
    assert "No such folder" in r.json()["detail"]


def test_adding_a_file_is_refused(multi_web, tmp_path):
    client, *_ = multi_web
    f = tmp_path / "afile"
    f.write_text("not a store")
    r = client.post("/api/stores", json={"path": str(f)})
    assert r.status_code == 400
    assert "Not a folder" in r.json()["detail"]


def test_adding_a_folder_that_is_not_a_store_is_refused(multi_web, tmp_path):
    """An added root is persisted AND handed to a *recursive* watchdog watch, so
    a typo naming a home directory would schedule thousands of watches and bump
    the change counter on every unrelated write."""
    junk = tmp_path / "downloads"
    junk.mkdir()
    (junk / "photo.png").write_bytes(b"x")
    r = client_of(multi_web).post("/api/stores", json={"path": str(junk)})
    assert r.status_code == 400
    assert "local store" in r.json()["detail"]
    assert "local init" in r.json()["detail"]


def test_an_empty_folder_is_a_valid_store(multi_web, tmp_path):
    """A store waiting for its first board — `local init` makes exactly this."""
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    assert client_of(multi_web).post(
        "/api/stores", json={"path": str(fresh)}).status_code == 200


def test_a_store_whose_boards_were_all_deleted_is_still_a_store(multi_web, tmp_path):
    """It keeps its `.lock`, which must not read as "some other folder's files"."""
    used = tmp_path / "emptied"
    used.mkdir()
    (used / ".lock").write_text("")
    assert client_of(multi_web).post(
        "/api/stores", json={"path": str(used)}).status_code == 200


def test_adding_a_store_twice_is_refused(multi_web):
    client, _, extra = multi_web
    r = client.post("/api/stores", json={"path": extra})
    assert r.status_code == 400
    assert "already in use" in r.json()["detail"]


def test_removing_a_store_drops_its_boards_but_no_files(multi_web):
    client, primary, extra = multi_web
    r = client.request("DELETE", "/api/stores", json={"path": extra})
    assert r.status_code == 200
    assert [s["root"] for s in r.json()["stores"]] == [primary]
    assert [b["name"] for b in client.get("/api/boards").json()] == ["Home"]
    # Forgotten, not deleted: the store still holds its board.
    assert [b["name"] for b in LocalBackend(extra).get_boards()] == ["Work"]


def test_removing_the_primary_store_is_refused(multi_web):
    client, primary, _ = multi_web
    r = client.request("DELETE", "/api/stores", json={"path": primary})
    assert r.status_code == 400
    assert "primary" in r.json()["detail"]
    assert len(client.get("/api/stores").json()["stores"]) == 2


def test_removing_an_unconfigured_store_is_a_404(multi_web, tmp_path):
    client, *_ = multi_web
    r = client.request("DELETE", "/api/stores", json={"path": str(tmp_path / "x")})
    assert r.status_code == 404


def test_removing_a_store_invalidates_an_open_streams_root_list(multi_web):
    """`/api/events` resolves its roots once per connection and re-arms them every
    tick, so without this the watcher `DELETE /api/stores` just stopped would be
    recreated a second later from that stale list."""
    from trello_cli.web import live

    client, _, extra = multi_web
    before = live.roots_epoch()
    client.request("DELETE", "/api/stores", json={"path": extra})
    assert live.roots_epoch() > before


@pytest.fixture
def proxied_web(tmp_path):
    """A hosted deployment: loopback bind behind a reverse proxy that forwards a
    public domain. A browser there must not be able to name server-side folders.
    """
    primary = str(tmp_path / "primary")
    use_local_cli(primary).create_board("Home")
    config.add_local_root(str(tmp_path / "work"))
    config.set_local_federation(True)
    get_backend.cache_clear()
    app = create_app(host="127.0.0.1", extra_hosts=("trellno.example.com",))
    return TestClient(app, base_url="http://127.0.0.1"), primary


def test_store_editing_is_off_for_a_proxied_deployment(proxied_web, tmp_path):
    client, _ = proxied_web
    assert client.post("/api/stores",
                       json={"path": str(tmp_path)}).status_code == 403
    assert client.request("DELETE", "/api/stores",
                          json={"path": str(tmp_path / "work")}).status_code == 403


def test_stores_are_still_listable_when_editing_is_off(proxied_web):
    """The list is also what labels each board with its store, so it stays — the
    `editable: false` is what the UI hides its controls on."""
    client, primary = proxied_web
    body = client.get("/api/stores").json()
    assert body["editable"] is False
    assert body["stores"][0]["root"] == primary


def test_allow_store_editing_forces_it_back_on(tmp_path):
    use_local_cli(str(tmp_path / "primary")).create_board("Home")
    config.set_local_federation(True)
    get_backend.cache_clear()
    app = create_app(host="0.0.0.0", allow_store_editing=True)
    client = TestClient(app, base_url="http://127.0.0.1")
    assert client.get("/api/stores").json()["editable"] is True


def test_a_non_local_backend_has_no_store_folders(store_root, monkeypatch):
    use_local_cli(store_root)
    monkeypatch.setattr(server_mod.config, "get_backend_name", lambda: "trello")
    client = TestClient(create_app(host="127.0.0.1"), base_url="http://127.0.0.1")
    body = client.get("/api/stores").json()
    assert body == {"editable": False, "stores": []}


# ── DELETE board confirm gate ─────────────────────────────────────────

def test_delete_board_without_confirm_refused(web):
    client, _, _, bid = web
    r = client.delete(f"/api/boards/{bid}")
    assert r.status_code == 400
    assert "confirm" in r.json()["detail"].lower()


def test_delete_board_with_confirm_purges(web):
    client, _, _, bid = web
    r = client.delete(f"/api/boards/{bid}?confirm=true")
    assert r.status_code == 200
    # gone afterwards
    assert client.get(f"/api/boards/{bid}").status_code == 404
