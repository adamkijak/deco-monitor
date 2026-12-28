"""Odczyt routera MikroTik (RouterOS 7, np. hEX) przez REST API. Tylko GET.

Konto w routerze: grupa z samym `read,api,rest-api` i adresem ograniczonym do Home Assistant (DOCS.md).
Zmiana konfiguracji z takim kontem jest niemożliwa (router odpowiada "not enough permissions").
"""

from __future__ import annotations

import base64
import json
import re
import urllib.error
import urllib.parse
import urllib.request

_UPTIME_RE = re.compile(r"(\d+)(w|d|h|m|s)")
_UPTIME_S = {"w": 604800, "d": 86400, "h": 3600, "m": 60, "s": 1}


class HexError(RuntimeError):
    pass


def parse_uptime(text) -> int | None:
    """'1w2h21m39s' -> sekundy."""
    parts = _UPTIME_RE.findall(str(text or ""))
    return sum(int(n) * _UPTIME_S[u] for n, u in parts) if parts else None


def parse_links(items) -> list:
    """['ether3=Kabel', 'ether4=Zapas 4G'] -> [('ether3', 'Kabel'), ...]; pierwsze = łącze główne."""
    out = []
    for item in items or []:
        iface, _, name = str(item).partition("=")
        if iface.strip():
            out.append((iface.strip(), name.strip() or iface.strip()))
    return out


def _int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def active_interface(routes: list) -> str | None:
    """Interfejs aktywnej trasy domyślnej w tablicy main (immediate-gw ma postać 'adres%interfejs')."""
    best = None
    for r in routes:
        if r.get("active") != "true" or r.get("routing-table", "main") != "main":
            continue
        iface = str(r.get("immediate-gw") or "").rpartition("%")[2]
        dist = _int(r.get("distance")) or 0
        if iface and (best is None or dist < best[0]):
            best = (dist, iface)
    return best[1] if best else None


class HexRouter:
    def __init__(self, host: str, username: str, password: str, timeout: float = 6.0):
        self.host = host
        self.base = f"http://{host}/rest/"
        self.timeout = timeout
        self._auth = "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode()

    def get(self, path: str, params: dict | None = None):
        url = self.base + path + ("?" + urllib.parse.urlencode(params, safe="/,") if params else "")
        req = urllib.request.Request(url, headers={"Authorization": self._auth})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            hint = " (hasło albo adres dozwolony dla konta)" if exc.code == 401 else ""
            raise HexError(f"{path}: HTTP {exc.code}{hint}") from exc
        except (OSError, ValueError) as exc:
            raise HexError(f"{path}: {exc}") from exc

    def read_fast(self) -> dict:
        """Stan zmienny: obciążenie, interfejsy z licznikami bajtów, aktywne łącze."""
        res = self.get("system/resource")
        ifaces = self.get("interface", {".proplist": "name,running,rx-byte,tx-byte"})
        routes = self.get("ip/route", {"dst-address": "0.0.0.0/0",
                                       ".proplist": "active,routing-table,immediate-gw,distance"})
        return {
            "cpu": _int(res.get("cpu-load")),
            "mem_free": _int(res.get("free-memory")), "mem_total": _int(res.get("total-memory")),
            "uptime": parse_uptime(res.get("uptime")),
            "version": str(res.get("version") or "").split(" ")[0], "model": res.get("board-name"),
            "ifaces": {i["name"]: {"running": i.get("running") == "true", "rx": _int(i.get("rx-byte")),
                                   "tx": _int(i.get("tx-byte"))} for i in ifaces if i.get("name")},
            "active": active_interface(routes),
        }

    def read_slow(self) -> dict:
        """Rzadziej: temperatura, adresy z DHCP dostawcy, urządzenia (dzierżawy i ARP)."""
        temp = None
        for h in self.get("system/health"):
            if "temperature" in str(h.get("name")) and temp is None:
                temp = _int(h.get("value"))
        wan = {c.get("interface"): str(c.get("address") or "").split("/")[0]
               for c in self.get("ip/dhcp-client", {".proplist": "interface,address,status"})
               if c.get("status") == "bound"}
        leases = self.get("ip/dhcp-server/lease",
                          {".proplist": "address,mac-address,status,last-seen,dynamic,host-name,comment"})
        arp = self.get("ip/arp", {".proplist": "address,mac-address,interface,status"})
        return {
            "temp": temp, "wan_ip": wan, "leases": sum(1 for x in leases if x.get("status") == "bound"),
            "clients": [{"ip": x.get("address") or "", "mac": x.get("mac-address") or "", "host": x.get("host-name") or "",
                         "comment": x.get("comment") or "", "fixed": x.get("dynamic") != "true",
                         "bound": x.get("status") == "bound",
                         "seen_s": parse_uptime(x.get("last-seen"))} for x in leases],
            "arp": [{"ip": x.get("address") or "", "mac": x.get("mac-address") or "", "iface": x.get("interface") or "",
                     "status": x.get("status") or ""} for x in arp],
        }
