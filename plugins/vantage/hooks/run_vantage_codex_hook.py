#!/usr/bin/env python3
"""Run the installed Vantage Codex hook."""

import json
import os
import pathlib
import re
import runpy
import sys


SEMVER = re.compile(
    r"^(?:v)?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)


def version_key(value):
    match = SEMVER.fullmatch(value)
    if not match:
        return None
    major, minor, patch, prerelease = match.groups()
    prerelease_key = ()
    if prerelease is not None:
        prerelease_key = tuple(
            (0, int(part)) if part.isdigit() else (1, part)
            for part in prerelease.split(".")
        )
    return (
        int(major),
        int(minor),
        int(patch),
        prerelease is None,
        prerelease_key,
    )


def declared_version(plugin_root):
    for manifest in (
        plugin_root / "plugin.json",
        plugin_root / ".codex-plugin" / "plugin.json",
    ):
        try:
            payload = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            continue
        value = payload.get("version") if isinstance(payload, dict) else None
        key = version_key(value) if isinstance(value, str) else None
        if key is not None:
            return key
    return None


def existing_hook(candidate, root):
    try:
        path = candidate.resolve()
        if path.is_relative_to(root) and path.is_file():
            return path
    except (OSError, RuntimeError, ValueError):
        pass
    return None


def installed_hooks(plugins, extra_roots=()):
    roots = [(root, plugins) for root in extra_roots]
    cache = plugins / "cache"
    for cache_root in (
        cache / "workspace-directory" / "vantage",
        cache / "vantage-codex-plugin" / "vantage",
        cache / "vantage-codex-plugin",
    ):
        try:
            root = cache_root.resolve()
            if root.is_relative_to(plugins):
                roots.extend((child, root) for child in root.iterdir())
        except (OSError, RuntimeError, ValueError):
            continue

    candidates = []
    for root, cache_root in roots:
        hook = existing_hook(root / "hooks" / "vantage_codex_hook.py", cache_root)
        version = declared_version(root) if hook is not None else None
        if version is not None:
            candidates.append((version, str(root), hook))

    return list(dict.fromkeys(
        hook for _, _, hook in sorted(candidates, reverse=True)
        if "\n" not in str(hook) and "\r" not in str(hook)
    ))


def selected_hook():
    try:
        override = os.environ.get("VANTAGE_CODEX_PLUGIN_ROOT", "").strip()
        if override:
            root = pathlib.Path(override).expanduser().resolve()
            hook = existing_hook(root / "hooks" / "vantage_codex_hook.py", root)
            if hook is not None:
                return hook
        home = pathlib.Path(os.environ.get("CODEX_HOME") or "~/.codex").expanduser().resolve()
        plugins = (home / "plugins").resolve()
    except (OSError, RuntimeError, ValueError):
        return None

    hooks = installed_hooks(plugins)
    if hooks:
        return hooks[0]

    try:
        lines = (home / "vantage" / "current").read_text(encoding="utf-8").split("\n")
    except (OSError, ValueError):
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
