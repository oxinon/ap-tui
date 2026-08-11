# Access Point Dashboard (Terminal-Version)

Eigenständige Python-Anwendung, die deinen USB-WLAN-Dongle
(z. B. Realtek `0bda:c811`, 802.11ac) oder eine interne PCIe-Karte
(z. B. MediaTek MT7921, Wi-Fi 6) in einen Access Point verwandelt –
jetzt als **htop-artiges Terminal-Dashboard** (`curses`), im Stil
deiner anderen ox-*-Terminal-Tools (`hmradio.py`, `dockerdash.py`,
`news.py`, `skript.py`) statt als Webanwendung.

Die App steuert `hostapd` und `dnsmasq` weiterhin direkt als Prozesse
(kein NetworkManager, kein Docker), zeigt Karten-Fähigkeiten,
IP-Konfiguration und verbundene Geräte live an.

**Was sich geändert hat:** Statt eines Flask-Webservers mit Browser-GUI
läuft jetzt alles in `ap_tui.py` direkt im Terminal. Die komplette
Kernlogik (`ap_manager.py`: Interface-Erkennung, hostapd/dnsmasq-Steuerung,
NAT, Autostart) ist **unverändert** und identisch mächtig wie vorher –
nur die Oberfläche ist eine Terminal-UI statt HTML/CSS/JS. Die
Web-Dateien (`app.py`, `templates/index.html`, `static/style.css`)
werden nicht mehr benötigt und können gelöscht werden.

## Warum kein Docker?

Ein Access Point braucht direkten Zugriff auf den physischen WLAN-Chip im
AP-Modus (`nl80211`), Kontrolle über Routing/iptables des Host-Kernels und
tiefe Interaktion mit dem Netzwerk-Stack. Das lässt sich in einem Container
nicht sauber abbilden – deshalb läuft diese App direkt auf dem Ubuntu-Host,
wie ein klassisches System-Tool.

## Interne PCIe-Karten (z. B. MediaTek MT7921, Wi-Fi 6)

Die App erkennt jede vom Kernel bereitgestellte WLAN-Schnittstelle
automatisch über `iw dev` – egal ob USB-Dongle oder interne PCIe-Karte wie
der MT7921. Ein Unterschied: eine PCIe-Karte hat keine USB-ID, im
Interface-Auswahldialog steht dann einfach "usb=–", das ist normal.

Vor dem ersten Start prüfen:

```bash
lsmod | grep mt76                 # Treiber geladen? (mt7921e, mt76, …)
iw dev                            # Interface-Name, z.B. wlp58s0
iw list | grep -A 10 "Supported interface modes"   # muss "* AP" enthalten
```

Typische Stolpersteine beim MT7921:

- **Firmware zu alt** → `AP` fehlt in der Modus-Liste oder hostapd bricht
  mit `-EOPNOTSUPP` ab. Fix: `sudo apt install --reinstall linux-firmware`
  und neu starten.
- **Kernel zu alt** → AP-Modus beim MT7921 ist erst ab ca. Kernel 5.19/6.x
  wirklich stabil. Bei Ubuntu 22.04 ggf. HWE-Kernel installieren:
  `sudo apt install linux-generic-hwe-22.04`.
- **rfkill-Sperre** (Flugmodus/Fn-Taste) – wird von der App beim Start
  automatisch aufgehoben (`rfkill unblock wifi`), lässt sich aber auch
  manuell prüfen: `rfkill list`.
- **Karte ist bereits verbunden**: Da eine interne Karte meist die normale
  WLAN-Verbindung des Rechners ist, trennt die App beim Start aktiv die
  bestehende Verbindung (`nmcli device disconnect`), bevor sie das
  Interface übernimmt. Für Internet-Freigabe daher eine andere
  Schnittstelle als Uplink wählen (z. B. Ethernet).
- **Eine Karte kann nicht gleichzeitig Uplink und AP sein**: Für die
  Internet-Weiterleitung brauchst du eine zweite Netzwerkverbindung
  (Kabel-Ethernet oder eine zweite WLAN-Karte) als Uplink-Schnittstelle.

## Voraussetzungen

```bash
sudo apt update
sudo apt install -y hostapd dnsmasq iw python3
```

Keine externen Python-Pakete nötig (kein Flask mehr) – `curses`, `json`
usw. sind Teil der Python-Standardbibliothek unter Linux.

**Wichtig für deinen Realtek-Dongle (Chipsatz RTL8811AU, ID `0bda:c811`):**
Der Standard-Ubuntu-Kernel hat für diesen Chip oft keinen oder nur einen
eingeschränkten Treiber (kein AP-Modus). In der Regel brauchst du den
DKMS-Treiber, z. B.:

```bash
sudo apt install -y dkms git build-essential
git clone https://github.com/morrownr/8811au-20210629.git
cd 8811au-20210629
sudo ./install-driver.sh
```

Nach der Installation prüfst du, ob der Chip AP-fähig ist:

```bash
iw list | grep -A 10 "Supported interface modes"
```

Steht `AP` in der Liste, funktioniert das Dashboard direkt. Im
Interface-Auswahldialog siehst du diese Info übrigens auch selbst
(Spalte "AP✓"/"AP✗") – so siehst du sofort, ob dein Treiber-Setup passt.

`hostapd` und `dnsmasq` dürfen dabei **nicht** als System-Dienste aktiv
laufen (sie würden mit den von der App gestarteten Instanzen kollidieren):

```bash
sudo systemctl disable --now hostapd dnsmasq 2>/dev/null || true
```

Die App startet und beendet beide Prozesse selbst, projektlokal, mit
eigenen Konfigurationsdateien unter `run/`.

## Installation & Start

```bash
cd ap_webgui
chmod +x run.sh
./run.sh
```

`run.sh` startet automatisch mit `sudo` neu (root wird für `ip`, `iw`,
`hostapd`, `dnsmasq`, `iptables` benötigt) und ruft dann `ap_tui.py` auf.

Manueller Start (falls du dein eigenes venv nutzt oder direkt aufrufen
willst):

```bash
sudo python3 ap_tui.py
```

## Bedienung

Das Dashboard zeigt drei Bereiche: **Konfiguration**, **Status** und
**Verbundene Geräte** – alles live aktualisiert.

Tastenkürzel im Hauptbildschirm:

| Taste | Aktion |
|---|---|
| `c` / `e` | Konfiguration bearbeiten |
| `s` | Access Point starten / stoppen |
| `a` | Autostart beim Systemboot ein-/ausschalten |
| `r` | Ansicht aktualisieren (Interfaces, Regulierungsdomäne, Programme) |
| `q` | Beenden |

Im Konfigurations-Bildschirm (`c`):

| Taste | Aktion |
|---|---|
| `↑` / `↓` | Feld wählen |
| `Enter` / `Leertaste` | Feld bearbeiten (Text-Eingabe, Auswahlliste oder Ja/Nein-Umschalter) |
| `s` | Speichern & zurück zum Dashboard |
| `Esc` | Änderungen verwerfen & zurück |

Alle Felder aus der bisherigen Web-Oberfläche sind vorhanden:

1. **WLAN-Schnittstelle** – Auswahlliste aller erkannten Interfaces mit
   Status (UP/DOWN), AP-Fähigkeit, Treiber und USB-ID.
2. **SSID, Passwort** (leer = offenes Netz, sonst min. 8 Zeichen WPA2).
3. **Band (2,4/5 GHz), Kanal, Kanalbreite, WLAN-Standard** – die
   Kanalliste wird live aus den tatsächlichen Fähigkeiten deines
   Dongles befüllt (inkl. Warnhinweis/Bestätigung bei DFS-Kanälen im
   5-GHz-Band). Ist keine Kanalliste ermittelbar, kannst du den Kanal
   manuell als Zahl eingeben.
4. **Versteckte SSID** (Ja/Nein).
5. **Netzwerk**: AP-IP, Prefix, Netzmaske, DHCP-Bereich, DNS für die
   Clients.
6. **Internet-Weiterleitung**: ein-/ausschalten, dazu eine
   Uplink-Schnittstelle aus einer Auswahlliste wählen (z. B. `eth0`) –
   die App richtet automatisch NAT (`iptables MASQUERADE`) und
   IP-Forwarding ein und macht beides beim Stoppen wieder rückgängig.

Nach dem Speichern (`s`) im Dashboard **"Access Point starten"** (`s`
im Hauptbildschirm). Im Dashboard siehst du live: Status, Laufzeit,
Regulierungsdomäne, Autostart-Status sowie die Tabelle der verbundenen
Geräte (MAC, IP, Hostname, Signalstärke, Verbindungsdauer, RX/TX).

## Was die App beim Start automatisch macht

- Nimmt das gewählte Interface aus der Verwaltung von NetworkManager
  (`nmcli device set <iface> managed no`), damit es nicht dazwischenfunkt.
- Setzt die statische AP-IP auf das Interface.
- Schreibt `hostapd.conf` / `dnsmasq.conf` unter `run/` und startet beide
  Prozesse.
- `dnsmasq` läuft nur als DHCP-Server (`port=0`), damit es nicht mit dem
  auf Ubuntu üblichen `systemd-resolved` (DNS auf Port 53) kollidiert.
- Bei aktivierter Internet-Weiterleitung: `ip_forward` aktivieren,
  `iptables`-NAT-Regeln setzen.

Beim Stoppen wird das alles vollständig rückgängig gemacht: Prozesse
beenden, IP vom Interface entfernen, `iptables`-Regeln löschen,
`ip_forward` auf den vorherigen Zustand zurücksetzen, Interface wieder an
NetworkManager übergeben.

**Hinweis:** Genau wie bei der bisherigen Web-Version laufen `hostapd`
und `dnsmasq` als Kindprozesse dieser Anwendung. Beendest du das
Dashboard mit `q`, während der Access Point aktiv ist, bekommst du eine
Warnung – die Prozesse laufen dann als verwaiste Hintergrundprozesse
weiter, lassen sich aber nicht mehr über ein neu gestartetes Dashboard
(neuer Python-Prozess ohne die alten Prozess-Handles) sauber stoppen.
Am zuverlässigsten stoppst du den AP daher **vor** dem Beenden mit `s`,
oder lässt das Dashboard einfach offen/im Hintergrund (z. B. in `tmux`
oder `screen`) laufen.

## Autostart beim Systemboot & WLAN-Standard

Im Dashboard gibt es die Taste `a` für den Autostart beim Systemboot:
richtet einen `systemd`-Dienst (`ap-tui.service`) ein, der beim Booten
automatisch als root die zuletzt gespeicherte Konfiguration lädt und den
Access Point startet (mit ein paar Wiederholversuchen, falls die
WLAN-Hardware beim Boot noch nicht sofort bereit ist) – ganz ohne
Terminal-UI, als schlanker Hintergrunddienst. Zum Deaktivieren einfach
`a` erneut drücken – der Dienst wird dann automatisch wieder
deinstalliert (`systemctl disable`, Unit-Datei gelöscht).

Willst du den Dienst-Status manuell prüfen:

```bash
sudo systemctl status ap-tui
sudo journalctl -u ap-tui -f
```

Zum interaktiven Bedienen/Beobachten öffnest du weiterhin `./run.sh` –
das ist unabhängig vom Autostart-Dienst.

**WLAN-Standard**: Auswahl zwischen 802.11n (kompatibelste Option),
802.11ac (nur 5 GHz, falls die Karte VHT unterstützt) und 802.11ax/Wi-Fi 6
(falls die Karte HE unterstützt – z. B. MT7921 auf beiden Bändern). Die
Auswahlmöglichkeiten passen sich automatisch an das gewählte Band an
(z. B. ist `ac` im 2,4-GHz-Band nicht wählbar).

## Hinweise

- Die App muss als **root** laufen – ohne Root-Rechte bricht sie beim
  Start sofort mit einer entsprechenden Meldung ab.
- **80 MHz-Kanalbreite** (VHT80) ist experimentell: die Mitten-Frequenz wird
  automatisch aus einer Standard-Tabelle abgeleitet, funktioniert aber nicht
  mit jedem Treiber/Regulierungsdomäne zuverlässig. Bei Problemen auf
  20 MHz oder 40 MHz zurückstellen.
- Fehlende Programme (hostapd/dnsmasq/iw/ip/iptables) werden im
  Dashboard oben als Warnbanner angezeigt.
- Logs von `hostapd`/`dnsmasq` liegen bei Startproblemen unter
  `run/hostapd.log` bzw. `run/dnsmasq.log` und werden bei Fehlstart auch
  im Dashboard als Fehlermeldung angezeigt.
- Konfiguration (SSID, Passwort etc.) wird weiterhin in `config.json` im
  Projektordner gespeichert (Klartext, analog zu den anderen Projekten).
- `app.py`, `templates/index.html` und `static/style.css` aus der
  bisherigen Web-Version werden nicht mehr gebraucht und können gelöscht
  werden, sobald du mit der Terminal-Version zufrieden bist.
