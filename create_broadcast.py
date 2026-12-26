#!/usr/bin/env python3
"""Thin backward-compatible CLI entry point for the YouTube broadcast preset manager."""

from __future__ import annotations

import sys

from broadcast_manager.cli import main

if __name__ == "__main__":
    sys.exit(main())
