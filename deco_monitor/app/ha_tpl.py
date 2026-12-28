"""Wartości z Home Assistant do mapy: szablony Jinja renderowane przez API Core (jedno zapytanie na raz)."""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request

log = logging.getLogger("ha_tpl")
SEP = "\u241e"  # znak, którego nie ma w wartościach
BAD_RETRY_S = 3600


class HATemplates:
    def __init__(self, url: str = "http://supervisor/core/api/template", token: str | None = None,
                 ttl: float = 20.0):
        self.url = url
        self.token = token or os.environ.get("SUPERVISOR_TOKEN")
        self.ttl = ttl
        self._lock = threading.Lock()
        self._at = 0.0
        self._key: tuple = ()
        self._values: dict = {}
        self._bad: dict = {}  # szablon z błędem -> czas; nie psuje reszty i nie zaśmieca logu

    def _post(self, template: str) -> str:
        req = urllib.request.Request(self.url, data=json.dumps({"template": template}).encode(), headers={
            "Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            return resp.read().decode("utf-8")

    def render(self, templates: list) -> dict:
        """szablon -> tekst albo None (błąd szablonu, HA niedostępny)."""
        if not self.token or not templates:
            return {}
        key = tuple(dict.fromkeys(templates))
        with self._lock:
            now = time.time()
            if key == self._key and now - self._at < self.ttl:
                return self._values
            todo = [t for t in key if now - self._bad.get(t, -BAD_RETRY_S) >= BAD_RETRY_S]
            values: dict = {}
            try:
                parts = self._post(SEP.join(todo)).split(SEP) if todo else []
                if len(parts) != len(todo):
                    raise ValueError("liczba wyników się nie zgadza")
                values = {t: p.strip() for t, p in zip(todo, parts)}
            except (urllib.error.HTTPError, ValueError):  # któryś szablon ma błąd: każdy osobno
                for t in todo:
                    try:
                        values[t] = self._post(t).strip()
                        self._bad.pop(t, None)
                    except urllib.error.HTTPError as exc:
                        self._bad[t] = now
                        log.warning("Szablon map_details nie działa (HTTP %s): %s", exc.code, t[:120])
                    except OSError as exc:
                        log.debug("Szablony HA: %s", exc)
                        break
            except OSError as exc:  # HA się restartuje: mapa bez tych wartości
                log.debug("Szablony HA: %s", exc)
            self._key, self._at, self._values = key, now, values
            return values
