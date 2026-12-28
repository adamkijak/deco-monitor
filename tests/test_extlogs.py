"""Logi innych urządzeń: odbiór po TCP, zasłanianie sekretów, reguły zdarzeń, wspólna oś."""

import json
import os
import socket
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "deco_monitor", "app"))

import extlogs  # noqa: E402
import main  # noqa: E402
import viz  # noqa: E402
from extlogs import ExtLogs, mask, parse_sources  # noqa: E402
from store import Store  # noqa: E402
from test_map import OPTS, state  # noqa: E402

ROUTER = "10.0.0.1"
SOURCES = [f"{ROUTER}=Router X", "10.0.1.1=Zapas", "10.0.0.80=Zigbee"]
RULES = [
    {"source": "Router X", "match": r"ether3 link down", "event": "wan_link_down", "severity": "problem",
     "text": "Kabel: brak linku"},
    {"source": "Router X", "match": r"ether3 link up", "event": "wan_link_up", "severity": "info", "text": "Kabel: link wrócił"},
    {"source": "Router X", "match": r"lacze: A -> B \((?P<powod>.+)\)", "event": "failover_to_mobile", "severity": "problem",
     "text": "Internet przez zapas: {powod}"},
    {"source": "Router X", "match": r"lacze: B -> A \(na B (?P<czas>[\d:]+), (?P<dane>\d+ MB)\)", "event": "failover_to_wan",
     "severity": "warning", "text": "Powrót po {czas}, {dane}"},
    {"source": "Router X", "match": r"zapas: brak \(3 z", "event": "backup_down", "severity": "warning", "text": "Zapas milczy"},
    {"source": "Router X", "match": r"zapas: dziala", "event": "backup_up", "severity": "info", "text": "Zapas działa"},
    {"source": "Router X", "match": r"unknown dhcp server, mac (?P<mac>\S+), ip (?P<ip>\S+)", "event": "rogue_dhcp",
     "severity": "problem", "text": "Obcy serwer DHCP: {ip} ({mac})"},
    {"source": "Zigbee", "match": r"Reboot reason: (?P<powod>\w+)", "event": "zigbee_restart", "severity": "warning",
     "text": "Koordynator: restart ({powod})"},
]


def line(ts, text, ip=ROUTER):
    return f"{datetime.fromtimestamp(ts, timezone(timedelta(hours=1))).isoformat(timespec='microseconds')} {ip} {text}"


class MaskTest(unittest.TestCase):
    def test_secrets(self):
        hidden = ["http://10.0.0.5:8123/api/webhook/abc-123_x", 'password="tajne"', "psw: tajne", "token=tajne",
                  "Authorization: Bearer tajne", "id 0a1b2c3d4e5f60718293a4b5c6d7e8f901"]
        for text in hidden:
            out = mask(text)
            self.assertIn("***", out, text)
            for secret in ("abc-123_x", "tajne", "0a1b2c3d"):
                self.assertNotIn(secret, out)

    def test_ordinary_lines_stay(self):
        for text in ("dhcp alert on bridge: discovered unknown dhcp server, mac AA:BB:CC:DD:EE:FF, ip 10.0.0.9",
                     "Web: url: https://example.com/firmware/slzb06x/core/slzb-os-u-v3.4.8-ota.bin",
                     "GetCurrProf result is:ipver:2  apn:internet  usr:  psw:"):
            self.assertEqual(mask(text), text)


class ExtLogsTest(unittest.TestCase):
    def setUp(self):
        self.store = Store(tempfile.mkdtemp(), 30, 7)
        self.events = []
        self.ext = ExtLogs(self.store, SOURCES, RULES, lambda *a: self.events.append(a))
        self.now = time.time()

    def test_sources(self):
        self.assertEqual(parse_sources(["10.0.0.1=Zapas 4G", "10.0.0.2=Zapas 4G", "bez nazwy", ""]),
                         {"10.0.0.1": ("zapas_4g", "Zapas 4G"), "10.0.0.2": ("zapas_4g", "Zapas 4G")})

    def test_line_is_stored_once_and_makes_event(self):
        raw = line(self.now - 5, "script,warning lacze: A -> B (Brak odpowiedzi od 3 s.)")
        self.assertTrue(self.ext.handle(raw))
        self.assertFalse(self.ext.handle(raw))  # wysłana drugi raz
        day = time.strftime("%Y-%m-%d", time.localtime(self.now - 5))
        lines = self.store.read_log(day, source="router_x")["lines"]
        self.assertEqual(len(lines), 1)
        self.assertRegex(lines[0], r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3} script,warning lacze: A -> B")
        (etype, text, sev, ts, data, old), = self.events
        self.assertEqual((etype, text, sev, old), ("failover_to_mobile", "Internet przez zapas: Brak odpowiedzi od 3 s.", "problem", False))
        self.assertAlmostEqual(ts, self.now - 5, places=3)
        self.assertEqual(data, {"powod": "Brak odpowiedzi od 3 s.", "source": "Router X"})

    def test_duplicates_after_restart(self):
        raw = line(self.now, "interface,info ether3 link down")
        self.ext.handle(raw)
        again = ExtLogs(self.store, SOURCES, RULES, lambda *a: self.fail("drugie zdarzenie"))
        self.assertFalse(again.handle(raw))

    def test_old_and_rejected_lines(self):
        self.assertTrue(self.ext.handle(line(self.now - 3 * 86400, "interface,info ether3 link down")))
        self.assertTrue(self.events[0][5])  # tylko historia
        for bad in ("", "bez czasu", line(self.now, "x", "10.0.0.99"), line(self.now + 86400, "x"),
                    line(self.now - 400 * 86400, "x"), "2026-13-45T00:00:00 10.0.0.1 x"):
            self.assertFalse(self.ext.handle(bad), bad)

    def test_secrets_never_reach_disk(self):
        self.ext.handle(line(self.now, "script,error fetch http://ha/api/webhook/sekretne-id failed\x07"))
        root = self.store.logs_dir
        text = "".join(open(os.path.join(root, f), encoding="utf-8").read() for f in os.listdir(root))
        self.assertIn("webhook/***", text)
        self.assertNotIn("sekretne", text)

    def test_flood_limit(self):
        with mock.patch.object(extlogs, "MAX_LINES_PER_DAY", 3), self.assertLogs(extlogs.log, "WARNING"):
            saved = [self.ext.handle(line(self.now, f"linia {i}")) for i in range(6)]
        self.assertEqual(saved, [True] * 4 + [False] * 2)
        lines = self.store.read_log(time.strftime("%Y-%m-%d", time.localtime(self.now)), source="router_x")["lines"]
        self.assertIn("reszty nie zapisuję", lines[-1])

    def test_bad_rule_is_skipped(self):
        with self.assertLogs(extlogs.log, "ERROR"):
            ext = ExtLogs(self.store, SOURCES, [{"source": "Router X", "match": "(", "event": "x", "text": "x"}, *RULES], None)
        self.assertEqual(len(ext.rules), len(RULES))

    def test_tcp(self):
        with self.assertLogs(extlogs.log, "INFO"):
            srv = self.ext.serve(["127.0.0.1"], port=0, host="127.0.0.1")
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)
            with socket.create_connection(srv.server_address) as s:
                s.sendall((line(self.now, "interface,info ether3 link down") + "\n" + "x" * 20000 + "\n"
                           + line(self.now, "zażółć") + "\n").encode())
            deadline = time.time() + 5
            while len(self.ext._seen.get(("router_x", time.strftime("%Y-%m-%d", time.localtime(self.now))), ())) < 2:
                self.assertLess(time.time(), deadline)
                time.sleep(0.02)
        self.assertEqual([e[0] for e in self.events], ["wan_link_down"])

    def test_tcp_foreign_sender(self):
        with self.assertLogs(extlogs.log, "WARNING"):
            srv = self.ext.serve(["10.9.9.9"], port=0, host="127.0.0.1")
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)
            with socket.create_connection(srv.server_address, timeout=5) as s:
                try:
                    self.assertEqual(s.recv(1), b"")
                except ConnectionResetError:
                    pass
        self.assertEqual(self.store.sources(), [])

    def test_retention(self):
        self.store.long_sources = {"router_x"}
        for age in (10, 40):
            when = datetime.now() - timedelta(days=age)
            for src in ("router_x", "pokoj"):
                self.store.append_log([(when, "x")], source=src)
        self.store.cleanup()
        self.assertEqual((len(self.store.days("router_x")), self.store.days("pokoj")), (1, []))


class MonitorTest(unittest.TestCase):
    """Log routera i odczyt REST opisują to samo zdarzenie: ma być na osi raz."""

    def setUp(self):
        tmp = tempfile.mkdtemp()
        os.environ.update(DECO_MONITOR_DATA=os.path.join(tmp, "data"), DECO_MONITOR_SHARE=os.path.join(tmp, "share"),
                          DECO_MONITOR_DRY_RUN="1")
        self.mon = main.Monitor({**json.loads(json.dumps(OPTS)), "log_sources": SOURCES, "log_events": RULES})
        self.clock = time.time() - 3600
        self.mon.extlogs._clock = lambda: self.clock

    def poll(self, st, dt=10.0):
        self.clock += dt
        self.mon.hex.read_fast = lambda: st
        self.mon.hex.read_slow = lambda: {"temp": 30, "wan_ip": {}, "leases": 5}
        with mock.patch.object(main.time, "time", lambda: self.clock):
            self.mon.poll_hex()

    def log(self, text, dt=0.0, ip=ROUTER):
        self.clock += dt
        self.assertTrue(self.mon.extlogs.handle(line(self.clock, text, ip)))

    def types(self):
        return [e["type"] for e in reversed(self.mon.store.events())]

    def test_failover_reported_once(self):
        self.poll(state())
        self.log("script,warning lacze: A -> B (Brak odpowiedzi od 3 s.)", 4)
        t = self.clock
        self.poll(state(active="ether4"), 6)
        self.assertEqual(self.types(), ["failover_to_mobile"])
        self.assertEqual(self.mon.counters["failovers"], 1)
        self.assertAlmostEqual(self.mon.wan_since, t, places=3)  # dokładny czas z logu
        self.assertIn("wan", self.mon.incidents._holds)
        for text in ("interface,info ether3 link down", "interface,info ether3 link up"):
            self.log(text, 5)
        self.assertTrue(self.mon.values["wan_link"])
        self.poll(state(active="ether4"), 5)
        self.log("script,warning lacze: B -> A (na B 00:05:50, 326 MB)", 335)
        self.poll(state(), 6)
        self.assertEqual(self.types(), ["failover_to_mobile", "wan_link_down", "wan_link_up", "failover_to_wan"])
        self.assertEqual(self.mon.incidents._holds, {})
        from incidents import summarize
        inc = summarize(self.mon.incidents._open)
        self.assertEqual((inc["cause"], inc["effects"]), ("Internet przez Zapas", ["przez zapas poszło 326 MB"]))
        self.assertAlmostEqual(inc["duration_s"], 356, delta=1)

    def test_rest_first_then_late_log(self):
        self.poll(state())
        self.poll(state(active="ether4"))
        self.log("script,warning lacze: A -> B (Modem bez linku.)", 1)
        self.assertEqual(self.types(), ["failover_to_mobile"])

    def test_without_log_rest_still_works(self):
        self.poll(state())
        self.poll(state(active="ether4", main_up=False))
        self.poll(state(), 600)
        self.assertEqual(self.types(), ["wan_link_down", "failover_to_mobile", "wan_link_up", "failover_to_wan"])

    def test_old_lines_only_history(self):
        self.poll(state())
        old = self.clock - 86400
        for ts, text in ((old, "lacze: A -> B (test)"), (old + 60, "lacze: B -> A (na B 00:01:00, 1 MB)")):
            self.assertTrue(self.mon.extlogs.handle(line(ts, text)))
        self.assertEqual(self.types(), ["failover_to_mobile", "failover_to_wan"])
        self.assertFalse(self.mon.incidents.is_open())
        self.assertNotIn("failovers", self.mon.counters)

    def test_router_restart(self):
        self.poll({**state(), "uptime": 7200})
        self.poll({**state(), "uptime": 15}, 60)
        self.assertEqual(self.types(), ["hex_reboot"])
        from incidents import summarize
        self.assertEqual(summarize(self.mon.incidents._open)["cause"], "Restart routera")

    def test_timeline_lanes(self):
        self.poll(state())
        self.log("lacze: A -> B (x)")
        self.log("lacze: B -> A (na B 00:01:00, 1 MB)", 60)
        self.log("zapas: brak (3 z rzedu)", 60)
        self.log("zapas: dziala", 120)
        self.log("setup: Reboot reason: POWERON", 1, "10.0.0.80")
        self.log("dhcp alert on bridge: discovered unknown dhcp server, mac AA:BB:CC:DD:EE:FF, ip 10.0.0.9", 1)
        with mock.patch.object(viz.time, "time", lambda: self.clock + 5):
            lanes = {ln["name"]: ln for ln in viz.timeline(self.mon.store, self.mon, 1)["lanes"]}
        self.assertEqual([(i[2], i[3]) for i in lanes["Zapas"]["intervals"]],
                         [("praca na łączu zapasowym", "warning"), ("zapas nie odpowiadał", "problem")])
        self.assertIn("Kabel Kabel", lanes)  # łącze główne z testu nazywa się "Kabel"
        self.assertNotIn("Łącze LTE", lanes)
        self.assertEqual(lanes["Zigbee"]["points"][0][1], "Koordynator: restart (POWERON)")
        self.assertEqual(lanes["Router X"]["points"][0][1], "Obcy serwer DHCP: 10.0.0.9 (AA:BB:CC:DD:EE:FF)")

    def test_now_on_backup_reaches_now(self):
        self.poll(state())
        self.log("lacze: A -> B (x)", 1)
        self.poll(state(active="ether4"))
        now = self.clock + 100
        with mock.patch.object(viz.time, "time", lambda: now):
            lane = next(ln for ln in viz.timeline(self.mon.store, self.mon, 1)["lanes"] if ln["name"] == "Zapas")
        self.assertEqual(lane["intervals"][0][1], now)

    def test_log_sources_and_merged_range(self):
        self.mon.nodes = {"gora": {"master": True}, "pokoj": {"master": False}}
        t = self.clock
        self.log("script,info pierwsza")
        self.log("SocketServer: New client", 4, "10.0.0.80")
        deco = [datetime.fromtimestamp(t + 2).strftime("%a %b %d %H:%M:%S %Y") + " daemon.notice netifd: x", "ciąg dalszy"]
        merged = self.mon.store.merge_range(deco, t - 10, t + 10, self.mon.extlogs.names)
        self.assertEqual([m.split(" ", 2)[2] if "[" in m else m[-3:] for m in merged],
                         ["[Router X] script,info pierwsza", "d: x"[-3:], "lszy"[-3:], "[Zigbee] SocketServer: New client"])
        src = self.mon.log_sources()
        self.assertEqual([(s["id"], s["name"], s.get("ext", False)) for s in src],
                         [("router_x", "Router X", True), ("zapas", "Zapas", True), ("zigbee", "Zigbee", True), ("", "Deco Góra", False)])
        self.assertEqual((self.mon.log_source("router x"), self.mon.log_source("Pokój")), ("router_x", None))

    def test_event_entity_knows_custom_types(self):
        cfg = self.mon.pub._entities[self.mon.ents["events"]][1]
        self.assertIn("zigbee_restart", cfg["event_types"])
        self.assertEqual(len(cfg["event_types"]), len(set(cfg["event_types"])))

    def test_moca_names_on_map(self):
        import netmap
        self.mon.moca_hosts, self.mon.moca_phy = ["10.0.2.1"], {}
        self.mon.moca_macs, self.mon.moca_names = {"10.0.2.1": "AA:BB:CC:DD:EE:01"}, {"ee01": "poddasze"}
        self.mon.moca_label = lambda mac: "poddasze"
        target = SimpleNamespace(key="moca", host="10.0.2.1", name="Adapter MoCA", up=True, kind="local")
        self.mon.pinger.targets["moca"] = target
        node = {"state": "ok", "details": []}
        netmap._moca(self.mon, node, {"moca": {"avg": 5.0, "loss": 0}})
        self.assertEqual(node["details"], [["Ping poddasze", "5 ms, strata 0%"]])

    def test_every_moca_adapter_has_a_name(self):
        st = {"mac": "AA:BB:CC:DD:EE:02", "node_id": 1}
        self.mon.moca_hosts = ["10.0.2.1", "10.0.2.2"]
        self.mon.moca_extra = [SimpleNamespace(read_status=lambda: st)]
        self.mon._poll_moca_extra(time.time())
        self.assertEqual(self.mon.moca_macs, {"10.0.2.2": "AA:BB:CC:DD:EE:02"})


if __name__ == "__main__":
    unittest.main()
