"""The command table: every CLI command is one ``Command`` entry.

The parser, ``--help`` texts and ``docs/cli.md`` are all generated from these entries,
so a command cannot exist without a summary, a description, its database login,
whether it changes data, and at least one example.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from typing import Callable

from ..config import Settings


class CliError(Exception):
    """A failure to report as ``error: <message>`` with exit status 1."""


@dataclass(frozen=True)
class Command:
    group: str
    name: str
    summary: str  # one line, shown in command lists
    description: str  # what it does, in a few sentences
    login: str  # database login used, or "none"
    changes_data: bool
    examples: tuple[str, ...]
    arguments: Callable[[argparse.ArgumentParser], None]
    run: Callable[[argparse.Namespace, Settings], int]

    @property
    def full_name(self) -> str:
        return f"{self.group} {self.name}"

    def help_description(self) -> str:
        """Description plus the login and data-change facts, for ``--help``."""
        return (f"{self.summary}\n\n{self.description}\n\n"
                f"Database login: {self.login}\nChanges data: {'yes' if self.changes_data else 'no'}")

    def help_epilog(self) -> str:
        return "Examples:\n" + "\n".join(f"  {example}" for example in self.examples)


def no_arguments(parser: argparse.ArgumentParser) -> None:
    """For commands without options."""
