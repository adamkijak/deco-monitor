"""Lista urządzeń (router + Deco) i statystyki ruchu."""

import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "deco_monitor", "app"))

import devices  # noqa: E402
import main  # noqa: E402
import stats  # noqa: E402
from stats import Agg, Stats, traffic  # noqa: E402
from store import Store  # noqa: E402
from test_map import OPTS, StubTemplates, deco, state  # noqa: E402

GB = 10**9
LINKS = [("ether3", "Kabel"), ("ether4", "Zapas")]


def mac(n):
    return f"AA:00:00:00:00:{n:02d}"


def lease(n, seen=60, bound=True, host="", comment="", fixed=True):
    return {"ip": f"10.0.0.{n}", "mac": mac(n), "host": host, "comment": comment, "fixed": fixed, "bound": bound, "seen_s": seen}


def arp(n, status="reachable", iface="bridge"):
    return {"ip": f"10.0.0.{n}", "mac": mac(n), "iface": iface, "status": status}


def client(n, name="", band="5 GHz", down=0, up=0):
    return {"name": name, "ip": f"10.0.0.{n}", "mac": mac(n).replace(":", "-"), "band": band, "down": down, "up": up}


class DevicesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp()
        os.environ.update(DECO_MONITOR_DATA=os.path.join(tmp, "data"), DECO_MONITOR_SHARE=os.path.join(tmp, "share"),
                          DECO_MONITOR_DRY_RUN="1")
        self.mon = m = main.Monitor(json.loads(json.dumps(OPTS)))
        m.nodes = {"gora": {**deco("gora", master=True, wired=False), "mac": "BB-00-00-00-00-01"}, "pokoj": deco("pokoj", ip="10.0.0.3")}
        self.now = time.time()

    def update(self, leases, arps, nodes, dt=60.0):
        self.now += dt
        self.mon.hex_slow = {"clients": leases, "arp": arps}
        self.mon.devices.update_router(leases, self.mon.lan_arp(), self.now)
        if nodes is not None:
            self.mon.node_clients, self.mon.node_clients_ok = nodes, self.now
            self.mon.devices.update_deco(nodes, self.now)

    def build(self):
        out = devices.build(self.mon, self.now)
        json.dumps(out)
        return out, {d["ip"]: d for d in out["devices"]}

    def test_places_names_and_order(self):
        leases = [lease(21), lease(40, host="esp", comment="rez: Lampa"), lease(41, host="wlan0"), lease(5, seen=None, bound=False)]
        nodes = {"gora": [client(21, "abc", down=5)], "pokoj": [client(40, "", "2,4 GHz", down=900, up=1)]}
        self.update(leases, [arp(21), arp(40), arp(5)], nodes)
        out, dev = self.build()
        self.assertEqual([d["name"] for d in out["devices"][:2]], ["Lampa", "Telewizor"])  # największy ruch pierwszy
        self.assertEqual((dev["10.0.0.21"]["named"], dev["10.0.0.40"]["named"]), (True, False))
        self.assertEqual((dev["10.0.0.40"]["where"], dev["10.0.0.40"]["band"]), ("Deco Pokój", "2,4 GHz"))
        self.assertEqual((dev["10.0.0.41"]["name"], dev["10.0.0.41"]["online"]), ("wlan0", False))
        self.assertAlmostEqual(dev["10.0.0.41"]["last"], self.now - 60, delta=1)
        self.assertEqual((dev["10.0.0.2"]["name"], dev["10.0.0.2"]["kind"]), ("Deco Góra", "net"))
        self.assertIsNone(dev["10.0.0.5"]["online"])  # za wcześnie, żeby uznać za kabel

    def test_wired_only_after_long_presence(self):
        leases = [lease(5, seen=None, bound=False), lease(41), lease(95, seen=400000, bound=False), lease(21)]
        for i in range(17):
            sleeper = [arp(41, "reachable" if i % 5 == 0 else "failed")]  # czujnik budzi się na chwilę
            self.update(leases, [arp(5, "stale"), arp(95, "stale"), arp(21), *sleeper], {"gora": [client(21)]})
        _, dev = self.build()
        self.assertEqual((dev["10.0.0.5"]["where"], dev["10.0.0.5"]["online"]), ("Kabel do switcha", True))
        self.assertEqual(dev["10.0.0.41"]["online"], False)
        self.assertEqual(dev["10.0.0.95"]["online"], False)  # stary wpis ARP nieobecnego laptopa
        book = devices.DeviceBook(json.loads(json.dumps(self.mon.devices.export(self.now))))
        self.assertTrue(book.get("AA-00-00-00-00-05")["wired"])  # pamięta po restarcie

    def test_wifi_device_leaves(self):
        self.update([lease(21)], [arp(21)], {"gora": [], "pokoj": [client(21)]})
        seen = self.now
        for _ in range(20):
            self.update([lease(21, seen=5000)], [arp(21, "stale")], {"gora": [], "pokoj": []})
        _, dev = self.build()
        d = dev["10.0.0.21"]
        self.assertEqual((d["online"], d["where"], d["kind"]), (False, "Deco Pokój", "client"))
        self.assertAlmostEqual(d["last"], seen, delta=1)

    def test_deco_list_hangs(self):
        self.update([lease(21)], [arp(21)], {"gora": [client(21, down=5)]})
        self.update([lease(21)], [arp(21)], None, dt=1200)
        out, dev = self.build()
        self.assertEqual((out["fresh"], dev["10.0.0.21"]["online"], dev["10.0.0.21"]["where"]), (False, None, "Deco Góra"))

    def test_router_down_and_other_interfaces(self):
        self.update([], [arp(1, iface="ether4")], {"gora": [client(21)]})
        self.assertEqual(self.mon.devices.talking(), set())
        self.mon.hex_fails = 3
        out, dev = self.build()
        self.assertEqual((out["router"], dev["10.0.0.21"]["online"]), (False, True))
        self.assertEqual(devices.online_count(self.mon, self.now), 1)

    def test_old_devices_are_forgotten(self):
        book = devices.DeviceBook({"A": {"first": 1, "last": self.now - 100 * 86400}, "B": {"first": 1, "last": self.now}})
        self.assertEqual(list(book.export(self.now)), ["B"])

    def test_sample_has_link_counters(self):
        self.mon.hex.read_fast = lambda: state(rx=500)
        self.mon.hex.read_slow = lambda: {"temp": 31, "wan_ip": {}, "leases": 0}
        self.mon.poll_hex()
        self.mon.publish_stats()
        row = list(self.mon.store.metrics_day(datetime.now().strftime("%Y-%m-%d")))[-1]
        self.assertEqual((row["w"], row["hc"], row["ht"]), ({"ether3": [500, 0], "ether4": [0, 0]}, 3, 31))

    def test_usage(self):
        self.mon.hex.read_fast = lambda: state(rx=5 * GB)
        self.mon.hex.read_slow = lambda: {}
        self.mon.poll_hex()
        self.mon.opts.update(backup_used="t", backup_limit_gb=10)
        self.mon.ha_usage = StubTemplates({"t": "3.87"})
        u = stats.usage(self.mon, self.now)
        self.assertEqual(u["backup"], {"name": "Zapas", "used": 3.87, "limit": 10.0})
        self.assertEqual(u["links"][0], {"name": "Kabel", "down": 5 * GB, "up": 0})
        self.mon.ha_usage = StubTemplates({"t": "unavailable"})
        self.assertIsNone(stats.usage(self.mon, self.now)["backup"])


class StatsTest(unittest.TestCase):
    def setUp(self):
        self.store = Store(tempfile.mkdtemp(), 40)
        self.now = datetime.now().replace(hour=15, minute=0, second=0, microsecond=0).timestamp()

    def fill(self, days, step=300, rate=(1000, 100)):
        """Stały ruch rate bajtów/s na ether3 przez `days` dni do teraz."""
        t0 = t = self.now - days * 86400
        while t <= self.now:
            s = t - t0
            self.store.append_metric({"t": round(t), "p": {"dns": [20.0, 25.0, 0.0]}, "cpu": 10, "hc": 4,
                                      "w": {"ether3": [int(5 * GB + s * rate[0]), int(s * rate[1])], "ether4": [7, 7]}})
            t += step

    def get(self, hours):
        with mock.patch.object(stats.time, "time", lambda: self.now):
            return Stats(self.store).metrics(hours, LINKS)

    def test_traffic_and_reset(self):
        self.assertEqual(traffic([100, 10], [150, 30]), (50, 20))
        self.assertEqual(traffic([100, 10], [5, 1]), (5, 1))
        self.assertEqual(traffic(None, [5, 1]), (0, 0))

    def test_every_range_gives_the_same_rate(self):
        self.fill(31)
        for hours in (1, 6, 24, 168, 720):
            m = self.get(hours)
            pts = m["wan"][0]["points"]
            self.assertGreater(len(pts), 5, hours)
            self.assertLess(len(pts), 420, hours)
            self.assertTrue(all(p[1] == 0.01 and p[2] == 0.0 for p in pts), (hours, pts[:3]))  # 1000 B/s = 0,008 Mb/s
            self.assertAlmostEqual(m["wan"][0]["total"][0] / (hours * 3600 * 1000), 1, delta=0.1)
            self.assertEqual({p[1] for p in m["ping"]["dns"]}, {20.0})
            self.assertEqual({p[1] for p in m["sys"]["hc"]}, {4.0})
            self.assertTrue(all(m["from"] - m["bucket"] <= p[0] <= m["to"] + m["bucket"] for p in pts))

    def test_daily_traffic_adds_up(self):
        self.fill(3)
        rows = self.daily(5)
        self.assertNotIn("traffic", rows[0])
        full = [r["traffic"][0] for r in rows[2:4]]
        for d, u in full:
            self.assertAlmostEqual(d / 86_400_000, 1, delta=0.01)
            self.assertAlmostEqual(u / 8_640_000, 1, delta=0.01)
        total = sum(r["traffic"][0][0] for r in rows if "traffic" in r)
        self.assertEqual(total, 3 * 86_400_000)  # nic nie ginie na granicy dni
        self.assertEqual(rows[3]["traffic"][1], [0, 0])

    def daily(self, days):
        class Now(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.fromtimestamp(self.now)
        with mock.patch.object(stats, "datetime", Now):
            return Stats(self.store).daily(days, LINKS)

    def test_gap_counts_bytes_but_not_speed(self):
        a = Agg(1800)
        a.add({"t": 0, "w": {"ether3": [0, 0]}})
        a.add({"t": 1700, "w": {"ether3": [10**6, 0]}})  # dodatek nie działał
        a.add({"t": 1730, "w": {"ether3": [10**6 + 30, 0]}})
        self.assertEqual(a.wan[(0, "ether3")], [10**6 + 30, 0, 30])

    def test_finished_day_is_read_once(self):
        self.fill(2)
        s = Stats(self.store)
        reads = []
        orig = self.store.metrics_day
        self.store.metrics_day = lambda d: (reads.append(d), orig(d))[1]
        day = (datetime.fromtimestamp(self.now) - timedelta(days=1)).strftime("%Y-%m-%d")
        s.day(day), s.day(day)
        self.assertEqual(reads, [day])
        self.store.append_metric({"t": self.now - 86400, "cpu": 1})
        s.day(day)
        self.assertEqual(len(reads), 2)

    def test_broken_line(self):
        self.fill(1)
        day = datetime.fromtimestamp(self.now).strftime("%Y-%m-%d")
        with open(self.store._metrics_path(day), "a", encoding="utf-8") as fh:
            fh.write('{"t": 1')
        self.assertGreater(len(self.get(1)["sys"]["cpu"]), 5)


if __name__ == "__main__":
    unittest.main()
