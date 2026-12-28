"""Model mapy sieci dla panelu: łącza internetu -> router -> switch -> węzły na piętrach.

Układ domu jest w opcjach dodatku (`map_nodes`), wartości spoza dodatku w `map_details`.
Stany: ok, warn, bad, idle (zapas w gotowości), unknown (brak danych).
"""

from __future__ import annotations

import time
from datetime import datetime

import devices
from mqtt_pub import slugify

CLIENTS_MAX_AGE_S = 600  # starszej listy klientów nie pokazujemy jako bieżącej
SUB, CHECK = "@podpis", "@stan"  # etykiety specjalne w map_details
_TRUE = {"true", "on", "1", "ok", "tak"}
_EMPTY = {"", "none", "unknown", "unavailable", "nieznany"}


def num(value, digits: int = 1) -> str:
    """Liczba po polsku: 0.23 -> '0,23', 120.0 -> '120'."""
    text = f"{value:.{digits}f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text.replace(".", ",")


def mbps(value) -> str:
    return "–" if value is None else num(value, 2 if value < 10 else 0)


def clock(ts, now: float) -> str:
    d = datetime.fromtimestamp(ts)
    return f"{d:%H:%M}" if d.date() == datetime.fromtimestamp(now).date() else f"{d:%d.%m, %H:%M}"


class _Details:
    """map_details: wiersze szczegółów, podpis i sprawdzenie stanu dla elementu o danej nazwie."""

    def __init__(self, mon):
        rows = [r for r in mon.opts.get("map_details") or [] if r.get("node") and r.get("value")]
        values = mon.ha_tpl.render([r["value"] for r in rows]) if rows and mon.ha_tpl else {}
        self.rows: dict = {}
        self.sub: dict = {}
        self.check: dict = {}
        for r in rows:
            node, label, val = r["node"], r.get("label") or "", values.get(r["value"])
            if val is None or val.lower() in _EMPTY:
                continue
            if label == SUB:
                self.sub[node] = val[:60]
            elif label == CHECK:
                self.check[node] = val.lower() in _TRUE
            else:
                self.rows.setdefault(node, []).append([label, val[:120]])


def _target(mon, host: str | None = None, key: str | None = None):
    if key and key in mon.pinger.targets:
        return mon.pinger.targets[key]
    return next((t for t in list(mon.pinger.targets.values()) if host and t.host == host), None)


def _ping_text(stats: dict, target) -> str | None:
    st = stats.get(target.key) if target is not None else None
    if not st or st.get("avg") is None:
        return None
    return f"{num(st['avg'])} ms, strata {num(st.get('loss') or 0, 0)}%"


def internet_up(mon) -> bool | None:
    ups = [t.up for t in list(mon.pinger.targets.values()) if t.kind == "internet"]
    if any(ups):
        return True
    return False if ups and all(u is False for u in ups) else None


def _links(mon, det, stats, now) -> list:
    inet = internet_up(mon)
    ping = next((t for t in list(mon.pinger.targets.values()) if t.kind == "internet"), None)
    if not mon.hex:
        state = "bad" if inet is False else "ok"
        return [{"id": "wan0", "name": "Internet", "title": "Internet", "state": state, "active": True,
                 "state_text": "nie działa" if inet is False else "działa", "sub": _ping_text(stats, ping) or "",
                 "details": [["Ping", _ping_text(stats, ping)]] if _ping_text(stats, ping) else []}]
    st, out = mon.hex_state, []
    stale = st is None or mon.hex_fails >= 3
    for i, (iface, name) in enumerate(mon.hex_links):
        info = (st or {}).get("ifaces", {}).get(iface) or {}
        rate = mon.hex_rates.get(iface)
        active = not stale and mon.wan_active == iface
        rows = []
        if stale:
            state, text = "unknown", "brak danych z routera"
        elif active and inet is False:
            state, text = "bad", "brak internetu"
        elif active:
            state, text = ("ok", "aktywne łącze") if i == 0 else ("warn", "dom korzysta z zapasu")
        elif not info.get("running"):
            state, text = ("bad" if i == 0 else "warn"), "brak linku"
        elif i == 0:
            state, text = "bad", "nie odpowiada"
        elif det.check.get(name) is False:
            state, text = "warn", "nie odpowiada"
        else:
            state, text = "idle", "w gotowości"
        if active and mon.wan_since:
            rows.append(["Używane od", clock(mon.wan_since, now)])
        if active and _ping_text(stats, ping):
            rows.append([f"Ping {ping.name}", _ping_text(stats, ping)])
        if rate and not stale:
            rows += [["Pobieranie teraz", f"{mbps(rate[0])} Mb/s"], ["Wysyłanie teraz", f"{mbps(rate[1])} Mb/s"]]
        if info.get("rx") is not None:
            rows += [["Pobrane od startu routera", f"{num(info['rx'] / 1e9)} GB"],
                     ["Wysłane od startu routera", f"{num((info.get('tx') or 0) / 1e9)} GB"]]
        rows.append(["Port routera", f"{iface}, {'link jest' if info.get('running') else 'brak linku'}"])
        sub = text
        if active and i == 0 and state == "ok" and rate:
            sub = f"↓ {mbps(rate[0])} ↑ {mbps(rate[1])} Mb/s"
        elif state == "idle":
            sub = det.sub.get(name) or text
        elif active and state == "warn":
            sub = "używany teraz"
        out.append({"id": f"wan{i}", "name": name, "title": name, "state": state, "state_text": text,
                    "active": active, "sub": sub, "details": rows + det.rows.get(name, []),
                    "log": mon.log_source(name)})
    return out


def _router(mon, det, stats, now) -> dict | None:
    if not mon.hex:
        return None
    name, st, slow = mon.hex_name, mon.hex_state, mon.hex_slow
    target = _target(mon, host=mon.hex.host)
    if mon.hex_fails >= 3 or st is None:
        dead = target is not None and target.up is False
        return {"id": "router", "name": name, "title": name, "state": "bad" if dead else "unknown",
                "log": mon.log_source(name),
                "state_text": "nie odpowiada" if dead else "brak odczytu", "sub": "brak odczytu",
                "details": [["Adres", mon.hex.host]] + det.rows.get(name, [])}
    active = next((n for i, n in mon.hex_links if i == mon.wan_active), None)
    rows = [["Aktywne łącze", active or "brak"], ["Procesor", f"{st['cpu']}%"]]
    if st.get("mem_total"):
        rows.append(["Wolna pamięć", f"{round(st['mem_free'] / 2**20)} z {round(st['mem_total'] / 2**20)} MB"])
    sub = f"CPU {st['cpu']}%"
    if slow.get("temp") is not None:
        rows.append(["Temperatura", f"{slow['temp']}°C"])
        sub += f", {slow['temp']}°C"
    if slow.get("leases") is not None:
        rows.append(["Ważne adresy DHCP", str(slow["leases"])])
    if st.get("uptime"):
        rows.append(["Działa od", clock(now - st["uptime"], now)])
    rows += [["System", f"RouterOS {st['version']}"], ["Adres", mon.hex.host]]
    return {"id": "router", "name": name, "title": name, "state": "ok", "state_text": "działa",
            "log": mon.log_source(name), "sub": det.sub.get(name) or sub, "details": rows + det.rows.get(name, [])}


def _switch(mon, det, stats) -> dict | None:
    if not mon.switch:
        return None
    host = mon.opts.get("switch_host")
    target = _target(mon, host=host)
    ports = [{"port": n, "label": "" if mon.port_labels.get(n) == f"port {n}" else mon.port_labels.get(n) or "",
              "up": p["up"], "mbps": p["mbps"], "link": p["link"], "rate": mon.port_rates.get(n),
              "bad": (p.get("rx_bad") or 0) + (p.get("tx_bad") or 0)} for n, p in sorted(mon.port_prev.items())]
    state, text = "ok", "działa"
    if mon._switch_fails >= 3 or not ports:
        dead = target is not None and target.up is False
        state, text = ("bad", "nie odpowiada") if dead else ("unknown", "brak odczytu")
    rows = [["Zajęte porty", f"{sum(p['up'] for p in ports)} z {len(ports)}"]] if ports else []
    if _ping_text(stats, target):
        rows.append(["Ping", _ping_text(stats, target)])
    rows.append(["Adres", host])
    router = mon.hex_name.lower() if mon.hex else None
    uplink = next((p["port"] for p in ports if router and p["label"].lower() == router), None)
    return {"id": "switch", "name": "Switch", "title": "Switch", "state": state, "state_text": text, "sub": "",
            "ports": ports, "uplink": uplink, "details": rows + det.rows.get("Switch", [])}


def _clients(mon, node: str) -> list:
    out = [{"name": mon.client_name(c), "ip": c["ip"], "band": c["band"], "down": c["down"], "up": c["up"]}
           for c in mon.node_clients.get(node, [])]
    return sorted(out, key=lambda c: (-(c["down"] + c["up"]), c["name"].lower()))


def _deco(mon, cfg, node, stats, now) -> None:
    info = mon.nodes.get(cfg["deco"])
    if info is None:
        node.update(state="unknown", state_text="brak danych z Deco", sub="brak danych")
        return
    target = _target(mon, host=info.get("ip"), key=f"mesh_{slugify(cfg['deco'])}")
    alive = target is not None and target.up is True
    if target is not None and target.up is False:
        node.update(state="bad", state_text="nie odpowiada", since=target.down_since)
    elif not info["online"] and not alive:
        node.update(state="bad", state_text="offline")
    elif cfg.get("wired") and not info["wired"] and info["online"]:
        node.update(state="warn", state_text="na radiu zamiast kabla")
    fresh = now - mon.node_clients_ok < CLIENTS_MAX_AGE_S and cfg["deco"] in mon.node_clients
    clients = _clients(mon, cfg["deco"]) if fresh and node["state"] != "bad" else []
    node["clients"] = clients
    node["deco"] = cfg["deco"]  # filtr w zakładce Urządzenia
    node["radio"] = not info["master"] and not info["wired"]
    if node["state"] == "bad":
        node["sub"] = "brak"
    elif fresh:
        node["sub"] = f"{len(clients)} urz."
    rows = [["Model", f"Deco {info['model']}"],
            ["Połączenie", "główny węzeł, kabel" if info["master"] else info["conn"]
             + (f" do: {info['parent']}" if info.get("parent") and not info["wired"] else "")]]
    if node.get("since"):
        rows.insert(0, ["Brak odpowiedzi od", clock(node["since"], now)])
    if info.get("signal_dbm") is not None and node["radio"]:
        rows.append(["Sygnał", f"{info['signal_dbm']} dBm"])
    if info.get("bh_speed"):
        rows.append(["Prędkość kabla", f"{info['bh_speed']} Mb/s"])
    if info["master"] and mon.values.get("cpu") is not None:
        rows += [["Procesor", f"{mon.values['cpu']}%"], ["Pamięć", f"{mon.values.get('mem')}%"]]
    if _ping_text(stats, target):
        rows.append(["Ping", _ping_text(stats, target)])
    rows += [["Adres", info.get("ip") or "–"], ["Oprogramowanie", str(info.get("fw") or "–").split(" ")[0]]]
    node["details"] = rows
    if info["master"]:
        node["log"] = ""
    elif mon.satlogs:
        node["log"] = next((s for s, n in mon.satlogs.names().items() if n == cfg["deco"]), None)
    if node["radio"]:
        node["note"] = f"Radio {info['signal_dbm']} dBm." if info.get("signal_dbm") is not None else "Połączenie radiowe."


def _moca(mon, node, stats) -> None:
    if mon.moca_link is False:
        node.update(state="bad", state_text="łącze zerwane", sub="zerwane")
    elif mon.moca_fails >= 3:
        node.update(state="unknown", state_text="brak odczytu", sub="brak odczytu")
    rows = [[f"{mon.moca_label(a)} → {mon.moca_label(b)}", f"{v} Mb/s"] for (a, b), v in sorted(mon.moca_phy.items())]
    if node["state"] == "ok" and mon.moca_phy:
        node["sub"] = f"{num(min(mon.moca_phy.values()) / 1000)} Gb/s"
    for t in list(mon.pinger.targets.values()):
        if t.host in mon.moca_hosts and _ping_text(stats, t):
            mac = mon.moca_macs.get(t.host)  # cel pierwszego adaptera nie ma w nazwie, gdzie on stoi
            rows.append([f"Ping {mon.moca_label(mac) if mac else t.host}", _ping_text(stats, t)])
    node["details"] = rows


def default_nodes(mon) -> list:
    """Bez map_nodes: główne Deco pod switchem/routerem, satelity piętro niżej."""
    master = next((n for n, i in mon.nodes.items() if i["master"]), None)
    out = [{"name": master, "deco": master, "floor": "Sieć"}] if master else []
    return out + [{"name": n, "deco": n, "floor": "Satelity", "parent": master}
                  for n, i in sorted(mon.nodes.items()) if not i["master"]]


def _nodes(mon, det, stats, switch, now) -> tuple[list, list]:
    cfgs = [c for c in mon.opts.get("map_nodes") or [] if c.get("name")] or default_nodes(mon)
    names = {c["name"] for c in cfgs}
    ports = {p["port"]: p for p in (switch or {}).get("ports", [])}
    floors, out = [], []
    for i, cfg in enumerate(cfgs):
        name, floor = cfg["name"], cfg.get("floor") or "Sieć"
        if floor not in floors:
            floors.append(floor)
        node = {"id": f"n{i}", "name": name, "title": cfg.get("title") or name, "floor": floor,
                "port": cfg.get("port"), "parent": cfg.get("parent") if cfg.get("parent") in names - {name} else None,
                "state": "ok", "state_text": "działa", "sub": "", "details": [], "radio": False}
        if cfg.get("deco"):
            _deco(mon, cfg, node, stats, now)
        else:
            node["log"] = mon.log_source(name)
            if cfg.get("moca"):
                _moca(mon, node, stats)
        port = ports.get(cfg.get("port"))
        if port and not port["up"]:
            node.update(state="bad", state_text=f"brak linku, port {port['port']}", sub="brak linku")
        elif det.check.get(name) is False and node["state"] == "ok":
            node.update(state="bad", state_text="nie odpowiada", sub="nie odpowiada")
        elif name in det.sub and node["state"] == "ok":
            node["sub"] = det.sub[name]
        if port:
            node["details"].append(["Switch", f"port {port['port']}, {port['link']}"])
        node["details"] += det.rows.get(name, [])
        out.append(node)
    return out, floors


def _status(mon, links, router, switch, nodes, now) -> dict:
    active = next((x for x in links if x["active"]), None)
    backup = next((x for x in links if not x["active"] and x["state"] in ("idle", "warn")), None)
    broken = [n for n in [router, switch, *nodes] if n and n["state"] == "bad"]
    since = next((f" od {clock(n['since'], now)}" for n in broken if n.get("since")), "")
    inet = f"Internet: {active['name']}." if active else ""
    if router and router["state"] == "bad":
        return {"level": "bad", "title": f"{router['name']} nie odpowiada", "text": "Dom może nie mieć internetu."}
    if internet_up(mon) is False or (links and not active and all(x["state"] in ("bad", "warn") for x in links)):
        return {"level": "bad", "title": "Brak internetu", "text": "Sieć w domu może działać, urządzenia poniżej."}
    if broken:
        title = f"{broken[0]['title']}: {broken[0]['state_text']}" if len(broken) == 1 else \
            "Nie działa: " + ", ".join(n["title"] for n in broken)
        return {"level": "bad", "title": title, "text": (f"Bez łączności{since}. " if since else "") + inet}
    if active and links.index(active) > 0:
        when = f" od {clock(mon.wan_since, now)}" if mon.hex and mon.wan_since else ""
        return {"level": "warn", "title": f"Internet idzie przez {active['name']}",
                "text": f"{links[0]['name']}: {links[0]['state_text']}. Zapas pracuje{when}."}
    warn = [n for n in [*links, *nodes] if n["state"] == "warn"]
    if warn:
        return {"level": "warn", "title": f"{warn[0]['title']}: {warn[0]['state_text']}", "text": inet}
    blind = [n["title"] for n in [router, switch, *nodes] if n and n["state"] == "unknown"]
    if blind:
        return {"level": "warn", "title": "Część danych niedostępna", "text": "Brak odczytu: " + ", ".join(blind) + "."}
    return {"level": "ok", "title": "Wszystko działa",
            "text": inet + (f" {backup['name']} w gotowości." if backup else "")}


def build(mon, now: float | None = None) -> dict:
    now = now or time.time()
    det, stats = _Details(mon), mon.pinger.stats(30)
    links = _links(mon, det, stats, now)
    router = _router(mon, det, stats, now)
    switch = _switch(mon, det, stats)
    nodes, floors = _nodes(mon, det, stats, switch, now)
    last = mon.store.incidents(1)
    return {
        "now": now, "status": _status(mon, links, router, switch, nodes, now),
        "links": links, "router": router, "switch": switch, "nodes": nodes, "floors": floors,
        "tiles": {"devices": devices.online_count(mon, now), "incident_active": bool(mon.values.get("incident_active")),
                  "last_incident": last[0]["start"] if last else None},
    }
