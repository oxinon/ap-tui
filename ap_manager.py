"""
ap_manager.py
Kernlogik für den Access-Point-Webclient: erkennt WLAN-Schnittstellen und
deren Fähigkeiten, erzeugt hostapd-/dnsmasq-Konfigurationen, startet/stoppt
den Access Point und liest Status sowie verbundene Geräte aus.

Muss als root laufen (ip/iw/iptables/hostapd/dnsmasq brauchen Root-Rechte).
"""

import os
import re
import time
import json
import signal
import shutil
import socket
import subprocess
import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
RUN_DIR = os.path.join(BASE_DIR, "run")
os.makedirs(RUN_DIR, exist_ok=True)

HOSTAPD_CONF = os.path.join(RUN_DIR, "hostapd.conf")
DNSMASQ_CONF = os.path.join(RUN_DIR, "dnsmasq.conf")
DNSMASQ_LEASES = os.path.join(RUN_DIR, "dnsmasq.leases")
HOSTAPD_LOG = os.path.join(RUN_DIR, "hostapd.log")
DNSMASQ_LOG = os.path.join(RUN_DIR, "dnsmasq.log")
# Persistierter Laufzeitzustand (PIDs + aktive Konfiguration). Damit kann ein
# neu gestarteter ap_tui.py-Prozess erkennen, dass hostapd/dnsmasq aus einer
# vorherigen Sitzung noch laufen, und sie weiterhin stoppen bzw. die
# Konfiguration ändern - sonst denkt eine frische AccessPoint()-Instanz nach
# einem Neustart des Dashboards fälschlich, der AP sei gestoppt, obwohl das
# Interface noch vom alten hostapd belegt ist.
STATE_PATH = os.path.join(RUN_DIR, "state.json")

# 80MHz-Kanalbreite: Startkanal -> VHT-Mittenfrequenz-Index (Standard-Segmente)
VHT80_CENTER = {
    36: 42, 40: 42, 44: 42, 48: 42,
    52: 58, 56: 58, 60: 58, 64: 58,
    100: 106, 104: 106, 108: 106, 112: 106,
    116: 122, 120: 122, 124: 122, 128: 122,
    132: 138, 136: 138, 140: 138, 144: 138,
    149: 155, 153: 155, 157: 155, 161: 155,
}


def run(cmd, check=False, capture=True):
    """Führt einen Befehl aus (Liste, kein shell=True). Gibt CompletedProcess zurück.
    Falls das Binary fehlt, wird ein leeres "Fehlschlag"-Ergebnis simuliert,
    statt die Anwendung mit FileNotFoundError abstürzen zu lassen."""
    try:
        return subprocess.run(
            cmd, capture_output=capture, text=True,
            check=check, timeout=15
        )
    except FileNotFoundError:
        return subprocess.CompletedProcess(cmd, returncode=127, stdout="", stderr=f"{cmd[0]}: nicht gefunden")


def which_ok(binary):
    return shutil.which(binary) is not None


# ─────────────────────────────────────────────────────────
# Interface- und Fähigkeiten-Erkennung
# ─────────────────────────────────────────────────────────

def list_wireless_interfaces():
    """Liste aller WLAN-Interfaces mit zugehörigem phy, Treiber, USB-ID."""
    result = []
    proc = run(["iw", "dev"])
    if proc.returncode != 0:
        return result

    current_phy = None
    current_if = None
    for line in proc.stdout.splitlines():
        line = line.strip()
        m = re.match(r"phy#(\d+)", line)
        if m:
            current_phy = "phy" + m.group(1)
            continue
        m = re.match(r"Interface (\S+)", line)
        if m:
            current_if = m.group(1)
            entry = {
                "ifname": current_if,
                "phy": current_phy,
                "driver": get_driver(current_if),
                "usb_id": get_usb_id(current_if),
                "is_up": is_interface_up(current_if),
            }
            result.append(entry)
    return result


def get_driver(ifname):
    path = f"/sys/class/net/{ifname}/device/driver"
    try:
        return os.path.basename(os.readlink(path))
    except OSError:
        return None


def get_usb_id(ifname):
    """Läuft den sysfs-Baum hoch, bis idVendor/idProduct gefunden werden (USB-Geräte)."""
    dev_path = f"/sys/class/net/{ifname}/device"
    try:
        real = os.path.realpath(dev_path)
    except OSError:
        return None
    cur = real
    for _ in range(6):
        vendor_f = os.path.join(cur, "idVendor")
        product_f = os.path.join(cur, "idProduct")
        if os.path.exists(vendor_f) and os.path.exists(product_f):
            try:
                with open(vendor_f) as f:
                    vendor = f.read().strip()
                with open(product_f) as f:
                    product = f.read().strip()
                return f"{vendor}:{product}"
            except OSError:
                return None
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return None


def is_interface_up(ifname):
    path = f"/sys/class/net/{ifname}/operstate"
    try:
        with open(path) as f:
            return f.read().strip() == "up"
    except OSError:
        return False


def get_phy_capabilities(phy):
    """Parst `iw phy <phy> info`: unterstützte Modi, Bänder/Kanäle, HT/VHT."""
    proc = run(["iw", "phy", phy, "info"])
    text = proc.stdout
    if proc.returncode != 0 or not text:
        return None

    modes = []
    modes_match = re.search(r"Supported interface modes:\s*\n((?:\s+\*.*\n?)+)", text)
    if modes_match:
        for line in modes_match.group(1).splitlines():
            line = line.strip()
            if line.startswith("*"):
                modes.append(line.lstrip("*").strip())

    supports_ht = "HT20/HT40" in text or re.search(r"Capabilities:.*\n(?:.*\n)*?HT20", text) is not None
    supports_vht = "VHT Capabilities" in text
    supports_he = "HE Iftypes: AP" in text or "HE PHY Capabilities" in text

    bands = {"2.4": [], "5": []}
    for band_block in re.split(r"\n\s*Band \d+:", text)[1:]:
        for line in band_block.splitlines():
            line = line.strip()
            m = re.search(r"\*\s*([\d.]+)\s*MHz\s*\[(\d+)\]\s*(.*)", line)
            if not m:
                continue
            freq = float(m.group(1))
            chan = int(m.group(2))
            flags = m.group(3)
            disabled = "disabled" in flags
            radar = "radar detection" in flags
            band = "2.4" if freq < 3000 else "5"
            if not disabled:
                bands[band].append({"channel": chan, "freq": freq, "dfs": radar})

    max_tx_power = None
    m = re.search(r"txpower\s+([\d.]+)\s*dBm", text)
    if m:
        max_tx_power = float(m.group(1))

    return {
        "modes": modes,
        "ap_capable": "AP" in modes,
        "supports_ht": supports_ht,
        "supports_vht": supports_vht,
        "supports_he": supports_he,
        "bands": bands,
        "max_tx_power": max_tx_power,
    }


def get_regulatory_domain():
    proc = run(["iw", "reg", "get"])
    m = re.search(r"country (\w+):", proc.stdout)
    return m.group(1) if m else None


def list_candidate_uplinks(exclude_ifname=None):
    """Interfaces (nicht das AP-Interface), die aktuell eine IP/Route haben könnten."""
    result = []
    proc = run(["ip", "-o", "link", "show"])
    for line in proc.stdout.splitlines():
        m = re.match(r"\d+:\s+([^:@]+)[:@]", line)
        if not m:
            continue
        name = m.group(1)
        if name == "lo" or name == exclude_ifname:
            continue
        if name.startswith("veth") or name.startswith("docker") or name.startswith("br-"):
            continue
        result.append({"ifname": name, "is_up": is_interface_up(name)})
    return result


# ─────────────────────────────────────────────────────────
# Konfigurationsdateien erzeugen
# ─────────────────────────────────────────────────────────

def build_hostapd_conf(cfg):
    iface = cfg["iface"]
    ssid = cfg["ssid"]
    channel = int(cfg["channel"])
    band = cfg["band"]  # "2.4" oder "5"
    width = cfg.get("width", "20")
    standard = cfg.get("standard", "n")  # "n", "ac" (nur 5GHz) oder "ax"
    hidden = cfg.get("hidden", False)
    password = cfg.get("password", "")

    lines = [
        f"interface={iface}",
        "driver=nl80211",
        f"ssid={ssid}",
        f"channel={channel}",
        "ieee80211n=1",
        "wmm_enabled=1",
        f"ignore_broadcast_ssid={'1' if hidden else '0'}",
        "country_code=DE",
    ]

    center80 = VHT80_CENTER.get(channel)

    if band == "5":
        lines.append("hw_mode=a")
        if width in ("40", "80"):
            lines.append("ht_capab=[HT40+]")

        if standard in ("ac", "ax"):
            lines.append("ieee80211ac=1")
            if width == "80" and center80:
                lines.append("vht_oper_chwidth=1")
                lines.append(f"vht_oper_centr_freq_seg0_idx={center80}")
            else:
                lines.append("vht_oper_chwidth=0")

        if standard == "ax":
            lines.append("ieee80211ax=1")
            if width == "80" and center80:
                lines.append("he_oper_chwidth=1")
                lines.append(f"he_oper_centr_freq_seg0_idx={center80}")
            else:
                lines.append("he_oper_chwidth=0")
    else:
        lines.append("hw_mode=g")
        if width == "40":
            lines.append("ht_capab=[HT40+]")
        if standard == "ax":
            lines.append("ieee80211ax=1")
            lines.append("he_oper_chwidth=0")

    if password:
        lines += [
            "wpa=2",
            f"wpa_passphrase={password}",
            "wpa_key_mgmt=WPA-PSK",
            "rsn_pairwise=CCMP",
        ]
    else:
        lines.append("auth_algs=1")

    return "\n".join(lines) + "\n"


def build_dnsmasq_conf(cfg):
    iface = cfg["iface"]
    ap_ip = cfg["ap_ip"]
    dhcp_start = cfg["dhcp_start"]
    dhcp_end = cfg["dhcp_end"]
    netmask = cfg.get("netmask", "255.255.255.0")
    dns_upstream = cfg.get("dns", "1.1.1.1")

    lines = [
        f"interface={iface}",
        "bind-interfaces",
        "port=0",  # Kein DNS-Server, nur DHCP -> keine Kollision mit systemd-resolved
        f"dhcp-range={dhcp_start},{dhcp_end},{netmask},12h",
        f"dhcp-option=3,{ap_ip}",
        f"dhcp-option=6,{dns_upstream}",
        f"dhcp-leasefile={DNSMASQ_LEASES}",
        "dhcp-authoritative",
    ]
    return "\n".join(lines) + "\n"


# ─────────────────────────────────────────────────────────
# Laufzeitzustand über Prozess-Neustarts hinweg (PID-Datei)
# ─────────────────────────────────────────────────────────

def _proc_alive(pid, name_hint=None):
    """Prüft, ob ein Prozess mit dieser PID noch lebt (und optional, ob sein
    Name zum erwarteten Programm passt, um PID-Wiederverwendung nach einem
    Reboot/Prozess-Recycling auszuschließen)."""
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass  # Prozess existiert, nur (theoretisch) kein Signal-Recht
    except OSError:
        return False
    if name_hint:
        try:
            with open(f"/proc/{pid}/comm") as f:
                comm = f.read().strip()
        except OSError:
            return True  # comm nicht lesbar -> nicht zu streng sein
        if comm != name_hint:
            return False
    return True


def _terminate_process(proc, pid, timeout=5):
    """Beendet einen Prozess sauber (SIGTERM, dann SIGKILL) - egal ob wir
    noch das Popen-Handle besitzen (gleicher Python-Prozess hat ihn
    gestartet) oder nur die PID aus einer vorherigen Sitzung kennen (Dashboard
    wurde neu gestartet, während hostapd/dnsmasq weiterliefen)."""
    if proc is not None:
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
        return
    if not pid:
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not _proc_alive(pid):
            return
        time.sleep(0.1)
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _read_state():
    try:
        with open(STATE_PATH) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def _clear_state():
    try:
        os.remove(STATE_PATH)
    except OSError:
        pass


class AccessPoint:
    def __init__(self):
        self.hostapd_proc = None
        self.dnsmasq_proc = None
        self.hostapd_pid = None
        self.dnsmasq_pid = None
        self.active_cfg = None
        self.started_at = None
        self.ip_forward_was_enabled = None
        self.nat_uplink = None
        self.last_error = None
        self._adopt_running_state()

    def _adopt_running_state(self):
        """Nach einem Neustart des Dashboards (neuer Python-Prozess ohne die
        alten Popen-Handles) prüfen, ob hostapd/dnsmasq aus einer vorherigen
        Sitzung noch laufen, und den internen Zustand daraus rekonstruieren -
        sonst lässt sich ein noch aktiver AP über ein neu gestartetes
        Dashboard weder stoppen noch sauber neu konfigurieren."""
        state = _read_state()
        if not state:
            return
        hpid = state.get("hostapd_pid")
        if not _proc_alive(hpid, "hostapd"):
            _clear_state()  # verwaister/veralteter Zustand -> aufräumen
            return
        dpid = state.get("dnsmasq_pid")
        self.hostapd_pid = hpid
        self.dnsmasq_pid = dpid if _proc_alive(dpid, "dnsmasq") else None
        self.active_cfg = state.get("cfg")
        self.nat_uplink = state.get("nat_uplink")
        self.ip_forward_was_enabled = state.get("ip_forward_was_enabled")
        started_at = state.get("started_at")
        if started_at:
            try:
                self.started_at = datetime.datetime.fromisoformat(started_at)
            except ValueError:
                self.started_at = None

    def _save_state(self):
        state = {
            "hostapd_pid": self.hostapd_pid,
            "dnsmasq_pid": self.dnsmasq_pid,
            "cfg": self.active_cfg,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "nat_uplink": self.nat_uplink,
            "ip_forward_was_enabled": self.ip_forward_was_enabled,
        }
        tmp = STATE_PATH + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(state, f)
            os.replace(tmp, STATE_PATH)
        except OSError:
            pass

    @property
    def is_running(self):
        if self.hostapd_proc is not None:
            return self.hostapd_proc.poll() is None
        return _proc_alive(self.hostapd_pid, "hostapd")

    def start(self, cfg):
        if self.is_running:
            raise RuntimeError("Access Point läuft bereits. Bitte zuerst stoppen.")

        iface = cfg["iface"]
        self.last_error = None

        # 1) Interface aus NetworkManager-Verwaltung nehmen (falls vorhanden)
        #    und eine eventuell aktive Verbindung sauber trennen (wichtig bei
        #    Karten wie dem MT7921, die normalerweise die reguläre WLAN-
        #    Verbindung des Rechners sind).
        if which_ok("nmcli"):
            run(["nmcli", "device", "disconnect", iface])
            run(["nmcli", "device", "set", iface, "managed", "no"])

        # 2) WLAN-rfkill-Sperre lösen (z.B. Flugmodus/Fn-Taste) und Interface
        #    zurücksetzen, dann statische IP vergeben
        if which_ok("rfkill"):
            run(["rfkill", "unblock", "wifi"])
        run(["ip", "link", "set", iface, "down"])
        run(["ip", "addr", "flush", "dev", iface])
        run(["ip", "link", "set", iface, "up"])
        prefix = cfg.get("prefix", "24")
        r = run(["ip", "addr", "add", f"{cfg['ap_ip']}/{prefix}", "dev", iface])
        if r.returncode != 0:
            self.last_error = f"IP-Zuweisung fehlgeschlagen: {r.stderr.strip()}"
            raise RuntimeError(self.last_error)

        # 3) Konfigurationsdateien schreiben
        with open(HOSTAPD_CONF, "w") as f:
            f.write(build_hostapd_conf(cfg))
        with open(DNSMASQ_CONF, "w") as f:
            f.write(build_dnsmasq_conf(cfg))
        # Alte Lease-Datei zurücksetzen
        open(DNSMASQ_LEASES, "w").close()

        # 4) hostapd starten
        hostapd_log = open(HOSTAPD_LOG, "w")
        self.hostapd_proc = subprocess.Popen(
            ["hostapd", HOSTAPD_CONF],
            stdout=hostapd_log, stderr=subprocess.STDOUT
        )
        self.hostapd_pid = self.hostapd_proc.pid
        time.sleep(2)
        if self.hostapd_proc.poll() is not None:
            self.hostapd_proc = None
            self.hostapd_pid = None
            log_tail = _tail(HOSTAPD_LOG)
            self.last_error = f"hostapd konnte nicht gestartet werden:\n{log_tail}"
            self._cleanup_network(iface, cfg)
            raise RuntimeError(self.last_error)

        # 5) dnsmasq starten
        dnsmasq_log = open(DNSMASQ_LOG, "w")
        self.dnsmasq_proc = subprocess.Popen(
            ["dnsmasq", "--keep-in-foreground", "--conf-file=" + DNSMASQ_CONF],
            stdout=dnsmasq_log, stderr=subprocess.STDOUT
        )
        self.dnsmasq_pid = self.dnsmasq_proc.pid
        time.sleep(1)
        if self.dnsmasq_proc.poll() is not None:
            log_tail = _tail(DNSMASQ_LOG)
            self.last_error = f"dnsmasq konnte nicht gestartet werden:\n{log_tail}"
            self.stop()
            raise RuntimeError(self.last_error)

        # 6) Internet-Weiterleitung (NAT) einrichten
        if cfg.get("share_internet") and cfg.get("uplink"):
            self._enable_nat(iface, cfg["uplink"])
            self.nat_uplink = cfg["uplink"]
        else:
            self.nat_uplink = None

        self.active_cfg = cfg
        self.started_at = datetime.datetime.now()
        self._save_state()
        return True

    def _enable_nat(self, iface, uplink):
        # ip_forward Ausgangszustand merken
        try:
            with open("/proc/sys/net/ipv4/ip_forward") as f:
                self.ip_forward_was_enabled = f.read().strip() == "1"
        except OSError:
            self.ip_forward_was_enabled = False

        with open("/proc/sys/net/ipv4/ip_forward", "w") as f:
            f.write("1\n")

        run(["iptables", "-t", "nat", "-A", "POSTROUTING", "-o", uplink, "-j", "MASQUERADE"])
        run(["iptables", "-A", "FORWARD", "-i", iface, "-o", uplink, "-j", "ACCEPT"])
        run(["iptables", "-A", "FORWARD", "-i", uplink, "-o", iface,
             "-m", "state", "--state", "RELATED,ESTABLISHED", "-j", "ACCEPT"])

    def _disable_nat(self, iface, uplink):
        run(["iptables", "-t", "nat", "-D", "POSTROUTING", "-o", uplink, "-j", "MASQUERADE"])
        run(["iptables", "-D", "FORWARD", "-i", iface, "-o", uplink, "-j", "ACCEPT"])
        run(["iptables", "-D", "FORWARD", "-i", uplink, "-o", iface,
             "-m", "state", "--state", "RELATED,ESTABLISHED", "-j", "ACCEPT"])
        if self.ip_forward_was_enabled is False:
            try:
                with open("/proc/sys/net/ipv4/ip_forward", "w") as f:
                    f.write("0\n")
            except OSError:
                pass

    def _cleanup_network(self, iface, cfg):
        run(["ip", "addr", "flush", "dev", iface])
        run(["ip", "link", "set", iface, "down"])
        if which_ok("nmcli"):
            run(["nmcli", "device", "set", iface, "managed", "yes"])

    def stop(self):
        cfg = self.active_cfg
        _terminate_process(self.dnsmasq_proc, self.dnsmasq_pid)
        _terminate_process(self.hostapd_proc, self.hostapd_pid)

        if cfg and self.nat_uplink:
            self._disable_nat(cfg["iface"], self.nat_uplink)

        if cfg:
            self._cleanup_network(cfg["iface"], cfg)

        self.hostapd_proc = None
        self.dnsmasq_proc = None
        self.hostapd_pid = None
        self.dnsmasq_pid = None
        self.nat_uplink = None
        self.started_at = None
        self.active_cfg = None
        _clear_state()
        return True

    def status(self):
        running = self.is_running
        uptime_s = None
        if running and self.started_at:
            uptime_s = (datetime.datetime.now() - self.started_at).total_seconds()
        return {
            "running": running,
            "config": self.active_cfg if running else None,
            "uptime_seconds": uptime_s,
            "last_error": self.last_error,
        }

    def get_clients(self):
        """Verbundene Geräte via `iw station dump` + dnsmasq-Leases."""
        if not self.is_running or not self.active_cfg:
            return []
        iface = self.active_cfg["iface"]

        stations = {}
        proc = run(["iw", "dev", iface, "station", "dump"])
        mac = None
        for line in proc.stdout.splitlines():
            line = line.strip()
            m = re.match(r"Station ([0-9a-fA-F:]{17})", line)
            if m:
                mac = m.group(1).lower()
                stations[mac] = {"mac": mac, "signal": None, "connected_time": None,
                                  "rx_bytes": 0, "tx_bytes": 0}
                continue
            if mac is None:
                continue
            m = re.match(r"signal:\s*(-?\d+)", line)
            if m:
                stations[mac]["signal"] = int(m.group(1))
            m = re.match(r"connected time:\s*(\d+)", line)
            if m:
                stations[mac]["connected_time"] = int(m.group(1))
            m = re.match(r"rx bytes:\s*(\d+)", line)
            if m:
                stations[mac]["rx_bytes"] = int(m.group(1))
            m = re.match(r"tx bytes:\s*(\d+)", line)
            if m:
                stations[mac]["tx_bytes"] = int(m.group(1))

        leases = self._read_leases()
        for mac, station in stations.items():
            lease = leases.get(mac)
            if lease:
                station["ip"] = lease.get("ip")
                station["hostname"] = lease.get("hostname")
            else:
                station["ip"] = None
                station["hostname"] = None

        return list(stations.values())

    def _read_leases(self):
        leases = {}
        if not os.path.exists(DNSMASQ_LEASES):
            return leases
        try:
            with open(DNSMASQ_LEASES) as f:
                for line in f:
                    parts = line.split()
                    if len(parts) >= 4:
                        mac = parts[1].lower()
                        ip = parts[2]
                        hostname = parts[3] if parts[3] != "*" else None
                        leases[mac] = {"ip": ip, "hostname": hostname}
        except OSError:
            pass
        return leases


def _tail(path, n=15):
    try:
        with open(path) as f:
            lines = f.readlines()
        return "".join(lines[-n:])
    except OSError:
        return ""


def check_binaries():
    missing = [b for b in ("hostapd", "dnsmasq", "iw", "ip", "iptables") if not which_ok(b)]
    return missing


# ─────────────────────────────────────────────────────────
# Autostart beim Systemboot (systemd)
# ─────────────────────────────────────────────────────────

SYSTEMD_UNIT_PATH = "/etc/systemd/system/ap-tui.service"
SYSTEMD_UNIT_NAME = "ap-tui.service"


def _systemd_unit_content():
    python_bin = shutil.which("python3") or "/usr/bin/python3"
    return f"""[Unit]
Description=Access Point Terminal-Dashboard (Autostart-Dienst)
After=network.target

[Service]
Type=simple
ExecStart={python_bin} {os.path.join(BASE_DIR, "ap_tui.py")} --daemon
WorkingDirectory={BASE_DIR}
Environment=PATH=/usr/sbin:/sbin:/usr/bin:/bin
Restart=on-failure
RestartSec=5
User=root

[Install]
WantedBy=multi-user.target
"""


def autostart_status():
    installed = os.path.exists(SYSTEMD_UNIT_PATH)
    enabled = False
    if which_ok("systemctl"):
        proc = run(["systemctl", "is-enabled", SYSTEMD_UNIT_NAME])
        enabled = proc.stdout.strip() == "enabled"
    return {"installed": installed, "enabled": enabled}


def autostart_enable():
    if not which_ok("systemctl"):
        raise RuntimeError("systemctl nicht gefunden - Autostart nur mit systemd möglich.")
    with open(SYSTEMD_UNIT_PATH, "w") as f:
        f.write(_systemd_unit_content())
    run(["systemctl", "daemon-reload"])
    r = run(["systemctl", "enable", SYSTEMD_UNIT_NAME])
    if r.returncode != 0:
        raise RuntimeError(f"systemctl enable fehlgeschlagen: {r.stderr.strip()}")
    return True


def autostart_disable():
    if which_ok("systemctl"):
        run(["systemctl", "disable", SYSTEMD_UNIT_NAME])
    if os.path.exists(SYSTEMD_UNIT_PATH):
        os.remove(SYSTEMD_UNIT_PATH)
    if which_ok("systemctl"):
        run(["systemctl", "daemon-reload"])
    return True
