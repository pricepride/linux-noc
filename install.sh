#!/usr/bin/env bash
set -euo pipefail

INSTALL_DIR="/opt/linux-noc"
PORT="${1:-8080}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "[1/3] 관제 파일 설치 중 (${INSTALL_DIR})..."
sudo mkdir -p "${INSTALL_DIR}"
sudo cp "${SCRIPT_DIR}/server.py" "${SCRIPT_DIR}/index.html" "${INSTALL_DIR}/"
sudo chmod +x "${INSTALL_DIR}/server.py"

echo "[2/3] systemd 서비스 등록 중 (linux-noc.service)..."
sudo tee /etc/systemd/system/linux-noc.service >/dev/null <<EOF
[Unit]
Description=00 Linux Server NOC Monitoring Dashboard
After=network.target

[Service]
Type=simple
WorkingDirectory=${INSTALL_DIR}
ExecStart=/usr/bin/python3 ${INSTALL_DIR}/server.py --host 0.0.0.0 --port ${PORT}
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now linux-noc.service

IP_ADDR="$(hostname -I | awk '{print $1}')"
IP_ADDR="${IP_ADDR:-192.168.1.67}"
echo "[3/3] 설치 완료!"
echo "=========================================================="
echo " PC 웹브라우저에서 아래 주소로 접속하세요:"
echo "   http://${IP_ADDR}:${PORT}/"
echo ""
echo " 방화벽(UFW)을 사용 중이라면 포트를 열어주세요:"
echo "   sudo ufw allow ${PORT}/tcp"
echo "=========================================================="
