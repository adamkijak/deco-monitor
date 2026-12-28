"""Urządzenia w sieci: dzierżawy DHCP i ARP z routera MikroTik + klienci Deco (węzeł, pasmo, ruch).

Router zna wszystkie urządzenia, ale nie wie, gdzie są. Deco wie, gdzie są, ale tylko te podłączone teraz.
`DeviceBook` łączy jedno z drugim po adresie MAC i pamięta ostatnie miejsce (plik w /data).
"""

from __future__ import annotations

import re
import threading

FRESH_S = 600  # starszej listy klientów Deco nie traktujemy jako bieżącej
FORGET_S = 90 * 86400
WIRED_AFTER_S = 900  # tyle bez przerwy w ARP i nigdy na liście Deco = kabel do switcha (śpiące czujniki budzą się na chwilę)
_PREFIX_RE = re.compile(r"^\w+:\s+")  # komentarze dzierżaw w stylu "rez: Drukarka"


def norm_mac(mac) -> str:
    return str(mac or "").upper().replace(":", "-")


class DeviceBook:
    def __init__(self, data: dict | None = None):
        self._lock = threading.Lock()
        self._seen: dict = data if isinstance(data, dict) else {}  # MAC -> {first, last, node, band, name, ip, wired}
        self._arp_since: dict = {}  # MAC -> od kiedy router z nim rozmawia

    def export(self, now: float) -> dict:
        with self._lock:
            self._seen = {m: d for m, d in self._seen.items() if now - d.get("last", 0) < FORGET_S}
            return {m: dict(d) for m, d in self._seen.items()}

    def get(self, mac: str) -> dict:
        with self._lock:
            return dict(self._seen.get(mac) or {})

    def _note(self, mac: str, now: float, **info) -> None:
        d = self._seen.setdefault(mac, {"first": round(now)})
        d["last"] = max(d.get("last", 0), round(now))
        d.update({k: v for k, v in info.items() if v})

    def update_deco(self, node_clients: dict, now: float) -> None:
        with self._lock:
            for node, clients in node_clients.items():
                for c in clients:
                    if c.get("mac"):
                        self._note(norm_mac(c["mac"]), now, node=node, band=c.get("band"), name=c.get("name"), ip=c.get("ip"))
                        self._seen[norm_mac(c["mac"])].pop("wired", None)

    def update_router(self, leases: list, arp: list, now: float) -> None:
        """Ostatni kontakt z serwerem DHCP (dla śpiących urządzeń to jedyny ślad) i urządzenia na kablu."""
        with self._lock:
            gone = set()  # dzierżawa wygasła, a wpis w ARP potrafi zostać na wiele dni
            for le in leases:
                mac = norm_mac(le["mac"])
                if mac and le["seen_s"] is not None:
                    self._note(mac, now - le["seen_s"], ip=le["ip"])
                    if not le["bound"]:
                        gone.add(mac)
            alive = {norm_mac(a["mac"]): a["ip"] for a in arp}
            self._arp_since = {m: self._arp_since.get(m, now) for m in alive if m not in gone}
            for mac, since in self._arp_since.items():
                known = self._seen.get(mac) or {}
                if known.get("wired") or (not known.get("node") and now - since >= WIRED_AFTER_S):
                    self._note(mac, now, wired=True, ip=known.get("ip") or alive[mac])

    def talking(self) -> set:
        """Urządzenia, z którymi router rozmawia teraz."""
        with self._lock:
            return set(self._arp_since)


def _name(mon, mac: str, ip: str, *others) -> tuple[str, bool]:
    """(nazwa, czy własna z opcji device_names)."""
    own = mon.device_names.get(mac) or mon.device_names.get(ip)
    if own:
        return own, True
    return next((o.strip() for o in others if o and o.strip()), "") or ip or mac, False


def build(mon, now: float) -> dict:
    """Lista dla panelu: urządzenia domowe i sprzęt sieci, najpierw obecne z największym ruchem."""
    router = mon.hex_slow if mon.hex and mon.hex_fails < 3 else {}
    leases = {norm_mac(x["mac"]): x for x in router.get("clients", []) if x["mac"]}
    talking = mon.devices.talking() if router else set()
    fresh = now - mon.node_clients_ok < FRESH_S
    clients = {norm_mac(c["mac"]): (node, c) for node, items in (mon.node_clients if fresh else {}).items()
               for c in items if c.get("mac")}
    titles = {c["deco"]: c.get("title") or c["name"] for c in mon.opts.get("map_nodes") or [] if c.get("deco")}
    decos = {norm_mac(i["mac"]): (n, i) for n, i in mon.nodes.items() if i.get("mac")}
    out = []
    for mac in {**leases, **clients, **decos, **mon.devices.export(now)}:
        lease, book = leases.get(mac) or {}, mon.devices.get(mac)
        node, c = clients.get(mac) or (None, {})
        ip = c.get("ip") or lease.get("ip") or book.get("ip") or ""
        comment = _PREFIX_RE.sub("", lease.get("comment") or "")
        item = {"mac": mac.replace("-", ":"), "ip": ip, "down": c.get("down", 0), "up": c.get("up", 0),
                "host": lease.get("host") or "", "fixed": lease.get("fixed"), "comment": comment,
                "first": book.get("first"), "last": None}
        item["name"], item["named"] = _name(mon, mac, ip, c.get("name"), book.get("name"), comment, lease.get("host"))
        if mac in decos:
            deco, info = decos[mac]
            item.update(name=titles.get(deco, deco), named=True, kind="net", ip=info.get("ip") or ip,
                        online=bool(info.get("online")), where="Węzeł Deco", node=None, band="")
        elif ip and mon.switch and ip == mon.opts.get("switch_host"):
            item.update(kind="net", online=mon._switch_fails < 3, where="Switch", node=None, band="")
        elif node:
            item.update(kind="client", online=True, where=titles.get(node, node), node=node, band=c.get("band") or "")
        elif book.get("node"):  # znane z Deco, teraz go tam nie ma (albo lista Deco jest stara)
            item.update(kind="client", online=False if fresh else None, where=titles.get(book["node"], book["node"]),
                        node=book["node"], band=book.get("band") or "")
        elif book.get("wired"):  # Deco go nigdy nie widziało, a router stale z nim rozmawia
            item.update(kind="wired", online=mac in talking if router else None, where="Kabel do switcha", node=None, band="")
        else:
            item.update(kind="client", online=None if mac in talking else False, where="", node=None, band="")
        if item["online"] is not True:
            item["last"] = book.get("last")
        out.append(item)
    out.sort(key=lambda d: (d["online"] is not True, -(d["down"] + d["up"]), d["name"].lower()))
    return {"now": now, "devices": out, "fresh": fresh, "deco_at": mon.node_clients_ok or None,
            "router": bool(router), "nodes": [{"id": n, "title": titles.get(n, n)} for n in mon.nodes]}


def online_count(mon, now: float) -> int | None:
    """Liczba obecnych urządzeń domowych (bez sprzętu sieci) do kafelka nad mapą."""
    found = [d for d in build(mon, now)["devices"] if d["online"] and d["kind"] != "net"]
    return len(found) or None
