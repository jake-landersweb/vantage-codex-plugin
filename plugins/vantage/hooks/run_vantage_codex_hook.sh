#!/bin/sh

python_path="${VANTAGE_CODEX_PYTHON:-}"
if [ -z "$python_path" ]; then
  python_path="$(command -v python3 2>/dev/null || true)"
  if [ "$python_path" = "/usr/bin/python3" ] && [ "$(uname -s)" = "Darwin" ]; then
    while IFS= read -r candidate; do
      if [ -f "$candidate" ] && [ -x "$candidate" ]; then
        python_path="$candidate"
        break
      fi
    done <<EOF
${VANTAGE_CODEX_PYTHON_CANDIDATES-/opt/homebrew/bin/python3
/usr/local/bin/python3
/Library/Frameworks/Python.framework/Versions/Current/bin/python3}
EOF
  fi
fi

if [ -z "$python_path" ] || [ ! -x "$python_path" ]; then
  exit 0
fi

if [ "$python_path" = "/usr/bin/python3" ] && command -v xcode-select >/dev/null 2>&1; then
  if ! xcode-select -p >/dev/null 2>&1; then
    exit 0
  fi
fi

script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
launcher="${script_dir}/run_vantage_codex_hook.py"
[ -f "$launcher" ] || exit 0
if [ "${1:-}" = spool ]; then
  [ -f "$script_dir/../enabled" ] || exit 0
  umask 077
  spool="$script_dir/../model-requests"
  if [ ! -d "$spool" ]; then
    mkdir -p "$spool" 2>/dev/null || exit 0
  fi

  pending=$(mktemp "$spool/pending.XXXXXXXX" 2>/dev/null) || exit 0
  trap 'rm -f "$pending" 2>/dev/null' EXIT
  trap 'exit 0' HUP INT TERM
  if cat 2>/dev/null > "$pending"; then
    mv "$pending" "$spool/request.${pending##*.}" 2>/dev/null && trap - EXIT
  fi
  exit 0
fi

exec "$python_path" -I "$launcher" "$@"
