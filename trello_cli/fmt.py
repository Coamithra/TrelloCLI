"""Compact output formatting for Trello CLI."""

from __future__ import annotations

import json


def print_json(data: object) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def short_id(full_id: str) -> str:
    """Show first 8 chars of a Trello ID."""
    return full_id[:8]


def label_str(labels: list[dict]) -> str:
    """Format labels as compact colored tags."""
    if not labels:
        return ""
    parts = []
    for lb in labels:
        # Fall back to the color, then a placeholder — never render "[None]"
        # (a label can have name:"" and color:null).
        name = lb.get("name") or lb.get("color") or "(unnamed)"
        parts.append(f"[{name}]")
    return " ".join(parts)


def due_str(due: str | None, due_complete: bool = False) -> str:
    if not due:
        return ""
    date = due[:10]
    return f"({date} {'done' if due_complete else 'due'})"


def truncate(text: str, length: int = 60) -> str:
    if len(text) <= length:
        return text
    return text[: length - 1] + "\u2026"


_IMAGE_EXTS = (
    ".png", ".jpg", ".jpeg", ".gif", ".webp",
    ".bmp", ".svg", ".tif", ".tiff", ".heic",
)


def is_image(att: dict) -> bool:
    """True if an attachment looks like an image (by mime type, else extension)."""
    mime = (att.get("mimeType") or "").lower()
    if mime:
        return mime.startswith("image/")
    name = (att.get("name") or att.get("url") or "").lower()
    return name.endswith(_IMAGE_EXTS)


def size_str(num_bytes: int | None) -> str:
    """Human-readable byte size, e.g. '24.0KB'. Empty string if unknown."""
    if not num_bytes:
        return ""
    n = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{int(n)}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024
    return ""


def print_table(headers: list[str], rows: list[list[str]]) -> None:
    """Print a compact aligned table."""
    if not rows:
        print("  (empty)")
        return

    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            if i < len(widths):
                widths[i] = max(widths[i], len(cell))

    fmt = "  ".join(f"{{:<{w}}}" for w in widths)
    print(fmt.format(*headers))
    print(fmt.format(*("-" * w for w in widths)))
    for row in rows:
        # Pad row to match header count
        padded = row + [""] * (len(headers) - len(row))
        print(fmt.format(*padded))


def print_comment(c: dict, indent: str = "    ", prefix: str = "") -> None:
    """One comment: `<date>  @<who>: <first line>`, the rest of its lines under
    it with a small fixed indent.

    The continuation indent is fixed rather than hung under the text: comments
    are where long rulings and closing summaries live, and a hanging indent
    paid ~25 spaces of context on every one of their lines. `prefix` goes
    before the date (`comment ls` puts the comment id there)."""
    who = c.get("memberCreator", {}).get("username", "?")
    date = c.get("date", "")[:10]
    lines = (c.get("data", {}).get("text") or "").splitlines()
    print(f"{indent}{prefix}{date}  @{who}: {lines[0] if lines else ''}")
    for line in lines[1:]:
        print(f"{indent}  {line}" if line else "")


def print_card_detail(card: dict, comments: list[dict] | None = None,
                      link: str | None = None, *, show_comments: bool = True,
                      more_comments: bool = False) -> None:
    """Print a single card's full details compactly.

    `link` is the card's magnet (built by the caller, so this stays backend-
    agnostic). It is the discovery path for the feature — `card show` is what
    an agent already runs — and it fills the hole where a local card has no
    `shortUrl` to print. The `URL:` line is omitted when there is no shortUrl
    rather than printed empty; an empty line was never informative.

    Comments are where a card's scope gets amended after it was written, and
    agents skip them: they sit last, under a description that can run long,
    and a reader that stops after the description (or pipes through `head`)
    never learns they exist. So a card that has any announces them in the
    header block, before the description. `show_comments=False` (the
    `--no-comments` view) keeps that line and prints a count plus the command
    that reads them, so hiding them never reads as "there are none".
    `more_comments` means the caller fetched only the newest N and more exist;
    the list then ends by saying so rather than looking complete."""
    print(f"  Card:    {card['name']}")
    print(f"  ID:      {card['id']}")
    if link:
        print(f"  Link:    {link}")
    if card.get("shortUrl"):
        print(f"  URL:     {card['shortUrl']}")

    labels = card.get("labels", [])
    if labels:
        print(f"  Labels:  {label_str(labels)}")

    due = card.get("due")
    if due:
        print(f"  Due:     {due_str(due, card.get('dueComplete', False))}")

    if comments:
        count = f"{len(comments)}{'+' if more_comments else ''}"
        if show_comments:
            print(f"  Comments: {count}, listed at the end"
                  " (newest first; they can amend the description)")
        else:
            print(f"  Comments: {count}, not shown (--no-comments)."
                  f" Read them: trello comment ls {short_id(card['id'])}")

    desc = card.get("desc", "").strip()
    if desc:
        lines = desc.splitlines()
        print(f"  Desc:    {lines[0]}")
        for line in lines[1:]:
            print(f"           {line}")

    checklists = card.get("checklists", [])
    for cl in checklists:
        items = cl.get("checkItems", [])
        done = sum(1 for it in items if it.get("state") == "complete")
        print(f"  Checklist: {cl['name']} ({done}/{len(items)})")
        for it in items:
            mark = "x" if it.get("state") == "complete" else " "
            print(f"    [{mark}] {it['name']}")

    attachments = card.get("attachments", [])
    if attachments:
        images = [a for a in attachments if is_image(a)]
        summary = str(len(attachments))
        if images:
            noun = "image" if len(images) == 1 else "images"
            summary += f", {len(images)} {noun}"
        print(f"  Attachments ({summary}):")
        for a in attachments:
            tag = "IMG" if is_image(a) else "   "
            name = a.get("name") or a.get("url") or "(unnamed)"
            size = size_str(a.get("bytes"))
            line = f"    {tag} {short_id(a['id'])}  {name}"
            if size:
                line += f"  ({size})"
            print(line)
        if images:
            print("    -> view images: trello attachment view <card_id>"
                  " (downloads to local paths you can open/read)")

    if comments and show_comments:
        print(f"  Comments ({len(comments)}, newest first):")
        for c in comments:
            print_comment(c)
        if more_comments:
            print(f"    ... older comments not shown. All of them:"
                  f" trello comment ls {short_id(card['id'])} --limit 0")
