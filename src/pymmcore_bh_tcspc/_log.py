"""Session log: every command sent to the SPC / DCC / GVD DLLs and every panel action, with time.

Written to ``%APPDATA%\\pymmcore_bh_tcspc\\session.log`` (override with
``PYMMCORE_BH_LOG_FILE``), rotated at 20 MB, three old files kept. Started
the first time a session object or a panel is created. The point is that
when a module stops counting, or an acquisition ends oddly, the lines
before it say what was sent to the hardware and when (owner, 2026-10-13).

Loggers: ``pymmcore_bh_tcspc.spc`` / ``.dcc`` / ``.gvd`` for DLL calls,
``pymmcore_bh_tcspc.panel`` for what the user did, ``.acq`` for
acquisitions and previews.
"""

from __future__ import annotations

import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path

__all__ = ["attach", "install_file_log", "log", "log_file"]

log = logging.getLogger("pymmcore_bh_tcspc")
log.setLevel(logging.INFO)
_handler: RotatingFileHandler | None = None
_tried = False


def log_file() -> Path:
    env = os.environ.get("PYMMCORE_BH_LOG_FILE")
    if env:
        return Path(env)
    base = os.environ.get("APPDATA") or str(Path.home())
    return Path(base) / "pymmcore_bh_tcspc" / "session.log"


def install_file_log() -> Path | None:
    """Start the session log (once per process). Returns its path, ``None`` if it cannot be written."""
    global _handler, _tried
    if _tried:
        return log_file() if _handler is not None else None
    _tried = True
    path = log_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(path, maxBytes=20_000_000, backupCount=3, encoding="utf-8")
    except OSError:
        return None
    handler.setFormatter(
        logging.Formatter("%(asctime)s.%(msecs)03d %(levelname)s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
    )
    log.addHandler(handler)
    _handler = handler
    log.info("=== session start, pid %d ===", os.getpid())
    return path


def attach(logger: logging.Logger) -> Path | None:
    """Make ``logger`` (another package's, the launcher's) write to the session log too.

    Starts the session log if needed. The logger keeps its own name in the
    lines, so a launcher can put core events, button clicks and the other
    panels' status lines next to the DLL commands in one chronological file.
    Loggers that are left at NOTSET or above INFO are set to INFO.
    Returns the file, ``None`` if it cannot be written.
    """
    path = install_file_log()
    if _handler is not None and _handler not in logger.handlers:
        logger.addHandler(_handler)
        if logger.level == logging.NOTSET or logger.level > logging.INFO:
            logger.setLevel(logging.INFO)
    return path


def param_name(enum_type, par) -> str:
    """``CFD_LIMIT_LOW`` for a parameter enum or its integer value (for log lines)."""
    try:
        return enum_type(par).name
    except ValueError:
        return str(int(par))
