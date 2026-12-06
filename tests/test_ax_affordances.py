"""Area 7 — the affordances the AX corpus asked for.

Each test here corresponds to a wrong turn that cold agents actually took
against the previous CLI surface (see `ax/FINDINGS.md`). They are ordinary unit
tests, but their job is to keep an *ergonomic* fix from silently regressing —
nothing else in the suite would notice if `card --help` went back to being
"Unknown flag: --help".
"""

from __future__ import annotations

import pytest

from trello_cli import config, main
from tests.conftest import use_local_cli


@pytest.fixture
def board(store_root):
    be = use_local_cli(store_root)
    b = be.create_board("Roadmap")
    config.set_board_override(b["id"])
    lists = {ls["name"]: ls["id"] for ls in be.get_lists(b["id"])}
    be.create_card(lists["To Do"], "Fix login bug")
    be.create_card(lists["Doing"], "Migrate database")
    gone = be.create_card(lists["Done"], "Drop legacy endpoint")
    be.archive_card(gone["id"])
    return be, b["id"], lists


# ── `card ls` without a list: the board, not an error ────────────────

def test_card_ls_without_list_shows_whole_board(board, capsys):
    main.cmd_card(["ls"])
    out = capsys.readouterr().out
    assert "Fix login bug" in out and "Migrate database" in out
    assert "List" in out.splitlines()[0]  # the extra column that says where


def test_card_ls_bare_noun_shows_whole_board(board, capsys):
    main.cmd_card([])
    assert "Migrate database" in capsys.readouterr().out


def test_card_ls_archived_finds_the_archived_card(board, capsys):
    main.cmd_card(["ls", "--archived"])
    out = capsys.readouterr().out
    assert "Drop legacy endpoint" in out
    assert "Fix login bug" not in out


def test_card_ls_archived_scoped_to_one_list(board, capsys):
    _be, _bid, lists = board
    main.cmd_card(["ls", "Done", "--archived"])
    assert "Drop legacy endpoint" in capsys.readouterr().out
    main.cmd_card(["ls", "To Do", "--archived"])
    assert "Drop legacy endpoint" not in capsys.readouterr().out


def test_card_ls_named_list_still_scopes(board, capsys):
    main.cmd_card(["ls", "Doing"])
    out = capsys.readouterr().out
    assert "Migrate database" in out and "Fix login bug" not in out


# ── ...but a board-wide read must not flood the caller's context ─────

@pytest.fixture
def big_board(store_root):
    be = use_local_cli(store_root)
    b = be.create_board("Big")
    config.set_board_override(b["id"])
    lists = {ls["name"]: ls["id"] for ls in be.get_lists(b["id"])}
    for i in range(60):
        be.create_card(lists["To Do"], f"Card {i:03d}")
    for i in range(5):
        be.create_card(lists["Doing"], f"Doing {i}")
    return be, b["id"]


def test_board_wide_ls_is_capped(big_board, capsys):
    main.cmd_card(["ls"])
    out = capsys.readouterr().out
    assert out.count("Card ") + out.count("Doing ") <= main._BOARD_LS_LIMIT + 2
    assert "Showing 50 of 65" in out


def test_cap_says_where_the_rest_are(big_board, capsys):
    main.cmd_card(["ls"])
    out = capsys.readouterr().out
    assert "To Do 60" in out and "Doing 5" in out       # per-column counts
    assert 'trello card ls "<list>"' in out             # how to narrow
    assert "--limit 0" in out                           # how to get everything


def test_limit_zero_shows_everything(big_board, capsys):
    main.cmd_card(["ls", "--limit", "0"])
    out = capsys.readouterr().out
    assert "Showing" not in out
    assert "Card 059" in out


def test_limit_is_honoured(big_board, capsys):
    main.cmd_card(["ls", "--limit", "3"])
    out = capsys.readouterr().out
    assert "Showing 3 of 65" in out


def test_json_stays_valid_and_warns_on_stderr(big_board, capsys):
    import json

    main.main.__globals__["_JSON_MODE"] = True
    try:
        main.cmd_card(["ls"])
        cap = capsys.readouterr()
    finally:
        main.main.__globals__["_JSON_MODE"] = False
    assert len(json.loads(cap.out)) == 50      # stdout is still parseable JSON
    assert "Showing 50 of 65" in cap.err       # the notice went to stderr


def test_named_list_is_not_capped_by_default(big_board, capsys):
    main.cmd_card(["ls", "To Do"])
    out = capsys.readouterr().out
    assert "Card 059" in out and "Showing" not in out


def test_named_list_honours_an_explicit_limit(big_board, capsys):
    main.cmd_card(["ls", "To Do", "--limit", "2"])
    assert "Showing 2 of 60" in capsys.readouterr().out


def test_limit_rejects_nonsense(big_board):
    with pytest.raises(SystemExit) as e:
        main.cmd_card(["ls", "--limit", "lots"])
    assert "number" in str(e.value)


def test_limit_rejects_a_negative(big_board):
    """A negative used to pass validation and then read as 'no limit', which is
    what 0 is documented for."""
    with pytest.raises(SystemExit) as e:
        main.cmd_card(["ls", "--limit", "-5"])
    assert "number" in str(e.value)


def test_comments_and_archived_work_together(board, capsys):
    be, bid, _lists = board
    gone = main.api.get_board_cards(bid, card_filter="closed")[0]
    be.add_comment(gone["id"], "Dropped: nobody calls it.")
    main.cmd_card(["ls", "--comments", "--archived"])
    assert "Dropped: nobody calls it." in capsys.readouterr().out


# ── per-group help ───────────────────────────────────────────────────

@pytest.mark.parametrize("group,cmd", [
    ("card", main.cmd_card),
    ("list", main.cmd_list),
    ("label", main.cmd_label),
    ("comment", main.cmd_comment),
    ("checklist", main.cmd_checklist),
    ("attachment", main.cmd_attachment),
    ("board", main.cmd_board),
])
def test_group_help_answers_instead_of_erroring(group, cmd, capsys):
    cmd(["--help"])
    out = capsys.readouterr().out
    assert group in out
    assert "Unknown" not in out


def test_group_help_reaches_the_verbs_of_that_group_only(capsys):
    main.cmd_list(["--help"])
    out = capsys.readouterr().out
    assert "list add" in out
    # No *command line* from another group (a cross-reference inside a
    # description is fine — `list add` explicitly mentions `card add`).
    described = [
        ln.strip().split()[0] for ln in out.splitlines()
        if ln.startswith("  ") and not ln.startswith("   ") and ln.strip()
    ]
    assert set(described) == {"list"}


def test_card_help_points_at_grab(capsys):
    main.cmd_card(["--help"])
    assert "grab" in capsys.readouterr().out


def test_help_flag_after_a_verb_also_helps(capsys):
    main.cmd_card(["ls", "--help"])
    assert "card ls" in capsys.readouterr().out


def test_trailing_help_flag_past_an_argument_still_helps(capsys):
    main.cmd_card(["ls", "To Do", "--help"])
    assert "card ls" in capsys.readouterr().out


# ── ...but a help word used as a *value* is a value ──────────────────

def test_a_card_can_be_called_help(board, capsys):
    """`card add "To Do" help` used to print the usage and exit 0 — a write
    silently doing nothing, which is the one failure an agent can't detect."""
    main.cmd_card(["add", "To Do", "help"])
    out = capsys.readouterr().out
    assert "Usage" not in out
    be, _bid, _lists = board
    assert "help" in [c["name"] for c in be.get_board_cards(_bid)]


def test_a_comment_can_be_the_word_help(board, capsys):
    be, bid, lists = board
    card = [c for c in be.get_board_cards(bid) if c["name"] == "Migrate database"][0]
    main.cmd_comment(["add", card["id"], "help"])
    assert "Usage" not in capsys.readouterr().out
    assert [a["data"]["text"] for a in be.get_comments(card["id"])] == ["help"]


def test_bare_help_still_helps_where_a_verb_belongs(capsys):
    main.cmd_card(["help"])
    assert "card ls" in capsys.readouterr().out


# ── unknown verbs say where the thing actually lives ─────────────────

def test_card_comment_points_at_the_comment_group(board):
    with pytest.raises(SystemExit) as e:
        main.cmd_card(["comment", "abc123", "hello"])
    msg = str(e.value)
    assert "trello comment add" in msg
    # ...and must NOT have fallen through to `card ls` and blamed a list.
    assert "List not found" not in msg


def test_board_list_points_at_boards(board):
    with pytest.raises(SystemExit) as e:
        main.cmd_board(["list"])
    assert "trello boards" in str(e.value)


def test_list_cards_points_at_card_ls(board):
    with pytest.raises(SystemExit) as e:
        main.cmd_list(["cards"])
    assert "trello card ls" in str(e.value)


def test_unknown_verb_still_allows_a_list_named_like_one(board):
    """The escape hatch the verb-guard needs: an explicit `ls` always wins."""
    with pytest.raises(SystemExit) as e:
        main.cmd_card(["archive"])  # no card id — reads as the verb it is
    assert "Usage: trello card archive" in str(e.value)


def test_list_name_that_is_not_a_verb_still_falls_through(board, capsys):
    main.cmd_card(["Doing"])
    assert "Migrate database" in capsys.readouterr().out


# ── flags and positions ──────────────────────────────────────────────

def test_unknown_flag_names_the_positional_form(board):
    with pytest.raises(SystemExit) as e:
        main.cmd_card(["ls", "--list", "To Do"])
    assert "positional" in str(e.value)


def test_flag_where_a_value_belongs_says_so(board):
    """`comment add` takes free text, so it can't use _parse_flags — an invented
    flag used to reach the resolver and come back as "Card not found: --card"."""
    with pytest.raises(SystemExit) as e:
        main.cmd_comment(["add", "--card", "Migrate database", "--text", "hi"])
    msg = str(e.value)
    assert "--card" in msg and "positionally" in msg
    assert "not found" not in msg.lower()


@pytest.mark.parametrize("argv,cmd", [
    (["ls", "--nope"], main.cmd_comment),
    (["set", "--nope", "bug"], main.cmd_label),
    (["add", "--nope", "Steps"], main.cmd_checklist),
])
def test_flag_guard_covers_the_other_resolvers(argv, cmd, board):
    with pytest.raises(SystemExit) as e:
        cmd(argv)
    assert "positionally" in str(e.value)


# ── ...and the free *text* a resolver never sees ─────────────────────

def test_invented_flags_do_not_become_a_label_name(board):
    """`label add --card X --label Y` created a label *named* "--card X --label
    Y" and exited 0 — nothing resolves a new name, so the resolver guard above
    never ran. A wrong write reported as a success."""
    with pytest.raises(SystemExit) as e:
        main.cmd_label(["add", "--card", "Add dark mode", "--label", "feature"])
    assert "--card" in str(e.value)
    assert not main.api.get_labels(main._require_board())


@pytest.mark.parametrize("group,argv", [
    ("card", ["rename", "<id>", "--name", "Nope"]),
    ("card", ["desc", "<id>", "--text", "Nope"]),
    ("card", ["due", "<id>", "--date", "tomorrow"]),
    ("checklist", ["add", "<id>", "--name", "Steps"]),
    ("list", ["rename", "Doing", "--name", "Later"]),
    ("board", ["rename", "--name", "Nope"]),
    ("comment", ["add", "<id>", "--text", "hi"]),
])
def test_free_text_verbs_refuse_an_invented_flag(group, argv, board):
    be, bid, _lists = board
    card = [c for c in be.get_board_cards(bid) if c["name"] == "Migrate database"][0]
    argv = [card["id"] if a == "<id>" else a for a in argv]
    with pytest.raises(SystemExit) as e:
        getattr(main, f"cmd_{group}")(argv)
    msg = str(e.value)
    assert "positionally" in msg and argv[-2] in msg


def test_a_comment_is_not_silently_built_out_of_flags(board):
    be, bid, _lists = board
    card = [c for c in be.get_board_cards(bid) if c["name"] == "Migrate database"][0]
    with pytest.raises(SystemExit):
        main.cmd_comment(["add", card["id"], "--text", "Blocked on design review."])
    assert be.get_comments(card["id"]) == []


def test_a_dashed_value_is_still_reachable_after_a_separator(board, capsys):
    """The guard can't be a wall: `--` ends flag parsing everywhere."""
    main.cmd_label(["add", "--", "--dashed-label"])
    assert "--dashed-label" in capsys.readouterr().out
    main.cmd_card(["add", "To Do", "--", "--dashed card"])
    assert "--dashed card" in capsys.readouterr().out


def test_ordinary_text_is_untouched(board, capsys):
    be, bid, _lists = board
    card = [c for c in be.get_board_cards(bid) if c["name"] == "Migrate database"][0]
    main.cmd_comment(["add", card["id"], "Blocked on design review."])
    main.cmd_card(["rename", card["id"], "Migrate the database"])
    capsys.readouterr()
    assert [a["data"]["text"] for a in be.get_comments(card["id"])] \
        == ["Blocked on design review."]
    assert be.get_card(card["id"])["name"] == "Migrate the database"


def test_quoted_relative_position_is_accepted(board, capsys):
    be, bid, lists = board
    a = be.create_card(lists["To Do"], "A")
    b = be.create_card(lists["To Do"], "B")
    # `card pos <id> "after <id>"` — exactly how the help text quotes it.
    main.cmd_card(["pos", b["id"], f"after {a['id']}"])
    order = [c["name"] for c in sorted(
        be.get_cards_in_list(lists["To Do"]), key=lambda c: c["pos"])]
    assert order.index("B") == order.index("A") + 1


def test_split_relative_pos_leaves_other_forms_alone():
    assert main._split_relative_pos(["id", "top"]) == ["id", "top"]
    assert main._split_relative_pos(["id", "after", "x"]) == ["id", "after", "x"]
    assert main._split_relative_pos(["id", "12.5"]) == ["id", "12.5"]


def test_board_as_a_positional_says_where_it_goes(board):
    config.set_board_override(None)
    with pytest.raises(SystemExit) as e:
        main.cmd_board(["show", "Roadmap"])
    assert "--board" in str(e.value)


def test_board_positional_is_not_swallowed_by_an_override(board):
    """With a board already selected, `board show <other>` used to drop the name
    and report the selected board instead — a wrong answer, stated confidently."""
    with pytest.raises(SystemExit) as e:
        main.cmd_board(["show", "Scratch"])
    assert "--board" in str(e.value)


# ── magnet links: discoverable from the surface alone ────────────────

def test_card_show_prints_the_link(board, capsys):
    """The discovery path: `card show` is what an agent already runs, and on a
    local card it is the only place a shareable reference can come from."""
    _be, bid, lists = board
    main.cmd_card(["ls", "To Do"])
    capsys.readouterr()
    card = [c for c in main.api.get_board_cards(bid) if c["name"] == "Fix login bug"][0]
    main.cmd_card(["show", card["id"]])
    out = capsys.readouterr().out
    assert f"Link:    trello://card/local/{bid}/{card['id']}" in out


def test_card_show_omits_an_empty_url_line(board, capsys):
    """A local card has no shortUrl; an empty `URL:` line told nobody anything."""
    _be, bid, _lists = board
    card = main.api.get_board_cards(bid)[0]
    main.cmd_card(["show", card["id"]])
    assert "URL:" not in capsys.readouterr().out


def test_card_help_advertises_link(board, capsys):
    main.cmd_card(["--help"])
    out = capsys.readouterr().out
    assert "card link" in out


def test_card_url_points_at_link(board):
    """`card url` is the obvious guess for "how do I reference this card"."""
    with pytest.raises(SystemExit) as ei:
        main.cmd_card(["url", "abc"])
    assert "card link" in str(ei.value)


def test_open_without_arguments_explains_itself(capsys):
    main.cmd_open([])
    out = capsys.readouterr().out
    assert "trello open <magnet>" in out
    assert "card link" in out  # where to get one


def test_open_on_a_bare_id_says_what_to_run_instead(board):
    with pytest.raises(SystemExit) as ei:
        main.cmd_open(["94ab1031"])
    assert "card show 94ab1031" in str(ei.value)


def test_link_rejects_a_bad_as_mode(board):
    _be, bid, _lists = board
    card = main.api.get_board_cards(bid)[0]
    with pytest.raises(SystemExit) as ei:
        main.cmd_card(["link", card["id"], "--as", "json"])
    assert "uri" in str(ei.value) and "cmd" in str(ei.value)


def test_board_link_positional_says_where_the_board_goes(board):
    """Same trap as `board archive Scratch`: a positional here would be dropped
    and the *--board* board linked instead."""
    with pytest.raises(SystemExit) as ei:
        main.cmd_board(["link", "Roadmap"])
    assert "global flag" in str(ei.value)


# ── the local store: never hijack the machine, always say where you looked ──

def test_local_help_advertises_set_default_and_root(capsys):
    """`local --help` is the only place a cold agent learns that `local init`
    alone is safe for a scratch store — and that `local root` exists at all."""
    main.cmd_local(["--help"])
    out = capsys.readouterr().out
    assert "--set-default" in out
    assert "--local-root" in out
    assert "local root" in out
    assert "Unknown" not in out


def test_scratch_store_setup_changes_nothing_global(tmp_path, capsys):
    """The wrong turn this card is about: an agent wanting a throwaway store
    reaches for `local init <path>`, which used to retarget every other
    `--backend local` invocation on the machine."""
    main.cmd_local(["init", str(tmp_path / "scratch")])
    assert not config.CONFIG_PATH.exists()
    out = capsys.readouterr().out
    assert "--local-root" in out and "TRELLO_LOCAL_ROOT" in out


def test_missing_board_points_at_the_store_and_the_recovery_command(store_root):
    """A retargeted root and a genuinely absent board look identical otherwise."""
    be = use_local_cli(store_root)
    be.create_board("Roadmap")
    with pytest.raises(SystemExit) as ei:
        main._resolve_board_ref("6a353ffc")
    msg = str(ei.value)
    assert store_root in msg
    assert "trello local root" in msg
    assert "--local-root" in msg


# ── comments: agents skip them, so the surface has to put them in the way ──

def _card_named(bid, name):
    return [c for c in main.api.get_board_cards(bid) if c["name"] == name][0]


def test_card_show_announces_comments_before_the_description(board, capsys):
    """A reader that stops after the description (or pipes through `head`)
    must still learn the card has a thread, and where it is."""
    be, bid, _lists = board
    card = _card_named(bid, "Fix login bug")
    be.update_card(card["id"], desc="A long spec.\n" * 30)
    be.add_comment(card["id"], "Scope change: Safari only.")
    main.cmd_card(["show", card["id"]])
    out = capsys.readouterr().out
    assert out.index("Comments: 1, listed at the end") < out.index("Desc:")
    assert "Comments (1, newest first):" in out
    assert "Scope change: Safari only." in out


def test_card_show_without_comments_adds_no_line(board, capsys):
    _be, bid, _lists = board
    main.cmd_card(["show", _card_named(bid, "Migrate database")["id"]])
    assert "Comments" not in capsys.readouterr().out


def test_no_comments_still_says_how_many_it_hid(board, capsys):
    """`--no-comments` is advertised, so agents reach for it to save context;
    hiding a thread must not read as there being none."""
    be, bid, _lists = board
    card = _card_named(bid, "Fix login bug")
    be.add_comment(card["id"], "Scope change: Safari only.")
    main.cmd_card(["show", card["id"], "--no-comments"])
    out = capsys.readouterr().out
    assert "Scope change" not in out
    assert "Comments: 1, not shown (--no-comments)" in out
    assert "trello comment ls" in out


def test_no_comments_json_keeps_its_shape_and_warns_on_stderr(board, capsys, monkeypatch):
    import json
    be, bid, _lists = board
    card = _card_named(bid, "Fix login bug")
    be.add_comment(card["id"], "Scope change: Safari only.")
    monkeypatch.setattr(main, "_JSON_MODE", True)
    main.cmd_card(["show", card["id"], "--no-comments"])
    cap = capsys.readouterr()
    assert json.loads(cap.out)["comments"] == []
    assert "1 comments not shown" in cap.err


def test_comments_flag_is_an_accepted_no_op(board, capsys):
    """Agents guess `--comments`; comments are already on, so it just works."""
    be, bid, _lists = board
    card = _card_named(bid, "Fix login bug")
    be.add_comment(card["id"], "Scope change: Safari only.")
    main.cmd_card(["show", card["id"], "--comments"])
    assert "Scope change: Safari only." in capsys.readouterr().out


def test_a_cut_thread_says_it_was_cut(board, capsys):
    be, bid, _lists = board
    card = _card_named(bid, "Fix login bug")
    for i in range(main._SHOW_COMMENTS + 1):
        be.add_comment(card["id"], f"note {i}")
    main.cmd_card(["show", card["id"]])
    out = capsys.readouterr().out
    assert f"Comments: {main._SHOW_COMMENTS}+," in out
    assert "older comments not shown" in out and "--limit 0" in out


def test_a_thread_of_exactly_the_cap_is_not_called_cut(board, capsys):
    be, bid, _lists = board
    card = _card_named(bid, "Fix login bug")
    for i in range(main._SHOW_COMMENTS):
        be.add_comment(card["id"], f"note {i}")
    main.cmd_card(["show", card["id"]])
    out = capsys.readouterr().out
    assert f"Comments: {main._SHOW_COMMENTS}," in out
    assert "older comments not shown" not in out


def test_grab_prints_the_card_it_got_including_comments(board, capsys):
    """The skipped step was `card show` after `grab`: agents started work from
    the title. The grab output now is the card."""
    be, bid, _lists = board
    card = _card_named(bid, "Fix login bug")
    be.update_card(card["id"], desc="Session cookie is dropped.")
    be.add_comment(card["id"], "Scope change: Safari only.")
    main.cmd_grab([])
    out = capsys.readouterr().out
    assert "Grabbed: Fix login bug" in out
    assert "Session cookie is dropped." in out
    assert "Scope change: Safari only." in out


def test_grab_json_carries_comments(board, capsys, monkeypatch):
    import json
    be, bid, _lists = board
    card = _card_named(bid, "Fix login bug")
    be.add_comment(card["id"], "Scope change: Safari only.")
    monkeypatch.setattr(main, "_JSON_MODE", True)
    main.cmd_grab([])
    got = json.loads(capsys.readouterr().out)
    assert got["name"] == "Fix login bug"
    assert [c["data"]["text"] for c in got["comments"]] == ["Scope change: Safari only."]


def test_comment_ls_is_not_silently_capped(board, capsys):
    """It used to stop at 10 with no word; it is where the hints send you."""
    be, bid, _lists = board
    card = _card_named(bid, "Fix login bug")
    for i in range(12):
        be.add_comment(card["id"], f"note {i}")
    main.cmd_comment(["ls", card["id"]])
    out = capsys.readouterr().out
    assert sum("note " in ln for ln in out.splitlines()) == 12
    main.cmd_comment(["ls", card["id"], "--limit", "5"])
    out = capsys.readouterr().out
    assert sum("note " in ln for ln in out.splitlines()) == 5
    assert "Showing the newest 5 comments. All of them: --limit 0" in out
    main.cmd_comment(["ls", card["id"], "--limit", "0"])
    assert sum("note " in ln for ln in capsys.readouterr().out.splitlines()) == 12


def test_comment_ls_limit_rejects_nonsense(board):
    _be, bid, _lists = board
    with pytest.raises(SystemExit) as ei:
        main.cmd_comment(["ls", _card_named(bid, "Fix login bug")["id"], "--limit", "-1"])
    assert "--limit" in str(ei.value)


# ── `card ls`: the bulk triage path, where comments went missing ──────

def test_card_ls_counts_comments_in_a_column(board, capsys):
    """A listing that looks complete hides the card whose present state lives
    in its comments; the count makes that card stand out."""
    be, bid, _lists = board
    card = _card_named(bid, "Fix login bug")
    be.add_comment(card["id"], "RULED: Safari only.")
    be.add_comment(card["id"], "Built per the ruling.")
    main.cmd_card(["ls"])
    out = capsys.readouterr().out
    assert "Cmts" in out.splitlines()[0]
    row = next(ln for ln in out.splitlines() if "Fix login bug" in ln)
    assert " 2 " in row
    assert "1 of these cards have comments" in out and "--comments" in out


def test_card_ls_says_nothing_when_no_card_has_comments(board, capsys):
    main.cmd_card(["ls"])
    assert "have comments" not in capsys.readouterr().out


def test_card_ls_json_carries_the_count_and_warns_on_stderr(board, capsys, monkeypatch):
    import json
    be, bid, _lists = board
    card = _card_named(bid, "Fix login bug")
    be.add_comment(card["id"], "RULED: Safari only.")
    monkeypatch.setattr(main, "_JSON_MODE", True)
    main.cmd_card(["ls", "To Do"])
    cap = capsys.readouterr()
    got = {c["name"]: c for c in json.loads(cap.out)}
    assert got["Fix login bug"]["badges"]["comments"] == 1
    assert "comments" not in got["Fix login bug"]
    assert "--comments" in cap.err


@pytest.mark.parametrize("argv", [["ls", "--comments"], ["ls", "To Do", "--comments"],
                                  ["ls", "--with-comment"]])
def test_card_ls_comments_prints_whole_threads(argv, board, capsys):
    """Board-wide `--with-comment` was silently ignored, and the per-list form
    cut the newest comment to ~70 chars. Both forms now print every comment in
    full; the old flag name still works."""
    be, bid, _lists = board
    card = _card_named(bid, "Fix login bug")
    long = "RULED: " + "the spread is fixed at three tiers " * 5 + "and that is final."
    be.add_comment(card["id"], "Filed.")
    be.add_comment(card["id"], long + "\nSecond line of the ruling.")
    main.cmd_card(argv)
    out = capsys.readouterr().out
    assert "and that is final." in out
    assert "Second line of the ruling." in out
    assert "Filed." in out
    assert "have comments" not in out


def test_card_ls_comments_json_gives_each_card_its_thread(board, capsys, monkeypatch):
    import json
    be, bid, _lists = board
    card = _card_named(bid, "Fix login bug")
    be.add_comment(card["id"], "RULED: Safari only.")
    monkeypatch.setattr(main, "_JSON_MODE", True)
    main.cmd_card(["ls", "--comments"])
    got = {c["name"]: c for c in json.loads(capsys.readouterr().out)}
    assert [c["data"]["text"] for c in got["Fix login bug"]["comments"]] == ["RULED: Safari only."]
    assert got["Migrate database"]["comments"] == []


# ── export --to local: an agent re-pulling a board must not wipe local work ──
#
# Agents follow help text literally, and a mirror re-export used to prune every
# locally created card without a word. The refusal is the documentation at that
# moment: it must say what would be lost and give both ways forward by flag.

def test_export_help_documents_the_local_work_guard(capsys):
    main.cmd_export(["--help"])
    out = capsys.readouterr().out
    assert "--discard-local" in out and "refuses" in out


def test_export_refusal_names_the_card_and_both_ways_forward(store_root, monkeypatch):
    from trello_cli.backends.local import LocalBackend

    be = LocalBackend(store_root)
    b = be.create_board("Moved off Trello")
    todo = be.get_lists(b["id"])[0]
    be.create_card(todo["id"], "Written after the move")
    config.set_backend_override("trello")
    config.set_local_root_override(store_root)
    monkeypatch.setattr(main, "_require_board", lambda: b["id"])
    snapshot = ({"id": b["id"], "name": "Moved off Trello"},
                [{"id": todo["id"], "name": "To Do", "pos": 1}], [], [])
    monkeypatch.setattr(main, "_gather_board", lambda _bid: snapshot)

    with pytest.raises(SystemExit) as e:
        main.cmd_export([])
    msg = str(e.value)
    assert "Written after the move" in msg
    assert "would be deleted" in msg
    assert "--discard-local" in msg            # the way to proceed anyway
    assert "--fork" in msg                     # the way to keep both
