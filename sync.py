#!/usr/bin/env python3
"""CLI entry point: run sync jobs with a live progress table.

Usage:
    python sync.py [--job SELECTOR] [--dry-run] [--stats]
"""

import sys
import traceback

if __name__ == "__main__":
    try:
        from sshsync.cli import run

        sys.exit(run())
    except Exception:
        traceback.print_exc()
        if (
            "--no-wait" not in sys.argv[1:]
            and sys.stdin is not None
            and sys.stdout is not None
            and sys.stdin.isatty()
            and sys.stdout.isatty()
        ):
            try:
                input("Press Enter to exit...")
            except EOFError:
                pass
        sys.exit(1)
