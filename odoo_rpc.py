"""
Cliente JSON-RPC liviano para Odoo 17 (solo necesita `requests`).
Mantiene la sesión por cookie, igual que el navegador.
"""

import json
import logging

import requests

log = logging.getLogger(__name__)


class OdooRPC:
    """
    Cliente JSON-RPC liviano para Odoo.
    Usa requests.Session para reutilizar la conexión y mantener cookies de sesión.
    """

    def __init__(self, url: str, db: str, user: str, password: str):
        self.url      = url
        self.db       = db
        self.user     = user
        self.password = password
        self._http    = requests.Session()
        self._http.headers.update({"Content-Type": "application/json"})
        self.uid      = None
        self._req_id  = 0

    def _call(self, endpoint: str, params: dict) -> object:
        self._req_id += 1
        payload = {
            "jsonrpc": "2.0",
            "method":  "call",
            "id":      self._req_id,
            "params":  params,
        }
        log.debug("-> POST %s  %s", endpoint, json.dumps(params, default=str)[:300])
        resp = self._http.post(f"{self.url}{endpoint}", json=payload, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        if "error" in data:
            err   = data["error"]
            debug = ""
            if isinstance(err, dict):
                d = err.get("data", {})
                if isinstance(d, dict):
                    debug = d.get("message", "") or d.get("debug", "")[-500:]
            raise RuntimeError(debug or str(err))
        log.debug("<- %s", str(data.get("result", ""))[:200])
        # Odoo omite "result" cuando el método devuelve None (p. ej. try_cash_in_out).
        return data.get("result")

    def authenticate(self) -> int:
        result = self._call("/web/session/authenticate", {
            "db":       self.db,
            "login":    self.user,
            "password": self.password,
        })
        self.uid = result.get("uid") if isinstance(result, dict) else None
        if not self.uid:
            raise RuntimeError("Usuario o contraseña incorrectos.")
        log.info("Conectado como uid=%d  (%s)", self.uid, self.user)
        return self.uid

    def execute(self, model: str, method: str, args: list, kwargs: dict = None) -> object:
        return self._call("/web/dataset/call_kw", {
            "model":  model,
            "method": method,
            "args":   args,
            "kwargs": kwargs or {},
        })

    def search_read(self, model: str, domain: list, fields: list, **kw) -> list[dict]:
        return self.execute(model, "search_read", [domain], {"fields": fields, **kw})

    def read(self, model: str, ids: list, fields: list) -> list[dict]:
        return self.execute(model, "read", [ids], {"fields": fields})

    def version_info(self) -> dict:
        """Versión del servidor Odoo (no requiere permisos especiales)."""
        return self._call("/web/webclient/version_info", {})
