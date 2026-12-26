#!/usr/bin/env bash
# Starts the access point terminal dashboard with the required root privileges.
set -e
cd "$(dirname "$0")"

if [ "$EUID" -ne 0 ]; then
    echo "Restarting with sudo (root is needed for ip/iw/hostapd/dnsmasq/iptables) …"
    exec sudo -E "$0" "$@"
fi

# Make sure /usr/sbin & /sbin are in PATH (that is where iw, hostapd,
# dnsmasq and iptables live) - otherwise "sudo -E" only passes on the
# calling user's PATH, which often lacks these directories.
export PATH="/usr/sbin:/sbin:/usr/bin:/bin:$PATH"

# No external Python packages needed any more (no Flask) - curses & json
# are part of the Python standard library.
exec python3 ap_tui.py "$@"
