#!/usr/bin/env bash
# 纯逻辑自检：不连真实评测节点，全部走 fake gateway。
set -u
REPO="$(cd "$(dirname "$0")/.." && pwd)"
PY="${CHECK_PYTHON:-}"
if [ -z "$PY" ]; then
  if command -v python3 >/dev/null 2>&1; then PY="python3"; else PY="python"; fi
fi
if PYTHONPATH="$REPO/src${PYTHONPATH:+:$PYTHONPATH}" "$PY" -m pytest -q -p no:cacheprovider "$REPO/tests" --basetemp "$REPO/.pytest_tmp"; then
  echo "[ok] tests passed"
  exit 0
fi
echo "[fail] tests failed"
exit 1
