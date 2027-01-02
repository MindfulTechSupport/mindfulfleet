#!/usr/bin/env bash
# Installs the update command and a daily update check. Called by the other installers.
set -euo pipefail
SOURCE="$(cd "$(dirname "$0")/.." && pwd)"

install -d -m 755 /opt/mindful-fleet /etc/mindful-fleet
install -m 644 "$SOURCE/VERSION" /opt/mindful-fleet/VERSION
install -m 755 "$SOURCE/install/mindful-fleet" /usr/local/bin/mindful-fleet
install -m 755 "$SOURCE/install/xmrig-api.py" /opt/mindful-fleet/xmrig-api.py
[[ -f /etc/mindful-fleet/update.conf ]] || printf 'AUTO_UPDATE=on\nSKIP_VERSION=\nINTERVAL=daily\n' > /etc/mindful-fleet/update.conf

cat > /etc/systemd/system/mindful-fleet-update.service <<'UNIT'
[Unit]
Description=MindfulFleet update check
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/bin/mindful-fleet update --auto
UNIT

# A random delay keeps a whole fleet from restarting at the same moment.
# "mindful-fleet every" changes the schedule with a separate file that updates don't touch.
cat > /etc/systemd/system/mindful-fleet-update.timer <<'UNIT'
[Unit]
Description=Daily MindfulFleet update check

[Timer]
OnCalendar=daily
RandomizedDelaySec=6h
Persistent=true

[Install]
WantedBy=timers.target
UNIT

# "Update all" on the dashboard: the hub or the reporter (neither is root) leaves a request file, and this starts the
# updater. The file only means "now": what gets installed is always the official release.
cat > /etc/systemd/system/mindful-fleet-update-now.path <<'UNIT'
[Unit]
Description=Start a MindfulFleet update when the dashboard asks for one

[Path]
PathExists=/run/mindful-fleet-hub/update
PathExists=/run/mindful-fleet-reporter/update

[Install]
WantedBy=paths.target
UNIT
cat > /etc/systemd/system/mindful-fleet-update-now.service <<'UNIT'
[Unit]
Description=MindfulFleet update, asked for on the dashboard

[Service]
Type=oneshot
ExecStartPre=/bin/rm -f /run/mindful-fleet-hub/update /run/mindful-fleet-reporter/update
ExecStart=/usr/local/bin/mindful-fleet update --asked
UNIT

systemctl daemon-reload
systemctl enable --now mindful-fleet-update.timer mindful-fleet-update-now.path >/dev/null 2>&1
