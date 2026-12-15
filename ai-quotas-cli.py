#!/usr/bin/env python3
"""Headless one-shot quota report for Antigravity, Codex and OpenCode Go.

This entry point deliberately does not import GTK or Cairo, so it can run on
Windows (and headless Ubuntu) without the top-bar dependencies.
"""

from __future__ import annotations

import argparse
import json
import math
import sys

import ai_quotas


def configure_stdio() -> None:
    """Use UTF-8 for redirected output so bars/emoji do not crash on Windows."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Collect AI agent quotas once without GTK."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--json", action="store_true", help="print quota data as JSON and exit"
    )
    mode.add_argument(
        "--dump",
        action="store_true",
        help="print the text report and exit (default)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="override the request/CLI timeout in seconds",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    configure_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.timeout is not None and not (
        math.isfinite(args.timeout) and args.timeout > 0
    ):
        parser.error("--timeout must be a positive number")
    try:
        groups = ai_quotas.collect_all(timeout=args.timeout)
        if args.json:
            print(json.dumps(ai_quotas.to_json(groups), ensure_ascii=False, indent=2))
        else:
            print(ai_quotas.render_plain(groups))
    except KeyboardInterrupt:
        print("ai-quotas: interrupted", file=sys.stderr)
        return 130
    except Exception as exc:
        message = ai_quotas.redact_sensitive(str(exc)) or type(exc).__name__
        print(f"ai-quotas: {message}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
