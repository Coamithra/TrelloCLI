"""MultiLocalBackend — several local store folders behind one Backend.

The routing is the whole feature, and every one of its failure modes is quiet:
a board that resolves to the wrong store writes to the wrong folder, an entity
op that falls through to the primary silently edits nothing, and a duplicated
store folder would make an id-addressed write a coin flip. So these tests assert
*which store* answered, not just that a call returned something.

Two temp stores throughout, both real `LocalBackend`s on `tmp_path` — no mocks,
since the point is that federation composes real stores.
"""

from __future__ import annotations

import pytest

from trello_cli import config
from trello_cli.backends import get_backend
from trello_cli.backends.base import Backend
from trello_cli.backends.local import LocalBackend
from trello_cli.backends.multilocal import MultiLocalBackend


@pytest.fixture
def two_stores(tmp_path):
    """(federated, primary, secondary, a_board_id, b_board_id).

    One board per store, each with the default lists and one card.
    """
    a = LocalBackend(str(tmp_path / "primary"))
    b = LocalBackend(str(tmp_path / "work"))
    ab = a.create_board("Home")
    bb = b.create_board("Work")
    a.create_card(a.get_lists(ab["id"])[0]["id"], "Home card")
    b.create_card(b.get_lists(bb["id"])[0]["id"], "Work card")
    fed = MultiLocalBackend([str(tmp_path / "primary"), str(tmp_path / "work")])
    return fed, a, b, ab["id"], bb["id"]


# ── conformance: nothing may fall through to the primary store ───────

def test_every_abc_op_is_delegated_explicitly():
    """A new abstract op must fail loudly here rather than silently answering
    from the primary store — which is why the delegations are written out one
    per line instead of generated."""
    missing = sorted(op for op in Backend.__abstractmethods__
                     if op not in MultiLocalBackend.__dict__)
    assert missing == []
    assert not MultiLocalBackend.__abstractmethods__


def test_delete_board_is_federated_too():
    """Not on the ABC (local-only), but the manage-boards panel offers it, so it
    has to route like everything else."""
    assert "delete_board" in MultiLocalBackend.__dict__


def test_no_roots_is_a_clean_error():
    with pytest.raises(SystemExit):
        MultiLocalBackend([])


# ── aggregate reads ──────────────────────────────────────────────────

def test_get_boards_merges_both_stores(two_stores):
    fed, a, b, *_ = two_stores
    names = [x["name"] for x in fed.get_boards()]
    assert names == ["Home", "Work"]  # primary first, then extras in order


def test_boards_are_tagged_with_their_store(two_stores):
    fed, a, b, aid, bid = two_stores
    by_id = {x["id"]: x for x in fed.get_boards()}
    assert by_id[aid]["_store"] == str(a.store.root)
    assert by_id[aid]["_storePrimary"] is True
    assert by_id[bid]["_store"] == str(b.store.root)
    assert by_id[bid]["_storePrimary"] is False


def test_the_store_tags_are_transient(two_stores):
    """Same contract as `_match` / `rebalanced` / `_magnet`: set on the way out,
    never written to disk, so no stored dict shape moves."""
    fed, a, _, aid, _ = two_stores
    fed.get_boards()
    assert "_store" not in a._load_board(aid)


def test_get_my_cards_spans_stores(two_stores):
    fed, *_ = two_stores
    assert {c["name"] for c in fed.get_my_cards()} == {"Home card", "Work card"}


# ── board-keyed routing ──────────────────────────────────────────────

def test_a_board_read_goes_to_its_own_store(two_stores):
    fed, _, _, aid, bid = two_stores
    assert fed.get_board(aid)["name"] == "Home"
    assert fed.get_board(bid)["name"] == "Work"
    assert [c["name"] for c in fed.get_board_cards(bid)] == ["Work card"]


def test_a_board_write_lands_in_the_owning_store_only(two_stores):
    fed, a, b, _, bid = two_stores
    fed.create_list(bid, "Later")
    assert "Later" in [l["name"] for l in b.get_lists(bid)]
    # The primary store never saw the board at all.
    with pytest.raises(SystemExit):
        a.get_board(bid)


def test_a_board_created_after_boot_resolves(two_stores):
    """The board map is memoized; a miss must rebuild it, or a board created by
    another process (or in a store added mid-session) is unreachable until the
    server restarts."""
    fed, _, b, _, _ = two_stores
    fed.get_boards()               # prime the map
    fresh = b.create_board("Later")  # created behind the federation's back
    assert fed.get_board(fresh["id"])["name"] == "Later"


def test_an_unknown_board_names_the_stores_searched(two_stores):
    fed, *_ = two_stores
    with pytest.raises(SystemExit) as e:
        fed.get_board("f" * 24)
    msg = str(e.value)
    assert "Board not found" in msg          # keeps web/server.py::_ok's 404
    for root in fed.roots:
        assert root in msg


def test_an_archived_board_still_routes(two_stores):
    """Archiving drops a board out of get_boards; the manage panel must still be
    able to restore it, which means routing has to see closed boards."""
    fed, _, _, _, bid = two_stores
    fed.update_board(bid, closed=True)
    assert bid not in [x["id"] for x in fed.get_boards()]
    assert fed.update_board(bid, closed=False)["closed"] is False


def test_create_board_lands_in_the_primary(two_stores):
    fed, a, b, *_ = two_stores
    made = fed.create_board("New")
    assert made["_storePrimary"] is True
    assert "New" in [x["name"] for x in a.get_boards()]
    assert "New" not in [x["name"] for x in b.get_boards()]


# ── entity-keyed routing ─────────────────────────────────────────────

def test_a_card_op_lands_in_the_owning_store(two_stores):
    fed, a, b, _, bid = two_stores
    card = b.get_board_cards(bid)[0]
    fed.update_card(card["id"], name="Renamed")
    assert b.get_card(card["id"])["name"] == "Renamed"
    # …and the other store was not touched: it doesn't hold that card at all.
    with pytest.raises(SystemExit):
        a.get_card(card["id"])


def test_a_list_op_lands_in_the_owning_store(two_stores):
    fed, _, b, _, bid = two_stores
    lst = b.get_lists(bid)[0]
    fed.rename_list(lst["id"], "Inbox")
    assert b.get_lists(bid)[0]["name"] == "Inbox"


def test_comments_and_checklists_route_by_their_own_ids(two_stores):
    fed, _, b, _, bid = two_stores
    card = b.get_board_cards(bid)[0]
    comment = fed.add_comment(card["id"], "hello")
    fed.update_comment(comment["id"], "edited")
    assert fed.get_comments(card["id"])[0]["data"]["text"] == "edited"
    cl = fed.create_checklist(card["id"], "Steps")
    fed.add_checkitem(cl["id"], "step one")
    assert fed.get_checklists(card["id"])[0]["checkItems"][0]["name"] == "step one"


def test_labels_route_without_a_locator(two_stores):
    """Labels are addressed by id with nothing to locate them by, so they use the
    try-each-store path — the one place a `SystemExit` has to be classified."""
    fed, _, _, _, bid = two_stores
    label = fed.create_label(bid, "urgent", "red")
    fed.update_label(label["id"], name="critical")
    assert [l["name"] for l in fed.get_labels(bid)] == ["critical"]
    fed.delete_label(label["id"])
    assert fed.get_labels(bid) == []


def test_an_unknown_card_reports_a_normal_miss(two_stores):
    fed, *_ = two_stores
    with pytest.raises(SystemExit) as e:
        fed.get_card("f" * 24)
    assert "Card not found" in str(e.value)
    assert fed.roots[1] in str(e.value)


def test_a_validation_error_is_not_retried_as_a_miss(two_stores):
    """A bad sort value is the caller's mistake, not "wrong store" — it must
    surface as itself rather than becoming a not-found after every store has
    refused it."""
    fed, _, b, _, bid = two_stores
    lst = b.get_lists(bid)[0]
    with pytest.raises(SystemExit) as e:
        fed.update_list(lst["id"], sort="weird")
    assert "not found" not in str(e.value).lower()


def test_a_cross_store_move_keeps_the_owning_stores_error(two_stores):
    """Routing a card op by ownership (rather than by "first store that doesn't
    raise") is what keeps this message: the card's own store is the authority on
    whether the destination list exists on its board."""
    fed, a, _, aid, bid = two_stores
    card = a.get_board_cards(aid)[0]
    foreign_list = fed.get_lists(bid)[1]["id"]
    with pytest.raises(SystemExit) as e:
        fed.move_card(card["id"], foreign_list)
    assert "Destination list not found" in str(e.value)


def test_grab_claims_from_the_owning_store(two_stores):
    fed, _, b, _, bid = two_stores
    lists = b.get_lists(bid)
    got = fed.grab_top_card(lists[0]["id"], lists[1]["id"])
    assert got["name"] == "Work card"
    assert b.get_card(got["id"])["idList"] == lists[1]["id"]


def test_attachments_and_their_blobs_route_per_store(tmp_path, two_stores):
    """`download_attachment` is the one op addressed by neither a board nor an
    entity id — only by a url relative to *some* store root."""
    fed, _, b, _, bid = two_stores
    card = b.get_board_cards(bid)[0]
    src = tmp_path / "note.txt"
    src.write_text("payload", encoding="utf-8")
    att = fed.add_attachment_file(card["id"], str(src))
    dest = tmp_path / "out.txt"
    fed.download_attachment(att["url"], str(dest), authed=True)
    assert dest.read_text(encoding="utf-8") == "payload"
    fed.delete_attachment(card["id"], att["id"])
    assert fed.get_attachments(card["id"]) == []


def test_a_download_that_no_store_can_serve_reports_the_real_reason(two_stores):
    fed, *_ = two_stores
    with pytest.raises(SystemExit) as e:
        fed.download_attachment("nope/missing.txt", "out.txt", authed=True)
    assert "Cannot download attachment" in str(e.value)


# ── cross-board search ───────────────────────────────────────────────

def test_search_fans_out_across_stores(two_stores):
    fed, *_ = two_stores
    hits = fed.search_cards(None, "card")
    assert {c["name"] for c in hits} == {"Home card", "Work card"}


def test_a_board_scoped_search_stays_in_its_store(two_stores):
    fed, _, _, _, bid = two_stores
    assert [c["name"] for c in fed.search_cards(bid, "card")] == ["Work card"]


def test_a_sort_key_orders_the_whole_merged_result(two_stores):
    """Each store sorted only its own hits; concatenating two sorted runs is not
    a sorted list, so the merge re-applies the key."""
    fed, a, b, aid, bid = two_stores
    a.update_card(a.get_board_cards(aid)[0]["id"], due="2030-01-01T00:00:00.000Z")
    b.update_card(b.get_board_cards(bid)[0]["id"], due="2020-01-01T00:00:00.000Z")
    hits = fed.search_cards(None, "card sort:due")
    assert [c["name"] for c in hits] == ["Work card", "Home card"]


# ── duplicate board ids across stores ────────────────────────────────

@pytest.fixture
def duplicated(tmp_path):
    """The same board id present in both stores — a copied store folder."""
    import shutil

    a = LocalBackend(str(tmp_path / "primary"))
    board = a.create_board("Twin")
    shutil.copytree(tmp_path / "primary", tmp_path / "copy")
    b = LocalBackend(str(tmp_path / "copy"))
    b.update_board(board["id"], name="Twin (copy)")
    fed = MultiLocalBackend([str(tmp_path / "primary"), str(tmp_path / "copy")])
    return fed, a, b, board["id"]


def test_a_shadowed_duplicate_is_dropped_and_warned(duplicated, capsys):
    fed, a, _, bid = duplicated
    boards = fed.get_boards()
    assert [x["name"] for x in boards] == ["Twin"]      # first store wins
    assert boards[0]["_store"] == str(a.store.root)
    err = capsys.readouterr().err
    assert bid in err and "more than one local store" in err


def test_a_shadowed_duplicate_is_warned_once(duplicated, capsys):
    fed, *_ = duplicated
    fed.get_boards()
    capsys.readouterr()
    fed.get_boards()
    assert capsys.readouterr().err == ""


# ── an unreadable store must not take the board list down ────────────

def test_one_unreadable_store_does_not_break_the_board_list(two_stores, capsys):
    """A federated list spans folders this process doesn't control: a
    permission-denied directory, or a stalled network / cloud-sync mount, raises
    from the very first `iterdir`. The `/api/stores` row reports it (with its
    error) and is how the user removes it — so the board list has to survive."""
    fed, _, _, aid, _ = two_stores

    def boom():
        raise OSError("device not ready")

    # The federation builds its OWN backends from the roots, so the store to
    # break is the one it holds — not the fixture's handle on the same folder.
    fed.backends[1].store.board_ids = boom
    boards = fed.get_boards()
    assert [x["name"] for x in boards] == ["Home"]
    assert "could not be read" in capsys.readouterr().err
    # …and the surviving store is fully usable.
    assert fed.get_board(aid)["name"] == "Home"


def test_an_unreadable_store_is_warned_once(two_stores, capsys):
    fed, *_ = two_stores

    def boom():
        raise OSError("device not ready")

    fed.backends[1].store.board_ids = boom
    fed.get_boards()
    capsys.readouterr()
    fed.get_boards()
    assert capsys.readouterr().err == ""


def test_writes_to_a_duplicated_id_go_to_the_winning_store(duplicated):
    fed, a, b, bid = duplicated
    fed.update_board(bid, name="Renamed")
    assert a.get_board(bid)["name"] == "Renamed"
    assert b.get_board(bid)["name"] == "Twin (copy)"


def test_a_shadowed_board_contributes_no_search_hits(duplicated):
    fed, a, _, bid = duplicated
    a.create_card(a.get_lists(bid)[0]["id"], "Only once")
    assert len(fed.search_cards(None, "once")) == 1


# ── the factory: federation is webview-only ──────────────────────────

def test_the_cli_never_federates(tmp_path):
    """`set_local_federation` is process-local and only `serve()` sets it, so a
    plain CLI invocation reads one root no matter what the config holds."""
    config.set_backend_override("local")
    config.set_local_root_override(str(tmp_path / "primary"))
    config.add_local_root(str(tmp_path))
    get_backend.cache_clear()
    assert isinstance(get_backend(), LocalBackend)
    assert not isinstance(get_backend(), MultiLocalBackend)


def test_federation_needs_more_than_one_root(tmp_path):
    """A single-store server must run exactly the code it ran before."""
    config.set_backend_override("local")
    config.set_local_root_override(str(tmp_path / "primary"))
    config.set_local_federation(True)
    get_backend.cache_clear()
    assert type(get_backend()) is LocalBackend


def test_a_federated_server_gets_the_routing_backend(tmp_path):
    config.set_backend_override("local")
    config.set_local_root_override(str(tmp_path / "primary"))
    config.add_local_root(str(tmp_path / "work"))
    config.set_local_federation(True)
    get_backend.cache_clear()
    be = get_backend()
    assert isinstance(be, MultiLocalBackend)
    assert be.roots == [str(tmp_path / "primary"), str(tmp_path / "work")]
