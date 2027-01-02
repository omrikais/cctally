#!/bin/bash
# usage: run-transcripts.sh {migrate|rebuild|moved-root|steady|speed} SRC_ROOT TAG TREE
#            [--data DIR] [--kill-after BATCHES] [--unreadable FILE]
#            [--retention-days N] [--deadline SECONDS]
#            [--port N] [--warm SECONDS] [--measure SECONDS] [--words WORD...]
#        run-transcripts.sh self-test TREE OLD_TREE
#
# One measured run of the transcript store (#945 spec §13, `transcripts.py`).
# Each part runs alone, ends by itself and prints how far it is.
#
#   migrate     `cache-sync` on the data folder of an older version (P1, P3, P4)
#   rebuild     `cache-sync --rebuild` (P1, P2, P4)
#   moved-root  another CODEX_HOME with the same rollouts, the old one gone,
#               against a `cache-sync --rebuild --source codex` on a clone (P6)
#   steady      a dashboard while 100 KiB a minute are appended (P5)
#   speed       opening and searching over HTTP; TREE may be an older version
#               with its own data (P7)
#
#   SRC_ROOT    a closed copy: data/, claude*/projects and codex*/sessions, at
#               the place that data/ names the transcripts by (source.json may
#               name the folders). It is read in place and never written;
#               moved-root renames its Codex homes for a while and back. The
#               live installation is refused.
#   --data DIR  start from this data folder instead of SRC_ROOT/data: the clone
#               that an earlier part left (its path is printed at the end).
#   --kill-after  SIGKILL after that many committed batches, then start again.
#   --unreadable  every open of this transcript fails, as without permission.
#
# Everything goes below WRITE_ATTRIBUTION_SCRATCH, which has to be on the APFS
# volume of the source: run-TAG (result.json, traces, logs), clone-TAG (the data
# folder; kept for the next part, remove it yourself) and writer (the roots that
# the second process and the appender write).
# Exit 0: every limit is kept. 1: a valid run missed one. 2: not valid.
set -u
P=$(cd "$(dirname "$0")" && pwd)
WA_COPY_INPUT=1
export WRITE_ATTRIBUTION_INPUTS=copy
. "$P/_inputs.sh"
X=${WRITE_ATTRIBUTION_SCRATCH:?set WRITE_ATTRIBUTION_SCRATCH to a folder on the external drive}
[ "$(uname)" = Darwin ] || { echo "macOS only: the write counter is its kernel's" >&2; exit 2; }
PY=${WA_PYTHON:-$(command -v python3)}
case $PY in /usr/bin/*) echo "the interposer cannot be loaded into $PY; set WA_PYTHON" >&2; exit 2 ;; esac
if [ "${1:-}" = self-test ]; then
  [ $# = 3 ] || { sed -n '2,6p' "$0" >&2; exit 2; }
  exec "$PY" "$P/transcripts_selftest.py" "$X" "$2" "$3"
fi
[ $# -ge 4 ] || { sed -n '2,6p' "$0" >&2; exit 2; }
MODE=$1; SRC=$2; TAG=$3; TREE=$4; shift 4
wa_refuse_live_store "$X" || exit 2
OUT=$X/run-$TAG; ROOT=$X/clone-$TAG
{ [ -e "$OUT" ] || [ -e "$ROOT" ]; } && { echo "run or clone exists; use a fresh TAG" >&2; exit 2; }
mkdir -p "$OUT" "$X/tmp"
export TMPDIR=$X/tmp/
LIMIT=21600; PREVIOUS=
for ARG in "$@"; do [ "$PREVIOUS" = --deadline ] && LIMIT=$ARG; PREVIOUS=$ARG; done
# A killed moved-root run cannot bring the Codex homes of SRC_ROOT back itself.
RUN=
bring_back() {
  [ -n "$RUN" ] && { wa_kill 9 "-$RUN"; wait "$RUN" 2>/dev/null; }
  [ -f "$OUT/away.tsv" ] || return 0
  while IFS=$'\t' read -r AWAY PLACE; do
    [ -e "$AWAY" ] && [ ! -e "$PLACE" ] && mv "$AWAY" "$PLACE"
  done < "$OUT/away.tsv"
}
wa_guard $((LIMIT + 600)) bring_back
DYLIB=$OUT/wtrace.dylib
clang -O2 -dynamiclib -o "$DYLIB" "$P/wtrace.c" || { echo "wtrace build failed" >&2; exit 2; }
if [ "${WA_INTERPOSER_TESTED:-0}" = 1 ]; then
  echo "tested by the self-test that started this run" > "$OUT/selftest.txt"
elif ! WTRACE_TEST_PAUSE_US=300000 DYLD_INSERT_LIBRARIES=$DYLIB WTRACE_DYLIB=$DYLIB \
    "$PY" "$P/selftest.py" "$OUT/selftest" > "$OUT/selftest.txt" 2>&1; then
  cat "$OUT/selftest.txt" >&2; echo "the interposer's self-test failed" >&2; exit 2
fi
"$PY" "$P/transcripts.py" "$MODE" "$SRC" "$TAG" "$TREE" --out "$OUT" --clone "$ROOT" \
  --writer "$X/writer" --dylib "$DYLIB" --python "$PY" "$@" &
RUN=$!
wait "$RUN"; RC=$?; RUN=
echo "result: $OUT/result.json"
[ -d "$ROOT/data" ] && echo "data folder for the next part: --data $ROOT/data"
echo "__exit_status=$RC"
exit $RC
