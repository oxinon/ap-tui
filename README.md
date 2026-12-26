# Access Point Dashboard (terminal version)

*Deutsche Version: [README_de.md](README_de.md)*

A standalone Python application that turns your USB Wi-Fi dongle (e.g. Realtek `0bda:c811`, 802.11ac) or an internal
PCIe card (e.g. MediaTek MT7921, Wi-Fi 6) into an access point — as an **htop-like terminal dashboard** (`curses`), in
the style of the other ox terminal tools (`hmradio.py`, `dockerdash.py`, `news.py`, `skript.py`) instead of a web
application.

The app controls `hostapd` and `dnsmasq` directly as processes (no NetworkManager, no Docker) and shows card
capabilities, IP configuration and connected devices live.

**History:** this used to be a Flask web server with a browser GUI. Now everything runs in `ap_tui.py` directly in the
terminal. The complete core logic (`ap_manager.py`: interface detection, hostapd/dnsmasq control, NAT, autostart) is
**unchanged** and just as capable as before — only the user interface is a terminal UI instead of HTML/CSS/JS.

## Why not Docker?

An access point needs direct access to the physical Wi-Fi chip in AP mode (`nl80211`), control over the host kernel's
routing/iptables and deep interaction with the network stack. That cannot be mapped cleanly into a container — so this
app runs directly on the Ubuntu host, like a classic system tool.

## Internal PCIe cards (e.g. MediaTek MT7921, Wi-Fi 6)

The app automatically detects every Wi-Fi interface the kernel provides via `iw dev` — whether a USB dongle or an
internal PCIe card like the MT7921. One difference: a PCIe card has no USB ID, so the interface selection dialog simply
shows "usb=–"; that is normal.

Check before the first start:

```bash
lsmod | grep mt76                 # driver loaded? (mt7921e, mt76, …)
iw dev                            # interface name, e.g. wlp58s0
iw list | grep -A 10 "Supported interface modes"   # must contain "* AP"
```

Typical pitfalls with the MT7921:

- **Firmware too old** → `AP` is missing from the mode list, or hostapd aborts with `-EOPNOTSUPP`. Fix:
  `sudo apt install --reinstall linux-firmware` and reboot.
- **Kernel too old** → AP mode on the MT7921 is only really stable from about kernel 5.19/6.x. On Ubuntu 22.04,
  install the HWE kernel if needed: `sudo apt install linux-generic-hwe-22.04`.
- **rfkill block** (airplane mode / Fn key) — the app lifts it automatically at start (`rfkill unblock wifi`); you
  can also check it manually: `rfkill list`.
- **Card is already connected:** since an internal card is usually the computer's normal Wi-Fi connection, the app
  actively disconnects the existing connection at start (`nmcli device disconnect`) before taking over the interface.
  For internet sharing, choose a different interface as the uplink (e.g. Ethernet).
- **One card cannot be uplink and AP at the same time:** for internet forwarding you need a second network
  connection (wired Ethernet or a second Wi-Fi card) as the uplink interface.

## Requirements

```bash
sudo apt update
sudo apt install -y hostapd dnsmasq iw python3
```

No external Python packages needed (no Flask any more) — `curses`, `json` etc. are part of the Python standard
library on Linux.

**Important for the Realtek dongle (chipset RTL8811AU, ID `0bda:c811`):** the standard Ubuntu kernel often has no
driver, or only a limited one (no AP mode), for this chip. You usually need the DKMS driver, e.g.:

```bash
sudo apt install -y dkms git build-essential
git clone https://github.com/morrownr/8811au-20210629.git
cd 8811au-20210629
sudo ./install-driver.sh
```

After installing, check whether the chip supports AP mode:

```bash
iw list | grep -A 10 "Supported interface modes"
```

If `AP` is in the list, the dashboard works right away. The interface selection dialog shows this as well (column
"AP✓"/"AP✗"), so you can see immediately whether your driver setup is right.

`hostapd` and `dnsmasq` must **not** be running as system services (they would collide with the instances the app
starts):

```bash
sudo systemctl disable --now hostapd dnsmasq 2>/dev/null || true
```

The app starts and stops both processes itself, locally in the project, with its own configuration files under `run/`.

## Installation & start

```bash
cd ap-tui
chmod +x run.sh
./run.sh
```

`run.sh` restarts itself with `sudo` (root is needed for `ip`, `iw`, `hostapd`, `dnsmasq`, `iptables`) and then calls
`ap_tui.py`.

Manual start (if you use your own venv or want to call it directly):

```bash
sudo python3 ap_tui.py
```

## Usage

The dashboard has three areas: **Configuration**, **Status** and **Connected devices** — all updated live.

Keys on the main screen:

| Key | Action |
|---|---|
| `c` / `e` | edit configuration |
| `s` | start / stop the access point |
| `a` | enable / disable autostart at system boot |
| `r` | refresh the view (interfaces, regulatory domain, programs) |
| `q` | quit |

On the configuration screen (`c`):

| Key | Action |
|---|---|
| `↑` / `↓` | select field |
| `Enter` / `Space` | edit field (text input, selection list or yes/no toggle) |
| `s` | save & back to the dashboard |
| `Esc` | discard changes & back |

All fields of the former web interface are available:

1. **Wi-Fi interface** — selection list of all detected interfaces with status (UP/DOWN), AP capability, driver and
   USB ID.
2. **SSID, password** (empty = open network, otherwise at least 8 characters, WPA2).
3. **Band (2.4/5 GHz), channel, channel width, Wi-Fi standard** — the channel list is filled live from the actual
   capabilities of your adapter (including a warning/confirmation for DFS channels in the 5 GHz band). If no channel
   list can be determined, you can enter the channel manually as a number.
4. **Hidden SSID** (yes/no).
5. **Network:** AP IP, prefix, netmask, DHCP range, DNS for the clients.
6. **Internet forwarding:** on/off, plus an uplink interface from a selection list (e.g. `eth0`) — the app sets up NAT
   (`iptables MASQUERADE`) and IP forwarding automatically and reverts both when stopping.

After saving (`s`), start the access point from the dashboard (`s` on the main screen). The dashboard shows live:
status, uptime, regulatory domain, autostart status and the table of connected devices (MAC, IP, hostname, signal
strength, connection time, RX/TX).

## What the app does automatically at start

- Takes the selected interface out of NetworkManager's control (`nmcli device set <iface> managed no`) so it does not
  interfere.
- Sets the static AP IP on the interface.
- Writes `hostapd.conf` / `dnsmasq.conf` under `run/` and starts both processes.
- `dnsmasq` runs only as a DHCP server (`port=0`), so it does not collide with `systemd-resolved` (DNS on port 53),
  which is common on Ubuntu.
- With internet forwarding enabled: enables `ip_forward` and sets the `iptables` NAT rules.

When stopping, all of this is reverted completely: processes are stopped, the IP is removed from the interface, the
`iptables` rules are deleted, `ip_forward` is restored to its previous state, and the interface is handed back to
NetworkManager.

**Note:** `hostapd` and `dnsmasq` run as child processes of this application. If you quit the dashboard with `q` while
the access point is active, you get a warning — the processes keep running as orphaned background processes, but a
newly started dashboard (a new Python process without the old process handles) cannot stop them cleanly. The most
reliable way is therefore to stop the AP with `s` **before** quitting, or to simply keep the dashboard running (e.g.
in `tmux` or `screen`).

## Autostart at system boot & Wi-Fi standard

Key `a` on the dashboard sets up autostart at system boot: a `systemd` service (`ap-tui.service`) that, at boot, runs
as root, loads the last saved configuration and starts the access point (with a few retries in case the Wi-Fi hardware
is not ready immediately at boot) — without the terminal UI, as a lean background service. To disable it, press `a`
again — the service is then uninstalled automatically (`systemctl disable`, unit file deleted).

To check the service status manually:

```bash
sudo systemctl status ap-tui
sudo journalctl -u ap-tui -f
```

For interactive control and monitoring, open `./run.sh` as usual — that is independent of the autostart service.

**Wi-Fi standard:** choose between 802.11n (most compatible), 802.11ac (5 GHz only, if the card supports VHT) and
802.11ax/Wi-Fi 6 (if the card supports HE — e.g. the MT7921 on both bands). The options adapt automatically to the
selected band (e.g. `ac` cannot be selected on 2.4 GHz).

## Notes

- The app must run as **root** — without root privileges it aborts immediately at start with a corresponding message.
- **80 MHz channel width** (VHT80) is experimental: the center frequency is derived automatically from a standard
  table, but does not work reliably with every driver/regulatory domain. If you have problems, switch back to 20 MHz
  or 40 MHz.
- Missing programs (hostapd/dnsmasq/iw/ip/iptables) are shown as a warning banner at the top of the dashboard.
- If the start fails, the `hostapd`/`dnsmasq` logs are in `run/hostapd.log` and `run/dnsmasq.log`; the error is also
  shown in the dashboard.
- The configuration (SSID, password etc.) is stored in `config.json` in the project folder (plain text).
