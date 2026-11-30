#!/bin/sh

umask 077
spool="${0%/*}/../model-requests"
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
