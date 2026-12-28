"""Statystyki do panelu: serie pomiarów, ruch łączy internetu i podsumowania dzienne.

Pomiary to JSONL, plik na dzień (co 30 s). Zakresy ponad dobę liczymy z półgodzinnych sum: zakończone dni raz
i do pamięci podręcznej, dzisiejszy za każdym razem. Dzięki temu 30 dni nie wymaga trzymania 86 tys. próbek.
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from datetime import datetime, timedelta

SYS = ("cpu", "mem", "cw", "cl", "hc", "ht")
BASE_S = 1800
MAX_GAP_S = 900  # po dłuższej przerwie w zapisie nie liczymy prędkości (bajty i tak wchodzą do sumy dnia)


def traffic(prev: list | None, cur: list | None) -> tuple[int, int]:
    """Bajty (pobrane, wysłane) między dwoma stanami liczników; po restarcie routera liczniki idą od zera."""
    if not prev or not cur:
        return 0, 0
    if cur[0] < prev[0] or cur[1] < prev[1]:
        return cur[0], cur[1]
    return cur[0] - prev[0], cur[1] - prev[1]


class Agg:
    """Sumy w przedziałach `bucket` s. Średnie łączymy z sum, więc kilka Agg można złożyć w jeden."""

    def __init__(self, bucket: float):
        self.bucket = bucket
        self.ping: dict = {}  # (przedział, cel) -> [suma średnich, liczba, maks., maks. strata]
        self.sys: dict = {}  # (przedział, nazwa) -> [suma, liczba]
        self.wan: dict = {}  # (przedział, interfejs) -> [pobrane, wysłane, sekundy]
        self.first = self.last = None  # (czas, liczniki) skrajnych próbek z licznikami łączy

    def _wan(self, t: float, before, w: dict) -> None:
        dt = t - before[0]
        for iface, cur in w.items():
            down, up = traffic(before[1].get(iface), cur)
            acc = self.wan.setdefault((int(t // self.bucket), iface), [0, 0, 0])
            acc[0] += down
            acc[1] += up
            if iface in before[1] and dt <= MAX_GAP_S:
                acc[2] += dt

    def add(self, m: dict) -> None:
        t = m.get("t")
        if t is None:
            return
        b = int(t // self.bucket)
        for key, (avg, mx, loss) in (m.get("p") or {}).items():
            a = self.ping.setdefault((b, key), [0.0, 0, None, None])
            if avg is not None:
                a[0] += avg
                a[1] += 1
            if mx is not None:
                a[2] = mx if a[2] is None else max(a[2], mx)
            if loss is not None:
                a[3] = loss if a[3] is None else max(a[3], loss)
        for k in SYS:
            if m.get(k) is not None:
                a = self.sys.setdefault((b, k), [0.0, 0])
                a[0] += m[k]
                a[1] += 1
        if m.get("w"):
            if self.last:
                self._wan(t, self.last, m["w"])
            self.first = self.first or (t, m["w"])
            self.last = (t, m["w"])

    def merge(self, other: "Agg") -> None:
        """Dołącza późniejszy okres (drobniejszy albo równy podział)."""
        def to(b):
            return int((b + 0.5) * other.bucket // self.bucket)

        for (b, key), v in other.ping.items():
            a = self.ping.setdefault((to(b), key), [0.0, 0, None, None])
            a[0] += v[0]
            a[1] += v[1]
            for i in (2, 3):
                if v[i] is not None:
                    a[i] = v[i] if a[i] is None else max(a[i], v[i])
        for (b, key), v in other.sys.items():
            a = self.sys.setdefault((to(b), key), [0.0, 0])
            a[0] += v[0]
            a[1] += v[1]
        if self.last and other.first:  # ruch między ostatnią próbką poprzedniego okresu a pierwszą tego
            self._wan(other.first[0], self.last, other.first[1])
        for (b, key), v in other.wan.items():
            a = self.wan.setdefault((to(b), key), [0, 0, 0])
            for i in range(3):
                a[i] += v[i]
        self.first = self.first or other.first
        self.last = other.last or self.last


class Stats:
    def __init__(self, store):
        self.store = store
        self._days: dict = {}  # dzień -> (rozmiar pliku, Agg)
        self._lock = threading.Lock()

    def day(self, day: str) -> Agg:
        """Sumy półgodzinne jednego dnia; z pamięci, dopóki plik się nie zmieni."""
        size = self.store.metrics_size(day)
        with self._lock:
            hit = self._days.get(day)
            if hit and hit[0] == size:
                return hit[1]
            agg = Agg(BASE_S)
            for m in self.store.metrics_day(day):
                agg.add(m)
            self._days[day] = (size, agg)
            while len(self._days) > 40:
                self._days.pop(min(self._days))
            return agg

    def _window(self, since: float, now: float, bucket: float) -> Agg:
        out = Agg(bucket)
        for day in _days_between(since, now):
            if bucket >= BASE_S:
                out.merge(self.day(day))
            else:
                for m in self.store.metrics_day(day):
                    if m.get("t", 0) >= since:
                        out.add(m)
        return out

    def metrics(self, hours: float, links: list, max_points: int = 400) -> dict:
        now = time.time()
        since = now - hours * 3600
        bucket = max(30.0, hours * 3600 / max_points)
        if hours > 24:  # wielokrotność podziału bazowego
            bucket = BASE_S * max(1, -(-hours * 3600 // max_points // BASE_S))
        agg = self._window(since, now, bucket)

        def at(b):
            return round((b + 0.5) * bucket)

        ping: dict = {}
        for (b, key), a in sorted(agg.ping.items()):
            ping.setdefault(key, []).append([at(b), round(a[0] / a[1], 1) if a[1] else None, a[2], a[3]])
        sys_: dict = {k: [] for k in SYS}
        for (b, key), a in sorted(agg.sys.items()):
            sys_[key].append([at(b), round(a[0] / a[1], 1)])
        first = since // bucket * bucket  # pierwszy przedział może zaczynać się przed oknem
        wan: dict = {iface: [] for iface, _ in links}
        total: dict = {iface: [0, 0] for iface, _ in links}
        for (b, iface), a in sorted(agg.wan.items()):
            if iface not in wan or at(b) < first:
                continue
            total[iface][0] += a[0]
            total[iface][1] += a[1]
            if a[2]:
                wan[iface].append([at(b), round(a[0] * 8 / a[2] / 1e6, 2), round(a[1] * 8 / a[2] / 1e6, 2)])
        for series in (*ping.values(), *sys_.values()):
            series[:] = [p for p in series if p[0] >= first]
        return {"from": since, "to": now, "bucket": bucket, "ping": ping, "sys": sys_,
                "wan": [{"iface": i, "name": n, "points": wan[i], "total": total[i]} for i, n in links]}

    def daily(self, days: int, links: list) -> list:
        """Problemy i dane przez łącza dzień po dniu."""
        start = (datetime.now() - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
        keys = {"incidents": 0, "wan_link_down": 0, "internet_offline": 0, "ping_internet": 0,
                "backhaul_radio_start": 0, "clients_kicked": 0, "wifi_mass_disconnect": 0}
        names = [(start + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(days)]
        out = OrderedDict((d, dict(keys)) for d in names)
        for e in self.store.events_since(start.timestamp()):
            day = e.get("time", "")[:10]
            if day not in out:
                continue
            typ = e.get("type")
            if typ == "ping_down" and (e.get("data") or {}).get("kind") == "internet":
                out[day]["ping_internet"] += 1
            elif typ in keys:
                out[day][typ] += 1
        for inc in self.store.incidents_since(start.timestamp()):
            day = inc.get("start", "")[:10]
            if day in out:
                out[day]["incidents"] += 1
        if links:
            before = None
            for day in names:
                agg = self.day(day)
                total = Agg(BASE_S)
                total.last = before
                total.merge(agg)
                before = total.last
                if agg.first:  # tego dnia był zapis liczników
                    out[day]["traffic"] = [[sum(v[i] for (_, k), v in total.wan.items() if k == iface) for i in (0, 1)]
                                           for iface, _ in links]
        return [{"day": d, **v} for d, v in out.items()]


def _days_between(since: float, now: float) -> list:
    day, out = datetime.fromtimestamp(since).date(), []
    while day <= datetime.fromtimestamp(now).date():
        out.append(day.isoformat())
        day += timedelta(days=1)
    return out


def usage(mon, now: float) -> dict:
    """Pakiet łącza zapasowego (z opcji) i dane od startu routera."""
    out: dict = {"links": [], "since": None, "backup": None}
    st = mon.hex_state
    if mon.hex and st:
        out["since"] = now - st["uptime"] if st.get("uptime") else None
        for iface, name in mon.hex_links:
            i = st["ifaces"].get(iface) or {}
            if i.get("rx") is not None:
                out["links"].append({"name": name, "down": i["rx"], "up": i.get("tx") or 0})
    tpl, limit = mon.opts.get("backup_used"), float(mon.opts.get("backup_limit_gb") or 0)
    if tpl and limit and len(mon.hex_links) > 1:
        try:
            used = float(mon.ha_usage.render([tpl]).get(tpl) or "")
            out["backup"] = {"name": mon.hex_links[1][1], "used": round(used, 2), "limit": limit}
        except ValueError:
            pass  # czujnik chwilowo bez wartości
    return out
