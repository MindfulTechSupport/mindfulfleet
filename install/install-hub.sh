#!/usr/bin/env bash
# Installs the MindfulFleet hub and dashboard as a service. Run with sudo.
set -euo pipefail

[[ "$(id -u)" -eq 0 ]] || { echo "Please run with sudo." >&2; exit 1; }
SOURCE="$(cd "$(dirname "$0")/.." && pwd)"
PORT="${1:-8742}"
case "$PORT" in ''|*[!0-9]*) echo "Port must be a number." >&2; exit 1 ;; esac

id mindful-fleet >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin mindful-fleet

install -d -m 755 /opt/mindful-fleet/hub/dashboard
# Every module the hub needs, so a new one can't be left behind.
install -m 644 "$SOURCE"/hub/*.py /opt/mindful-fleet/hub/
chmod 755 /opt/mindful-fleet/hub/mindful_fleet_hub.py
install -m 644 "$SOURCE"/hub/dashboard/* /opt/mindful-fleet/hub/dashboard/
# Fleet Engine files: start. The engine and the flavor the hub reads its name, settings and port from (doc 22).
for part in engine addons flavors packs; do
  while IFS= read -r -d '' dir; do
    install -d -m 755 "/opt/mindful-fleet/${dir#"$SOURCE"/}"
  done < <(find "$SOURCE/$part" -type d -not -name __pycache__ -print0)
  while IFS= read -r -d '' file; do
    install -m 644 "$file" "/opt/mindful-fleet/${file#"$SOURCE"/}"
  done < <(find "$SOURCE/$part" -type f -not -path '*/__pycache__/*' -print0)
done
# Fleet Engine files: end
# History and Export moved to packs/plus in 0.3.0; take away the copies older versions left beside the hub.
rm -f /opt/mindful-fleet/hub/history_store.py /opt/mindful-fleet/hub/xlsx.py
# The Pi tools (tidy, Wi-Fi watchdog) work on a hub-only computer too.
install -d -m 755 /opt/mindful-fleet/tools
install -m 755 "$SOURCE"/tools/mindful_fleet_tools.py /opt/mindful-fleet/tools/

install -d -m 750 -o root -g mindful-fleet /etc/mindful-fleet
EXTRA=""
if [[ -f /etc/mindful-fleet/hub.env ]]; then
  TOKEN="$(sed -n 's/^MINDFUL_FLEET_TOKEN=//p' /etc/mindful-fleet/hub.env)"
  # Keep the owner's own lines, such as MINDFUL_FLEET_ALLOWED_HOSTS, through every update.
  EXTRA="$(grep -vE '^MINDFUL_FLEET_(TOKEN|PORT|STATE)=' /etc/mindful-fleet/hub.env || true)"
else
  TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
fi
umask 027
{
  echo "MINDFUL_FLEET_TOKEN=$TOKEN"
  echo "MINDFUL_FLEET_PORT=$PORT"
  echo "MINDFUL_FLEET_STATE=/var/lib/mindful-fleet/fleet.json"
  if [[ -n "$EXTRA" ]]; then printf '%s\n' "$EXTRA"; fi
} > /etc/mindful-fleet/hub.env
chown root:mindful-fleet /etc/mindful-fleet/hub.env
chmod 640 /etc/mindful-fleet/hub.env

cat > /etc/systemd/system/mindful-fleet-hub.service <<'EOF'
[Unit]
Description=MindfulFleet hub and dashboard
After=network-online.target
Wants=network-online.target

[Service]
User=mindful-fleet
EnvironmentFile=/etc/mindful-fleet/hub.env
ExecStart=/usr/bin/python3 /opt/mindful-fleet/hub/mindful_fleet_hub.py
StateDirectory=mindful-fleet
RuntimeDirectory=mindful-fleet-hub
Restart=always
RestartSec=5
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes

[Install]
WantedBy=multi-user.target
EOF

bash "$SOURCE/install/install-updater.sh"
systemctl daemon-reload
systemctl enable mindful-fleet-hub >/dev/null
systemctl restart mindful-fleet-hub

IP="$(hostname -I | awk '{print $1}')"
echo
echo "Hub installed."
echo "Dashboard:  http://$IP:$PORT/"
echo "Fleet token (keep this private):  $TOKEN"
echo
if [[ ! -f /var/lib/mindful-fleet/password.json ]]; then
  echo "Next, give the dashboard a password, so only you can open it:"
  echo "  sudo mindful-fleet password"
  echo
fi
echo "To add a computer, including this one, paste this line on it:"
echo "curl -fsSL https://raw.githubusercontent.com/MindfulTechSupport/mindfulfleet/release/install.sh | sudo bash -s -- join http://$IP:$PORT $TOKEN"
