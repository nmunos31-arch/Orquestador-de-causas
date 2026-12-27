"""Servidor local de la oficina (solo biblioteca estándar).

Uso:
    python -m gestion_causas.oficina_servidor [--puerto 8765] [--no-abrir]

Escucha solo en 127.0.0.1 (no es accesible desde otra máquina). Las
acciones (POST) exigen un token aleatorio que se genera al arrancar y va
inyectado en la página, para que otro sitio abierto en el navegador no
pueda disparar un cierre por su cuenta.
"""

from __future__ import annotations

import argparse
import json
import secrets
import webbrowser
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import oficina as oficina_mod

RUTA_HTML = Path(__file__).parent / "oficina.html"
PUERTO_DEFAULT = 8765
_MARCADOR_TOKEN = "__TOKEN_OFICINA__"


def crear_manejador(token: str, rutas: dict | None = None, leer_estado=None):
    """Devuelve la clase manejadora con el token y las rutas de registro
    fijadas (los tests pasan rutas en tmp_path)."""
    rutas = rutas or {}

    def _estado() -> dict:
        if leer_estado is not None:
            return leer_estado()
        return oficina_mod.estado_oficina(
            date.today(),
            **{k: v for k, v in rutas.items() if k in (
                "ruta_ultima_corrida", "ruta_causas", "ruta_pedidos", "ruta_seguimiento"
            )},
        )

    class Manejador(BaseHTTPRequestHandler):
        def log_message(self, formato, *args):  # silencioso: no ensuciar la consola
            pass

        def _responder(self, codigo: int, cuerpo: bytes, tipo: str) -> None:
            self.send_response(codigo)
            self.send_header("Content-Type", tipo)
            self.send_header("Content-Length", str(len(cuerpo)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(cuerpo)

        def _json(self, codigo: int, datos: dict) -> None:
            self._responder(codigo, json.dumps(datos, ensure_ascii=False, default=str).encode("utf-8"),
                            "application/json; charset=utf-8")

        def do_GET(self):
            if self.path in ("/", "/index.html"):
                html = RUTA_HTML.read_text(encoding="utf-8").replace(_MARCADOR_TOKEN, token)
                self._responder(200, html.encode("utf-8"), "text/html; charset=utf-8")
            elif self.path == "/api/estado":
                try:
                    self._json(200, _estado())
                except Exception as e:
                    self._json(500, {"error": f"{type(e).__name__}: {e}"})
            else:
                self._json(404, {"error": "No encontrado"})

        def do_POST(self):
            if self.headers.get("X-Token-Oficina") != token:
                self._json(403, {"error": "Token inválido"})
                return
            try:
                largo = int(self.headers.get("Content-Length") or 0)
                cuerpo = json.loads(self.rfile.read(largo) or b"{}")
            except ValueError:
                self._json(400, {"error": "JSON inválido"})
                return
            try:
                if self.path == "/api/confirmar-cierre":
                    kwargs = {"ruta_causas": rutas["ruta_causas"]} if "ruta_causas" in rutas else {}
                    oficina_mod.confirmar_cierre(str(cuerpo.get("rit", "")), **kwargs)
                elif self.path == "/api/cerrar-pedido":
                    kwargs = {"ruta_pedidos": rutas["ruta_pedidos"]} if "ruta_pedidos" in rutas else {}
                    oficina_mod.cerrar_pedido_manual(str(cuerpo.get("thread_id", "")), **kwargs)
                elif self.path == "/api/responder-audiencia":
                    kwargs = {"ruta_causas": rutas["ruta_causas"]} if "ruta_causas" in rutas else {}
                    oficina_mod.responder_audiencia(
                        str(cuerpo.get("rit", "")), str(cuerpo.get("resultado", "")),
                        fecha=cuerpo.get("fecha") or None, nueva_fecha=cuerpo.get("nueva_fecha") or None,
                        nota=str(cuerpo.get("nota", "")), **kwargs,
                    )
                elif self.path == "/api/responder-causa":
                    kwargs = {k: rutas[k] for k in ("ruta_causas", "ruta_pedidos") if k in rutas}
                    oficina_mod.responder_causa(
                        str(cuerpo.get("rit", "")), str(cuerpo.get("respuesta", "")),
                        nota=str(cuerpo.get("nota", "")), **kwargs,
                    )
                elif self.path == "/api/resolver-insistencia":
                    kwargs = {"ruta_seguimiento": rutas["ruta_seguimiento"]} if "ruta_seguimiento" in rutas else {}
                    oficina_mod.resolver_insistencia(
                        str(cuerpo.get("thread_id", "")), str(cuerpo.get("accion", "")),
                        dias=int(cuerpo.get("dias") or oficina_mod.DIAS_POSPONER_DEFAULT), **kwargs,
                    )
                else:
                    self._json(404, {"error": "No encontrado"})
                    return
            except oficina_mod.DecisionInvalida as e:
                self._json(409, {"error": str(e)})
                return
            except Exception as e:
                self._json(500, {"error": f"{type(e).__name__}: {e}"})
                return
            self._json(200, {"ok": True, "estado": _estado()})

    return Manejador


def crear_servidor(puerto: int = PUERTO_DEFAULT, token: str | None = None, rutas: dict | None = None,
                   leer_estado=None):
    token = token or secrets.token_urlsafe(24)
    return ThreadingHTTPServer(("127.0.0.1", puerto), crear_manejador(token, rutas, leer_estado)), token


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Oficina de gestión de causas (servidor local)")
    parser.add_argument("--puerto", type=int, default=PUERTO_DEFAULT)
    parser.add_argument("--no-abrir", action="store_true", help="No abrir el navegador automáticamente")
    args = parser.parse_args(argv)

    servidor, _ = crear_servidor(args.puerto)
    url = f"http://127.0.0.1:{args.puerto}/"
    print(f"Oficina abierta en {url}  (Ctrl+C para cerrar)")
    if not args.no_abrir:
        webbrowser.open(url)
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        servidor.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
