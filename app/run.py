#!/usr/bin/env python3
"""Application entry point for SpotShift."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.server import run_web_app
from app.spotify import SUPPORTED_LANGUAGES


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SpotShift — Spotify Playlist Transfer")
    parser.add_argument("--lang", choices=sorted(SUPPORTED_LANGUAGES.keys()), default=None)
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args(argv)
    run_web_app(lang=args.lang, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
