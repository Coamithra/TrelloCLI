"""Coverage for the card drawer's ?card= restore, its stale-response guards and
the board-switch gate.

PR #57 gave the web client a `?card=` deep link. `tests/test_card_url.py` covers
the four lines that write the param; this file covers the logic that decides
whether a restored id is allowed to OPEN -- which is where the real failure modes
are, because every one of them is silent by design. A restore that should have
been dropped renders a card the board behind it doesn't contain; a drop that
fires on a click hides a genuine error; a response that lands after the drawer
closed puts a dismissed card back in the URL, so a reload reopens it. None of
those announce themselves.

Same vehicle as the other JS tests: the REAL source is sliced out of `app.js` and
run under `node`, nothing copy-pasted (see `tests/jsrunner.py`). Six slices, five
of them marked for this file:

- `card-url`     -- setCardInUrl, shared with test_card_url.py and run FOR REAL
                    here, so "the drop left no ?card= behind" is an assertion
                    about the app's own URL writer rather than about a spy
- `drawer-state` -- openCard / drawerIsCard / detailReqSeq / closeDetail
- `board-select` -- selectBoard
- `manage-open`  -- openManageBoards
- `detail-open`  -- openDetail
- `boot-init`    -- init (the marker stops before the bare `init();` call, so the
                    slice doesn't boot itself on import)

Collaborators are recording spies from `tests/detailshim.js`, which is where the
reasoning about that shim lives. Auto-skips when `node` is not on PATH.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.jsrunner import app_js_source, run_node, slice_between

SHIM = (Path(__file__).resolve().parent / "detailshim.js").read_text(encoding="utf-8")

SLICES = {
    "card-url": (
        "// >>> card-url (sliced by tests/test_card_url.py + tests/test_detail_drawer.py) >>>",
        "// <<< card-url <<<",
    ),
    "drawer-state": (
        "// >>> drawer-state (sliced by tests/test_detail_drawer.py) >>>",
        "// <<< drawer-state <<<",
    ),
    "board-select": (
        "// >>> board-select (sliced by tests/test_detail_drawer.py) >>>",
        "// <<< board-select <<<",
    ),
    "manage-open": (
        "// >>> manage-open (sliced by tests/test_detail_drawer.py) >>>",
        "// <<< manage-open <<<",
    ),
    "detail-open": (
        "// >>> detail-open (sliced by tests/test_detail_drawer.py) >>>",
        "// <<< detail-open <<<",
    ),
    "boot-init": (
        "// >>> boot-init (sliced by tests/test_detail_drawer.py) >>>",
        "// <<< boot-init <<<",
    ),
}

# Declaration order is irrelevant to the slices (they are function declarations
# plus module-scope `let`s, all evaluated before the driver runs), so this is
# just app.js's own order, which keeps a diff readable next to the source.
ORDER = ["card-url", "drawer-state", "board-select", "manage-open", "detail-open", "boot-init"]

CARD = "{ id: 'c1', idBoard: 'b1', name: 'A card', desc: '', comments: [], checklists: [] }"


def _slice(name: str) -> str:
    start, end = SLICES[name]
    return slice_between(app_js_source(), start, end)


def _run(body: str):
    return run_node(SHIM + "\n" + "\n".join(_slice(n) for n in ORDER) + "\n" + body)


# ---------------------------------------------------------------- sanity

def test_slice_markers_are_present():
    """If a marker moves, every test below would silently test nothing."""
    src = app_js_source()
    for name, (start, end) in SLICES.items():
        assert src.count(start) == 1, name
        assert src.count(end) == 1, name
        assert src.index(start) < src.index(end), name


@pytest.mark.parametrize("name,expected", [
    ("card-url", ["function setCardInUrl("]),
    ("drawer-state", ["let openCard", "let drawerIsCard", "let detailReqSeq",
                      "function closeDetail()"]),
    ("board-select", ["function selectBoard("]),
    ("manage-open", ["async function openManageBoards()"]),
    ("detail-open", ["async function openDetail(", "fromUrl"]),
    ("boot-init", ["async function init()"]),
])
def test_each_slice_carries_what_it_should(name, expected):
    block = _slice(name)
    for token in expected:
        assert token in block, f"{name}: {token}"


def test_the_boot_slice_does_not_call_init():
    """`init();` runs on load in the browser. Inside the slice it would boot the
    app the moment the driver imported it, before any test set up its api stub."""
    assert "\ninit();" not in _slice("boot-init")


# ------------------------------------------------- fromUrl: the silent drops

def test_a_restored_card_from_another_board_is_dropped_silently():
    """The id in the address bar is whatever was last there -- it can name a card
    on a board you are no longer looking at. Opening it would render a card the
    board behind it doesn't contain, and refreshCardFace would have nothing to
    patch. So: closed drawer, no error, and no ?card= left to survive a reload."""
    got = _run("""
currentBoardId = 'b1';
location.href = 'http://localhost:8787/?board=b1&card=c9';
apiHandler = async () => ({ id: 'c9', idBoard: 'OTHER', name: 'Elsewhere' });
await openDetail('c9', { fromUrl: true });
out(drawer());
""")
    assert got["hidden"] and got["overlayHidden"]
    assert got["openCardId"] is None
    assert got["drawerIsCard"] is False
    assert got["hasError"] is False
    assert "card" not in got["params"]
    assert got["params"]["board"] == "b1"


def test_a_restored_card_on_this_board_opens():
    """The control for the drop above: the check is conditional, not a blanket
    refusal to restore."""
    got = _run(f"""
currentBoardId = 'b1';
location.href = 'http://localhost:8787/?board=b1&card=c1';
apiHandler = async () => ({CARD});
await openDetail('c1', {{ fromUrl: true }});
out(drawer());
""")
    assert got["hidden"] is False
    assert got["openCardId"] == "c1"
    assert got["drawerIsCard"] is True
    assert got["params"]["card"] == "c1"
    assert got["hasError"] is False


def test_a_clicked_card_from_another_board_is_not_dropped():
    """`fromUrl` is the whole gate. A click can only name a card on screen, so a
    cross-board id arriving this way is a bug worth showing, not URL noise --
    and dropping it would make the drawer silently do nothing on a click."""
    got = _run("""
currentBoardId = 'b1';
location.href = 'http://localhost:8787/?board=b1';
apiHandler = async () => ({ id: 'c9', idBoard: 'OTHER', name: 'Elsewhere',
                            desc: '', comments: [], checklists: [] });
await openDetail('c9');
out(drawer());
""")
    assert got["hidden"] is False
    assert got["openCardId"] == "c9"
    assert got["params"]["card"] == "c9"


def test_a_failed_restore_closes_without_an_error_panel():
    """A stale or junk id in the URL 404s. That is not a failure the user caused
    by doing anything, so it degrades to just the board."""
    got = _run("""
currentBoardId = 'b1';
location.href = 'http://localhost:8787/?board=b1&card=junk';
apiHandler = async () => { throw new Error('Card not found'); };
await openDetail('junk', { fromUrl: true });
out(drawer());
""")
    assert got["hidden"] and got["overlayHidden"]
    assert got["hasError"] is False
    assert got["openCardId"] is None
    assert got["drawerIsCard"] is False
    assert "card" not in got["params"]


def test_a_failed_click_reports_the_error():
    """The other side of the same branch: a card archived by another agent
    between the last reload and the click has to say so."""
    got = _run("""
currentBoardId = 'b1';
location.href = 'http://localhost:8787/?board=b1';
apiHandler = async () => { throw new Error('Card not found'); };
await openDetail('c1');
out(drawer());
""")
    assert got["hidden"] is False
    assert got["hasError"] is True
    assert "Card not found" in got["error"]
    # The outgoing card is released before the fetch, so a failed open never
    # leaves the PREVIOUS card's id in the URL.
    assert "card" not in got["params"]


# ------------------------------------------------- detailReqSeq: late responses

def test_a_response_landing_after_close_does_not_reopen_the_drawer():
    """closeDetail's ++detailReqSeq. Without it the success path still runs on a
    dismissed drawer -- re-showing the card AND putting it back in the URL, so
    the next reload reopens something the user closed."""
    got = _run(f"""
currentBoardId = 'b1';
location.href = 'http://localhost:8787/?board=b1';
let release;
apiHandler = () => new Promise((r) => {{ release = r; }});
const pending = openDetail('c1');
closeDetail();
release({CARD});
await pending;
out(drawer());
""")
    assert got["hidden"] and got["overlayHidden"]
    assert got["openCardId"] is None
    assert got["drawerIsCard"] is False
    assert "card" not in got["params"]
    # Nothing of the success path ran.
    assert "inlineEditable" not in got["calls"]


def test_a_failed_response_landing_after_close_leaves_no_error_panel():
    """The catch branch checks the same token first. A rejection arriving after
    the close would otherwise paint an error into a drawer that is gone --
    visible again the next time anything opens it."""
    got = _run("""
currentBoardId = 'b1';
location.href = 'http://localhost:8787/?board=b1';
let reject;
apiHandler = () => new Promise((res, rej) => { reject = rej; });
const pending = openDetail('c1');
closeDetail();
reject(new Error('boom'));
await pending;
out(drawer());
""")
    assert got["hasError"] is False
    assert got["hidden"] is True


def test_the_slower_of_two_opens_does_not_win():
    """Two clicks in a row: the first response must not overwrite the second."""
    got = _run("""
currentBoardId = 'b1';
location.href = 'http://localhost:8787/?board=b1';
let releaseA;
apiHandler = (path) => (path.endsWith('cA')
  ? new Promise((r) => { releaseA = r; })
  : Promise.resolve({ id: 'cB', idBoard: 'b1', name: 'B', desc: '',
                      comments: [], checklists: [] }));
const first = openDetail('cA');
await openDetail('cB');
releaseA({ id: 'cA', idBoard: 'b1', name: 'A', desc: '', comments: [], checklists: [] });
await first;
out(drawer());
""")
    assert got["openCardId"] == "cB"
    assert got["params"]["card"] == "cB"


# ------------------------------------------------- selectBoard's drawerIsCard gate

def test_switching_boards_closes_a_card_in_the_drawer():
    """The card belongs to the board being left. Keeping it would leave the URL
    claiming board B plus a card that is only on board A -- and a reload would
    then try to restore it, hitting the cross-board drop."""
    got = _run(f"""
currentBoardId = 'b1';
location.href = 'http://localhost:8787/?board=b1';
apiHandler = async () => ({CARD});
await openDetail('c1');
selectBoard('b2');
out({{ ...drawer(), currentBoardId }});
""")
    assert got["hidden"] is True
    assert got["drawerIsCard"] is False
    assert "card" not in got["params"]
    assert got["params"]["board"] == "b2"
    assert got["currentBoardId"] == "b2"
    # Closing the drawer is not instead of the switch: the rest of it still runs.
    assert got["calls"][-4:] == ["setBoardInUrl", "renderNav", "loadBoard:start", "initLive"]


def test_switching_boards_leaves_the_manage_panel_open():
    """The gate is `drawerIsCard`, not `openCard`, precisely for this: the manage
    panel shares the drawer and drives its OWN board switch (reloadBoardsNav
    moves off a board it just archived). Closing on that would shut the panel
    mid-use, from a click the user made inside it."""
    got = _run("""
currentBoardId = 'b1';
location.href = 'http://localhost:8787/?board=b1';
await openManageBoards();
selectBoard('b2');
out(drawer());
""")
    assert got["hidden"] is False
    assert got["overlayHidden"] is False
    assert got["drawerIsCard"] is False
    assert got["params"]["board"] == "b2"


def test_opening_the_manage_panel_over_a_card_clears_the_card_param():
    """The panel takes over the drawer, so the URL must stop claiming a card is
    open behind it."""
    got = _run(f"""
currentBoardId = 'b1';
location.href = 'http://localhost:8787/?board=b1';
apiHandler = async () => ({CARD});
await openDetail('c1');
await openManageBoards();
out(drawer());
""")
    assert "card" not in got["params"]
    assert got["drawerIsCard"] is False
    assert got["openCardId"] is None


# ------------------------------------------------- init(): board, THEN card

INIT_BOARDS = "[{ id: 'b1', name: 'One' }, { id: 'b2', name: 'Two' }]"


def test_the_card_is_restored_only_after_the_board_has_loaded():
    """Ordering, not tidiness: the restore patches the card's face in place
    (refreshCardFace), so the face has to be on screen first. And the id it opens
    must come from ?card= -- an order-only assertion would pass on the wrong
    source (the first card of the board, say)."""
    got = _run(f"""
location.href = 'http://localhost:8787/?board=b1&card=c1';
apiHandler = async (path) => {{
  if (path === '/api/boards') return {INIT_BOARDS};
  return {CARD};
}};
await init();
await new Promise((r) => setImmediate(r));
out({{ ...drawer(), currentBoardId }});
""")
    names = got["calls"]
    # Exactly two fetches: the board list, then the card. The card one comes
    # after loadBoard RESOLVED -- an unawaited loadBoard would put it between
    # :start and :end.
    assert names.count("api") == 2, names
    last_api = len(names) - 1 - names[::-1].index("api")
    assert names.index("loadBoard:end") < last_api, names
    assert got["openCardId"] == "c1"
    assert got["currentBoardId"] == "b1"


def test_the_restore_requests_the_id_from_the_card_param():
    got = _run(f"""
location.href = 'http://localhost:8787/?board=b1&card=c1';
apiHandler = async (path) => {{
  requested.push(path);
  if (path === '/api/boards') return {INIT_BOARDS};
  return {CARD};
}};
const requested = [];
await init();
await new Promise((r) => setImmediate(r));
out({{ requested, openCardId: openCard ? openCard.id : null, drawerIsCard }});
""")
    assert got["requested"] == ["/api/boards", "/api/cards/c1"]
    assert got["openCardId"] == "c1"
    assert got["drawerIsCard"] is True


def test_a_url_with_no_card_param_opens_no_drawer():
    got = _run(f"""
location.href = 'http://localhost:8787/?board=b1';
apiHandler = async (path) => {{
  if (path === '/api/boards') return {INIT_BOARDS};
  throw new Error('init asked for a card it should not have');
}};
await init();
await new Promise((r) => setImmediate(r));
out(drawer());
""")
    assert got["hidden"] is True
    assert got["openCardId"] is None
    assert got["calls"].count("api") == 1


def test_a_restored_card_from_another_board_degrades_to_just_the_board():
    """The whole feature end to end: ?board= names one board, ?card= a card from
    a different one (an old bookmark, or a link edited by hand). The board still
    loads; only the card is dropped."""
    got = _run(f"""
location.href = 'http://localhost:8787/?board=b1&card=c9';
apiHandler = async (path) => {{
  if (path === '/api/boards') return {INIT_BOARDS};
  return {{ id: 'c9', idBoard: 'b2', name: 'Elsewhere' }};
}};
await init();
await new Promise((r) => setImmediate(r));
out({{ ...drawer(), currentBoardId }});
""")
    assert got["currentBoardId"] == "b1"
    assert got["calls"].count("loadBoard:end") == 1
    assert got["hidden"] is True
    assert got["hasError"] is False
    assert "card" not in got["params"]
