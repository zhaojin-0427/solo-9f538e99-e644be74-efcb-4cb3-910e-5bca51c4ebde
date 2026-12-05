#!/usr/bin/env bash
# 端到端业务剧本演示：先确保 API 已启动，再运行带断言的演示脚本。
# 用法：BASE_URL=http://127.0.0.1:8000 scripts/demo.sh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"

echo "等待 API 健康检查通过：${BASE_URL}/health ..."
for i in $(seq 1 30); do
  if python3 - <<PY
import urllib.request, sys
try:
    r = urllib.request.urlopen("${BASE_URL}/health", timeout=3)
    sys.exit(0 if r.status == 200 else 1)
except Exception:
    sys.exit(1)
PY
  then
    echo "API 已就绪。"
    break
  fi
  if [[ "${i}" == "30" ]]; then
    echo "API 30 次尝试后仍不可用，请先运行：docker compose up --build" >&2
    exit 1
  fi
  sleep 1
done

exec python3 "${SCRIPT_DIR}/demo_flow.py" "${BASE_URL}"
