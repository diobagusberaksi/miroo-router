#!/usr/bin/env bash
# Install Miroo Router systemd service (run as root)
set -e
USER="${1:-ubuntu}"
if [ "$USER" = "root" ]; then
    echo "Please specify non-root user: sudo ./install-systemd.sh ubuntu"
    exit 1
fi

cp "$(dirname "$0")/miroo-router@.service" /etc/systemd/system/miroo-router@${USER}.service
systemctl daemon-reload
systemctl enable miroo-router@${USER}
systemctl restart miroo-router@${USER}
echo "Service installed for user ${USER}"
echo "Status: systemctl status miroo-router@${USER}"
