"""``config`` group: show effective settings."""

from __future__ import annotations

from ..config import SETTINGS, describe_secret_file
from .registry import Command, no_arguments


def format_value(setting, value) -> str:
    """Human-readable value; secret files show presence and mode, never content."""
    if setting.secret_file:
        return f"{value} [{describe_secret_file(value)}]" if value is not None else "(not set)"
    if value is None or value == "" or value == ():
        return "(empty)"
    if isinstance(value, tuple):
        return ",".join(str(part) for part in value)
    return str(value)


def _show(args, settings) -> int:
    rows = [(s.name, format_value(s, getattr(settings, s.attribute)), settings.sources.get(s.name, "default"))
            for s in SETTINGS]
    width = max(len(name) for name, _, _ in rows)
    for name, value, source in rows:
        print(f"{name:<{width}}  {source:<7}  {value}")
    print(f"\nschema files: {settings.resolved_schema_dir()}")
    return 0


COMMANDS = (
    Command(
        group="config", name="show",
        summary="Print every setting with its effective value and source (env or default).",
        description="Reads the HEALTH_* environment variables (see docs/configuration.md) and prints each "
                    "setting with its value and whether it came from the environment or the default. For "
                    "secret files only the path, whether the file exists and its mode are shown, never the "
                    "content. Fails if a setting is malformed or a secret is passed as a value.",
        login="none", changes_data=False,
        examples=("health-assist config show",
                  "HEALTH_DB_HOST=127.0.0.1 HEALTH_DB_PORT=5433 health-assist config show"),
        arguments=no_arguments, run=_show,
    ),
)
