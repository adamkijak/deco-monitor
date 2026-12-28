#!/usr/bin/env python3
"""Deco Monitor - dodatek Home Assistant.

Źródła danych:
  * syslog głównego Deco (eksport logu, co `syslog_interval` s) -> archiwum + zdarzenia
  * lokalne API Deco (węzły mesh, backhaul, WAN, CPU/RAM, klienci)
  * switch TP-Link Easy Smart (link/ruch/błędy portów)
  * router MikroTik przez REST (łącza internetu, ruch, obciążenie), tylko odczyt
  * logi innych urządzeń (router, modem zapasowy, Zigbee) przysyłane przez rsyslog po TCP
  * adapter MoCA MaxLinear, np. Kiwee KB-M3-02 (łącze, PHY rate, błędy ramek)
  * ping co `ping_interval` s (internet, sieć lokalna, satelity)
Wszystko trafia do HA przez MQTT discovery; incydenty są składane z sygnałów.
"""

from __future__ import annotations

import hashlib
import heapq
import itertools
import json
import logging
import os
import sys
import tempfile
import threading
import time
from collections import deque
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dashboard import build_config, build_dashboard  # noqa: E402
from deco_api import DecoClient, DecoError, DecoTransientError, b64_name  # noqa: E402
from devices import DeviceBook, norm_mac as _norm_mac  # noqa: E402
from extlogs import ExtLogs  # noqa: E402
from ha_tpl import HATemplates  # noqa: E402
from ha_ws import HAError, HomeAssistantWS  # noqa: E402
from hex_api import HexError, HexRouter, parse_links  # noqa: E402
from incidents import IncidentTracker  # noqa: E402
from migrate import remove_false_alarms  # noqa: E402
from moca_api import MocaAdapter, MocaError, MocaUnreachable  # noqa: E402
from noise import NOISE_RE  # noqa: E402
from mqtt_pub import UNKNOWN, Publisher, slugify, supervisor_mqtt  # noqa: E402
from pinger import Pinger, ping_once  # noqa: E402
from presence import Presence  # noqa: E402
from satlogs import SatelliteLogs  # noqa: E402
from stats import Stats  # noqa: E402
from store import Store  # noqa: E402
from switch_api import EasySmartSwitch, SwitchError  # noqa: E402
from syslog_parser import EVENT_TYPES, LineDeduper, LogAnalyzer, parse_line  # noqa: E402
from webui import start_webui  # noqa: E402

VERSION = "1.7.0"
log = logging.getLogger("deco_monitor")

COUNTERS = {
    "wan_link_drops": ("Zaniki kabla WAN", "mdi:ethernet-cable-off"),
    "internet_drops": ("Zaniki internetu", "mdi:web-off"),
    "clients_kicked": ("Wyrzucenia klientów przez Deco", "mdi:account-multiple-remove"),
    "eth_ports_reset": ("Resety portów Ethernet", "mdi:ethernet"),
    "lan_dhcp_restarts": ("Restarty DHCP LAN", "mdi:ip-network"),
    "failovers": ("Przełączenia na LTE", "mdi:sim"),
    "mesh_unreachable": ("Niedostępność satelit", "mdi:access-point-network-off"),
    "backhaul_fallbacks": ("Utraty kabla satelit", "mdi:lan-disconnect"),
    "wifi_connects": ("Połączenia WiFi", "mdi:wifi-plus"),
    "wifi_disconnects": ("Rozłączenia WiFi", "mdi:wifi-minus"),
    "wifi_mass_disconnects": ("Masowe rozłączenia WiFi", "mdi:wifi-alert"),
    "wifi_flapping": ("Niestabilne urządzenia WiFi", "mdi:wifi-sync"),
    "router_boots": ("Restarty Deco", "mdi:restart"),
    "incidents": ("Incydenty", "mdi:alert-octagon"),
    "ping_outages": ("Zaniki ping", "mdi:lan-pending"),
    "switch_link_drops": ("Utraty linku na switchu", "mdi:ethernet-off"),
    "switch_resets": ("Restarty switcha", "mdi:restart-alert"),
    "moca_link_drops": ("Zaniki łącza MoCA", "mdi:cable-data"),
}

MOCA_PHY_EVERY_S = 300  # pomiar PHY (FMR) między adapterami - rzadziej niż stan
MOCA_RESTORE_EVERY_S = 600  # najczęściej tak często wywołujemy usługę przywracającą adres
MOCA_ERR_EVENT_EVERY_S = 900  # okno liczenia błędnych ramek; ostrzeżenie najwyżej co 15 min na adapter
MOCA_ERR_SUMMARY_EVERY_S = 3600  # pojedyncze błędy poniżej progu: jedno podsumowanie (info) na godzinę

NODE_GONE_POLLS = 10  # ok. 5 min przy api_interval 30 s
# 16.12: client_list głównego Deco wisiał (timeout), a device_list działał. Nieudana próba trwa ok. 40 s
# (timeout 20 s + ponowienie po zalogowaniu) i trzyma blokadę klienta Deco wspólną z syslogiem.
CLIENT_LIST_RETRY_S = 300  # po błędzie client_list następna próba najwcześniej po 5 min
CLIENT_LIST_WARN_S = 3600  # ostrzeżenie o niedziałającym client_list najwyżej co godzinę
NODE_CLIENTS_EVERY_S = 60  # klienci z podziałem na węzły: osobne zapytanie na węzeł, więc rzadziej niż stan
HEX_SLOW_EVERY_S = 60  # temperatura, adres od dostawcy, urządzenia
DEVICES_SAVE_S = 600
ARP_ALIVE = {"reachable", "stale", "delay", "probe", "permanent"}
# Z routerem MikroTik te zdarzenia i stany pochodzą z niego: Deco w trybie AP nie widzi łącza dostawcy
HEX_EVENTS = {"wan_link_down", "wan_link_up", "wan_lease", "failover_to_mobile", "failover_to_wan"}
# Log routera zgłasza to samo co odczyt REST (dokładniej i z powodem). Drugie zgłoszenie w tym odstępie pomijamy
HEX_SAME_S = 30
LOG_COUNTERS = {"wan_link_down": ("wan_link_drops",), "failover_to_mobile": ("failovers",)}
CONN_TEXT = {"wired": "kabel", "band5": "radio 5 GHz", "band2_4": "radio 2,4 GHz", "band6": "radio 6 GHz"}


def parse_speed(value) -> int | None:
    """backhual_speed z device_list (np. "100") -> Mbit/s; brak/0/śmieci -> None."""
    try:
        speed = int(float(value))
    except (TypeError, ValueError):
        return None
    return speed if speed > 0 else None


def resolve_parents(devs: list, name_of) -> dict:
    """Węzeł nadrzędny (uplink) każdej satelity: nazwa -> nazwa rodzica albo None (nie wiadomo).

    X50 podaje parent_device_id; główne Deco nie ma device_id we własnym rekordzie, więc nieznany
    identyfikator = główne Deco. M3W nie podaje parent_device_id, ale ma pole "previous" z MAC-iem
    rodzica - używane tylko jako zapas."""
    ids, macs, master = {}, {}, None
    for dev in devs:
        name = name_of(dev)
        if dev.get("device_id"):
            ids[dev["device_id"]] = name
        if dev.get("mac"):
            macs[_norm_mac(dev["mac"])] = name
        if dev.get("role") == "master":
            master = name
    out = {}
    for dev in devs:
        name = name_of(dev)
        if dev.get("role") == "master":
            continue
        pid, prev = dev.get("parent_device_id"), _norm_mac(dev.get("previous"))
        parent = ids.get(pid) if pid else None
        if parent is None and prev:
            parent = macs.get(prev)
        if parent is None and pid:
            parent = master
        out[name] = parent if parent != name else None
    return out


def topology_text(nodes: dict) -> tuple[str, str]:
    """(krótki stan, drzewo w markdown) z węzłów z polem "parent"."""
    master = next((n for n, i in nodes.items() if i.get("master")), None)
    kids: dict = {}
    for n, i in nodes.items():
        if not i.get("master"):
            kids.setdefault(i.get("parent") if i.get("parent") in nodes else master, []).append(n)
    lines, seen = [], set()

    def walk(n, depth):
        if n in seen:
            return
        seen.add(n)
        i = nodes[n]
        desc = "główne Deco" if i.get("master") else i.get("conn", "")
        if i.get("bh_speed"):
            desc += f" {i['bh_speed']} Mbit/s"
        if i.get("signal_dbm") is not None:
            desc += f", {i['signal_dbm']} dBm"
        if not i.get("online", True):
            desc += ", **offline**"
        lines.append(f"{'&nbsp;' * 4 * depth}{'└ ' if depth else ''}**{n}** – {desc}")
        for k in sorted(kids.get(n, [])):
            walk(k, depth + 1)

    if master:
        walk(master, 0)
    for n in sorted(nodes):  # bez znanego rodzica / cykl
        walk(n, 1)
    short = " | ".join(f"{p}: {', '.join(sorted(c))}" for p, c in sorted(kids.items(), key=lambda kv: kv[0] != master)
                       if p)
    return short[:250] or "brak danych", "  \n".join(lines)


def parse_names(items) -> dict:
    """['192.168.1.20=Drukarka', 'AA:BB:CC:DD:EE:FF=Telewizor'] -> {adres IP albo MAC: nazwa}."""
    out = {}
    for item in items or []:
        key, _, name = str(item).partition("=")
        key = key.strip()
        if key and name.strip():
            out[_norm_mac(key) if ":" in key or key.count("-") == 5 else key] = name.strip()
    return out


def load_json(path: str, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def config_hash(obj) -> str:
    return hashlib.sha1(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


DASH_URL = "siec-deco"



_SAVE_LOCK = threading.Lock()


def save_json(path: str, obj) -> None:
    """Zapis atomowy. Wywoływany z kilku wątków (np. równoczesne zmiany pingu), więc każdy zapis ma
    własny plik tymczasowy, a blokada pilnuje, żeby starszy stan nie nadpisał nowszego."""
    with _SAVE_LOCK:
        fd, tmp = tempfile.mkstemp(prefix=os.path.basename(path) + ".", suffix=".tmp",
                                   dir=os.path.dirname(path) or ".")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(obj, fh, ensure_ascii=False)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


def parse_hosts(value) -> list:
    """'192.168.144.200, 192.168.144.201' (albo lista) -> lista adresów bez pustych i powtórzeń."""
    items = value if isinstance(value, (list, tuple)) else str(value or "").replace(";", ",").split(",")
    out = []
    for h in items:
        h = str(h).strip()
        if h and h not in out:
            out.append(h)
    return out


class Monitor:
    def __init__(self, opts: dict):
        self.opts = opts
        self.data_dir = os.environ.get("DECO_MONITOR_DATA", "/data")
        self.share_dir = os.environ.get("DECO_MONITOR_SHARE", "/share/deco_monitor")
        os.makedirs(self.data_dir, exist_ok=True)
        self.store = Store(self.share_dir, int(opts.get("log_retention_days", 30)),
                           int(opts.get("satellite_log_retention_days", 7)))

        sup = supervisor_mqtt()
        self.pub = Publisher(
            opts.get("mqtt_host") or sup.get("host"),
            int(opts.get("mqtt_port") or sup.get("port") or 1883),
            opts.get("mqtt_username") or sup.get("username"),
            opts.get("mqtt_password") or sup.get("password"),
            VERSION,
            dry_run=os.environ.get("DECO_MONITOR_DRY_RUN") == "1",
        )

        self.deco = DecoClient(opts["deco_host"], opts["deco_password"])
        self.satlogs = None
        if opts.get("satellite_syslog", True):
            self.satlogs = SatelliteLogs(self.store, opts["deco_password"],
                                         float(opts.get("satellite_syslog_interval", 300)))
        self.analyzer = LogAnalyzer()
        self.analyzer.node_ips = load_json(os.path.join(self.data_dir, "node_ips.json"), {})
        self.dedup = LineDeduper()
        self.syslog_interval = float(opts.get("syslog_interval", 10))
        # zdarzenia z logu publikujemy z przesunięciem `lag`, zachowując odstępy czasowe
        self.lag = self.syslog_interval + 5
        self.incidents = IncidentTracker(self.lag + 20, self._incident_closed)
        self.incidents.internet_targets = lambda: {m["name"] for m in self.ping_meta.values()
                                                   if m["kind"] == "internet"}
        self.presence = Presence(opts.get("presence") or [],
                                 60 * float(opts.get("presence_away_minutes", 5)),
                                 night_names=opts.get("presence_night") or [],
                                 night_hours=opts.get("presence_night_hours") or "23:00-07:00")
        self._presence_saved_at = 0.0
        self._presence_night: dict = {}
        self.pinger = Pinger(float(opts.get("ping_interval", 2)), 2, self._ping_change)

        self.counters = load_json(os.path.join(self.data_dir, "counters.json"), {})
        self._counters_lock = threading.Lock()
        self.persist = load_json(os.path.join(self.data_dir, "state.json"), {})
        self._persist_lock = threading.Lock()
        self.presence.load(self.persist.get("presence"))
        if not self.persist.get("archive_deduped_1_2"):
            # wersje < 1.2.0 dopisywały nieaktualne zrzuty bufora drugi raz
            removed = self.store.dedupe_archive()
            if removed:
                log.warning("Usunięto %d zduplikowanych linii z archiwum (kopie: *.przed-1.2.0)", removed)
            self.persist["archive_deduped_1_2"] = True
            self.persist.pop("anchor", None)
            self.persist.pop("anchor_len", None)
            save_json(os.path.join(self.data_dir, "state.json"), self.persist)
        self.dedup.remember(self.store.tail_lines())

        self.ents: dict = {}
        self.values: dict = {}  # ostatnie wartości (dla web UI)
        self.nodes: dict = {}  # nazwa -> info
        self._node_missing: dict = {}  # nazwa -> ile odczytów z rzędu nie ma jej na liście Deco
        self.clients_fail_at = 0.0  # ostatni nieudany odczyt client_list (0 = działa)
        self.clients_warn_at = 0.0  # ostatnie ostrzeżenie w logu o client_list
        self.ping_meta: dict = {}  # key -> {"name","kind","host"}
        self.log_state_at: dict = {}  # klucz stanu -> czas ostatniej zmiany z logu
        self.recent_lines = deque(maxlen=40)
        self.status = {"deco": "start", "switch": None, "syslog_at": None}

        self._sched: list = []
        self._sched_seq = itertools.count()
        self._sched_cv = threading.Condition()
        self._dash_sig = None
        self._first_syslog = True

        self.switch = None
        if opts.get("switch_host") and opts.get("switch_password"):
            self.switch = EasySmartSwitch(opts["switch_host"], opts.get("switch_username") or "admin",
                                          opts["switch_password"])
        names = list(opts.get("switch_port_names") or [])
        self.port_labels = {i + 1: (names[i] if i < len(names) and names[i] else f"port {i + 1}")
                            for i in range(8)}
        self.port_prev: dict = {}
        self.port_up: dict = {}
        self.port_down_since: dict = {}
        self.port_rate_at = 0.0
        self.port_rate_prev: dict = {}
        self.port_rates: dict = {}
        self._switch_fails = 0

        # router MikroTik (tylko odczyt)
        self.hex = None
        if opts.get("hex_host") and opts.get("hex_username") and opts.get("hex_password"):
            self.hex = HexRouter(opts["hex_host"], opts["hex_username"], opts["hex_password"])
        self.hex_name = opts.get("hex_name") or "Router"
        self.hex_links = parse_links(opts.get("hex_wan"))  # [(interfejs, nazwa)], pierwsze = główne
        self.hex_state: dict | None = None
        self.hex_slow: dict = {}
        self.hex_slow_at = 0.0
        self.hex_at = 0.0
        self.hex_fails = 0
        self.hex_rates: dict = {}  # interfejs -> (pobieranie, wysyłanie) w Mb/s
        self.wan_active: str | None = None  # interfejs, przez który idzie internet
        self.wan_since: float | None = None  # od kiedy (None = od przed startu dodatku)
        self._hex_reports: deque = deque(maxlen=200)  # (typ, czas, źródło) z REST i z logu routera
        self._hex_reports_lock = threading.Lock()

        # logi innych urządzeń: `log_from` włącza odbiór
        self.extlogs = ExtLogs(self.store, opts.get("log_sources"), opts.get("log_events"), self._log_event)
        self.store.long_sources = set(self.extlogs.names)

        # mapa: nazwy urządzeń, klienci na węzeł, wartości z HA
        self.device_names = parse_names(opts.get("device_names"))
        self.node_clients: dict = {}  # węzeł Deco -> klienci
        self.node_clients_at = 0.0  # ostatnia próba
        self.node_clients_ok = 0.0  # ostatni udany odczyt
        self.ha_tpl = HATemplates()
        self.ha_usage = HATemplates(ttl=60)  # osobno, bo każdy pamięta tylko ostatni zestaw szablonów
        self.stats = Stats(self.store)
        self.devices = DeviceBook(load_json(os.path.join(self.data_dir, "devices.json"), {}))
        self._devices_saved_at = time.time()

        # moca_host: jeden adres albo kilka po przecinku. Pierwszy adapter daje stan sieci i PHY,
        # z każdego zbieramy liczniki jego portu Ethernet (adapter widzi tylko swój port).
        self.moca_hosts = parse_hosts(opts.get("moca_host"))
        creds = (opts.get("moca_username") or "admin", opts.get("moca_password") or "maxlinear")
        self.moca = MocaAdapter(self.moca_hosts[0], *creds) if self.moca_hosts else None
        self.moca_extra = [MocaAdapter(h, *creds) for h in self.moca_hosts[1:]]
        self.moca_extra_fails: dict = {}  # host -> kolejne nieudane odczyty
        self.moca_names = {}
        for item in opts.get("moca_names") or []:
            mac, _, name = str(item).partition("=")
            if name.strip():
                self.moca_names[mac.strip().lower()[-5:].replace(":", "")] = name.strip()
        self.moca_link = None  # ostatni znany stan łącza
        self.moca_fails = 0
        self.moca_phy_at = 0.0
        self.moca_phy: dict = {}  # (mac_od, mac_do) -> Mb/s
        self.moca_phy_low: set = set()
        self.moca_frames: dict = {}  # mac -> ostatnie liczniki
        self.moca_rate_at: dict = {}
        self.moca_restore_at = 0.0
        self.moca_ping = False
        self.moca_macs: dict = {}  # host -> mac adaptera (nazwa na mapie)
        self.moca_pinged: set = set()  # hosty dodatkowych adapterów z celem pingu
        # Błędne ramki: ostrzeżenie, gdy w oknie 15 min przybędzie >= moca_err_warn; mniejsze przyrosty
        # zbieramy i podajemy raz na godzinę jako informację (pojedyncze błędy na kablu dawały zdarzenie co 15 min).
        self.moca_err_warn = max(1, int(opts.get("moca_err_warn") or 10))
        self.moca_err_pending: dict = {}  # mac -> [błędne, odrzucone] w bieżącym oknie
        self.moca_err_win_at: dict = {}  # mac -> początek bieżącego okna
        self.moca_err_event_at: dict = {}  # mac -> czas ostatniego ostrzeżenia moca_eth_errors
        self.moca_err_low: dict = {}  # mac -> [błędne, odrzucone] poniżej progu, jeszcze bez podsumowania
        self.moca_err_low_at: dict = {}  # mac -> początek okresu podsumowania

        self.ingress_url = self._ingress_url()
        self._register_static()

    @staticmethod
    def _ingress_url() -> str:
        """Adres panelu dodatku w HA (slug zależy od repozytorium, z którego go zainstalowano)."""
        token = os.environ.get("SUPERVISOR_TOKEN")
        if token:
            import urllib.request

            req = urllib.request.Request("http://supervisor/addons/self/info",
                                         headers={"Authorization": f"Bearer {token}"})
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    slug = json.loads(resp.read())["data"]["slug"]
                return f"/hassio/ingress/{slug}"
            except Exception as exc:
                log.warning("Nie udało się odczytać sluga dodatku: %s", exc)
        return "/hassio/ingress/local_deco_monitor"

    # ------------------------------------------------------------------ encje
    def ent(self, key: str, domain: str, name: str, **kw) -> str:
        if key not in self.ents:
            self.ents[key] = self.pub.entity(domain, name, **kw)
        return self.ents[key]

    def set(self, key: str, value, attrs: dict | None = None) -> None:
        self.values[key] = value
        self.pub.state(self.ents[key], value)
        if attrs is not None:
            self.pub.attrs(self.ents[key], attrs)

    def _register_static(self) -> None:
        conn = {"device_class": "connectivity"}
        self.ent("wan_link", "binary_sensor", "Kabel WAN", icon="mdi:ethernet-cable", **conn)
        self.ent("internet", "binary_sensor", "Internet", **conn)
        self.ent("wan_ip", "sensor", "Adres IP WAN", icon="mdi:ip")
        self.ent("mesh_topology", "sensor", "Topologia mesh", attrs=True, icon="mdi:sitemap")
        self.ent("cpu", "sensor", "CPU Deco", unit_of_measurement="%", state_class="measurement",
                 icon="mdi:cpu-64-bit")
        self.ent("mem", "sensor", "RAM Deco", unit_of_measurement="%", state_class="measurement",
                 icon="mdi:memory")
        self.ent("clients_wifi", "sensor", "Klienci WiFi", state_class="measurement", icon="mdi:wifi")
        self.ent("clients_wired", "sensor", "Klienci przewodowi", state_class="measurement", icon="mdi:lan")
        self.ent("last_event", "sensor", "Ostatnie zdarzenie", attrs=True, icon="mdi:bell-ring")
        self.ent("last_incident", "sensor", "Ostatni incydent", attrs=True, icon="mdi:alert-octagon")
        self.ent("incident_active", "binary_sensor", "Trwa incydent", device_class="problem")
        self.ent("log_line", "sensor", "Log ostatnie linie", attrs=True, icon="mdi:text-box-outline")
        types = EVENT_TYPES + sorted({r.event for r in self.extlogs.rules} - set(EVENT_TYPES))
        self.ent("events", "event", "Zdarzenia", event_types=types, icon="mdi:timeline-alert")
        self.ent("monitor_status", "sensor", "Status monitora", attrs=True, icon="mdi:heart-pulse",
                 entity_category="diagnostic")
        for key, (name, icon) in COUNTERS.items():
            self.ent(f"cnt_{key}", "sensor", name, icon=icon, state_class="total_increasing")
            self.set(f"cnt_{key}", int(self.counters.get(key, 0)))
        self.set("incident_active", False)
        self._publish_history()
        for t in self.opts.get("ping_targets") or []:
            self.add_ping_target(f"t_{slugify(t['name'])}", t["name"], t["host"], t.get("kind", "local"))
        if self.switch:
            for n in range(1, 9):
                self._register_port(n)
        if self.moca:
            self.ent("moca_link", "binary_sensor", "MoCA łącze", device_class="connectivity", icon="mdi:cable-data")
            self.ent("moca_nodes", "sensor", "MoCA adaptery", attrs=True, state_class="measurement",
                     icon="mdi:cable-data")
        for n in self.presence.names:
            self.ent(f"presence_{slugify(n)}", "device_tracker", f"Obecność {n}", attrs=True,
                     source_type="router", payload_home="home", payload_not_home="not_home",
                     icon="mdi:cellphone", no_availability=True)

    def _publish_history(self) -> None:
        """Ostatni incydent i ostatnie zdarzenie z archiwum (np. po starcie albo po migracji)."""
        inc = self.store.incidents(1)
        if inc:
            self.set("last_incident", inc[0]["summary"], {**inc[0], "log": inc[0].get("log", [])[:40]})
        else:
            self.set("last_incident", "brak", {})
        ev = [e for e in self.store.events(20) if not e.get("historyczne")]
        if ev:
            e = ev[0]
            self.set("last_event", f"{e['time'][11:19]} {e['message']}"[:255],
                     {"typ": e["type"], "waga": e["severity"], "czas": e["time"], **(e.get("data") or {})})

    def _remove_false_alarms(self) -> None:
        if self.persist.get("false_alarms_removed_1_2_1"):
            return
        try:
            stats = remove_false_alarms(self.store, self.analyzer.MASS_DEVICES, set(self.analyzer.satellites))
            if stats["usuniete_zdarzenia"] or stats["usuniete_incydenty"]:
                log.warning("Usunięto fałszywe alarmy sprzed wersji 1.2.0: %d zdarzeń, %d incydentów",
                            stats["usuniete_zdarzenia"], stats["usuniete_incydenty"])
                self._publish_history()
        except Exception:
            log.exception("Nie udało się usunąć starych fałszywych alarmów")
            return
        self.persist["false_alarms_removed_1_2_1"] = True
        self.save_persist()

    def add_ping_target(self, key: str, name: str, host: str, kind: str) -> None:
        if not self.pinger.set_target(key, name, host, kind):
            return
        self.ping_meta[key] = {"name": name, "kind": kind, "host": host}
        self.ent(f"ping_{key}", "binary_sensor", f"Ping {name}", device_class="connectivity")
        self.ent(f"ping_{key}_rtt", "sensor", f"Ping {name} opóźnienie", unit_of_measurement="ms",
                 state_class="measurement", icon="mdi:timer-outline", suggested_display_precision=1)
        self.ent(f"ping_{key}_loss", "sensor", f"Ping {name} strata", unit_of_measurement="%",
                 state_class="measurement", icon="mdi:package-variant-remove")

    def _register_port(self, n: int) -> None:
        self.ent(f"port{n}", "sensor", f"Switch port {n}", attrs=True, icon="mdi:ethernet")
        self.ent(f"port{n}_link", "binary_sensor", f"Switch port {n} link", device_class="connectivity")
        self.ent(f"port{n}_rxbad", "sensor", f"Switch port {n} błędy RX", state_class="total_increasing",
                 icon="mdi:alert-circle-outline")
        self.ent(f"port{n}_rate", "sensor", f"Switch port {n} ruch", unit_of_measurement="pkt/s",
                 state_class="measurement", icon="mdi:swap-vertical")

    def _register_node(self, name: str, master: bool, has_signal: bool) -> None:
        self.ent(f"node_{name}_conn", "sensor", f"{name} połączenie", attrs=True, icon="mdi:router-wireless")
        self.ent(f"node_{name}_online", "binary_sensor", f"{name} online", device_class="connectivity")
        if not master:
            self.ent(f"node_{name}_radio", "binary_sensor", f"{name} backhaul radiowy",
                     icon="mdi:access-point")
            self.ent(f"node_{name}_parent", "sensor", f"{name} podłączony do", icon="mdi:source-branch")
        if has_signal or not master:  # satelita na kablu też: sygnał "nieznany" zamiast starej wartości
            self.ent(f"node_{name}_signal", "sensor", f"{name} sygnał", unit_of_measurement="dBm",
                     device_class="signal_strength", state_class="measurement")

    def _set_node_signal(self, name: str, info: dict) -> None:
        """Sygnał radiowy satelity. Na kablu Deco go nie podaje (puste signal_strength), więc encja dostaje
        unknown. Do 1.4.4 trzymała ostatnią wartość z radia (28.11 salon na kablu: -84 dBm z 27.11)."""
        key = f"node_{name}_signal"
        if key not in self.ents:
            return
        if info["signal_dbm"] is not None:
            self.set(key, info["signal_dbm"])
        elif info["online"] and info["wired"]:
            self.set(key, UNKNOWN)

    def _prune_missing_nodes(self, seen: set) -> None:
        """Węzeł usunięty z sieci Deco znika z device_list (offline wciąż na niej jest).
        Po NODE_GONE_POLLS odczytach z rzędu bez niego zapominamy go razem z encjami."""
        for name in list(self.nodes):
            if name in seen:
                self._node_missing.pop(name, None)
                continue
            self._node_missing[name] = self._node_missing.get(name, 0) + 1
            if self._node_missing[name] >= NODE_GONE_POLLS:
                self._forget_node(name)

    def _forget_node(self, name: str) -> None:
        log.warning("Węzeł %s zniknął z sieci Deco - usuwam jego encje, ping i logi satelity", name)
        self.nodes.pop(name, None)
        self._node_missing.pop(name, None)
        self.incidents.release(f"node:{name}")
        pkey = f"mesh_{slugify(name)}"
        self.pinger.remove_target(pkey)
        self.ping_meta.pop(pkey, None)
        keys = [f"node_{name}_{s}" for s in ("conn", "online", "radio", "parent", "signal", "bh_speed")]
        keys += [f"ping_{pkey}", f"ping_{pkey}_rtt", f"ping_{pkey}_loss"]
        for k in keys:
            if k in self.ents:
                self.pub.remove(self.ents.pop(k))
            self.values.pop(k, None)
        if self.satlogs:
            self.satlogs.remove_node(name)

    def _mesh_ping_ok(self, name: str) -> bool:
        t = self.pinger.targets.get(f"mesh_{slugify(name)}")
        return t is not None and t.up is True

    def _compare_node(self, name: str, prev: dict | None, info: dict, now: float) -> None:
        """Zdarzenia ze zmian węzła między odczytami device_list.

        Węzeł offline nie ma w device_list connection_type ani parent_device_id, więc jego "radio"
        i rodzic (nieznany id = główne Deco) są fałszywe: póki jest offline, trzymamy ostatni stan
        online i porównujemy dopiero z nim, po powrocie."""
        online = info["online"]
        if prev is None:
            if not online and not info["master"]:  # offline od startu dodatku: stanu nie znamy
                info.update(conn="nieznane", parent=None, wired=False, bh_speed=None)
            return
        if not online:
            for k in ("conn", "parent", "wired", "bh_speed"):
                info[k] = prev.get(k)
        if prev["online"] and not online:
            if self._mesh_ping_ok(name):
                # 16.11: SSH głównego Deco do kuchni "Connection refused" przez 3 min, a satelita działała
                self.emit("node_offline", f"Węzeł {name}: Deco główne straciło z nim kontakt (ruch działa)",
                          "warning", now, {"node": name, "ping_ok": True})
            else:
                self.emit("node_offline", f"Węzeł {name}: offline", "problem", now, {"node": name})
                self.incidents.hold(f"node:{name}")
        elif not prev["online"] and online:
            self.emit("node_online", f"Węzeł {name}: znów online", "info", now, {"node": name})
            self.incidents.release(f"node:{name}")
        if not online:
            return
        if prev["conn"] != info["conn"] and prev["conn"] != "nieznane":
            self.emit("node_backhaul_change", f"Węzeł {name}: połączenie {prev['conn']} → {info['conn']}",
                      "warning", now, {"node": name, "from": prev["conn"], "to": info["conn"]})
        old_p, new_p = prev.get("parent"), info["parent"]
        if old_p and new_p and old_p != new_p:
            self.emit("node_parent_change", f"Węzeł {name}: podłączony do {new_p} (było: {old_p})",
                      "warning", now, {"node": name, "from": old_p, "to": new_p})
        old_sp, new_sp = prev.get("bh_speed"), info["bh_speed"]
        if old_sp and new_sp and old_sp != new_sp:
            self.emit("node_backhaul_speed",
                      f"Węzeł {name}: prędkość kabla {old_sp} → {new_sp} Mbit/s",
                      "warning" if new_sp < old_sp else "info", now,
                      {"node": name, "from": old_sp, "to": new_sp})

    def _register_bh_speed(self, name: str) -> None:
        self.ent(f"node_{name}_bh_speed", "sensor", f"{name} prędkość kabla", unit_of_measurement="Mbit/s",
                 device_class="data_rate", state_class="measurement", icon="mdi:speedometer")

    # -------------------------------------------------------------- zdarzenia
    def bump(self, key: str) -> None:
        # emit() przychodzi też z równoległych wątków pingu: bez blokady ginęły zwiększenia licznika
        with self._counters_lock:
            self.counters[key] = int(self.counters.get(key, 0)) + 1
            value = self.counters[key]
            save_json(os.path.join(self.data_dir, "counters.json"), self.counters)
        self.set(f"cnt_{key}", value)

    def counters_copy(self) -> dict:
        with self._counters_lock:
            return dict(self.counters)

    def emit(self, etype: str, message: str, severity: str, ts: float, data: dict | None = None,
             states: dict | None = None, counters=(), delay_to: float | None = None,
             quiet: bool = False) -> None:
        data = data or {}
        if not quiet:
            for c in counters:
                self.bump(c)
        if etype.startswith("_"):
            # pojedyncze (dis)asocjacje WiFi: tylko jako szczegóły trwającego incydentu
            if not quiet and self.incidents.is_open():
                self.incidents.signal(ts, etype, message, "info", data, extend=False)
            return
        when = datetime.fromtimestamp(ts)
        self.store.add_event({"time": when.isoformat(timespec="seconds"), "type": etype, "severity": severity,
                              "message": message, "data": data, "historyczne": bool(quiet)})
        if quiet:
            return
        self.incidents.signal(ts, etype, message, severity, data)

        def publish():
            for skey, val in (states or {}).items():
                self._apply_state(skey, val)
            self.set("last_event", f"{when:%H:%M:%S} {message}"[:255],
                     {"typ": etype, "waga": severity, "czas": when.isoformat(timespec="seconds"), **data})
            payload = {"event_type": etype, "message": message, "severity": severity,
                       "time": when.isoformat(timespec="seconds"), **data}
            self.pub.state(self.ents["events"], json.dumps(payload, ensure_ascii=False, default=str),
                           retain=False)
            if self.incidents.is_open() and not self.values.get("incident_active"):
                self.set("incident_active", True)

        if delay_to and delay_to > time.time():
            self.schedule(delay_to, publish)
        else:
            publish()

    def _apply_state(self, skey: str, val) -> None:
        if self.hex and skey in ("wan_link", "wan_ip"):
            return
        self.log_state_at[skey] = time.time()
        if skey.startswith("radio_backhaul:"):
            name = skey.split(":", 1)[1]
            if f"node_{name}_radio" in self.ents:
                self.set(f"node_{name}_radio", bool(val))
        elif skey in self.ents:
            self.set(skey, val)

    def _incident_closed(self, inc: dict) -> None:
        # log z tego okresu (bez szumu modemu LTE) - do panelu i atrybutów encji
        try:
            start = datetime.fromisoformat(inc["start"]).timestamp()
            end = datetime.fromisoformat(inc["end"]).timestamp()
            lines = self.store.read_range(start - 20, end + 20, max_lines=5000)
            lines = [l for l in lines if not NOISE_RE.search(l)]
            inc["log"] = self.store.merge_range(lines, start - 20, end + 20, self.extlogs.names)[:150]
        except Exception:
            log.exception("Nie udało się dołączyć logu do incydentu")
        self.store.add_incident(inc)
        self.bump("incidents")
        attrs = {**inc, "log": inc.get("log", [])[:40]}
        self.set("last_incident", inc["summary"], attrs)
        self.set("incident_active", False)
        payload = {"event_type": "incident", "message": inc["summary"], "severity": "problem",
                   "time": inc["start"], "cause": inc["cause"], "duration_s": inc["duration_s"]}
        self.pub.state(self.ents["events"], json.dumps(payload, ensure_ascii=False), retain=False)
        log.warning("INCYDENT: %s", inc["summary"])

    def _ping_change(self, target, up: bool, outage) -> None:
        key = target.key
        if f"ping_{key}" not in self.ents:  # cel usunięty (węzeł zniknął z sieci) w trakcie pomiaru
            return
        self.set(f"ping_{key}", up)
        data = {"name": target.name, "host": target.host, "kind": target.kind}
        if not up:
            self.emit("ping_down", f"Ping {target.name} ({target.host}): brak odpowiedzi", "problem",
                      target.down_since or time.time(), data, counters=("ping_outages",))
        elif outage is not None:
            data["outage_s"] = round(outage, 1)
            self.emit("ping_up", f"Ping {target.name}: wrócił po {outage:.0f} s", "info", time.time(), data)

    # -------------------------------------------------------------- harmonogram
    def schedule(self, when: float, fn) -> None:
        with self._sched_cv:
            heapq.heappush(self._sched, (when, next(self._sched_seq), fn))
            self._sched_cv.notify()

    def _sched_loop(self) -> None:
        while True:
            with self._sched_cv:
                while not self._sched or self._sched[0][0] > time.time():
                    timeout = (self._sched[0][0] - time.time()) if self._sched else None
                    self._sched_cv.wait(timeout)
                _, _, fn = heapq.heappop(self._sched)
            try:
                fn()
            except Exception:
                log.exception("Błąd zaplanowanej publikacji")

    # -------------------------------------------------------------- pętle
    def _loop(self, name: str, interval: float, fn) -> None:
        backoff = interval
        while True:
            start = time.time()
            try:
                fn()
                backoff = interval
            except Exception:
                log.exception("Błąd w pętli %s", name)
                backoff = min(backoff * 2, 300)
            time.sleep(max(0.5, backoff - (time.time() - start)))

    def poll_syslog(self) -> None:
        try:
            text = self.deco.fetch_syslog()
        except DecoTransientError as exc:
            log.debug("%s", exc)
            return
        except DecoError as exc:
            self.status["deco"] = f"błąd: {exc}"
            log.warning("Syslog: %s", exc)
            self.deco.stok = None
            return
        lines = [l for l in text.splitlines() if l.strip()]
        new = self.dedup.new_lines(lines)
        self.status.update(deco="OK", syslog_at=datetime.now().isoformat(timespec="seconds"),
                           stale_dumps=self.dedup.stale_dumps)
        if not new:
            return
        parsed = [parse_line(l) for l in new]
        self.store.append_log([(p.time, p.raw) for p in parsed])
        now = time.time()
        # po starcie dodatku nie publikujemy starych wpisów z bufora jako nowych zdarzeń
        quiet_before = now - 120 if self._first_syslog else None
        if self._first_syslog:
            log.info("Syslog: pierwszy zrzut, %d nowych linii zapisanych do archiwum", len(new))
        self._first_syslog = False
        for p in parsed:
            for ev in self.analyzer.analyze(p):
                if self.hex and ev.type in HEX_EVENTS:
                    continue
                ts = p.time.timestamp()
                quiet = quiet_before is not None and ts < quiet_before
                self.emit(ev.type, ev.message, ev.severity, ts, ev.data, ev.states, ev.counters,
                          delay_to=ts + self.lag, quiet=quiet)
                if quiet:
                    for skey, val in ev.states.items():
                        self._apply_state(skey, val)
        self.recent_lines.extend(new[-40:])
        self.set("log_line", new[-1][:250], {"linie": list(self.recent_lines), "nowe": len(new)})

    def _update_presence(self, clients: list) -> None:
        if not self.presence.names:
            return
        decoded = [{**c, "name": b64_name(c.get("name", ""))} for c in clients]
        now = time.time()
        changed = False
        for n, (state, attrs) in self.presence.update(decoded, now, self._phone_answers).items():
            key = f"presence_{slugify(n)}"
            if self.values.get(key) != state:
                changed = True
                log.info("Obecność %s: %s%s", n, state,
                         " (poza listą Deco, odpowiada na ping)" if "odpowiada_na_ping" in attrs else "")
            hold = bool(attrs.get("noc_zakladamy_dom"))
            if hold and not self._presence_night.get(n):
                log.info("Obecność %s: poza listą Deco, w nocy zostaje home", n)
            self._presence_night[n] = hold
            for a in ("ostatnio_widziany", "odpowiada_na_ping"):
                if a in attrs:
                    attrs[a] = datetime.fromtimestamp(attrs[a]).isoformat(timespec="seconds")
            self.set(key, state, attrs)
        # czas ostatniego widzenia przetrwa restart dodatku (zapis co najwyżej co 2 min albo przy zmianie)
        if changed or now - self._presence_saved_at > 120:
            self._presence_saved_at = now
            with self._persist_lock:
                self.persist["presence"] = self.presence.export()
                save_json(os.path.join(self.data_dir, "state.json"), self.persist)

    @staticmethod
    def _phone_answers(ip: str) -> bool:
        # telefon w uśpieniu odpowiada nawet po ~2 s (OnePlus-15, 16.11)
        return any(ping_once(ip, 3) is not None for _ in range(3))

    def _read_clients(self) -> list | None:
        """Lista klientów z głównego Deco albo None, gdy client_list nie działa.

        Błąd client_list nie przerywa odczytu węzłów z device_list (16.12 cały odczyt API stał przez client_list).
        Po błędzie następna próba najwcześniej po CLIENT_LIST_RETRY_S, ostrzeżenie najwyżej co CLIENT_LIST_WARN_S.
        """
        if self.clients_fail_at and time.time() - self.clients_fail_at < CLIENT_LIST_RETRY_S:
            return None
        try:
            clients = self.deco.read("admin/client", "client_list", {"device_mac": "default"}).get("client_list", [])
        except DecoError as exc:
            now = time.time()
            self.clients_fail_at = now
            self.status["klienci"] = f"błąd: {exc}"
            if now - self.clients_warn_at >= CLIENT_LIST_WARN_S:
                self.clients_warn_at = now
                log.warning("Lista klientów Deco (client_list) nie działa: %s. Węzły dalej z device_list, "
                            "klienci i obecność bez zmian, ponowna próba co %d s", exc, CLIENT_LIST_RETRY_S)
            return None
        if self.clients_fail_at:
            log.info("Lista klientów Deco (client_list) znów działa")
        self.clients_fail_at = self.clients_warn_at = 0.0
        self.status["klienci"] = "OK"
        return clients

    def _read_node_clients(self, devs: list, name_of) -> None:
        """Klienci z podziałem na węzły (client_list z MAC-iem węzła). Błąd traktujemy jak błąd client_list."""
        now = time.time()
        if now - self.node_clients_at < NODE_CLIENTS_EVERY_S:
            return
        self.node_clients_at = now
        out = {}
        for dev in devs:
            if dev.get("group_status") != "connected" or not dev.get("mac"):
                continue
            try:
                items = self.deco.read("admin/client", "client_list", {"device_mac": dev["mac"]}).get("client_list", [])
            except DecoError as exc:
                log.debug("Klienci węzła %s: %s", name_of(dev), exc)
                self.clients_fail_at = now  # nie ponawiać od razu: nieudana próba blokuje odczyt syslogu
                return
            out[name_of(dev)] = [{
                "name": b64_name(c.get("name", "")), "ip": c.get("ip") or "", "mac": c.get("mac") or "",
                "band": {"band5": "5 GHz", "band2_4": "2,4 GHz", "band6": "6 GHz", "wired": "kabel"}.get(
                    c.get("connection_type"), ""),
                "down": int(c.get("down_speed") or 0), "up": int(c.get("up_speed") or 0),
            } for c in items]
        self.node_clients, self.node_clients_ok = out, now
        self.devices.update_deco(out, now)
        self._save_devices(now)

    def _save_devices(self, now: float) -> None:
        if now - self._devices_saved_at >= DEVICES_SAVE_S:
            self._devices_saved_at = now
            save_json(os.path.join(self.data_dir, "devices.json"), self.devices.export(now))

    def client_name(self, c: dict) -> str:
        """Nazwa z opcji device_names (po IP albo MAC), inaczej z Deco."""
        return (self.device_names.get(c.get("ip")) or self.device_names.get(_norm_mac(c.get("mac")))
                or (c.get("name") or "").strip() or c.get("ip") or "bez nazwy")

    # -------------------------------------------------------------- router MikroTik
    def poll_hex(self) -> None:
        now = time.time()
        try:
            st = self.hex.read_fast()
            if now - self.hex_slow_at >= HEX_SLOW_EVERY_S:
                self.hex_slow = self.hex.read_slow()
                self.hex_slow_at = now
                self.devices.update_router(self.hex_slow.get("clients", []), self.lan_arp(), now)
        except HexError as exc:
            self.hex_fails += 1
            if self.hex_fails == 3:
                log.warning("Router nie odpowiada (3 odczyty z rzędu): %s", exc)
                self.status["router"] = f"błąd: {exc}"
            return
        if self.hex_fails >= 3:
            log.info("Router znów odpowiada")
        self.hex_fails = 0
        self.status["router"] = "OK"
        self._hex_rates(st, now)
        prev, self.hex_state, self.hex_at = self.hex_state, st, now
        if prev and prev["uptime"] and st["uptime"] is not None and st["uptime"] < prev["uptime"]:
            boot = now - st["uptime"]
            self.emit("hex_reboot", f"{self.hex_name}: restart", "problem", boot, {"name": self.hex_name})
        if self.hex_links:
            self._hex_wan(prev, st, now)

    def lan_arp(self) -> list:
        """Adresy, z którymi router ostatnio rozmawiał w sieci domowej (bez portów łączy internetu)."""
        wan = {iface for iface, _ in self.hex_links}
        return [a for a in self.hex_slow.get("arp", []) if a["mac"] and a["iface"] not in wan and a["status"] in ARP_ALIVE]

    def _hex_rates(self, st: dict, now: float) -> None:
        old, dt = (self.hex_state or {}).get("ifaces", {}), now - self.hex_at
        rates = {}
        for name, i in st["ifaces"].items():
            p = old.get(name)
            if not p or not 1 <= dt <= 120 or None in (i["rx"], i["tx"], p["rx"], p["tx"]):
                continue
            rx, tx = i["rx"] - p["rx"], i["tx"] - p["tx"]
            if rx >= 0 and tx >= 0:  # ujemne = router po restarcie wyzerował liczniki
                rates[name] = (round(rx * 8 / dt / 1e6, 2), round(tx * 8 / dt / 1e6, 2))
        self.hex_rates = rates

    def _hex_wan(self, prev: dict | None, st: dict, now: float) -> None:
        """Link i adres łącza głównego oraz przełączenia na zapas i z powrotem."""
        names = dict(self.hex_links)
        main_if, main_name = self.hex_links[0]
        link = bool(st["ifaces"].get(main_if, {}).get("running"))
        was = prev and prev["ifaces"].get(main_if, {}).get("running")
        if self.values.get("wan_link") != link:
            self.set("wan_link", link)
        if prev and bool(was) != link:
            data = {"iface": main_if, "name": main_name}
            etype = "wan_link_up" if link else "wan_link_down"
            if self._hex_reported(etype, now, "rest") is not None:
                pass  # było już z logu routera
            elif link:
                self.emit(etype, f"{main_name}: link na porcie {main_if} wrócił", "info", now, data)
            else:
                self.emit(etype, f"{main_name}: brak linku na porcie {main_if}", "problem", now, data,
                          counters=("wan_link_drops",))
        ip = self.hex_slow.get("wan_ip", {}).get(main_if)
        if ip and self.values.get("wan_ip") != ip:
            self.set("wan_ip", ip)
        active, old = st["active"], self.wan_active
        if active not in names or active == old:
            return  # bez aktywnej trasy: trwa przełączanie albo oba łącza leżą (widać to w pingu)
        self.wan_active = active
        if old is None:
            return
        etype = "failover_to_wan" if active == main_if else "failover_to_mobile"
        logged = self._hex_reported(etype, now, "rest")
        since, self.wan_since = self.wan_since, logged or now
        data = {"from": names[old], "to": names[active]}
        if active == main_if:
            if logged is None:
                took = f" (na zapasie {self._minutes(now - since)})" if since else ""
                self.emit(etype, f"Internet: powrót na {names[active]}{took}", "warning", now, data)
            self.incidents.release("wan")
        else:
            if logged is None:
                self.emit(etype, f"Internet: {names[old]} → {names[active]}", "problem", now, data,
                          counters=("failovers",))
            self.incidents.hold("wan")

    def _hex_reported(self, etype: str, ts: float, via: str) -> float | None:
        """Zapisuje zgłoszenie; zwraca czas tego samego zdarzenia z drugiego źródła (REST albo log), jeśli już było."""
        window = max(HEX_SAME_S, 2 * float(self.opts.get("hex_interval") or 10) + 10)
        with self._hex_reports_lock:
            other = next((t for e, t, v in reversed(self._hex_reports)
                          if e == etype and v != via and abs(t - ts) <= window), None)
            self._hex_reports.append((etype, ts, via))
        return other

    def _log_event(self, etype: str, text: str, severity: str, ts: float, data: dict, old: bool) -> None:
        """Zdarzenie z logu innego urządzenia. old: linia sprzed ponad 2 min, tylko do historii."""
        if etype in HEX_EVENTS and self._hex_reported(etype, ts, "log") is not None:
            return  # było już z odczytu REST
        if etype in ("failover_to_mobile", "failover_to_wan") and len(self.hex_links) > 1:
            names = [self.hex_links[0][1], self.hex_links[1][1]]
            data["from"], data["to"] = names if etype == "failover_to_mobile" else names[::-1]
        self.emit(etype, text, severity, ts, data, counters=LOG_COUNTERS.get(etype, ()), quiet=old)
        if old:
            return
        if etype in ("wan_link_down", "wan_link_up"):
            self.set("wan_link", etype == "wan_link_up")
        elif etype == "failover_to_mobile":
            self.incidents.hold("wan")
        elif etype == "failover_to_wan":
            self.incidents.release("wan")

    @staticmethod
    def _minutes(seconds: float) -> str:
        return f"{seconds:.0f} s" if seconds < 90 else f"{seconds / 60:.0f} min"

    def poll_api(self) -> None:
        d = self.deco
        perf = d.read("admin/network", "performance")
        inet = d.read("admin/network", "internet")
        wan = d.read("admin/network", "wan_ipv4")
        devs = d.read("admin/device", "device_list").get("device_list", [])
        clients = self._read_clients()

        self.set("cpu", round(float(perf.get("cpu_usage", 0)) * 100))
        self.set("mem", round(float(perf.get("mem_usage", 0)) * 100))
        ip = (wan.get("wan", {}).get("ip_info") or {}).get("ip")
        if ip and ip != "0.0.0.0" and not self.hex:
            self.set("wan_ip", ip)
        recent = time.time() - 120
        if not self.hex and self.log_state_at.get("wan_link", 0) < recent and inet.get("link_status"):
            self.set("wan_link", inet["link_status"] == "plugged")
        v4 = inet.get("ipv4") or {}
        if self.log_state_at.get("internet", 0) < recent and v4.get("inet_status"):
            self.set("internet", v4["inet_status"] == "online")
        if clients is not None:  # bez listy klientów: liczby klientów i obecność bez zmian, węzły dalej
            self.analyzer.update_clients({c.get("mac"): b64_name(c.get("name", "")) for c in clients})
            wifi = sum(1 for c in clients if c.get("wire_type") == "wireless")
            self.set("clients_wifi", wifi)
            self.set("clients_wired", len(clients) - wifi)
            self._update_presence(clients)

        def name_of(dev):
            return b64_name(dev.get("custom_nickname", "")) or dev.get("nickname") or dev.get("device_model", "?")

        parents = resolve_parents(devs, name_of)
        node_list = []
        for dev in devs:
            master = dev.get("role") == "master"
            name = name_of(dev)
            conn = dev.get("connection_type") or []
            wired = "wired" in conn
            if master:
                conn_text = "główny (WAN)"
            elif conn:
                conn_text = " + ".join(CONN_TEXT.get(c, c) for c in conn)
            else:
                conn_text = "radio"
            online = dev.get("group_status") == "connected"
            sig = (dev.get("signal_strength") or {}).get("band5")
            info = {
                "name": name, "master": master, "ip": dev.get("device_ip"), "model": dev.get("device_model"),
                "mac": dev.get("mac"), "wired": wired, "conn": conn_text, "online": online,
                "signal_level": dev.get("signal_level"), "signal_dbm": sig,
                "inet": dev.get("inet_status"), "fw": dev.get("software_ver"),
                "macs": [m for m in (dev.get("mac"), dev.get("bssid_2g"), dev.get("bssid_5g")) if m],
                "bh_speed": parse_speed(dev.get("backhual_speed")) if wired and not master else None,
                "parent": parents.get(name),
            }
            node_list.append(info)
            self._register_node(name, master, sig is not None)
            self._compare_node(name, self.nodes.get(name), info, time.time())
            self.nodes[name] = info
            if info["bh_speed"]:
                self._register_bh_speed(name)
                self.set(f"node_{name}_bh_speed", info["bh_speed"])
            elif f"node_{name}_bh_speed" in self.ents:
                self.set(f"node_{name}_bh_speed", 0)  # bez kabla (na radiu) -> 0 na wykresie
            self.set(f"node_{name}_conn", info["conn"],
                     {k: v for k, v in info.items() if k not in ("macs",)})
            self.set(f"node_{name}_online", online)
            if not master:
                self.set(f"node_{name}_parent", info["parent"] or "nieznany")
            if not master and self.log_state_at.get(f"radio_backhaul:{name}", 0) < recent:
                self.set(f"node_{name}_radio", not info["wired"])
            self._set_node_signal(name, info)
            if self.opts.get("ping_mesh_nodes", True) and not master and info["ip"]:
                self.add_ping_target(f"mesh_{slugify(name)}", f"Satelita {name}", info["ip"], "mesh")
        self._prune_missing_nodes({n["name"] for n in node_list})
        if clients is not None:
            self._read_node_clients(devs, name_of)
        short, tree = topology_text({n["name"]: n for n in node_list})
        self.set("mesh_topology", short, {"drzewo": tree})
        known_ips = dict(self.analyzer.node_ips)
        self.analyzer.update_nodes(node_list)
        if self.analyzer.node_ips != known_ips:
            save_json(os.path.join(self.data_dir, "node_ips.json"), self.analyzer.node_ips)
        if self.satlogs:
            self.satlogs.update_nodes(node_list)
        self.status["deco"] = "OK"
        self._write_dashboard()

    def poll_switch(self) -> None:
        host = self.opts.get("switch_host")
        self.pinger.mark_busy(host, time.time() + 60)  # na czas odczytu (z ponownymi próbami)
        try:
            ports = self.switch.read_ports()
        except SwitchError as exc:
            self.pinger.mark_busy(host, time.time() + 2)
            self._switch_fails += 1
            if self._switch_fails == 3:  # pojedyncze odrzucenia to norma dla tego switcha
                log.warning("Switch nie odpowiada (3 odczyty z rzędu): %s", exc)
                self.status["switch"] = f"błąd: {exc}"
            return
        self.pinger.mark_busy(host, time.time() + 2)
        if self._switch_fails >= 3:
            log.info("Switch znów odpowiada")
        self._switch_fails = 0
        self.status["switch"] = "OK"
        now = time.time()
        reset = False
        for p in ports:
            n = p["port"]
            label = self.port_labels.get(n, f"port {n}")
            prev = self.port_prev.get(n)
            if prev and (p["rx_good"] < prev["rx_good"] or p["tx_good"] < prev["tx_good"]):
                reset = True
            was_up = self.port_up.get(n)
            if was_up is None or was_up != p["up"]:
                self.set(f"port{n}_link", p["up"])
            if was_up is not None and was_up != p["up"]:
                data = {"port": n, "label": label}
                if not p["up"]:
                    self.port_down_since[n] = now
                    self.emit("switch_port_down", f"Switch: {label} (port {n}) stracił link", "problem", now,
                              data, counters=("switch_link_drops",))
                else:
                    since = self.port_down_since.pop(n, None)
                    out = f" po {now - since:.0f} s" if since else ""
                    if since:
                        data["outage_s"] = round(now - since, 1)
                    self.emit("switch_port_up", f"Switch: {label} (port {n}) link wrócił{out} ({p['link']})",
                              "info", now, data)
            self.port_up[n] = p["up"]
            self.port_prev[n] = p
        if reset:
            self.emit("switch_counters_reset", "Switch: liczniki wyzerowane - restart switcha lub ręczne czyszczenie",
                      "problem", now, counters=("switch_resets",))
        if now - self.port_rate_at >= 30:
            dt = now - self.port_rate_at if self.port_rate_at else None
            for p in ports:
                n = p["port"]
                total = p["rx_good"] + p["tx_good"]
                prev_total = self.port_rate_prev.get(n)
                self.set(f"port{n}", p["link"], {"opis": self.port_labels.get(n), **p})
                self.set(f"port{n}_rxbad", p["rx_bad"])
                if dt and prev_total is not None and total >= prev_total:
                    self.port_rates[n] = round((total - prev_total) / dt, 1)
                    self.set(f"port{n}_rate", self.port_rates[n])
                self.port_rate_prev[n] = total
            self.port_rate_at = now

    # ---------------------------------------------------------------- MoCA
    def moca_label(self, mac: str) -> str:
        tail = mac.replace(":", "")[-4:]
        return self.moca_names.get(tail, tail)

    def _restore_moca_address(self) -> None:
        """Adapter ma stały adres w osobnej podsieci; adres hosta w tej podsieci ustawia usługa HA
        (np. shell_command z `ip addr add`), bo dodatek nie ma dostępu do sieci HAOS."""
        service = self.opts.get("moca_address_service")
        token = os.environ.get("SUPERVISOR_TOKEN")
        now = time.time()
        if not service or not token or "." not in service or now - self.moca_restore_at < MOCA_RESTORE_EVERY_S:
            return
        self.moca_restore_at = now
        import urllib.request

        domain, name = service.split(".", 1)
        req = urllib.request.Request(f"http://supervisor/core/api/services/{domain}/{name}", data=b"{}",
                                     headers={"Authorization": f"Bearer {token}",
                                              "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                resp.read()
            log.info("Adapter MoCA niedostępny - wywołano %s (przywrócenie adresu)", service)
        except Exception as exc:
            log.warning("Nie udało się wywołać %s: %s", service, exc)

    def poll_moca(self) -> None:
        try:
            st = self.moca.read_status()
        except MocaError as exc:
            self.moca_fails += 1
            if self.moca_fails == 2:
                log.warning("Adapter MoCA nie odpowiada: %s", exc)
                self.status["moca"] = f"błąd: {exc}"
            if isinstance(exc, MocaUnreachable) and self.moca_fails >= 2:
                self._restore_moca_address()
            return
        if self.moca_fails >= 2:
            log.info("Adapter MoCA znów odpowiada")
        self.moca_fails = 0
        self.status["moca"] = "OK"
        now = time.time()
        self.moca_macs[self.moca_hosts[0]] = st["mac"]
        if not self.moca_ping:
            self.moca_ping = True
            self.add_ping_target("moca", "Adapter MoCA", self.moca_hosts[0], "local")
        extra = self._poll_moca_extra(now)
        nodes = st["nodes"]
        link = bool(st["link_up"] and len(nodes) >= 2)
        if self.moca_link is not None and link != self.moca_link:
            data = {"adaptery": len(nodes)}
            if not link:
                self.emit("moca_link_down", f"MoCA: łącze zerwane (adapterów w sieci: {len(nodes)})", "problem",
                          now, data, counters=("moca_link_drops",))
            else:
                self.emit("moca_link_up", "MoCA: łącze wróciło", "info", now, data)
        if link != self.moca_link:
            self.set("moca_link", link)
        self.moca_link = link
        self.set("moca_nodes", len(nodes), {
            "adaptery": [{"nazwa": self.moca_label(n["mac"]), "mac": n["mac"], "moca": f"{n['ver'] >> 4}.{n['ver'] & 0xf}",
                          "zarzadza_siecia": i == st["nc_id"], "odpowiada": i == st["node_id"] or i in extra}
                         for i, n in sorted(nodes.items())],
            "wersja_sieci": st["net_version"], "czestotliwosc_mhz": st["lof_mhz"], "kanaly": st["channels"],
        })
        self._moca_frames(st["mac"], st["frames"], now)
        for est in extra.values():
            self._moca_frames(est["mac"], est["frames"], now)
        if link and now - self.moca_phy_at >= MOCA_PHY_EVERY_S:
            self.moca_phy_at = now
            try:
                phy = self.moca.read_phy(st)
            except MocaError as exc:
                log.warning("Nie udało się odczytać PHY MoCA: %s", exc)
                return
            self._moca_phy(phy, now)

    def _poll_moca_extra(self, now: float) -> dict:
        """Dodatkowe adaptery (każdy z własnym adresem): {node_id: stan}. Błąd jednego nie psuje reszty."""
        out = {}
        for ad, host in zip(self.moca_extra, self.moca_hosts[1:]):
            try:
                st = ad.read_status()
            except MocaError as exc:
                n = self.moca_extra_fails[host] = self.moca_extra_fails.get(host, 0) + 1
                if n == 2:
                    log.warning("Adapter MoCA %s nie odpowiada: %s", host, exc)
                    self.status[f"moca {host}"] = f"błąd: {exc}"
                continue
            if self.moca_extra_fails.get(host, 0) >= 2:
                log.info("Adapter MoCA %s znów odpowiada", host)
            self.moca_extra_fails[host] = 0
            self.status[f"moca {host}"] = "OK"
            if not st.get("mac"):
                continue
            self.moca_macs[host] = st["mac"]
            if host not in self.moca_pinged:
                self.moca_pinged.add(host)
                tail = st["mac"].replace(":", "")[-4:]
                self.add_ping_target(f"moca_{tail}", f"Adapter MoCA {self.moca_label(st['mac'])}", host, "local")
            out[st["node_id"]] = st
        return out

    def _moca_frames(self, mac: str | None, fr: dict, now: float) -> None:
        if not mac:
            return
        lab = self.moca_label(mac)
        k = f"moca_{mac.replace(':', '')[-4:]}"
        if f"{k}_bad" not in self.ents:
            self.ent(f"{k}_bad", "sensor", f"MoCA {lab} Ethernet błędne ramki", state_class="total_increasing",
                     icon="mdi:alert-circle-outline", attrs=True)
            self.ent(f"{k}_dropped", "sensor", f"MoCA {lab} Ethernet odrzucone ramki",
                     state_class="total_increasing", icon="mdi:package-variant-remove")
            self.ent(f"{k}_rate", "sensor", f"MoCA {lab} Ethernet ruch", unit_of_measurement="pkt/s",
                     state_class="measurement", icon="mdi:swap-vertical")
        bad = fr["tx_bad"] + fr["rx_bad"]
        dropped = fr["tx_dropped"] + fr["rx_dropped"]
        prev = self.moca_frames.get(mac)
        self.moca_err_win_at.setdefault(mac, now)
        if prev:
            pbad = prev["tx_bad"] + prev["rx_bad"]
            pdrop = prev["tx_dropped"] + prev["rx_dropped"]
            pend = self.moca_err_pending.setdefault(mac, [0, 0])
            pend[0] += max(0, bad - pbad)  # liczniki zerują się przy restarcie adaptera i zestawieniu łącza
            pend[1] += max(0, dropped - pdrop)
            self._moca_err_events(mac, lab, now)
            total = fr["tx_good"] + fr["rx_good"]
            ptotal = prev["tx_good"] + prev["rx_good"]
            dt = now - self.moca_rate_at.get(mac, now)
            if dt > 0 and total >= ptotal:
                self.set(f"{k}_rate", round((total - ptotal) / dt, 1))
        self.set(f"{k}_bad", bad, fr)
        self.set(f"{k}_dropped", dropped)
        self.moca_frames[mac] = fr
        self.moca_rate_at[mac] = now

    def _moca_err_events(self, mac: str, lab: str, now: float) -> None:
        warn = self.moca_err_warn
        pend = self.moca_err_pending[mac]
        win_at = self.moca_err_win_at[mac]
        last = self.moca_err_event_at.get(mac)
        data = {"adapter": lab, "mac": mac}
        if sum(pend) >= warn:
            if last is None or now - last >= MOCA_ERR_EVENT_EVERY_S:
                mins = round((now - win_at) / 60)
                okres = f"w {mins} min " if mins else ""
                self.emit("moca_eth_errors", f"MoCA {lab}: {okres}błędne ramki +{pend[0]}, odrzucone +{pend[1]} "
                          "(port Ethernet adaptera)", "warning", now,
                          {**data, "bledne": pend[0], "odrzucone": pend[1], "prog": warn})
                self.moca_err_event_at[mac] = now
                self.moca_err_pending[mac] = [0, 0]
                self.moca_err_win_at[mac] = now
            # powyżej progu, ale ostrzeżenie było przed chwilą: okno rośnie do następnego ostrzeżenia
        elif now - win_at >= MOCA_ERR_EVENT_EVERY_S:
            if any(pend):
                low = self.moca_err_low.setdefault(mac, [0, 0])
                if not any(low):
                    self.moca_err_low_at[mac] = win_at
                low[0] += pend[0]
                low[1] += pend[1]
            self.moca_err_pending[mac] = [0, 0]
            self.moca_err_win_at[mac] = now
        low = self.moca_err_low.get(mac)
        if low and any(low) and now - self.moca_err_low_at[mac] >= MOCA_ERR_SUMMARY_EVERY_S:
            mins = round((now - self.moca_err_low_at[mac]) / 60)
            self.emit("moca_eth_errors", f"MoCA {lab}: w {mins} min pojedyncze błędne ramki +{low[0]}, odrzucone "
                      f"+{low[1]} (port Ethernet adaptera, poniżej progu {warn} na 15 min)", "info", now,
                      {**data, "bledne": low[0], "odrzucone": low[1], "prog": warn})
            self.moca_err_low[mac] = [0, 0]

    def _moca_phy(self, phy: dict, now: float) -> None:
        low = int(self.opts.get("moca_phy_min", 2000))
        for (a, b), rate in phy.items():
            la, lb = self.moca_label(a), self.moca_label(b)
            k = f"moca_phy_{a.replace(':', '')[-4:]}_{b.replace(':', '')[-4:]}"
            if k not in self.ents:
                self.ent(k, "sensor", f"MoCA PHY {la} do {lb}", unit_of_measurement="Mbit/s",
                         state_class="measurement", icon="mdi:speedometer")
            self.set(k, rate)
            data = {"od": la, "do": lb, "phy_mbps": rate, "prog": low}
            if rate < low and k not in self.moca_phy_low:
                self.moca_phy_low.add(k)
                self.emit("moca_phy_low", f"MoCA: PHY {la} → {lb} spadło do {rate} Mb/s (próg {low})",
                          "warning", now, data)
            elif rate >= low and k in self.moca_phy_low:
                self.moca_phy_low.discard(k)
                self.emit("moca_phy_ok", f"MoCA: PHY {la} → {lb} wróciło do {rate} Mb/s", "info", now, data)
        self.moca_phy = phy

    def poll_satellites(self) -> None:
        self.satlogs.poll()
        self.status["satelity"] = self.satlogs.status()

    def log_sources(self) -> list:
        """Źródła logu do panelu: główny Deco, satelity (znane teraz albo z archiwum), inne urządzenia."""
        names, ext = self.satlogs.names() if self.satlogs else {}, self.extlogs.names
        titles = {c["deco"]: c.get("title") or c["name"] for c in self.opts.get("map_nodes") or [] if c.get("deco")}
        out = [{"id": src, "name": name, "ext": True} for src, name in ext.items()]
        master = next((n for n, i in self.nodes.items() if i["master"]), None)
        out.append({"id": "", "name": titles.get(master, "Deco główne")})
        for src in sorted((set(self.store.sources()) | set(names)) - set(ext)):
            out.append({"id": src, "name": titles.get(names.get(src)) or f"{names.get(src, src)} (satelita)"})
        return out

    def log_source(self, name: str) -> str | None:
        """Źródło logu urządzenia o nazwie z mapy (log_sources z tą samą nazwą)."""
        return next((s for s, n in self.extlogs.names.items() if n.lower() == name.lower()), None)

    def publish_stats(self) -> None:
        sample = {"t": round(time.time()), "p": {}}
        for key, st in self.pinger.stats(30).items():
            if st["samples"] and f"ping_{key}_loss" in self.ents:
                if st["avg"] is not None:
                    self.set(f"ping_{key}_rtt", st["avg"])
                self.set(f"ping_{key}_loss", st["loss"])
                sample["p"][key] = [st["avg"], st["max"], st["loss"]]
        for k, short in (("cpu", "cpu"), ("mem", "mem"), ("clients_wifi", "cw"), ("clients_wired", "cl")):
            if k.startswith("clients") and self.clients_fail_at:
                continue  # przy niedziałającym client_list przerwa na wykresie zamiast starej wartości
            if self.values.get(k) is not None:
                sample[short] = self.values[k]
        if self.hex_state and self.hex_fails == 0:
            sample["w"] = {n: [i["rx"], i["tx"]] for n, i in self.hex_state["ifaces"].items()
                           if n in dict(self.hex_links) and None not in (i["rx"], i["tx"])}
            for value, short in ((self.hex_state["cpu"], "hc"), (self.hex_slow.get("temp"), "ht")):
                if value is not None:
                    sample[short] = value
        self.store.append_metric(sample)
        if self.extlogs.last_at:
            self.status["logi"] = datetime.fromtimestamp(self.extlogs.last_at).isoformat(timespec="seconds")
        self.set("monitor_status", "OK" if self.status.get("deco") == "OK" else "problem",
                 {**self.status, "wersja": VERSION, "encje": len(self.ents)})

    def tick_incidents(self) -> None:
        all_up = all(t.up is not False for t in self.pinger.targets.values())
        self.incidents.tick(all_up)

    def save_persist(self) -> None:
        with self._persist_lock:
            save_json(os.path.join(self.data_dir, "state.json"), self.persist)

    def _write_dashboard(self) -> None:
        sig = (tuple(sorted(self.nodes)), tuple(sorted(self.ping_meta)), bool(self.switch),
               tuple(sorted(k for k in self.ents if k.endswith("_bh_speed") or k.startswith("moca_"))))
        if sig == self._dash_sig:
            return
        self._dash_sig = sig
        try:
            import yaml

            with open(os.path.join(self.share_dir, "dashboard.yaml"), "w", encoding="utf-8") as fh:
                fh.write(build_dashboard(self))
            with open(os.path.join(self.share_dir, "dashboard-wbudowane.yaml"), "w", encoding="utf-8") as fh:
                fh.write("# Dashboard Deco Monitor tylko z wbudowanymi kartami HA (bez HACS).\n")
                fh.write(yaml.safe_dump(build_config(self, False), allow_unicode=True, sort_keys=False, width=120))
            log.info("Zapisano dashboard do %s", self.share_dir)
        except Exception:
            log.exception("Nie udało się wygenerować dashboardu")
        if self.opts.get("auto_dashboard", True) and os.environ.get("SUPERVISOR_TOKEN"):
            threading.Thread(target=self.install_dashboard, daemon=True, name="dashboard").start()

    def install_dashboard(self) -> None:
        """Tworzy/aktualizuje pulpit "Sieć Deco" w HA. Nie nadpisuje zmian zrobionych ręcznie."""
        if not self.nodes or not (self.opts.get("auto_dashboard", True) and os.environ.get("SUPERVISOR_TOKEN")):
            return
        try:
            with HomeAssistantWS() as ha:
                try:
                    resources = ha.call("lovelace/resources") or []
                except HAError:
                    resources = []
                urls = " ".join(str(r.get("url", "")) for r in resources).lower()
                hacs = "mushroom" in urls and "apexcharts" in urls
                config = build_config(self, hacs)
                new_hash = config_hash(config)
                last_hash = self.persist.get("dashboard_hash")
                dashes = ha.call("lovelace/dashboards/list") or []
                if not any(d.get("url_path") == DASH_URL for d in dashes):
                    ha.call("lovelace/dashboards/create", url_path=DASH_URL, title="Sieć Deco",
                            icon="mdi:router-network", show_in_sidebar=True, require_admin=False, mode="storage")
                    log.info("Utworzono pulpit 'Sieć Deco' w pasku bocznym HA")
                    current = None
                else:
                    try:
                        current = ha.call("lovelace/config", url_path=DASH_URL)
                    except HAError:
                        current = None
                if current:
                    cur_hash = config_hash(current)
                    if cur_hash == new_hash:
                        return
                    if cur_hash != last_hash:
                        if not self.persist.get("dashboard_edited_logged"):
                            log.info("Pulpit 'Sieć Deco' zmieniono ręcznie w HA - dodatek go nie nadpisuje "
                                     "(usuń pulpit, żeby dodatek utworzył go od nowa)")
                            self.persist["dashboard_edited_logged"] = True
                            self.save_persist()
                        return
                ha.call("lovelace/config/save", url_path=DASH_URL, config=config)
                self.persist.update(dashboard_hash=new_hash, dashboard_edited_logged=False)
                self.save_persist()
                log.info("Pulpit 'Sieć Deco' zapisany (%s)",
                         "karty Mushroom + ApexCharts" if hacs else "karty wbudowane - brak Mushroom/ApexCharts w HACS")
        except Exception as exc:
            log.warning("Nie udało się utworzyć pulpitu w HA: %s", exc)

    def snapshot(self) -> dict:
        pings = {}
        stats = self.pinger.stats(30)
        for key, meta in self.ping_meta.items():
            t = self.pinger.targets.get(key)
            pings[key] = {**meta, "up": t.up if t else None, **stats.get(key, {})}
        return {
            "version": VERSION,
            "status": self.status,
            "values": {k: self.values.get(k) for k in ("wan_link", "internet", "wan_ip", "cpu", "mem",
                                                        "clients_wifi", "clients_wired", "incident_active")},
            "nodes": [{**{k: v for k, v in n.items() if k != "macs"},
                       "radio": self.values.get(f"node_{n['name']}_radio")} for n in self.nodes.values()],
            "pings": pings,
            "ports": [{**p, "label": self.port_labels.get(n), "rate": self.port_rates.get(n)}
                      for n, p in sorted(self.port_prev.items())],
            "counters": self.counters_copy(),
            "last_incident": self.values.get("last_incident"),
        }

    # -------------------------------------------------------------- start
    def run(self) -> None:
        threading.Thread(target=self._sched_loop, daemon=True, name="sched").start()
        start_webui(self, int(os.environ.get("DECO_MONITOR_WEB_PORT", "8099")))
        if self.opts.get("log_from") and self.extlogs.sources:
            self.extlogs.serve(self.opts["log_from"])
        log.info("Deco Monitor %s - logowanie do Deco %s", VERSION, self.opts["deco_host"])
        for attempt in range(1, 1000):
            try:
                self.deco.login()
                self.poll_api()
                break
            except Exception as exc:
                log.error("Deco niedostępne (%s), ponowna próba za 30 s", exc)
                time.sleep(30)
        log.info("Węzły mesh: %s", ", ".join(f"{n['name']} ({n['conn']})" for n in self.nodes.values()))
        self._remove_false_alarms()
        loops = [
            ("syslog", self.syslog_interval, self.poll_syslog),
            ("api", float(self.opts.get("api_interval", 30)), self.poll_api),
            ("stats", 30, self.publish_stats),
            ("incydenty", 2, self.tick_incidents),
            ("sprzątanie", 6 * 3600, self.store.cleanup),
            ("pulpit", 3600, self.install_dashboard),  # np. po doinstalowaniu kart z HACS
        ]
        if self.switch:
            loops.append(("switch", float(self.opts.get("switch_interval", 10)), self.poll_switch))
        if self.hex:
            loops.append(("router", float(self.opts.get("hex_interval") or 10), self.poll_hex))
        if self.moca:
            loops.append(("moca", float(self.opts.get("moca_interval", 60)), self.poll_moca))
        if self.satlogs:
            # satelity bez dostępu (403) są pomijane do czasu kolejnej próby
            loops.append(("satelity", self.satlogs.interval, self.poll_satellites))
        for name, interval, fn in loops:
            threading.Thread(target=self._loop, args=(name, interval, fn), daemon=True, name=name).start()
        threading.Thread(target=self.pinger.run, daemon=True, name="ping").start()
        log.info("Monitor działa: %d encji w HA", len(self.ents))
        while True:
            time.sleep(3600)


def main() -> None:
    path = os.environ.get("DECO_MONITOR_OPTIONS", "/data/options.json")
    opts = load_json(path, None)
    if not opts:
        sys.exit(f"Brak opcji ({path})")
    logging.basicConfig(
        level=getattr(logging, str(opts.get("log_level", "info")).upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s [%(name)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    if not opts.get("deco_password"):
        sys.exit("Ustaw deco_password w konfiguracji dodatku.")
    Monitor(opts).run()


if __name__ == "__main__":
    main()
