"""Log format of every service and progress lines of long-running commands.

Log records and progress lines start with a UTC time stamp such as ``2026/12/24 18:00:52``
(the containers have no time zone of their own).

Commands that run for more than a moment say what they are doing by default, so ``docker
compose run`` and cron logs show it live; ``--quiet`` turns it off. Lines name steps, metrics,
dates, counts and durations only: never measured values, document text, tokens or secrets.
The report a command prints at the end stays on stdout.
"""

from __future__ import annotations

import logging
import sys
import time
from datetime import datetime, timezone
from typing import Callable

Progress = Callable[[str], None]
DATE_FORMAT = "%Y/%m/%d %H:%M:%S"
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def configure_logging(level: str) -> None:
    """Root logging for every command and service. The uvicorn services pass ``log_config=None``
    so uvicorn's own records use this format as well."""
    formatter = logging.Formatter(LOG_FORMAT, DATE_FORMAT)
    formatter.converter = time.gmtime
    handler = logging.StreamHandler()
    handler.setFormatter(formatter)
    logging.basicConfig(level=level, handlers=[handler])


def stamp() -> str:
    return datetime.now(timezone.utc).strftime(DATE_FORMAT)


def reporter(quiet: bool = False) -> Progress:
    if quiet:
        return lambda line: None

    def report(line: str) -> None:
        print(f"{stamp()} {line}", file=sys.stderr, flush=True)
    return report


def add_quiet(parser, legacy_verbose: bool = False) -> None:
    """``--quiet``; ``legacy_verbose`` keeps an old ``--verbose`` accepted (progress is now the default)."""
    parser.add_argument("--quiet", action="store_true", help="no progress lines (on stderr)")
    if legacy_verbose:
        import argparse
        parser.add_argument("--verbose", action="store_true", help=argparse.SUPPRESS)


def duration(seconds: float) -> str:
    seconds = int(round(seconds))
    if seconds < 60:
        return f"{seconds}s"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m{seconds:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"
