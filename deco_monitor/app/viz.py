"""Oś czasu panelu: pasy z odcinkami i punktami ze zdarzeń."""

from __future__ import annotations

import time
from collections import OrderedDict
from datetime import datetime


def _ts(iso: str) -> float:
    return datetime.fromisoformat(iso).timestamp()


# typ zdarzenia otwierającego -> (typ zamykającego, pas, waga, etykieta)
PAIRS = {
    "internet_offline": ("internet_online", "Internet (Deco)", "problem", "brak internetu"),
    "wan_link_down": ("wan_link_up", "Kabel WAN", "problem", "brak linku WAN"),
    "failover_to_mobile": ("failover_to_wan", "Łącze LTE", "warning", "praca na łączu zapasowym"),
    "backup_down": ("backup_up", "Łącze LTE", "problem", "zapas nie odpowiadał"),
}
CLOSERS = {closer for closer, *_ in PAIRS.values()}
POINTS = {
    "clients_kicked": "Deco wyrzuciło klientów WiFi",
    "eth_ports_reset": "reset portów Ethernet",
    "lan_dhcp_restart": "restart DHCP",
    "wifi_mass_disconnect": "masowe rozłączenia WiFi",
    "wifi_client_flapping": "urządzenie WiFi rozłącza się co chwilę",
    "router_boot": "restart Deco",
    "switch_counters_reset": "restart switcha",
    "moca_phy_low": "MoCA: spadek PHY",
    "moca_eth_errors": "MoCA: błędne ramki na porcie Ethernet",
}


def _link_names(mon) -> dict:
    """Nazwy pasów łączy: z routerem MikroTik takie jak na mapie."""
    links = getattr(mon, "hex_links", None) or []
    return {"Kabel WAN": f"Kabel {links[0][1]}", "Łącze LTE": links[1][1]} if len(links) > 1 else {}


def _ping_lane(name: str, kind: str | None) -> str:
    # pingi do satelit trafiają na pas danej satelity ("Satelita bedroom")
    return name if kind == "mesh" else f"Ping {name}"


def timeline(store, mon, hours: float, start: float | None = None, end: float | None = None,
             compact: bool = False) -> dict:
    """Pasy osi czasu. start/end - wycinek (np. jeden incydent); compact - tylko pasy z aktywnością."""
    now = end or time.time()
    since = start if start is not None else now - hours * 3600
    events = [e for e in store.events_since(since - 6 * 3600) if e.get("time", "") <=
              datetime.fromtimestamp(now).isoformat(timespec="seconds")]  # zapas: otwarcia sprzed okna
    lanes: "OrderedDict[str, dict]" = OrderedDict()
    link_names = _link_names(mon)

    def lane(name: str, group: str) -> dict:
        name = link_names.get(name, name)
        if name not in lanes:
            lanes[name] = {"name": name, "group": group, "intervals": [], "points": []}
        return lanes[name]

    lane("Incydenty", "inc")
    lane("Internet (Deco)", "wan")
    lane("Kabel WAN", "wan")
    lane("Łącze LTE", "lte")
    for key, meta in mon.ping_meta.items():
        if meta["kind"] != "mesh":
            lane(f"Ping {meta['name']}", meta["kind"])
    for name, info in sorted(mon.nodes.items(), key=lambda kv: kv[0]):
        if not info["master"]:
            lane(f"Satelita {name}", "mesh")
    lane("Zdarzenia Deco", "dev")
    # starsze zdarzenia "nie może połączyć się z satelitą" mają czasem samo IP zamiast nazwy
    ip_names = dict(getattr(getattr(mon, "analyzer", None), "node_ips", None) or {})
    ip_names.update({i["ip"]: n for n, i in mon.nodes.items() if i.get("ip")})

    open_: dict = {}
    node_lost: dict = {}  # węzeł -> offline tylko dla głównego Deco (ping działał)
    ping_kinds: dict = {}  # nazwa -> rodzaj z samego zdarzenia (cel mógł już zniknąć z ping_meta)

    def close(key, end, lname, group, sev, label):
        start = open_.pop(key, None)
        if start is not None:
            lane(lname, group)["intervals"].append([start, end, label, sev])

    for e in events:
        try:
            t = _ts(e["time"])
        except (KeyError, ValueError):
            continue
        typ, data = e.get("type"), e.get("data") or {}
        if typ in PAIRS:
            open_.setdefault(typ, t)
        for opener, (closer, lname, sev, label) in PAIRS.items():
            if typ == closer:
                close(opener, t, lname, "lte" if lname == "Łącze LTE" else "wan", sev, label)
        if typ in ("ping_down", "ping_up") and data.get("kind"):
            ping_kinds[data.get("name")] = data["kind"]
        if typ == "ping_down":
            open_.setdefault(("ping", data.get("name")), t)
        elif typ == "ping_up":
            close(("ping", data.get("name")), t, _ping_lane(data.get("name"), data.get("kind")),
                  data.get("kind", "local"), "problem", "brak odpowiedzi na ping")
        elif typ == "backhaul_radio_start":
            node = data.get("node")
            if mon.nodes.get(node, {}).get("wired"):
                open_.setdefault(("radio", node), t)
        elif typ == "backhaul_radio_end":
            node = data.get("node")
            close(("radio", node), t, f"Satelita {node}", "mesh", "warning", "na radiu zamiast kabla")
        elif typ == "mesh_node_unreachable":
            node = ip_names.get(data.get("node"), data.get("node"))
            lane(f"Satelita {node}", "mesh")["points"].append([t, "niedostępna dla głównego Deco",
                                                                            "warning"])
        elif typ == "node_offline":
            if ("node", data.get("node")) not in open_:
                node_lost[data.get("node")] = bool(data.get("ping_ok"))
            open_.setdefault(("node", data.get("node")), t)
        elif typ == "node_online":
            lost = node_lost.pop(data.get("node"), False)
            close(("node", data.get("node")), t, f"Satelita {data.get('node')}", "mesh",
                  "warning" if lost else "problem",
                  "brak kontaktu z głównym Deco (ping działał)" if lost else "offline")
        elif typ == "node_parent_change":
            lane(f"Satelita {data.get('node')}", "mesh")["points"].append(
                [t, f"podłączona do {data.get('to')} (było: {data.get('from')})", "warning"])
        elif typ == "switch_port_down":
            open_.setdefault(("port", data.get("port")), t)
        elif typ == "switch_port_up":
            n = data.get("port")
            close(("port", n), t, f"Switch port {n} ({data.get('label', '')})", "switch", "problem", "brak linku")
        elif typ == "moca_link_down":
            open_.setdefault(("moca",), t)
        elif typ == "moca_link_up":
            close(("moca",), t, "Łącze MoCA", "switch", "problem", "zerwane")
        elif typ == "hex_reboot":
            lane(getattr(mon, "hex_name", "Router"), "ext")["points"].append([t, "restart", "problem"])
        elif data.get("source") and typ not in PAIRS and typ not in CLOSERS and e.get("severity") != "info":
            lane(data["source"], "ext")["points"].append([t, e.get("message", typ), e.get("severity", "warning")])
        elif typ in POINTS:
            lane("Zdarzenia Deco", "dev")["points"].append([t, POINTS[typ], e.get("severity", "warning")])

    # wciąż otwarte: do teraz, jeśli stan nadal zły; inaczej krótki odcinek
    for key, start in list(open_.items()):
        still_bad = False
        if isinstance(key, tuple) and key[0] == "ping":
            still_bad = any(m["name"] == key[1] and mon.pinger.targets[k].up is False
                            for k, m in mon.ping_meta.items() if k in mon.pinger.targets)
            kind = next((m["kind"] for m in mon.ping_meta.values() if m["name"] == key[1]),
                        ping_kinds.get(key[1], "local"))
            close(key, now if still_bad else start + 2, _ping_lane(key[1], kind), kind, "problem",
                  "brak odpowiedzi na ping")
        elif key == "wan_link_down":
            still_bad = mon.values.get("wan_link") is False
            close(key, now if still_bad else start + 2, "Kabel WAN", "wan", "problem", "brak linku WAN")
        elif key == "internet_offline":
            still_bad = mon.values.get("internet") is False
            close(key, now if still_bad else start + 2, "Internet (Deco)", "wan", "problem", "brak internetu")
        elif key in ("failover_to_mobile", "backup_down"):
            # zapas: do teraz, dopóki router nie pokaże powrotu; bez routera nie wiadomo
            links = getattr(mon, "hex_links", None) or []
            still_bad = len(links) > 1 and (key == "backup_down" or getattr(mon, "wan_active", None) == links[1][0])
            close(key, now if still_bad else start + 2, "Łącze LTE", "lte", *PAIRS[key][2:])
        elif key == ("moca",):
            still_bad = mon.values.get("moca_link") is False
            close(key, now if still_bad else start + 2, "Łącze MoCA", "switch", "problem", "zerwane")
        else:
            open_.pop(key, None)

    for inc in store.incidents_since(since):
        try:
            s, e = _ts(inc["start"]), _ts(inc["end"])
        except (KeyError, ValueError):
            continue
        lanes["Incydenty"]["intervals"].append([s, max(e, s + 1), inc.get("summary", ""), "problem"])

    for ln in lanes.values():
        ln["intervals"] = [i for i in ln["intervals"] if i[1] >= since]
        ln["points"] = [p for p in ln["points"] if p[0] >= since]
    for ln in lanes.values():
        ln["intervals"] = [[max(i[0], since), min(i[1], now)] + i[2:] for i in ln["intervals"]]
    # satelity usunięte z sieci Deco (nie ma ich już na liście węzłów): bez pasów z ich historią
    current = {f"Satelita {n}" for n, i in mon.nodes.items() if not i.get("master")}
    hide = {ln["name"] for ln in lanes.values()
            if mon.nodes and ln["group"] == "mesh" and ln["name"].startswith("Satelita ")
            and ln["name"] not in current}
    # porty switcha i zapas bez routera MikroTik: tylko gdy coś się działo; w trybie compact - wszystkie puste pasy znikają
    out = [ln for ln in lanes.values()
           if ln["name"] not in hide
           and (ln["group"] != "switch" and (ln["group"] != "lte" or link_names) or ln["intervals"])
           and (not compact or ln["intervals"] or ln["points"] or ln["group"] == "wan")]
    return {"from": since, "to": now, "lanes": out}
