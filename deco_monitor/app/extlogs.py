"""Logi innych urządzeń sieci: router, modem zapasowy, koordynator Zigbee.

Te urządzenia wysyłają syslog do komputera z rsyslogiem, a on przekazuje go tutaj po TCP, linia po linii:
    2026-12-20T20:55:04.504740+01:00 192.168.1.1 script,warning lacze: przelaczam
czyli czas odbioru (ISO 8601), adres urządzenia i treść. Czas jest w linii, więc opóźniona dostawa
(np. po restarcie dodatku) niczego nie zmienia, a linie wysłane drugi raz są pomijane.

Adres decyduje o źródle (`log_sources`), reguły (`log_events`) zamieniają linie na zdarzenia. Hasła
i identyfikatory webhooków są zasłaniane przed zapisem.
"""

from __future__ import annotations

import logging
import re
import socket
import socketserver
import threading
import time
from datetime import datetime

from mqtt_pub import slugify

log = logging.getLogger("extlogs")

PORT = 5514
MAX_LINE = 8192
MAX_LINES_PER_DAY = 50_000  # na źródło; chroni dysk, gdy urządzenie zacznie zalewać logiem
LIVE_S = 120  # starsza linia trafia do historii: bez incydentu i powiadomień
MAX_AGE_S = 366 * 86400
_LINE_RE = re.compile(r"^(\S+) (\d{1,3}(?:\.\d{1,3}){3}) +(.*\S)\s*$")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_MASKS = (
    (re.compile(r"(webhook/)[^\s\"'/?]+", re.I), r"\1***"),
    (re.compile(r"\b(pass(?:word|wd)?|psw|pwd|secret|token|api[_-]?key|authorization)(\"?\s*[=:]\s*\"?)(?:(?:Bearer|Basic) )?[^\s\";,]+",
                re.I), r"\1\2***"),
    (re.compile(r"(?<![\w-])(?=[\w-]*\d)(?=[\w-]*[A-Za-z])[\w-]{32,}(?![\w-])"), "***"),
)


def mask(text: str) -> str:
    """Zasłania hasła, tokeny i ID webhooków (w tym każdy ciąg liter i cyfr od 32 znaków)."""
    for rx, repl in _MASKS:
        text = rx.sub(repl, text)
    return text


def parse_sources(items) -> dict:
    """['192.168.1.1=Router'] -> {adres: (slug, nazwa)}; kilka adresów może mieć tę samą nazwę."""
    out = {}
    for item in items or []:
        ip, _, name = str(item).partition("=")
        name = name.strip()
        if ip.strip() and slugify(name):
            out[ip.strip()] = (slugify(name)[:40], name)
    return out


class Rule:
    def __init__(self, cfg: dict):
        self.source = slugify(cfg["source"])
        self.rx = re.compile(cfg["match"])
        self.event = cfg["event"]
        self.severity = cfg.get("severity") or "info"
        self.text = cfg["text"]

    def apply(self, line: str) -> tuple[str, dict] | None:
        """(treść zdarzenia, grupy nazwane z wyrażenia) albo None."""
        m = self.rx.search(line)
        if not m:
            return None
        data = {k: v for k, v in m.groupdict().items() if v}
        return re.sub(r"\{(\w+)\}", lambda k: data.get(k.group(1), ""), self.text), data


def parse_rules(items) -> list:
    out = []
    for cfg in items or []:
        try:
            out.append(Rule(cfg))
        except (KeyError, re.error) as exc:
            log.error("Pomijam błędną regułę log_events %s: %s", cfg, exc)
    return out


class ExtLogs:
    def __init__(self, store, sources, rules, on_event, clock=time.time):
        self.store = store
        self.sources = parse_sources(sources)
        self.rules = parse_rules(rules)
        self.on_event = on_event  # (typ, treść, waga, czas, dane, z_historii)
        self.last_at: float | None = None  # czas ostatniej przyjętej linii
        self._clock = clock
        self._lock = threading.Lock()
        self._seen: dict = {}  # (źródło, dzień) -> linie już zapisane
        self._unknown: set = set()

    @property
    def names(self) -> dict:
        """slug -> nazwa"""
        return dict(self.sources.values())

    def handle(self, raw: str) -> bool:
        """Jedna linia od nadawcy. True = nowa i zapisana."""
        m = _LINE_RE.match(_CTRL_RE.sub(" ", raw))
        if not m:
            return False
        ip = m.group(2)
        if ip not in self.sources:
            if ip not in self._unknown and len(self._unknown) < 50:
                self._unknown.add(ip)
                log.info("Logi z %s pomijam: adresu nie ma w log_sources", ip)
            return False
        try:
            when = datetime.fromisoformat(m.group(1)).astimezone().replace(tzinfo=None)
        except ValueError:
            return False
        ts, now = when.timestamp(), self._clock()
        if not now - MAX_AGE_S < ts < now + 3600:
            return False
        source, name = self.sources[ip]
        text = mask(m.group(3))
        if not self._save(source, when, f"{when:%Y-%m-%d %H:%M:%S}.{when.microsecond // 1000:03d} {text}"):
            return False
        self.last_at = max(self.last_at or 0, ts)
        for rule in self.rules:
            hit = rule.apply(text) if rule.source == source else None
            if hit:
                self.on_event(rule.event, hit[0], rule.severity, ts, {**hit[1], "source": name}, now - ts > LIVE_S)
                break  # pierwsza pasująca reguła
        return True

    def _save(self, source: str, when: datetime, line: str) -> bool:
        day = f"{when:%Y-%m-%d}"
        with self._lock:
            seen = self._seen.get((source, day))
            if seen is None:
                while len(self._seen) >= 8:  # zwykle: kilka źródeł razy dziś i wczoraj
                    self._seen.pop(next(iter(self._seen)))
                seen = self._seen[(source, day)] = set(self.store.read_log(day, limit=10**9, source=source)["lines"])
            if line in seen or len(seen) > MAX_LINES_PER_DAY:
                return False
            seen.add(line)
            if len(seen) > MAX_LINES_PER_DAY:
                line = f"{line[:23]} Deco Monitor: ponad {MAX_LINES_PER_DAY} linii tego dnia, reszty nie zapisuję"
                log.warning("Log %s: ponad %d linii dnia %s, reszty nie zapisuję", source, MAX_LINES_PER_DAY, day)
            self.store.append_log([(when, line)], source=source)
            return True

    # ------------------------------------------------------------------ odbiór
    def serve(self, allowed: list, port: int = PORT, host: str = "0.0.0.0"):
        """Serwer TCP w tle. Przyjmuje połączenia tylko z adresów `allowed`."""
        ext = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                peer = self.client_address[0]
                if peer not in allowed:
                    log.warning("Logi: odrzucone połączenie z %s (nie ma go w log_from)", peer)
                    return
                log.info("Logi: połączony nadawca %s", peer)
                sock = self.connection
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                if hasattr(socket, "TCP_KEEPIDLE"):  # nadawca zniknął bez pożegnania: wątek kończy się po ok. 10 min
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 300)
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 60)
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 5)
                try:
                    while True:
                        raw = self.rfile.readline(MAX_LINE)
                        if not raw:
                            break
                        try:
                            ext.handle(raw.decode("utf-8", "replace").rstrip("\r\n"))
                        except Exception:
                            log.exception("Logi: błąd linii od %s", peer)
                except OSError as exc:
                    log.debug("Logi: %s: %s", peer, exc)
                log.info("Logi: nadawca %s rozłączony", peer)

        class Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        srv = Server((host, port), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True, name="logi").start()
        log.info("Odbiór logów urządzeń na porcie %d (od: %s)", srv.server_address[1], ", ".join(allowed))
        return srv
