#!/usr/bin/env bash

set -euo pipefail

PROJECT_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
UNIT_SOURCE="$PROJECT_ROOT/deploy/quantstone-data.service"
UNIT_DIRECTORY="$HOME/.config/systemd/user"
UNIT_TARGET="$UNIT_DIRECTORY/quantstone-data.service"

[[ -f "$PROJECT_ROOT/.env" ]] || {
    echo "缺少 $PROJECT_ROOT/.env。" >&2
    exit 1
}
[[ -x "$PROJECT_ROOT/.venv/bin/uvicorn" ]] || {
    echo "缺少后端环境，请先安装 Python 依赖。" >&2
    exit 1
}

npm --prefix "$PROJECT_ROOT/web" run build
mkdir -p "$UNIT_DIRECTORY"
install -m 0644 "$UNIT_SOURCE" "$UNIT_TARGET"
systemctl --user daemon-reload
systemctl --user enable --now quantstone-data.service
loginctl enable-linger "$USER"

echo "QuantStone Data 服务已安装并启用开机自启。"
systemctl --user status quantstone-data.service --no-pager
