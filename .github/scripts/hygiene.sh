#!/usr/bin/env bash
# Repository hygiene checks (see docs/ci.md). Run from the repository root.
set -u
fail=0
report() { echo "FAIL: $1"; fail=1; }

# Every check below reads the list of tracked files. Without that list (no Git, or not a checkout)
# nothing would be checked, so stop here instead of reporting OK.
if ! tracked=$(git -c core.quotePath=false ls-files) || [ -z "$tracked" ]; then
  report "Git lists no tracked files here, so nothing was checked"
  exit "$fail"
fi

# 1. Raw host data and run outputs must not be tracked.
bad=$(printf '%s\n' "$tracked" | grep -E '^(local|runs)/' || true)
[ -z "$bad" ] || report "tracked files under local/ or runs/:
$bad"

# 2. No absolute home paths or email addresses in tracked text files.
# Allow-list: license files, and this script (it holds the patterns).
allow='^(LICENSE|NOTICE|\.github/scripts/hygiene\.sh)$'
home_re='/home/[A-Za-z0-9_.-]+/'
mail_re='[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}'
files=$(printf '%s\n' "$tracked" | grep -Ev "$allow" || true)
while IFS= read -r f; do
  [ -f "$f" ] || continue
  grep -Iq . "$f" || continue   # skip binary and empty files
  hits=$(grep -InE -e "$home_re" -e "$mail_re" "$f" || true)
  [ -z "$hits" ] || report "home path or email address in $f:
$hits"
done <<< "$files"

# 3. No tracked file over 5 MB.
limit=$((5 * 1024 * 1024))
while IFS= read -r f; do
  [ -f "$f" ] || continue
  size=$(wc -c < "$f")
  [ "$size" -le "$limit" ] || report "file over 5 MB ($size bytes): $f"
done <<< "$tracked"

[ "$fail" -eq 0 ] && echo "hygiene: OK"
exit "$fail"
