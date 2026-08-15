"""Live-refresh plumbing for the local-backend web app.

Watches the local file-store root(s) with `watchdog` and exposes a monotonic
version counter. The SSE endpoint (`GET /api/events`) polls `get_version()`; when
it moves, the browser reloads the board — so a Dropbox sync (or another
`--backend local` CLI mutation) shows up without a manual refresh. A federated
webview (several store folders, see `backends/multilocal.py`) watches each of
them; the counter is shared, so any store's change is a change.

The watchdog observers run on their own threads; the only thing shared with the
async SSE generator is an integer behind a lock. That deliberately avoids any
event-loop hand-off (`call_soon_threadsafe`) — a counter the generator polls once
a second is simpler and naturally coalesces the burst of events an atomic write
(temp file + os.replace) produces into a single reload. Trello has no local files,
so this is a local-backend-only feature; the SSE endpoint just never starts a
watcher for the Trello backend.
"""

from __future__ import annotations

import threading
from collections.abc import Iterable
from pathlib import Path
from typing import Any

_lock = threading.Lock()
_version = 0
# root path → its running watchdog Observer. One per store folder (the web app
# can federate several — see backends/multilocal.py); the version counter stays
# GLOBAL, so a change in any store bumps it. That is deliberately coarse: the
# client's payload compare (`lastBoardSig`) already turns a bump for a board you
# aren't looking at into a no-op render, which is far cheaper than teaching the
# watcher which board a file belongs to.
_observers: dict[str, Any] = {}
# Bumped whenever a root is RETIRED (`stop_watching`). The SSE stream resolves
# its root list once per connection and re-arms it every tick, so without this a
# removed store's watcher would be recreated a second later from that stale list
# — and the thread and OS handle `stop_watching` exists to release come straight
# back. Additions need no bump: a captured list missing a new root is harmless,
# since the route that added it armed its watcher itself.
_roots_epoch = 0


def _bump() -> None:
    global _version
    with _lock:
        _version += 1


def get_version() -> int:
    """Current change counter — increments on any file event under the root."""
    with _lock:
        return _version


def watchdog_available() -> bool:
    """Whether the `watchdog` package can be imported.

    Live refresh for the local backend needs it (see `start_watching`); without
    it the SSE stream silently degrades to keep-alive only. `serve()` checks this
    at startup so the degradation is announced rather than silent."""
    import importlib.util

    return importlib.util.find_spec("watchdog") is not None


def start_watching(root: str) -> bool:
    """Start watching `root` for changes (idempotent, per root).

    Returns True if a watcher is active for that root afterwards. No-ops if the
    root doesn't exist yet, if watchdog isn't installed, or if this root is
    already being watched."""
    key = str(Path(root).expanduser())
    existing = _observers.get(key)
    if existing is not None:
        # Recover a dead watcher: watchdog's observer thread can stop if the
        # watched root is removed/recreated (or on an internal error), after
        # which it silently stops emitting events. Detect that here and fall
        # through to recreate, so live refresh heals on the next SSE tick instead
        # of appearing alive forever while nothing updates.
        if existing.is_alive():
            return True
        try:
            existing.stop()
        except Exception:
            pass
        _observers.pop(key, None)
    p = Path(root).expanduser()
    if not p.exists():
        return False
    try:
        from watchdog.events import FileSystemEventHandler
        from watchdog.observers import Observer
    except ModuleNotFoundError:
        return False

    class _Handler(FileSystemEventHandler):
        def on_any_event(self, event: object) -> None:
            # The store lock file lives inside the watched root, but acquiring it
            # isn't a data change — the mutator holding it also writes the real
            # card/list file, which fires its own event. Skip pure `.lock` churn
            # so it doesn't trigger spurious board reloads. (dest_path first so a
            # rename *onto* a real file — the atomic-write os.replace — still counts.)
            path = getattr(event, "dest_path", "") or getattr(event, "src_path", "")
            if Path(path).name == ".lock":
                return
            _bump()

    obs = Observer()
    obs.schedule(_Handler(), str(p), recursive=True)
    obs.daemon = True
    obs.start()
    _observers[key] = obs
    return True


def start_watching_all(roots: Iterable[str]) -> bool:
    """Arm a watcher for every root. True if at least one is active — which is
    what the SSE tick loop gates its version check on, exactly as it did with a
    single store (a root that doesn't exist yet is simply retried next tick)."""
    return any([start_watching(r) for r in roots])


def roots_epoch() -> int:
    """Counter of root RETIREMENTS — see `_roots_epoch`. A caller holding a
    resolved root list re-resolves it when this moves."""
    return _roots_epoch


def stop_watching(root: str) -> None:
    """Drop a root's watcher (idempotent).

    Called when a store is removed from the webview: without it, a folder nobody
    is looking at any more would keep bumping the counter — and keep a thread and
    an OS handle open on it — for the life of the server."""
    global _roots_epoch
    _roots_epoch += 1
    obs = _observers.pop(str(Path(root).expanduser()), None)
    if obs is None:
        return
    try:
        obs.stop()
    except Exception:
        pass
