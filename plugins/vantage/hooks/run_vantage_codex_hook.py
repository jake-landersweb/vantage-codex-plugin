#!/usr/bin/env python3
"""Run the Vantage Codex hook selected by the installed pointer."""

import os
import pathlib
import runpy
import sys


def existing_hook(candidate, root):
    try:
        path = candidate.resolve()
        if path.is_relative_to(root) and path.is_file():
            return path
    except (OSError, RuntimeError, ValueError):
        pass
    return None


def selected_hook():
    try:
        override = os.environ.get("VANTAGE_CODEX_PLUGIN_ROOT", "").strip()
        if override:
            root = pathlib.Path(override).expanduser().resolve()
            hook = existing_hook(root / "hooks" / "vantage_codex_hook.py", root)
            if hook is not None:
                return hook
        home = pathlib.Path(os.environ.get("CODEX_HOME") or "~/.codex").expanduser().resolve()
        lines = (home / "vantage" / "current").read_text(encoding="utf-8").split("\n")
        plugins = (home / "plugins").resolve()
    except (OSError, RuntimeError, ValueError):
        return None

    for line in lines:
        candidate = pathlib.Path(line)
        if candidate.is_absolute():
            hook = existing_hook(candidate, plugins)
            if hook is not None:
                return hook
    return None


def main():
    explicit = bool(sys.argv[1:])
    if sys.version_info < (3, 9):
        if explicit:
            print("Vantage telemetry requires Python 3.9 or newer.", file=sys.stderr)
            return 4
        return 0
    hook = selected_hook()
    if hook is None:
        if explicit:
            print("Vantage attribution hook is not installed.", file=sys.stderr)
            return 1
        return 0
    runpy.run_path(str(hook), run_name="__main__")
    return 0


if __name__ == "__main__":
    sys.exit(main())
