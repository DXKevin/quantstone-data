#!/usr/bin/env bash

set -euo pipefail

PROJECT_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
SERVICE="quantstone-data.service"
PORT="${QUANTSTONE_PORT:-5173}"

require_runtime() {
    [[ -x "$PROJECT_ROOT/.venv/bin/uvicorn" ]] || {
        echo "缺少后端环境，请先安装 Python 依赖。" >&2
        exit 1
    }
    [[ -f "$PROJECT_ROOT/web/dist/index.html" ]] || {
        echo "缺少前端构建产物，请先在 web 目录运行 npm run build。" >&2
        exit 1
    }
    [[ -f "$PROJECT_ROOT/.env" ]] || {
        echo "缺少 $PROJECT_ROOT/.env。" >&2
        exit 1
    }
    [[ -f "$HOME/.config/systemd/user/$SERVICE" ]] || {
        echo "尚未安装 $SERVICE，请先安装 deploy/quantstone-data.service。" >&2
        exit 1
    }
}

print_access_urls() {
    local found=0
    local address
    for address in $(hostname -I 2>/dev/null || true); do
        case "$address" in
            10.* | 192.168.*)
                ;;
            172.*)
                local second_octet="${address#172.}"
                second_octet="${second_octet%%.*}"
                if ((second_octet < 16 || second_octet > 31)); then
                    continue
                fi
                ;;
            *)
                continue
                ;;
        esac
        echo "局域网访问：http://$address:$PORT"
        found=1
    done
    if [[ "$found" -eq 0 ]]; then
        echo "局域网访问：http://<服务器内网IP>:$PORT"
    fi
}

start_service() {
    require_runtime
    systemctl --user start "$SERVICE"
    for _ in {1..40}; do
        if curl --fail --silent --output /dev/null "http://127.0.0.1:$PORT/health"; then
            echo "QuantStone Data 已启动。"
            print_access_urls
            return
        fi
        if ! systemctl --user is-active --quiet "$SERVICE"; then
            break
        fi
        sleep 0.5
    done
    echo "服务启动失败，最近日志：" >&2
    journalctl --user -u "$SERVICE" -n 30 --no-pager >&2 || true
    exit 1
}

case "${1:-start}" in
    start)
        start_service
        ;;
    stop)
        systemctl --user stop "$SERVICE"
        ;;
    restart)
        require_runtime
        systemctl --user restart "$SERVICE"
        echo "QuantStone Data 已重启。"
        print_access_urls
        ;;
    status)
        systemctl --user status "$SERVICE" --no-pager
        ;;
    logs)
        journalctl --user -u "$SERVICE" -n 60 --no-pager
        ;;
    *)
        echo "用法：$0 {start|stop|restart|status|logs}" >&2
        exit 2
        ;;
esac
