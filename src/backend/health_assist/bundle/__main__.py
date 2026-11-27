"""Command line: python -m health_assist.bundle <command> (PYTHONPATH=src/backend).

The same commands are available as ``health-assist bundle <command>``; see commands.py.
"""

import sys

from .commands import main

if __name__ == "__main__":
    sys.exit(main())
