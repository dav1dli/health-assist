"""``health-assist`` / ``python -m health_assist``: the one operator command line.

Commands are registered from the tables in the ``cmd_*`` modules (see registry.py), and
``docs/cli.md`` is generated from the same tables with ``health-assist docs cli``.

Exit status: 0 success, 1 error, 2 usage or configuration error.
"""

from __future__ import annotations

import argparse
import logging
import sys

import psycopg

from ..bundle.commands import _describe_db_error
from ..config import ConfigError, Settings
from ..db import DatabaseUnavailable
from ..migrate import MigrationError
from . import (cmd_access, cmd_agent, cmd_backup, cmd_bundle, cmd_clinical, cmd_config, cmd_db, cmd_device_sync,
               cmd_documents, cmd_intake, cmd_jobs, cmd_profile, cmd_secrets, cmd_stats, cmd_subjects, cmd_web, docs)
from .registry import CliError, Command, no_arguments

GROUPS = {
    "db": "Database state and schema migrations",
    "config": "Effective settings",
    "subjects": "People whose data is stored",
    "profile": "A subject's profile: birth date, height, activity goals, home time zone",
    "clinical": "Lab results of reviewed clinical documents and mapped intake results (read-only)",
    "access": "Google accounts allowed to use the web app",
    "stats": "Derived wellbeing stats: refresh and status",
    "jobs": "Operator job queue and the job worker",
    "documents": "Filed clinical documents: search, read, deletion",
    "intake": "Intake uploads waiting for review (read-only until intake is rebuilt)",
    "bundle": "Encrypted data bundles (backup, restore, legacy export)",
    "backup": "Encrypted backups with free-space check, retention and history",
    "secrets": "Deployment secret files (generate missing, adopt from a bundle)",
    "web": "Web backend",
    "agent": "Agent API for Hermes (REST and MCP, read-only)",
    "device-sync": "Apple Health sync through PulsHealth: device ingest service, archived batches",
    "docs": "Generated documentation",
}


def _docs_cli(args, settings) -> int:
    parser, parsers = build_parser()
    sys.stdout.write(docs.cli_markdown(COMMANDS, parsers))
    return 0


def _docs_config(args, settings) -> int:
    sys.stdout.write(docs.config_markdown())
    return 0


_DOCS_COMMANDS = (
    Command(
        group="docs", name="cli",
        summary="Print Markdown documentation of every command (docs/cli.md).",
        description="Generates the command reference from the command table: summary, description, login, "
                    "whether data changes, arguments and examples. docs/cli.md must equal this output; a test "
                    "checks it.",
        login="none", changes_data=False,
        examples=("health-assist docs cli > docs/cli.md",),
        arguments=no_arguments, run=_docs_cli,
    ),
    Command(
        group="docs", name="config",
        summary="Print Markdown documentation of every setting (docs/configuration.md).",
        description="Generates the settings reference from the settings table in health_assist/config.py. "
                    "docs/configuration.md must equal this output; a test checks it.",
        login="none", changes_data=False,
        examples=("health-assist docs config > docs/configuration.md",),
        arguments=no_arguments, run=_docs_config,
    ),
)

COMMANDS: tuple[Command, ...] = (
    *cmd_db.COMMANDS, *cmd_config.COMMANDS, *cmd_subjects.COMMANDS, *cmd_profile.COMMANDS,
    *[c for c in cmd_clinical.COMMANDS if c.group == "clinical"], *cmd_access.COMMANDS, *cmd_stats.COMMANDS,
    *cmd_jobs.COMMANDS, *[c for c in cmd_clinical.COMMANDS if c.group == "documents"], *cmd_documents.COMMANDS,
    *cmd_intake.COMMANDS, *cmd_bundle.COMMANDS, *cmd_backup.COMMANDS, *cmd_secrets.COMMANDS, *cmd_web.COMMANDS,
    *cmd_agent.COMMANDS, *cmd_device_sync.COMMANDS,
    *_DOCS_COMMANDS,
)


def _formatter(prog):
    return argparse.RawDescriptionHelpFormatter(prog, width=100)


def build_parser() -> tuple[argparse.ArgumentParser, dict[str, argparse.ArgumentParser]]:
    """The top-level parser and a map from "group command" to each command's parser."""
    parser = argparse.ArgumentParser(
        prog="health-assist", formatter_class=_formatter,
        description="Health Assist operator commands. See docs/cli.md for the full reference.",
        epilog="Examples:\n  health-assist db status\n  health-assist subjects list\n  health-assist db migrate --help")
    groups = parser.add_subparsers(dest="group", metavar="GROUP")
    group_parsers, parsers = {}, {}
    for group, text in GROUPS.items():
        group_parser = groups.add_parser(group, help=text, description=text, formatter_class=_formatter)
        group_parsers[group] = group_parser.add_subparsers(dest="command", metavar="COMMAND")
    for command in COMMANDS:
        sub = group_parsers[command.group].add_parser(
            command.name, help=command.summary, description=command.help_description(),
            epilog=command.help_epilog(), formatter_class=_formatter)
        command.arguments(sub)
        sub.set_defaults(handler=command)
        parsers[command.full_name] = sub
    return parser, parsers


def main(argv: list[str] | None = None) -> int:
    parser, parsers = build_parser()
    args = parser.parse_args(argv)
    command: Command | None = getattr(args, "handler", None)
    if command is None:
        target = parser if args.group is None else parser._subparsers._group_actions[0].choices[args.group]
        target.print_help(sys.stderr)
        return 2
    try:
        settings = Settings.from_env()
        logging.basicConfig(level=settings.log_level, format="%(levelname)s %(name)s: %(message)s")
        return command.run(args, settings)
    except ConfigError as exc:
        print(f"error: configuration: {exc}", file=sys.stderr)
        return 2
    except DatabaseUnavailable as exc:
        print(f"error: database unavailable: {exc}", file=sys.stderr)
        return 1
    except (CliError, MigrationError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except psycopg.Error as exc:
        print(f"error: database: {_describe_db_error(exc)}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130
