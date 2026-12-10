"""Watch one SQLite database in the current PyPrompt runtime."""

import sqlite3
import sys
from collections.abc import Callable
from pathlib import Path
from threading import Event, Lock, Thread
from types import ModuleType

import pyprompt.assistant as assistant


def _version(connection: sqlite3.Connection) -> int:
    return connection.execute("PRAGMA main.data_version").fetchone()[0]


class _Watch:
    def __init__(self, path: Path, send: Callable[[str], None]) -> None:
        self.path = path
        self.stop = Event()
        self.thread = Thread(target=self._poll, name="sqlite-watch", daemon=True)
        self._send = send
        # Open and validate synchronously; after startup only the worker uses it.
        self._connection = sqlite3.connect(
            path.as_uri() + "?mode=ro", uri=True, timeout=0.2, check_same_thread=False
        )
        try:
            self._previous = _version(self._connection)
            self.thread.start()
        except BaseException:
            self._connection.close()
            raise

    def _poll(self) -> None:
        try:
            while not self.stop.wait(1.0):
                try:
                    current = _version(self._connection)
                except sqlite3.Error as error:
                    code = getattr(error, "sqlite_errorcode", 0) & 0xFF
                    if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                        continue
                    if not self.stop.is_set():
                        self._send("Database watch stopped because SQLite could not check for changes.")
                    break
                if current != self._previous and not self.stop.is_set():
                    self._previous = current
                    self._send("The watched SQLite database changed.")
        finally:
            self._connection.close()


class _State:
    def __init__(self) -> None:
        self.lock = Lock()
        self.watch: _Watch | None = None


# PyPrompt can reload source modules between runs. Keep the handle in a
# runtime-only module so a later script call can find and stop the worker.
_cache_name = "_software_factory_database_watch_runtime"
_cache = sys.modules.setdefault(_cache_name, ModuleType(_cache_name))
_state: _State = vars(_cache).setdefault(__file__, _State())


def connect(database: str | Path) -> str:
    """Start polling an existing SQLite file and notify the calling assistant."""
    with _state.lock:
        watch = _state.watch
        if watch is not None and watch.thread.is_alive():
            raise RuntimeError("A database watch is already running. Disconnect it first.")
        agent = assistant.current()
        if agent is None:
            raise RuntimeError("Connect from a PyPrompt session with an attached assistant.")
        path = Path(database).expanduser().resolve(strict=True)
        if not path.is_file():
            raise ValueError(f"Not a database file: {path}")
        _state.watch = _Watch(path, agent.send)
        return f"Watching {path} (read-only, once per second)."


def status() -> str:
    """Describe the current watch without starting or stopping it."""
    with _state.lock:
        watch = _state.watch
        if watch is not None and watch.thread.is_alive():
            if watch.stop.is_set():
                return "The database watch is disconnecting."
            return f"Watching {watch.path}."
        return "No database is being watched."


def disconnect() -> str:
    """Stop polling and close the read-only connection."""
    with _state.lock:
        watch = _state.watch
        if watch is None or not watch.thread.is_alive():
            _state.watch = None
            return "No database is being watched."
        watch.stop.set()
        watch.thread.join(timeout=1.0)
        if watch.thread.is_alive():
            return "Disconnect requested; the database watch is still shutting down."
        _state.watch = None
        return "Disconnected the database watch."
