"""
OPC-UA-specific file logging.

Writes a separate `opcua.log` next to the rest of the bridge output, capturing
everything that asyncua emits *plus* our own reader / discover modules. The
existing console logging (set up by bridge.main / discover.main via
`logging.basicConfig`) is unaffected — this only ADDS a file handler scoped
to the OPC-UA loggers.

Read this file when investigating connect / subscribe / read-write issues
against the OPC-UA server.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

DEFAULT_LOG_FILE = Path("opcua_bridge/out/opcua.log")

# Loggers that get duplicated into the file. asyncua's own logger is the
# main one; the two below are the bridge-side modules that drive it.
_OPCUA_LOGGERS: tuple[str, ...] = (
    "asyncua",
    "opcua_bridge.reader",
    "opcua_bridge.discover",
)

_FORMAT = "%(asctime)s.%(msecs)03d %(levelname)-7s %(name)s | %(message)s"
_DATEFMT = "%Y-%m-%d %H:%M:%S"


def setup_opcua_file_logging(path: str | Path | None = None,
                              level: int = logging.INFO,
                              asyncua_level: int | None = None) -> Path | None:
    """
    Attach a file handler to every logger in `_OPCUA_LOGGERS`.

    Args:
        path:           destination file. Pass ``""`` or ``None`` to disable.
                        Defaults to ``opcua_bridge/out/opcua.log``.
        level:          minimum level for bridge modules (reader, discover).
                        Default INFO — subscription/poll events, warnings,
                        errors. Set to DEBUG for full investigation; that
                        bloats the file fast.
        asyncua_level:  override the level used for the ``asyncua`` logger
                        (its DEBUG output is what makes the file huge). If
                        ``None``, falls back to ``level``.

    Returns the resolved path on success, ``None`` if disabled or if the
    file couldn't be opened.
    """
    if path == "" or path is None:
        path = DEFAULT_LOG_FILE
    path = Path(path)

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(path, mode="a", encoding="utf-8")
    except OSError as e:
        # Don't break the bridge if logging can't be set up.
        print(f"[opcua-log] could not open {path}: {e}", file=sys.stderr)
        return None

    # Handler accepts the most permissive of the configured levels; per-logger
    # filtering happens via the loggers themselves.
    effective_asyncua_level = asyncua_level if asyncua_level is not None else level
    handler.setLevel(min(level, effective_asyncua_level))
    handler.setFormatter(logging.Formatter(_FORMAT, datefmt=_DATEFMT))

    # Mark which handler is ours so we don't double-attach on repeat calls
    # (e.g. when bridge.main() and discover.main() share a process).
    handler.set_name("opcua_bridge.file")

    for name in _OPCUA_LOGGERS:
        lg = logging.getLogger(name)
        target_level = effective_asyncua_level if name == "asyncua" else level
        if lg.level == logging.NOTSET or lg.level > target_level:
            lg.setLevel(target_level)
        already = any(getattr(h, "name", "") == "opcua_bridge.file" for h in lg.handlers)
        if not already:
            lg.addHandler(handler)
        # Allow propagation to root so console logging also continues to work
        lg.propagate = True

    handler.emit(logging.LogRecord(
        name="opcua_bridge", level=logging.INFO, pathname=__file__, lineno=0,
        msg="===== session start =====", args=None, exc_info=None,
    ))
    return path.resolve()
