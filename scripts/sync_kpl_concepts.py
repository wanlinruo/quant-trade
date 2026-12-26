#!/usr/bin/env python3
"""Compatibility wrapper for the packaged kpl-concept-sync entrypoint."""

from qsys.data.kpl_concepts_cli import main


if __name__ == "__main__":
    raise SystemExit(main())
