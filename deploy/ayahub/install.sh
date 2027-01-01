#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
umask 077
: "${LAN_IP:?Set LAN_IP to the server LAN address}"
: "${CI_DIR:?Set CI_DIR to the AyaCI directory}"
: "${MODEL_DIR:?Set MODEL_DIR to the model library}"
test -d "$MODEL_DIR"
test -x "$CI_DIR/bin/dagu"
mkdir -p data/jobs "$MODEL_DIR/AyaHub" "$HOME/.config/systemd/user"
if [[ ! -s data/password ]]; then openssl rand -hex 20 > data/password; fi
chmod 600 data/password
cat > .env <<ENV
PUID=$(id -u)
PGID=$(id -g)
LAN_IP=$LAN_IP
DAGU_URL=http://$LAN_IP:8765
MODEL_DIR=$MODEL_DIR
CI_DIR=$CI_DIR
ENV
cat > "$CI_DIR/dagu/dags/ayahub.yaml" <<DAG
description: AyaHub verified model downloads and local SHA256 checks
hist_retention_days: 7
params:
  - JOB: invalid
steps:
  - id: models
    run: /usr/bin/python3 "$PWD/bridge.py" run
DAG
DAGU_HOME="$CI_DIR/dagu" "$CI_DIR/bin/dagu" validate "$CI_DIR/dagu/dags/ayahub.yaml"
cat > "$HOME/.config/systemd/user/ayahub-dispatch.service" <<UNIT
[Service]
Type=oneshot
WorkingDirectory=$PWD
EnvironmentFile=$PWD/.env
ExecStart=/usr/bin/python3 $PWD/bridge.py
UMask=0077
UNIT
cat > "$HOME/.config/systemd/user/ayahub-dispatch.timer" <<UNIT
[Timer]
OnBootSec=20
OnUnitInactiveSec=15
AccuracySec=2
[Install]
WantedBy=timers.target
UNIT
docker compose up -d --pull never
systemctl --user daemon-reload
systemctl --user enable --now ayahub-dispatch.timer
systemctl --user start ayahub-dispatch.service
