#!/usr/bin/env bash
# Startet das Access-Point-Terminal-Dashboard mit den nötigen Root-Rechten.
set -e
cd "$(dirname "$0")"

if [ "$EUID" -ne 0 ]; then
    echo "Starte mit sudo neu (root wird für ip/iw/hostapd/dnsmasq/iptables benötigt) …"
    exec sudo -E "$0" "$@"
fi

# Sicherstellen, dass /usr/sbin & /sbin im PATH sind (dort liegen iw,
# hostapd, dnsmasq, iptables) - "sudo -E" gibt sonst nur das PATH des
# aufrufenden Nutzers weiter, dem diese Verzeichnisse oft fehlen.
export PATH="/usr/sbin:/sbin:/usr/bin:/bin:$PATH"

# Keine externen Python-Pakete mehr nötig (kein Flask) - curses & json
# sind Teil der Python-Standardbibliothek.
exec python3 ap_tui.py "$@"
