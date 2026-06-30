#!/usr/bin/env bash
# Miroo Router — management CLI
cd "$(dirname "$0")"

CMD="${1:-status}"
USER="ubuntu"

svc="miroo-router@${USER}"

case "$CMD" in
    start)
        systemctl start "$svc" ; echo "Started"; systemctl status "$svc" --no-pager ;;
    stop)
        systemctl stop "$svc"; echo "Stopped" ;;
    restart)
        systemctl restart "$svc"; echo "Restarted"; systemctl status "$svc" --no-pager ;;
    status)
        systemctl status "$svc" --no-pager ;;
    logs)
        journalctl -u "$svc" -f ;;
    install)
        sudo bash ./install-systemd.sh "$USER" ;;
    run)
        source venv/bin/activate
        python3 -m uvicorn miroo_router.server:app --host 0.0.0.0 --port 8765 --reload ;;
    *)
        echo "Usage: ./manage.sh {start|stop|restart|status|logs|install|run}"
        ;;
esac
