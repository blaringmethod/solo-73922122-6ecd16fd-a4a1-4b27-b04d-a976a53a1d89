#!/usr/bin/env bash
# 一键自检：先跑 pytest 语义套件（含改速/竞态/改速后回单），再用临时 SQLite
# 在 8123 端口启动服务，最后跑 scripts/verify_http.py 的 79 项端到端断言
# （遮屏跨句 / 回单 / 幂等 / 改速跨句 / 改速后回单 / 原回单留存 / 并发）。
# 不依赖 Docker；容器化验收请用 `docker compose up --build` 后运行 scripts/demo.sh。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT}"

PY="${PYTHON:-${ROOT}/.venv/bin/python}"
if [[ ! -x "${PY}" ]]; then
  PY="python3"
fi
echo "使用解释器：${PY}"

echo "--- 1/3  pytest 语义套件 ---"
if "${PY}" -m pytest --version >/dev/null 2>&1; then
  "${PY}" -m pytest -q
else
  echo "未安装 pytest，跳过（可先 pip install -r requirements-dev.txt）"
fi

echo "--- 2/3  启动临时服务（临时数据库）---"
export DB_PATH="$(mktemp -d)/errata-selfcheck.db"
# 端口：显式 SELFCHECK_PORT 优先；否则由内核分配一个空闲端口，
# 避免与本机残留的同名演示服务（如默认 8123）撞端口而打到旧进程。
if [[ -n "${SELFCHECK_PORT:-}" ]]; then
  PORT="${SELFCHECK_PORT}"
else
  PORT="$("${PY}" -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1]); s.close()')"
fi
export PORT
echo "使用端口：${PORT}"
"${PY}" -m uvicorn app.main:app --host 127.0.0.1 --port "${PORT}" \
  >"${TMPDIR:-/tmp}/errata-selfcheck.log" 2>&1 &
SRV_PID=$!
cleanup() { kill "${SRV_PID}" 2>/dev/null || true; }
trap cleanup EXIT

"${PY}" - <<'PY'
import time
import urllib.request
for _ in range(60):
    try:
        with urllib.request.urlopen("http://127.0.0.1:%s/api/health" % __import__("os").environ.get("PORT", "8123"), timeout=2) as r:
            if r.status == 200:
                print("服务已就绪")
                break
    except Exception:
        time.sleep(0.5)
else:
    raise SystemExit("服务启动超时，见 errata-selfcheck.log")
PY

echo "--- 3/3  HTTP 端到端核对 ---"
"${PY}" scripts/verify_http.py --base-url "http://127.0.0.1:${PORT}"

echo
echo "SELFCHECK OK"
