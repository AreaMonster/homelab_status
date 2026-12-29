#!/bin/sh
# Installs the homelab dashboard agent as a systemd service on this Linux host.
#
#   sudo sh install.sh vm          virtual machines and LXC containers
#   sudo sh install.sh baremetal   physical machines (adds temperatures, SMART, ZFS/RAID health)
#   sudo sh install.sh proxmox     a Proxmox VE node (adds its VMs, containers, storage, quorum)
#   sudo sh install.sh truenas     TrueNAS (run it from a folder on one of your pools)
#   sudo sh install.sh             works out which one fits
#
# Optional: AGENT_TOKEN=secret sudo -E sh install.sh proxmox   (the collector then needs token = "secret")
set -e
# Work from the folder this script is in, wherever it's run from.
cd "$(dirname "$0")"
PROFILE="${1:-auto}"
case "$PROFILE" in auto|vm|baremetal|proxmox|truenas) ;; *) echo "Unknown version '$PROFILE'. Use vm, baremetal, proxmox, truenas or leave it out."; exit 1;; esac
[ "$(id -u)" = 0 ] || { echo "Run it with sudo."; exit 1; }
command -v python3 >/dev/null || { echo "python3 is needed first (apt install python3)."; exit 1; }

if [ "$PROFILE" = auto ] && [ -x /usr/bin/midclt ]; then PROFILE=truenas; fi
if [ "$PROFILE" = truenas ]; then
  # TrueNAS replaces its system folders with every update, so nothing is installed
  # there. The agent runs from this folder, started by a TrueNAS "Post Init" script.
  DIR=$(pwd -P)
  command -v midclt >/dev/null || { echo "This isn't TrueNAS. Use baremetal instead."; exit 1; }
  case "$DIR" in /mnt/*/*) ;; *) echo "Put the repo on one of your pools first, like /mnt/tank/homelab_status, and run this from there."; exit 1;; esac
  case "$DIR" in *[!A-Za-z0-9/._-]*) echo "The folder's path may only have letters, digits, dots, dashes and underscores."; exit 1;; esac
  umask 077
  { echo "AGENT_TOKEN='${AGENT_TOKEN:-}'"; echo "AGENT_DOCKER='${AGENT_DOCKER:-1}'"; } > truenas.env
  sh truenas-start.sh
  CMD="sh $DIR/truenas-start.sh"
  if midclt call initshutdownscript.query 2>/dev/null | grep -qF "$CMD"; then
    echo "It already starts with TrueNAS."
  elif midclt call initshutdownscript.create "{\"type\": \"COMMAND\", \"command\": \"$CMD\", \"when\": \"POSTINIT\", \"enabled\": true, \"timeout\": 30, \"comment\": \"Homelab dashboard agent\"}" >/dev/null 2>&1; then
    echo "Added to TrueNAS under System > Advanced Settings > Init/Shutdown Scripts, so it starts with the machine."
  else
    echo "Couldn't add it to TrueNAS's start-up. Add it by hand under System > Advanced Settings > Init/Shutdown Scripts:"
    echo "  Type: Command   When: Post Init   Command: $CMD"
  fi
  sleep 7
  systemctl is-active --quiet homelab-agent || { echo "The agent didn't start. See: journalctl -u homelab-agent"; exit 1; }
  echo
  echo "Agent (TrueNAS) is running on port 9101. Add this host on the dashboard with the address $(hostname -I 2>/dev/null | awk '{print $1}')"
  exit 0
fi

if [ "$PROFILE" = auto ]; then
  PROFILE=$(python3 -c "import sys; sys.path.insert(0, '.'); import agent; print(agent.detect_profile()[0])")
  echo "Detected: $PROFILE"
fi

if [ "$PROFILE" != vm ] && ! command -v smartctl >/dev/null; then
  if command -v apt-get >/dev/null; then
    echo "Installing smartmontools for drive health..."
    apt-get install -y -q smartmontools >/dev/null || echo "Couldn't install smartmontools; drive health will be skipped."
  else
    echo "Tip: install smartmontools to get drive health."
  fi
fi

install -D -m 755 agent.py /opt/homelab-agent/agent.py
if [ "$PROFILE" = baremetal ]; then
  install -m 755 calibrate.py /opt/homelab-agent/calibrate.py   # see "Power per machine" in the README
fi
if [ "$PROFILE" != vm ] && command -v ipmitool >/dev/null; then
  # Servers with IPMI measure their own power. Load its drivers now and at every start.
  if modprobe ipmi_si 2>/dev/null && modprobe ipmi_devintf 2>/dev/null; then
    printf 'ipmi_si\nipmi_devintf\n' > /etc/modules-load.d/homelab-agent.conf
  fi
fi

if [ "$PROFILE" = vm ]; then
  # Needs no special rights: run as a throwaway user.
  USERLINES="DynamicUser=yes
ProtectSystem=strict"
  # To list Docker containers it needs the Docker socket. It only reads from it.
  # Set AGENT_DOCKER=0 when running this script to leave Docker out.
  if [ "${AGENT_DOCKER:-1}" != 0 ] && getent group docker >/dev/null 2>&1; then
    USERLINES="$USERLINES
SupplementaryGroups=docker"
    echo "Docker found: the agent will list its containers."
  fi
else
  # SMART and pvesh need root. Keep the rest of the system read-only to it.
  USERLINES="User=root
ProtectSystem=full"
fi

cat > /etc/systemd/system/homelab-agent.service <<UNIT
[Unit]
Description=Homelab dashboard agent ($PROFILE) on :9101
After=network-online.target
Wants=network-online.target

[Service]
ExecStart=/usr/bin/python3 /opt/homelab-agent/agent.py --profile $PROFILE
Environment=AGENT_LISTEN=0.0.0.0:9101
Environment=AGENT_TOKEN=${AGENT_TOKEN:-}
Environment=AGENT_DOCKER=${AGENT_DOCKER:-1}
$USERLINES
ProtectHome=read-only
NoNewPrivileges=yes
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload
systemctl enable homelab-agent >/dev/null 2>&1
systemctl restart homelab-agent
sleep 7
if command -v curl >/dev/null; then
  curl -s ${AGENT_TOKEN:+-H "Authorization: Bearer $AGENT_TOKEN"} http://127.0.0.1:9101/metrics.json | head -c 400; echo
fi
echo
echo "Agent ($PROFILE) is running on port 9101. Add this host to config.toml with:"
echo "  agent = \"http://$(hostname -I 2>/dev/null | awk '{print $1}'):9101\""
