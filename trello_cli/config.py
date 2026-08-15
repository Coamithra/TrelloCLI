"""Config and state management for Trello CLI.

Stores credentials and the local-backend root in ~/.trello-cli.json. Board and
backend *selection* are per-invocation only — the `--board` / `--backend` flags
and the `TRELLO_BOARD` / `TRELLO_BACKEND` env vars — never persisted. The CLI is
used by many agents and projects concurrently, so it keeps no shared mutable
session state (no "active board"); see the Statelessness guideline in CLAUDE.md.
"""

import json
import os
from pathlib import Path

CONFIG_PATH = Path.home() / ".trello-cli.json"
DEFAULT_LOCAL_ROOT = Path.home() / "Dropbox" / "trello-cli"

_board_override: str | None = None
_backend_override: str | None = None
_local_root_override: str | None = None
_server_override: str | None = None


def set_board_override(value: str) -> None:
    """Set a per-invocation board override (from --board flag)."""
    global _board_override
    _board_override = value


def get_board_override() -> str | None:
    """Return board override: --board flag > TRELLO_BOARD env var > None."""
    return _board_override or os.environ.get("TRELLO_BOARD")


def get_board_flag() -> str | None:
    """The board set *explicitly* this invocation (the --board flag or a
    magnet), ignoring the TRELLO_BOARD env var.

    The two channels are not equivalent: the env is an ambient default a
    session exports once, while a flag is a decision made about this command.
    Anything that overrides the ambient one silently must still refuse to
    override an explicit one (see `search --all-boards`)."""
    return _board_override


def set_backend_override(value: str) -> None:
    """Set a per-invocation backend override (from --backend flag)."""
    global _backend_override
    _backend_override = value


def get_backend_name() -> str:
    """Return the selected backend: --backend flag > TRELLO_BACKEND env > 'trello'.

    Deliberately not persisted — a stored default would be shared mutable state
    across concurrent invocations. Selection is always per-invocation."""
    return (_backend_override or os.environ.get("TRELLO_BACKEND") or "trello").lower()


def _load() -> dict:
    if not CONFIG_PATH.exists():
        return {}
    try:
        return json.loads(CONFIG_PATH.read_text())
    except (json.JSONDecodeError, ValueError) as e:
        # A half-synced or hand-edited config shouldn't spew a raw JSON traceback
        # from every command — surface a clean one-liner instead.
        raise SystemExit(f"Corrupt config file {CONFIG_PATH}: {e}")


def _save(data: dict) -> None:
    # Atomic write (temp + os.replace) so a crash mid-write can't leave a
    # truncated config, mirroring store.py's writes. The file holds credentials,
    # so chmod it owner-only (0o600); chmod is best-effort — a no-op on Windows.
    tmp = CONFIG_PATH.with_name(CONFIG_PATH.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, CONFIG_PATH)


def get_auth() -> tuple[str, str]:
    """Return (api_key, token) from env vars or config."""
    cfg = _load()
    key = os.environ.get("TRELLO_API_KEY") or cfg.get("api_key")
    token = os.environ.get("TRELLO_TOKEN") or cfg.get("token")
    if not key or not token:
        raise SystemExit(
            "Missing Trello credentials.\n"
            "Set TRELLO_API_KEY and TRELLO_TOKEN env vars,\n"
            "or run: trello configure <api_key> <token>"
        )
    return key, token


def set_local_root_override(value: str) -> None:
    """Set a per-invocation local-root override (from --local-root flag)."""
    global _local_root_override
    _local_root_override = value


def get_local_root() -> str:
    """Root directory for the local file backend.

    --local-root flag > TRELLO_LOCAL_ROOT env > config 'local_root' > ~/Dropbox/
    trello-cli. The flag/env are per-invocation overrides; the config value is a
    stable data location (like credentials), not session state, so it persists —
    but only when it was written deliberately (`local init --set-default`), since
    silently retargeting it breaks every other invocation on the machine."""
    root = (
        _local_root_override
        or os.environ.get("TRELLO_LOCAL_ROOT")
        or _load().get("local_root")
        or str(DEFAULT_LOCAL_ROOT)
    )
    return os.path.expanduser(root)


def local_root_source() -> str:
    """Where `get_local_root()`'s answer came from, as a human label.

    The whole point of the local-root diagnosis (`local root`, and the
    "Board not found" hint) is telling an agent WHO set the root it is looking
    at — a wrong root looks exactly like a missing board otherwise. Kept next to
    `get_local_root` so the two orders cannot drift apart."""
    if _local_root_override:
        return "--local-root flag"
    if os.environ.get("TRELLO_LOCAL_ROOT"):
        return "TRELLO_LOCAL_ROOT env var"
    if _load().get("local_root"):
        return f"config {CONFIG_PATH}"
    return "built-in default"


def get_stored_local_root() -> str | None:
    """The persisted `local_root`, ignoring flag/env overrides (None if unset)."""
    return _load().get("local_root")


def set_local_root(path: str) -> None:
    cfg = _load()
    cfg["local_root"] = path
    _save(cfg)


# ── extra store roots (webview federation) ───────────────────────────
# `local_roots` is a persisted list of ADDITIONAL store folders, additive only:
# unlike `local_root` it retargets nothing, so no existing invocation changes
# behaviour because of it — which is why it needs none of `local init
# --set-default`'s ceremony. Only a federated consumer (the web app, see
# `set_local_federation`) ever reads it; a plain CLI invocation keeps its single
# `--local-root`.

_local_federation = False


def _real_path(path: str) -> str:
    """Comparison key for two paths naming the same folder (symlinks, case,
    trailing separators). Only ever used to dedupe/match — the *stored* value
    stays the path the user actually gave."""
    return os.path.normcase(os.path.realpath(os.path.expanduser(path)))


def is_same_path(a: str, b: str) -> bool:
    """Whether two paths name the same folder (see `_real_path`)."""
    return _real_path(a) == _real_path(b)


def get_extra_local_roots() -> list[str]:
    """The persisted extra store roots, expanded (empty when none)."""
    raw = _load().get("local_roots") or []
    return [os.path.expanduser(str(p)) for p in raw if str(p).strip()]


def get_local_roots() -> list[str]:
    """Every store root a federated consumer should read: `[primary] + extras`.

    Index 0 is whatever `get_local_root()` resolves (flag/env/config/default), so
    the primary store is the same folder every non-federated caller sees. Deduped
    by real path with order preserved — an extra that names the primary (or names
    it twice) collapses instead of double-listing every board it holds."""
    out: list[str] = []
    seen: set[str] = set()
    for path in [get_local_root(), *get_extra_local_roots()]:
        key = _real_path(path)
        if key in seen:
            continue
        seen.add(key)
        out.append(path)
    return out


def add_local_root(path: str) -> bool:
    """Persist an extra store root. Returns False (writing nothing) when that
    folder is already reachable — as the primary or as an existing extra."""
    path = os.path.abspath(os.path.expanduser(path))
    key = _real_path(path)
    if any(_real_path(p) == key for p in get_local_roots()):
        return False
    cfg = _load()
    cfg["local_roots"] = [*(cfg.get("local_roots") or []), path]
    _save(cfg)
    return True


def remove_local_root(path: str) -> bool:
    """Forget an extra store root — the path only; nothing on disk is touched.
    Returns False when it wasn't configured (the primary never is)."""
    key = _real_path(path)
    stored = _load().get("local_roots") or []
    keep = [p for p in stored if _real_path(str(p)) != key]
    if len(keep) == len(stored):
        return False
    cfg = _load()
    cfg["local_roots"] = keep
    _save(cfg)
    return True


def set_local_federation(enabled: bool = True) -> None:
    """Opt this *process* into reading every `get_local_roots()` store.

    Process-local on purpose: not persisted and not an env var, so the CLI is
    untouched by definition rather than by convention — `local gc`, `local rm`
    and `export` stay unambiguously single-root no matter what is in the config.
    Only `web.server.serve()` turns it on."""
    global _local_federation
    _local_federation = bool(enabled)


def local_federation_enabled() -> bool:
    """Whether this process reads every configured store (see above)."""
    return _local_federation


def set_server_override(value: str) -> None:
    """Set a per-invocation server-URL override (from --server flag)."""
    global _server_override
    _server_override = value


def get_server_url() -> str | None:
    """Base URL of a hosted trellno server, for the http backend.

    --server flag > TRELLO_SERVER env > config 'server_url'. Like credentials
    and `local_root`, the URL is stable config (a data location), so the config
    value persists; the flag/env are per-invocation overrides. None when no
    server was ever configured — the http backend turns that into a clear
    error with the setup command."""
    return (
        _server_override
        or os.environ.get("TRELLO_SERVER")
        or _load().get("server_url")
    )


def get_server_token() -> str | None:
    """API token for the hosted trellno server (the `serve --token` value):
    TRELLO_SERVER_TOKEN env > config 'server_token'. None means "send no
    token" — fine for a server that doesn't require one."""
    return os.environ.get("TRELLO_SERVER_TOKEN") or _load().get("server_token")


def save_http_server(url: str, token: str | None = None) -> None:
    """Persist the hosted server URL (+ token, when given — omitting it keeps
    any stored token, so the URL can be updated without re-entering it)."""
    cfg = _load()
    cfg["server_url"] = url
    if token is not None:
        cfg["server_token"] = token
    _save(cfg)


def save_credentials(api_key: str, token: str) -> None:
    cfg = _load()
    cfg["api_key"] = api_key
    cfg["token"] = token
    _save(cfg)
