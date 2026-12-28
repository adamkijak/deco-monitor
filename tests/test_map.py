"""Mapa sieci: odczyt routera przez REST, przełączenia łączy, szablony HA i model mapy."""

import base64
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "deco_monitor", "app"))

import main  # noqa: E402
import netmap  # noqa: E402
from ha_tpl import SEP, HATemplates  # noqa: E402
from hex_api import HexError, HexRouter, active_interface, parse_links, parse_uptime  # noqa: E402

GB = 10**9


def serve(handler):
    srv = HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


class FakeRouter(BaseHTTPRequestHandler):
    calls: list = []
    data = {
        "/rest/system/resource": {"cpu-load": "2", "free-memory": str(400 * 2**20), "total-memory": str(512 * 2**20),
                                  "uptime": "1w2h21m39s", "version": "7.24.8 (long-term)", "board-name": "hEX S"},
        "/rest/interface": [{".id": "*3", "name": "ether3", "running": "true", "rx-byte": "1000", "tx-byte": "2000"},
                            {".id": "*4", "name": "ether4", "running": "false", "rx-byte": "5", "tx-byte": "6"}],
        "/rest/ip/route": [
            {"distance": "2", "immediate-gw": "10.0.0.1%ether4", "routing-table": "main"},
            {"active": "true", "distance": "1", "immediate-gw": "203.0.113.1%ether3", "routing-table": "main"},
            {"active": "true", "distance": "1", "immediate-gw": "10.0.0.1%ether4", "routing-table": "sonda"}],
        "/rest/system/health": [{"name": "voltage", "value": "11.6"}, {"name": "board-temperature1", "value": "30"}],
        "/rest/ip/dhcp-client": [{"interface": "ether3", "address": "203.0.113.25/21", "status": "bound"}],
        "/rest/ip/dhcp-server/lease": [
            {"address": "10.0.0.21", "mac-address": "AA:00:00:00:00:01", "status": "bound", "last-seen": "5m3s",
             "dynamic": "false", "host-name": "tv", "comment": "rez: Telewizor"},
            {"address": "10.0.0.5", "mac-address": "AA:00:00:00:00:05", "status": "waiting", "last-seen": "never"},
            {"address": "10.0.0.30", "mac-address": "AA:00:00:00:00:30", "status": "bound", "last-seen": "1h", "dynamic": "true"}],
        "/rest/ip/arp": [{"address": "10.0.0.5", "mac-address": "AA:00:00:00:00:05", "interface": "bridge", "status": "reachable"}],
    }

    def log_message(self, *a):
        pass

    def do_GET(self):
        u = urlparse(self.path)
        self.calls.append((u.path, parse_qs(u.query)))
        ok = self.headers["Authorization"] == "Basic " + base64.b64encode(b"podglad:x").decode()
        body = json.dumps(self.data[u.path] if ok else {"error": 401}).encode()
        self.send_response(200 if ok else 401)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class HexApiTest(unittest.TestCase):
    def setUp(self):
        self.srv = serve(FakeRouter)
        self.addr = f"127.0.0.1:{self.srv.server_port}"
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)

    def test_read(self):
        FakeRouter.calls.clear()
        r = HexRouter(self.addr, "podglad", "x")
        st, slow = r.read_fast(), r.read_slow()
        self.assertEqual((st["cpu"], st["version"], st["model"], st["active"]), (2, "7.24.8", "hEX S", "ether3"))
        self.assertEqual(st["ifaces"]["ether3"], {"running": True, "rx": 1000, "tx": 2000})
        self.assertFalse(st["ifaces"]["ether4"]["running"])
        self.assertEqual((slow["temp"], slow["wan_ip"], slow["leases"]), (30, {"ether3": "203.0.113.25"}, 2))
        self.assertEqual(slow["clients"][0], {"ip": "10.0.0.21", "mac": "AA:00:00:00:00:01", "host": "tv", "fixed": True,
                                              "comment": "rez: Telewizor", "bound": True, "seen_s": 303})
        self.assertEqual([(c["fixed"], c["bound"], c["seen_s"]) for c in slow["clients"][1:]], [(True, False, None), (False, True, 3600)])
        self.assertEqual(slow["arp"], [{"ip": "10.0.0.5", "mac": "AA:00:00:00:00:05", "iface": "bridge", "status": "reachable"}])
        route = next(q for p, q in FakeRouter.calls if p == "/rest/ip/route")
        self.assertEqual(route["dst-address"], ["0.0.0.0/0"])

    def test_wrong_password_and_dead_router(self):
        with self.assertRaisesRegex(HexError, "401.*hasło"):
            HexRouter(self.addr, "podglad", "zle").read_fast()
        with self.assertRaises(HexError):
            HexRouter("127.0.0.1:1", "podglad", "x", timeout=1).read_fast()

    def test_parsers(self):
        self.assertEqual(parse_uptime("1w2h21m39s"), 604800 + 7200 + 21 * 60 + 39)
        self.assertIsNone(parse_uptime(""))
        self.assertEqual(parse_links(["ether3=Kabel", "ether4", ""]), [("ether3", "Kabel"), ("ether4", "ether4")])
        self.assertIsNone(active_interface([{"active": "true", "routing-table": "main", "immediate-gw": ""}]))


class FakeTemplateAPI(BaseHTTPRequestHandler):
    calls: list = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        tpl = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["template"]
        self.calls.append(tpl)
        bad = "BLAD" in tpl
        body = b"" if bad else SEP.join(f" <{t}> " for t in tpl.split(SEP)).encode()
        self.send_response(400 if bad else 200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class TemplatesTest(unittest.TestCase):
    def setUp(self):
        self.srv = serve(FakeTemplateAPI)
        FakeTemplateAPI.calls.clear()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.url = f"http://127.0.0.1:{self.srv.server_port}/"

    def test_one_request_and_cache(self):
        t = HATemplates(self.url, "TOKEN")
        self.assertEqual(t.render(["a", "b", "a"]), {"a": "<a>", "b": "<b>"})
        t.render(["a", "b", "a"])
        self.assertEqual(len(FakeTemplateAPI.calls), 1)

    def test_broken_template_does_not_spoil_others(self):
        t = HATemplates(self.url, "TOKEN", ttl=0)
        with self.assertLogs("ha_tpl", "WARNING") as logs:
            self.assertEqual(t.render(["a", "BLAD"]), {"a": "<a>"})
            self.assertEqual(t.render(["a", "BLAD"]), {"a": "<a>"})
        self.assertEqual(len(logs.records), 1)  # zły szablon jest pomijany przez godzinę
        self.assertEqual(FakeTemplateAPI.calls[-1], "a")

    def test_ha_down(self):
        self.assertEqual(HATemplates("http://127.0.0.1:1/", "TOKEN").render(["a"]), {})
        self.assertEqual(HATemplates("http://127.0.0.1:1/", "").render(["a"]), {})


class StubTemplates:
    def __init__(self, values):
        self.values = values

    def render(self, templates):
        return {t: self.values[t] for t in templates if t in self.values}


OPTS = {
    "deco_host": "127.0.0.1", "deco_password": "x", "satellite_syslog": False, "ping_mesh_nodes": False,
    "switch_host": "10.0.0.70", "switch_password": "x",
    "switch_port_names": ["Deco Góra", "Zigbee", "", "Router X"],
    "hex_host": "10.0.0.1", "hex_username": "podglad", "hex_password": "x", "hex_name": "Router X",
    "hex_wan": ["ether3=Kabel", "ether4=Zapas"],
    "ping_targets": [{"name": "DNS", "host": "8.8.8.8", "kind": "internet"},
                     {"name": "Router", "host": "10.0.0.1", "kind": "local"}],
    "device_names": ["10.0.0.21=Telewizor", "AA:00:00:00:00:02=Drukarka"],
    "map_nodes": [
        {"name": "Góra", "title": "Deco Góra", "floor": "Poddasze", "port": 1, "deco": "gora"},
        {"name": "Zigbee", "floor": "Poddasze", "port": 2},
        {"name": "Pokój", "title": "Deco Pokój", "floor": "Parter", "parent": "Góra", "deco": "pokoj"}],
    "map_details": [{"node": "Zigbee", "label": "@podpis", "value": "t1"}, {"node": "Zigbee", "label": "@stan", "value": "t2"},
                    {"node": "Zapas", "label": "Pakiet", "value": "t3"}, {"node": "Zapas", "label": "Brak", "value": "t4"}],
}


def deco(name, master=False, wired=True, online=True, ip="10.0.0.2"):
    return {"name": name, "master": master, "wired": wired, "online": online, "ip": ip, "model": "X50", "fw": "1.0 Build",
            "conn": "kabel" if wired else "radio 5 GHz", "parent": None if master else "gora", "bh_speed": None,
            "signal_dbm": None if wired else -63}


def port(n, up=True):
    return {"port": n, "up": up, "mbps": 1000 if up else 0, "link": "1000 Mb/s" if up else "brak linku",
            "rx_bad": 0, "tx_bad": 0, "rx_good": 1, "tx_good": 1}


def state(active="ether3", rx=0, main_up=True):
    return {"cpu": 3, "mem_free": 400 * 2**20, "mem_total": 512 * 2**20, "uptime": 7200, "version": "7.24.8", "model": "hEX",
            "ifaces": {"ether3": {"running": main_up, "rx": rx, "tx": 0}, "ether4": {"running": True, "rx": 0, "tx": 0}},
            "active": active}


class MapTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp()
        os.environ.update(DECO_MONITOR_DATA=os.path.join(tmp, "data"), DECO_MONITOR_SHARE=os.path.join(tmp, "share"),
                          DECO_MONITOR_DRY_RUN="1")
        self.mon = m = main.Monitor(json.loads(json.dumps(OPTS)))
        m.ha_tpl = StubTemplates({"t1": "47 z 47", "t2": "True", "t3": "3,9 z 10 GB", "t4": "unavailable"})
        m.nodes = {"gora": deco("gora", master=True, wired=False), "pokoj": deco("pokoj", wired=False, ip="10.0.0.3")}
        m.port_prev = {n: port(n, n != 3) for n in range(1, 5)}
        m.node_clients = {"gora": [], "pokoj": [
            {"name": "abc", "ip": "10.0.0.21", "mac": "AA-00-00-00-00-01", "band": "5 GHz", "down": 1, "up": 0},
            {"name": "BRW", "ip": "10.0.0.22", "mac": "AA-00-00-00-00-02", "band": "2,4 GHz", "down": 90, "up": 9}]}
        m.node_clients_ok = time.time()
        m.moca_link = None
        for t in m.pinger.targets.values():
            t.up = True
        self.clock = 1_900_000_000.0
        self.events = []
        emit = m.emit
        m.emit = lambda *a, **k: (self.events.append((a[0], a[1])), emit(*a, **k))

    def poll(self, st, dt=10):
        self.clock += dt
        self.mon.hex.read_fast = lambda: st
        self.mon.hex.read_slow = lambda: {"temp": 30, "wan_ip": {"ether3": "203.0.113.25"}, "leases": 5}
        with mock.patch.object(main.time, "time", lambda: self.clock):
            self.mon.poll_hex()

    def build(self):
        m = netmap.build(self.mon)
        return m, {n["name"]: n for n in m["nodes"]}

    def test_all_ok(self):
        self.poll(state())
        self.poll(state(rx=12_500_000))  # 12,5 MB w 10 s = 10 Mb/s
        m, nodes = self.build()
        self.assertEqual(m["status"], {"level": "ok", "title": "Wszystko działa",
                                       "text": "Internet: Kabel. Zapas w gotowości."})
        self.assertEqual([(x["state"], x["active"]) for x in m["links"]], [("ok", True), ("idle", False)])
        self.assertEqual(m["links"][0]["sub"], "↓ 10 ↑ 0 Mb/s")
        self.assertIn(["Pakiet", "3,9 z 10 GB"], m["links"][1]["details"])
        self.assertNotIn("Brak", [d[0] for d in m["links"][1]["details"]])  # unavailable pomijamy
        self.assertEqual((m["switch"]["uplink"], m["floors"]), (4, ["Poddasze", "Parter"]))
        self.assertEqual(m["switch"]["ports"][2]["label"], "")
        self.assertEqual(nodes["Zigbee"]["sub"], "47 z 47")
        self.assertEqual([c["name"] for c in nodes["Pokój"]["clients"]], ["Drukarka", "Telewizor"])
        self.assertEqual((nodes["Pokój"]["sub"], nodes["Pokój"]["radio"]), ("2 urz.", True))
        self.assertEqual((self.mon.values["wan_link"], self.mon.values["wan_ip"]), (True, "203.0.113.25"))
        json.dumps(m)

    def test_failover_and_return(self):
        self.poll(state())
        self.poll(state(active=None))  # chwila bez trasy: jeszcze bez zdarzenia
        self.assertEqual(self.events, [])
        self.poll(state(active="ether4"))
        m, _ = self.build()
        self.assertEqual((m["status"]["level"], m["status"]["title"]), ("warn", "Internet idzie przez Zapas"))
        self.assertEqual([x["state"] for x in m["links"]], ["bad", "warn"])
        self.assertEqual(self.mon.counters["failovers"], 1)
        self.assertTrue(self.mon.incidents.is_open())
        self.poll(state(), dt=350)
        self.assertEqual(self.events, [("failover_to_mobile", "Internet: Kabel → Zapas"),
                                       ("failover_to_wan", "Internet: powrót na Kabel (na zapasie 6 min)")])
        self.assertEqual(self.mon.incidents._holds, {})
        from incidents import summarize
        self.assertEqual(summarize(self.mon.incidents._open)["cause"], "Internet przez Zapas")

    def test_link_down_and_router_dead(self):
        self.poll(state())
        self.poll(state(active="ether4", main_up=False))
        self.assertEqual([e[0] for e in self.events], ["wan_link_down", "failover_to_mobile"])
        self.assertFalse(self.mon.values["wan_link"])
        self.mon.hex.read_fast = mock.Mock(side_effect=HexError("timeout"))
        with self.assertLogs(main.log, "WARNING"):
            for _ in range(4):
                self.mon.poll_hex()
        m, _ = self.build()
        self.assertEqual((m["router"]["state"], m["links"][0]["state"]), ("unknown", "unknown"))  # ping działa
        next(t for t in self.mon.pinger.targets.values() if t.host == "10.0.0.1").up = False
        self.assertEqual(self.build()[0]["status"]["title"], "Router X nie odpowiada")

    def test_counters_after_router_restart(self):
        self.poll(state(rx=GB))
        self.poll(state(rx=100))
        self.assertNotIn("ether3", self.mon.hex_rates)

    def test_broken_nodes(self):
        self.poll(state())
        self.mon.pinger.set_target("mesh_pokoj", "Satelita pokoj", "10.0.0.3", "mesh")
        t = self.mon.pinger.targets["mesh_pokoj"]
        t.up, t.down_since = False, time.time() - 60
        m, nodes = self.build()
        self.assertEqual((nodes["Pokój"]["state"], nodes["Pokój"]["clients"]), ("bad", []))
        self.assertEqual(m["status"]["title"], "Deco Pokój: nie odpowiada")
        t.up = True
        self.mon.nodes["pokoj"]["online"] = False  # główne Deco straciło kontakt, a ruch działa
        self.assertEqual(self.build()[1]["Pokój"]["state"], "ok")
        self.mon.port_prev[2] = port(2, up=False)
        self.assertEqual(self.build()[1]["Zigbee"]["state_text"], "brak linku, port 2")
        self.mon.port_prev[2] = port(2)
        self.mon.ha_tpl.values["t2"] = "False"
        self.assertEqual(self.build()[1]["Zigbee"]["state"], "bad")

    def test_no_internet(self):
        self.poll(state())
        next(t for t in self.mon.pinger.targets.values() if t.kind == "internet").up = False
        self.assertEqual(self.build()[0]["status"]["title"], "Brak internetu")

    def test_old_client_list_is_not_shown(self):
        self.mon.node_clients_ok = time.time() - 3600
        self.assertEqual(self.build()[1]["Pokój"]["sub"], "")

    def test_without_router_and_map(self):
        for k in ("map_nodes", "map_details"):
            self.mon.opts[k] = []
        self.mon.hex = None
        m, nodes = self.build()
        self.assertEqual((m["links"][0]["name"], m["router"]), ("Internet", None))
        self.assertEqual((nodes["pokoj"]["parent"], m["floors"]), ("gora", ["Sieć", "Satelity"]))

    def test_deco_log_does_not_touch_wan(self):
        self.poll(state())
        self.mon._first_syslog = False
        stamp = time.strftime("%a %b %d %H:%M:%S %Y")
        self.mon.deco.fetch_syslog = lambda: f"{stamp} daemon.notice netifd: Network device 'br-wan' link is down\n"
        self.mon.poll_syslog()
        self.assertEqual(self.events, [])
        self.mon._apply_state("wan_link", False)
        self.assertTrue(self.mon.values["wan_link"])

    def test_clients_per_node(self):
        class Deco:
            def read(self, path, form, params=None):
                return {"client_list": [{"name": "VFY=", "ip": "10.0.0.9", "mac": "AA-1", "connection_type": "wired",
                                         "down_speed": 5, "up_speed": None}] if params["device_mac"] == "M1" else []}
        self.mon.deco = Deco()
        devs = [{"n": "gora", "mac": "M1", "group_status": "connected"}, {"n": "pokoj", "mac": "M2", "group_status": "lost"}]
        self.mon._read_node_clients(devs, lambda d: d["n"])
        self.assertEqual(list(self.mon.node_clients), ["gora"])
        self.assertEqual((self.mon.node_clients["gora"][0]["band"], self.mon.node_clients["gora"][0]["up"]), ("kabel", 0))


if __name__ == "__main__":
    unittest.main()
