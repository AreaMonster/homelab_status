#!/bin/sh
# Starts the agent on TrueNAS. TrueNAS runs this after every boot (Post Init),
# and install.sh runs it after an update.
cd "$(dirname "$0")" || exit 1
DIR=$(pwd -P)
AGENT_TOKEN=""
AGENT_DOCKER=1
[ -f truenas.env ] && . ./truenas.env
systemctl stop homelab-agent 2>/dev/null
systemctl reset-failed homelab-agent 2>/dev/null
exec systemd-run --quiet --unit homelab-agent --description "Homelab dashboard agent (TrueNAS) on :9101" \
  -p Restart=always -p RestartSec=5 -p NoNewPrivileges=yes -p ProtectHome=read-only \
  --setenv=AGENT_LISTEN=0.0.0.0:9101 --setenv=AGENT_TOKEN="$AGENT_TOKEN" --setenv=AGENT_DOCKER="$AGENT_DOCKER" \
  --setenv=AGENT_INSTALL="$(dirname "$DIR")" --setenv=PYTHONDONTWRITEBYTECODE=1 \
  /usr/bin/python3 "$DIR/agent.py" --profile baremetal
