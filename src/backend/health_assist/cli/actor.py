"""The audit actor for CLI changes: ``local:<operating-system user>``."""

from __future__ import annotations

import getpass
import re


def local_actor() -> str:
    """``local:<user>`` with the user name reduced to safe characters."""
    try:
        user = getpass.getuser()
    except (KeyError, OSError):  # no passwd entry (e.g. an arbitrary container uid)
        user = "unknown"
    user = re.sub(r"[^A-Za-z0-9._-]", "_", user)[:64] or "unknown"
    return f"local:{user}"
