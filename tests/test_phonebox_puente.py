"""Tests del puente oficina -> PhoneBox. Todos los datos son inventados."""

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from gestion_causas import oficina
from gestion_causas import phonebox_puente as puente_mod
from gestion_causas import registro as registro_mod

HOY = date(2026, 12, 9)
LIMITE = 64 * 1024


@pytest.fixture(autouse=True)
def sin_registros_reales(monkeypatch):
    """Ningún test puede llegar a leer los registros del proyecto."""
    def prohibido():
        raise AssertionError("un test intentó leer los registros reales")

    monkeypatch.setattr(puente_mod, "_leer_oficina", prohibido)


@pytest.fixture(autouse=True)
def equipo_aislado(monkeypatch, tmp_path_factory):
    """Temporal propio y puerto de instancia efímero: un test no borra ni
    bloquea nada de un puente real."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path_factory.mktemp("sistema")))
    monkeypatch.setattr(puente_mod, "PUERTO_INSTANCIA", 0)


class Falso:
    """PhoneBox de mentira: servidor HTTP real en un puerto efímero."""

    def __init__(self):
        self.peticiones = []  # (ruta, content_type, cuerpo en bytes)
        self.codigo = {}  # prefijo de ruta -> código de respuesta
        self.destino_redireccion = None
        falso = self

        class Manejador(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                falso.peticiones.append((self.path, None, b""))
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_POST(self):
                cuerpo = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                falso.peticiones.append((self.path, self.headers.get("Content-Type"), cuerpo))
                codigo = next((c for p, c in falso.codigo.items() if self.path.startswith(p)), 200)
                self.send_response(codigo)
                if falso.destino_redireccion:
                    self.send_header("Location", falso.destino_redireccion)
                self.send_header("Content-Length", "0")
                self.end_headers()

        self.servidor = ThreadingHTTPServer(("127.0.0.1", 0), Manejador)
        self.url = f"http://127.0.0.1:{self.servidor.server_address[1]}"
        threading.Thread(target=self.servidor.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def empujes(self):
        return [json.loads(c) for r, _, c in self.peticiones if r.startswith("/api/push/")]

    def avisos(self):
        return [json.loads(c) for r, _, c in self.peticiones if r == "/api/notify"]

    def cerrar(self):
        self.servidor.shutdown()
        self.servidor.server_close()


@pytest.fixture
def falso():
    f = Falso()
    yield f
    f.cerrar()


def _decision(tipo="pedido", rit="O-1-2026", thread_id="hilo-a", urgencia="alta", accionable=True, **extra):
    return {"tipo": tipo, "rit": rit, "thread_id": thread_id, "urgencia": urgencia, "accionable": accionable,
            "caratula": "Persona Ficticia con Empresa Inventada", "que": "texto libre", **extra}


def _estado(decisiones=(), audiencias=()):
    return {
        "hoy": HOY.isoformat(),
        "corrida": {"fecha_hoy": HOY.isoformat(), "corrida": "manana", "generado_en": "2026-12-09T09:05:00"},
        "personajes": [{"clave": p["clave"], "nombre": p["nombre"], "estado": "ok", "pendientes": 0}
                       for p in oficina.PERSONAJES],
        "decisiones": list(decisiones),
        "audiencias": list(audiencias),
    }


class Fuente:
    """`leer_estado` controlable: un dict, o una excepción a lanzar."""

    def __init__(self, estado):
        self.estado = estado

    def __call__(self):
        if isinstance(self.estado, BaseException):
            raise self.estado
        return self.estado


def _puente(falso_o_url, fuente, **kwargs):
    url = falso_o_url if isinstance(falso_o_url, str) else falso_o_url.url
    lineas = []
    p = puente_mod.Puente(puente_mod.Cliente(url, timeout=5), fuente, anotar=lineas.append, **kwargs)
    return p, lineas


class TestResumen:
    def test_forma_del_contrato(self):
        cuerpo = puente_mod.resumen(_estado(
            [_decision("cierre")], [{"rit": "O-2-2026", "fecha": "2026-12-30", "tipo": "Juicio", "caratula": "x"}]
        ))
        assert set(cuerpo) == {"v", "hoy", "corrida", "error", "personajes", "decisiones", "audiencias"}
        assert cuerpo["v"] == 1 and cuerpo["error"] is None and cuerpo["hoy"] == "2026-12-09"
        assert cuerpo["corrida"] == {"generado_en": "2026-12-09T09:05:00", "turno": "manana"}
        assert [p["clave"] for p in cuerpo["personajes"]] == [p["clave"] for p in oficina.PERSONAJES]
        assert set(cuerpo["personajes"][0]) == {"clave", "nombre", "estado", "pendientes"}
        assert cuerpo["decisiones"] == {"total": 1, "accionables": 1, "items": [
            {"rit": "O-1-2026", "tipo": "cierre", "texto": "Confirmar cierre", "urgencia": "alta"}]}
        assert cuerpo["audiencias"] == {"total": 1, "items": [
            {"rit": "O-2-2026", "fecha": "2026-12-30", "tipo": "Juicio"}]}

    def test_no_modifica_el_estado_recibido(self):
        estado = _estado([_decision()])
        copia = json.loads(json.dumps(estado))
        puente_mod.resumen(estado)
        assert estado == copia

    def test_sin_corrida(self):
        estado = _estado()
        estado["corrida"] = None
        assert puente_mod.resumen(estado)["corrida"] is None

    def test_con_nombres_agrega_caratula(self):
        estado = _estado([_decision()], [{"rit": "O-2-2026", "fecha": "2026-12-30", "tipo": "Única",
                                          "caratula": "Otra Ficticia"}])
        cuerpo = puente_mod.resumen(estado, con_nombres=True)
        assert cuerpo["decisiones"]["items"][0]["caratula"] == "Persona Ficticia con Empresa Inventada"
        assert cuerpo["audiencias"]["items"][0]["caratula"] == "Otra Ficticia"

    def test_informativa_es_info_con_texto_fijo(self):
        item = puente_mod.resumen(_estado([_decision(None, accionable=False, urgencia="rara")]))["decisiones"]["items"][0]
        assert item["tipo"] == "info" and item["urgencia"] == "media"
        assert item["texto"] == puente_mod.TEXTOS["info"]

    @pytest.mark.parametrize("valor,esperado", [
        ("O-1-2026", "O-1-2026"), ("m-1-2026", "M-1-2026"), ("RIT-12-2025", "RIT-12-2025"),
        ("Fulana Inventada", ""), ("O-1-2026 Fulana", ""), ("", ""), (None, ""), ("1234", ""),
        ("O-1234567890-2026", ""), ("O-1-2026\nx", ""),
    ])
    def test_rit_validado(self, valor, esperado):
        assert puente_mod.resumen(_estado([_decision(rit=valor)]))["decisiones"]["items"][0]["rit"] == esperado

    @pytest.mark.parametrize("valor,esperado", [
        ("Juicio", "Juicio"), ("Única", "Única"), ("unica", "Única"), ("Preparatoria", "Preparatoria"),
        ("Audiencia de juicio", "Juicio"), ("Ambiguo", "Audiencia"), ("", "Audiencia"), (None, "Audiencia"),
        ("Fulana Inventada", "Audiencia"),
    ])
    def test_tipo_de_audiencia_de_lista_cerrada(self, valor, esperado):
        cuerpo = puente_mod.resumen(_estado(audiencias=[{"rit": "O-1-2026", "fecha": "2026-12-30", "tipo": valor}]))
        assert cuerpo["audiencias"]["items"][0]["tipo"] == esperado

    def test_audiencias_desde_hoy_y_por_fecha(self):
        fechas = ["2026-12-30", "2026-12-08", "2026-12-09", "no es fecha", "2026-12-10"]
        cuerpo = puente_mod.resumen(_estado(audiencias=[{"rit": "O-1-2026", "fecha": f, "tipo": "Juicio"} for f in fechas]))
        assert [a["fecha"] for a in cuerpo["audiencias"]["items"]] == ["2026-12-09", "2026-12-10", "2026-12-30"]
        assert cuerpo["audiencias"]["total"] == 3

    def test_recorta_conservando_totales_y_prioridad(self):
        decisiones = [_decision(None, accionable=False, urgencia="alta") for _ in range(50)]
        decisiones += [_decision("novedad", urgencia="baja") for _ in range(40)]
        decisiones += [_decision("cierre", urgencia="alta")]
        audiencias = [{"rit": "O-1-2026", "fecha": (HOY + timedelta(days=i)).isoformat(), "tipo": "Juicio"}
                      for i in range(60)]
        cuerpo = puente_mod.resumen(_estado(decisiones, audiencias))
        d = cuerpo["decisiones"]
        assert (d["total"], d["accionables"], len(d["items"])) == (91, 41, 30)
        assert d["items"][0]["tipo"] == "cierre"
        assert all(i["tipo"] == "novedad" for i in d["items"][1:])
        assert cuerpo["audiencias"]["total"] == 60 and len(cuerpo["audiencias"]["items"]) == 20

    @pytest.mark.parametrize("relleno", ["x", "😀", '"', "\\", "\x00", "\ud800"])
    def test_siempre_menos_de_64_kb(self, relleno):
        largo = relleno * 100_000
        estado = _estado(
            [_decision(largo, rit=largo, urgencia=largo, caratula=largo, thread_id=largo) for _ in range(200)],
            [{"rit": largo, "fecha": "2026-12-30", "tipo": largo, "caratula": largo} for _ in range(200)],
        )
        estado["corrida"] = {"corrida": largo, "generado_en": largo}
        estado["personajes"] = [{"clave": p["clave"], "nombre": largo, "estado": largo, "pendientes": largo}
                                for p in oficina.PERSONAJES]
        for con_nombres in (False, True):
            datos = puente_mod.serializar(puente_mod.resumen(estado, con_nombres=con_nombres))
            assert len(datos) < LIMITE
            json.loads(datos.decode("utf-8"))


class TestCliente:
    @pytest.mark.parametrize("url", ["http://127.0.0.1:8770", "http://localhost:8770/", "http://127.0.0.1"])
    def test_acepta_loopback(self, url):
        puente_mod.validar_url(url)

    @pytest.mark.parametrize("url", [
        "https://127.0.0.1:8770", "http://192.168.1.5:8770", "http://ejemplo.invalid", "http://127.0.0.1.ejemplo.invalid",
        "http://127.0.0.1@ejemplo.invalid", "http://u:p@127.0.0.1:8770", "127.0.0.1:8770", "file:///tmp/x",
        "http://127.0.0.1:puerto", "http://127.0.0.1:8770/?a=1", "http://127.0.0.1:8770/otra", "", "http://[::1]:8770",
    ])
    def test_rechaza_lo_demas(self, url):
        with pytest.raises(ValueError, match="loopback|URL"):
            puente_mod.validar_url(url)

    def test_empuja_con_ttl_y_json(self, falso):
        puente_mod.Cliente(falso.url).empujar({"v": 1, "texto": "gestión"})
        (ruta, tipo, cuerpo), = falso.peticiones
        assert ruta == "/api/push/oficina?ttl=300" and tipo == "application/json"
        assert json.loads(cuerpo.decode("utf-8")) == {"v": 1, "texto": "gestión"}

    def test_ignora_los_proxies_del_entorno(self, falso, monkeypatch):
        for nombre in ("http_proxy", "HTTP_PROXY", "all_proxy"):
            monkeypatch.setenv(nombre, "http://proxy.invalid:9")
        monkeypatch.delenv("no_proxy", raising=False)
        monkeypatch.delenv("NO_PROXY", raising=False)
        puente_mod.Cliente(falso.url).empujar({})
        assert len(falso.peticiones) == 1

    @pytest.mark.parametrize("codigo", [301, 302, 303, 307, 308])
    def test_no_sigue_redirecciones(self, falso, codigo):
        falso.codigo = {"/api/push/": codigo}
        falso.destino_redireccion = falso.url + "/otro"
        with pytest.raises(Exception):
            puente_mod.Cliente(falso.url).empujar({})
        assert len(falso.peticiones) == 1


class TestAvisos:
    def test_la_linea_base_no_avisa_y_empuja_cada_ciclo(self, falso):
        p, _ = _puente(falso, Fuente(_estado([_decision()])))
        assert p.ciclo() and p.ciclo()
        assert len(falso.empujes()) == 2 and falso.avisos() == []

    def test_decision_nueva_avisa_una_sola_vez(self, falso):
        fuente = Fuente(_estado())
        p, _ = _puente(falso, fuente)
        p.ciclo()
        fuente.estado = _estado([_decision("cierre")])
        p.ciclo()
        p.ciclo()
        (aviso,) = falso.avisos()
        assert set(aviso) == {"title", "text", "level"}
        assert "O-1-2026" in aviso["text"] and "Ficticia" not in json.dumps(aviso)

    def test_varias_nuevas_un_solo_aviso(self, falso):
        fuente = Fuente(_estado())
        p, _ = _puente(falso, fuente)
        p.ciclo()
        fuente.estado = _estado([_decision(thread_id="a"), _decision(thread_id="b"), _decision("cierre", "O-2-2026")])
        p.ciclo()
        (aviso,) = falso.avisos()
        assert "3" in aviso["text"] and "O-1-2026" in aviso["text"] and "O-2-2026" in aviso["text"]
        assert "hilo" not in json.dumps(aviso)

    def test_dos_pedidos_del_mismo_rit_son_dos_decisiones(self, falso):
        fuente = Fuente(_estado([_decision(thread_id="a")]))
        p, _ = _puente(falso, fuente)
        p.ciclo()
        fuente.estado = _estado([_decision(thread_id="a"), _decision(thread_id="b")])
        p.ciclo()
        assert len(falso.avisos()) == 1

    def test_las_informativas_no_avisan(self, falso):
        fuente = Fuente(_estado())
        p, _ = _puente(falso, fuente)
        p.ciclo()
        fuente.estado = _estado([_decision(None, accionable=False)])
        p.ciclo()
        assert falso.avisos() == []

    def test_si_se_resuelve_y_reaparece_vuelve_a_avisar(self, falso):
        fuente = Fuente(_estado())
        p, _ = _puente(falso, fuente)
        p.ciclo()
        for decisiones in ([_decision()], [], [_decision()]):
            fuente.estado = _estado(decisiones)
            p.ciclo()
        assert len(falso.avisos()) == 2

    def test_si_falla_el_aviso_se_reintenta(self, falso):
        fuente = Fuente(_estado())
        p, _ = _puente(falso, fuente)
        p.ciclo()
        fuente.estado = _estado([_decision()])
        falso.codigo = {"/api/notify": 500}
        assert p.ciclo()  # el empuje sí llegó
        falso.codigo = {}
        p.ciclo()
        p.ciclo()
        assert len(falso.avisos()) == 2  # el fallido y el reintento

    def test_una_lectura_fallida_no_altera_lo_conocido(self, falso):
        fuente = Fuente(_estado([_decision()]))
        p, _ = _puente(falso, fuente)
        p.ciclo()
        fuente.estado = ValueError("a medias")
        p.ciclo()
        fuente.estado = _estado([_decision()])
        p.ciclo()
        assert falso.avisos() == []

    def test_si_la_primera_lectura_falla_la_base_se_toma_despues(self, falso):
        fuente = Fuente(ValueError("a medias"))
        p, _ = _puente(falso, fuente)
        p.ciclo()
        fuente.estado = _estado([_decision()])
        p.ciclo()
        assert falso.avisos() == []

    def test_sin_avisos(self, falso):
        fuente = Fuente(_estado())
        p, _ = _puente(falso, fuente, avisar=False)
        p.ciclo()
        fuente.estado = _estado([_decision()])
        p.ciclo()
        assert falso.avisos() == []


class TestRobustez:
    def test_error_de_lectura_empuja_cuerpo_generico_y_anota_una_vez(self, falso):
        fuente = Fuente(RuntimeError("Fulana Inventada"))
        p, lineas = _puente(falso, fuente)
        for _ in range(3):
            p.ciclo()
        cuerpo = falso.empujes()[-1]
        assert cuerpo["error"] == "No se pudo leer la oficina" and cuerpo["personajes"] == []
        assert cuerpo["decisiones"] == {"total": 0, "accionables": 0, "items": []}
        assert "Fulana" not in json.dumps(falso.empujes()) and "Fulana" not in "".join(lineas)
        assert len(lineas) == 1
        fuente.estado = _estado()
        p.ciclo()
        p.ciclo()
        assert len(lineas) == 2

    def test_un_estado_con_forma_inesperada_no_bota_el_ciclo(self, falso):
        p, _ = _puente(falso, Fuente({"decisiones": 5}))
        p.ciclo()
        assert falso.empujes()[0]["error"] == "No se pudo leer la oficina"

    def test_phonebox_apagado_anota_una_sola_vez_y_sigue(self, falso):
        url = falso.url
        falso.cerrar()
        p, lineas = _puente(url, Fuente(_estado()))
        assert not p.ciclo() and not p.ciclo()
        assert len(lineas) == 1

    def test_registro_corrupto_no_se_modifica(self, falso, tmp_path):
        causas = tmp_path / "causas.json"
        causas.write_bytes(b'{"O-1-2026": {"rit": ')

        def leer():
            return oficina.estado_oficina(
                HOY, ruta_causas=causas, ruta_pedidos=tmp_path / "p.json",
                ruta_seguimiento=tmp_path / "s.json", ruta_ultima_corrida=tmp_path / "c.json",
            )

        p, _ = _puente(falso, leer)
        p.ciclo()
        assert falso.empujes()[0]["error"] == "No se pudo leer la oficina"
        assert causas.read_bytes() == b'{"O-1-2026": {"rit": '
        assert [f.name for f in tmp_path.iterdir()] == ["causas.json"]

    def test_bucle_sale_limpio_con_ctrl_c(self, falso):
        esperas = []

        def esperar(segundos):
            esperas.append(segundos)
            if len(esperas) == 3:
                raise KeyboardInterrupt

        p, _ = _puente(falso, Fuente(RuntimeError()))
        assert p.correr(60, esperar=esperar) == 0
        assert esperas == [60, 60, 60] and len(falso.empujes()) == 3

    def test_anotar_no_falla_en_consola_sin_utf8(self, monkeypatch):
        crudo = io.BytesIO()
        monkeypatch.setattr("sys.stdout", io.TextIOWrapper(crudo, encoding="ascii"))
        puente_mod._anotar("gestión → ok")
        assert b"gesti" in crudo.getvalue()
        monkeypatch.setattr("sys.stdout", None)
        puente_mod._anotar("sin consola")


def test_privacidad_nada_sensible_sale_del_equipo(falso, tmp_path):
    """Centinelas en todos los campos de texto de los registros y la corrida."""
    s = "CENTINELA"
    causas, pedidos, seguimiento, corrida, mapa = (
        tmp_path / n for n in ("causas.json", "pedidos.json", "seg.json", "corrida.json", "mapa.json"))

    def leer():
        return oficina.estado_oficina(
            HOY, ruta_causas=causas, ruta_pedidos=pedidos, ruta_seguimiento=seguimiento, ruta_ultima_corrida=corrida)

    p, _ = _puente(falso, leer)
    p.ciclo()  # línea base vacía, para que lo que sigue dispare avisos

    sensibles = {
        "empresa": f"{s} empresa", "demandante": f"{s} demandante", "trabajador_demandado": f"{s} trabajador",
        "thread_id": f"{s}-hilo", "message_id": f"{s}-msg", "carpeta": f"/{s}/carpeta", "ceco": f"{s} ceco",
        "monto": f"{s} 987654321", "campos_faltantes": [f"{s} campo"], "nota": f"{s} nota",
    }
    registro_mod.registrar_causa("O-1-2026", {**sensibles, "estado_acuerdo": "pago_recibido_pendiente_confirmar"},
                                 ruta=causas)
    registro_mod.registrar_causa("O-2-2026", {
        **sensibles, "audiencia_seguimiento": {"fecha": "2026-12-01", "tipo": "Juicio"},
        "audiencia_resultados": [{"fecha": "2026-11-01", "resultado": f"{s} resultado", "nota": f"{s} nota"}],
    }, ruta=causas)
    registro_mod.registrar_causa("O-3-2026", {**sensibles, "fecha_audiencia": "2026-12-20"}, ruta=causas)
    registro_mod.registrar_causa("O-4-2026", {**sensibles, "novedades": [
        {"fecha": "2026-11-01", "respuesta": f"{s} respuesta", "nota": f"{s} nota"}]}, ruta=causas)
    registro_mod.registrar_causa(f"{s} rit libre", {
        **sensibles, "fecha_audiencia": "2026-12-21", "estado_acuerdo": "pago_recibido_pendiente_confirmar"},
        ruta=causas)
    pedido = {"destinatario": f"{s}@ejemplo.invalid", "items_pedidos": [f"{s} item"], "label_id": f"{s}-label",
              "fecha_envio": "2026-11-20", "message_id": f"{s}-msg", "nota": f"{s} nota"}
    registro_mod.registrar_pedido(f"{s}-hilo-1", {**pedido, "rit": "O-3-2026", "estado": "gestion_manual",
                                                  "tipo": f"{s} tipo"}, ruta=pedidos)
    registro_mod.registrar_pedido(f"{s}-hilo-2", {**pedido, "rit": "O-4-2026", "estado": "esperando",
                                                  "tipo": "documentos"}, ruta=pedidos)
    registro_mod.registrar_pedido(f"{s}-hilo-3", {**pedido, "rit": f"{s} otro rit", "estado": "gestion_manual",
                                                  "thread_id": f"{s}-hilo-3"}, ruta=pedidos)
    registro_mod.sincronizar_avisos(f"{s}-hilo-2", [], "documentos", "O-4-2026",
                                    {"fecha": "2026-12-01", "draft_id": f"{s}-draft"}, ruta=seguimiento)
    mapa.write_text(json.dumps({"rit_a_audiencia": {"O-3-2026": {
        "fecha": "2026-12-20", "tipo": f"{s} tipo", "resumen": f"{s} resumen"}}}), encoding="utf-8")
    fases = []
    for personaje in oficina.PERSONAJES:
        fases.append({
            "fase": personaje["clave"], "error": f"{s} excepción", "titular": f"{s} titular",
            "resultado": f"{s} resultado", "metricas": [{"etiqueta": f"{s} etiqueta", "valor": f"{s} valor"}],
            "items": [{"detalle": f"{s} detalle"}], "notas": [{"tipo": f"{s}", "detalle": f"{s} nota"}],
            "acciones": [{"rit": f"{s} rit", "que": f"{s} que", "urgencia": f"{s} urgencia"}],
        })
    corrida.write_text(json.dumps({
        "fecha_hoy": f"{s} fecha", "corrida": f"{s} turno", "generado_en": f"{s} generado", "fases": fases,
        "mapa_audiencias_ruta": str(mapa),
        "borradores_pendientes": [{"rit": "O-1-2026", "empresa": f"{s} empresa", "demandante": f"{s} demandante"}],
    }), encoding="utf-8")

    p.ciclo()
    causas.write_text(f'{{"{s}": ', encoding="utf-8")  # y el camino de error
    p.ciclo()

    bueno, malo = falso.empujes()[1:]
    assert bueno["error"] is None and malo["error"] == "No se pudo leer la oficina"
    # Los datos sembrados sí llegaron al resumen; si no, el test no probaría nada.
    assert {d["tipo"] for d in bueno["decisiones"]["items"]} == {
        "cierre", "pedido", "insistencia", "audiencia", "novedad", "info"}
    assert bueno["audiencias"]["items"] and len(falso.avisos()) == 1
    enviado = b"".join(r.encode() + c for r, _, c in falso.peticiones).decode("utf-8").lower()
    for centinela in (s.lower(), "987654321", "ejemplo.invalid", "caratula"):
        assert centinela not in enviado


class TestInstantanea:
    @pytest.fixture
    def rutas(self, tmp_path, monkeypatch):
        originales = tmp_path / "originales"
        temporales = tmp_path / "temporales"
        originales.mkdir()
        temporales.mkdir()
        monkeypatch.setattr(tempfile, "tempdir", str(temporales))
        monkeypatch.setattr(puente_mod, "_cache_sin_lock", {})
        r = {
            "ruta_causas": originales / "causas.json", "ruta_pedidos": originales / "pedidos.json",
            "ruta_seguimiento": originales / "seg.json", "ruta_ultima_corrida": originales / "corrida.json",
        }
        registro_mod.registrar_causa("O-1-2026", {
            "empresa": "Inventada", "demandante": "Ficticia", "fecha_audiencia": "2026-12-15",
        }, ruta=r["ruta_causas"])
        registro_mod.registrar_pedido("hilo-1", {
            "rit": "O-1-2026", "tipo": "documentos", "estado": "esperando", "fecha_envio": "2026-11-20",
        }, ruta=r["ruta_pedidos"])
        registro_mod.sincronizar_avisos(
            "hilo-1", [], "documentos", "O-1-2026", {"fecha": "2026-12-01"}, ruta=r["ruta_seguimiento"])
        mapa = originales / "mapa.json"
        mapa.write_text(json.dumps({"rit_a_audiencia": {"O-1-2026": {"fecha": "2026-12-20", "tipo": "Única"}}}),
                        encoding="utf-8")
        r["ruta_ultima_corrida"].write_text(json.dumps({
            "fecha_hoy": "2026-12-09", "corrida": "resto", "generado_en": "2026-12-09T15:00:00",
            "fases": [{"fase": "smu", "error": "x"}], "mapa_audiencias_ruta": str(mapa),
        }), encoding="utf-8")
        return r

    @staticmethod
    def _sobrantes(tmp_path):
        return list((tmp_path / "temporales").iterdir()) + list(tmp_path.rglob("*.lock"))

    @staticmethod
    def _contenido(tmp_path):
        return {f.name: f.read_bytes() for f in (tmp_path / "originales").iterdir()}

    def test_igual_que_leer_directo_y_sin_restos(self, rutas, tmp_path):
        antes = self._contenido(tmp_path)
        directo = oficina.estado_oficina(HOY, **rutas)
        copia = puente_mod.leer_instantanea(HOY, **rutas)
        assert copia == directo
        assert directo["audiencias"][0]["fecha"] == "2026-12-20"  # el mapa se usó
        assert puente_mod.resumen(copia)["corrida"]["turno"] == "resto"
        assert self._contenido(tmp_path) == antes and self._sobrantes(tmp_path) == []

    def test_la_oficina_solo_abre_las_copias(self, rutas, tmp_path, monkeypatch):
        abiertos = []
        abrir = io.open

        def espia(archivo, *args, **kwargs):
            abiertos.append(str(archivo))
            return abrir(archivo, *args, **kwargs)

        real = oficina.estado_oficina

        def vigilado(*args, **kwargs):
            with monkeypatch.context() as m:
                m.setattr(io, "open", espia)
                m.setattr("builtins.open", espia)
                return real(*args, **kwargs)

        monkeypatch.setattr(puente_mod.oficina_mod, "estado_oficina", vigilado)
        puente_mod.leer_instantanea(HOY, **rutas)
        assert any("mapa.json" in a for a in abiertos)
        prohibidos = (str(tmp_path / "originales"), str(registro_mod.RUTA_REGISTRO_CAUSAS.parent / "registro_"),
                      str(oficina.RUTA_ULTIMA_CORRIDA), "_audiencias_corrida")
        assert not [a for a in abiertos if a.startswith(prohibidos) or "_audiencias_corrida" in a]

    def test_un_lock_a_la_vez_y_solo_de_los_registros(self, rutas, monkeypatch):
        real = registro_mod._lock
        tomados, historia = [], []

        @contextmanager
        def contado(ruta):
            assert tomados == [], "dos locks a la vez"
            with real(ruta):
                tomados.append(ruta)
                historia.append(ruta)
                try:
                    yield
                finally:
                    tomados.pop()

        monkeypatch.setattr(registro_mod, "_lock", contado)
        puente_mod.leer_instantanea(HOY, **rutas)
        assert historia == [rutas["ruta_causas"], rutas["ruta_pedidos"], rutas["ruta_seguimiento"]]

    def test_sin_registro_de_causas_sale_el_cuerpo_de_error(self, rutas, falso, tmp_path, monkeypatch):
        monkeypatch.setattr(registro_mod, "_lock", lambda ruta: pytest.fail(f"lock de {ruta}"))
        for ruta in rutas.values():
            ruta.unlink()
        p, _ = _puente(falso, lambda: puente_mod.leer_instantanea(HOY, **rutas))
        p.ciclo()
        assert falso.empujes()[0]["error"] == "No se pudo leer la oficina"
        assert list((tmp_path / "originales").glob("*")) == [tmp_path / "originales" / "mapa.json"]
        assert self._sobrantes(tmp_path) == []

    def test_pedidos_y_seguimiento_ausentes_son_validos(self, rutas, tmp_path):
        for nombre in ("ruta_pedidos", "ruta_seguimiento", "ruta_ultima_corrida"):
            rutas[nombre].unlink()
        estado = puente_mod.leer_instantanea(HOY, **rutas)
        assert puente_mod.resumen(estado)["error"] is None
        assert not list(tmp_path.rglob("*.lock"))

    @pytest.mark.parametrize("donde", ["estado_oficina", "segunda_lectura"])
    def test_sin_restos_si_algo_lanza(self, rutas, tmp_path, monkeypatch, donde):
        def lanzar(*args, **kwargs):
            raise RuntimeError("falla")

        if donde == "estado_oficina":
            monkeypatch.setattr(puente_mod.oficina_mod, "estado_oficina", lanzar)
        else:
            rutas["ruta_pedidos"].unlink()
            rutas["ruta_pedidos"].mkdir()  # existe pero no se puede leer
        with pytest.raises((RuntimeError, OSError)):
            puente_mod.leer_instantanea(HOY, **rutas)
        assert self._sobrantes(tmp_path) == []

    def test_lock_ocupado_cae_en_el_cuerpo_de_error_y_sigue(self, rutas, falso, monkeypatch):
        monkeypatch.setattr(registro_mod, "LOCK_TIMEOUT_SEG", 0)
        ajeno = rutas["ruta_pedidos"].with_name("pedidos.json.lock")
        ajeno.write_bytes(b"")
        p, _ = _puente(falso, lambda: puente_mod.leer_instantanea(HOY, **rutas))
        assert p.ciclo()
        assert ajeno.exists()  # el lock de otro no se toca
        ajeno.unlink()
        assert p.ciclo()
        primero, segundo = falso.empujes()
        assert primero["error"] == "No se pudo leer la oficina" and segundo["error"] is None

    def test_lo_que_no_tiene_lock_solo_se_reabre_si_cambia(self, rutas, monkeypatch):
        leidos = []
        leer = Path.read_bytes
        monkeypatch.setattr(Path, "read_bytes", lambda ruta: leidos.append(ruta.name) or leer(ruta))
        puente_mod.leer_instantanea(HOY, **rutas)
        puente_mod.leer_instantanea(HOY, **rutas)
        assert leidos.count("corrida.json") == 1 and leidos.count("mapa.json") == 1
        assert leidos.count("causas.json") == 2
        rutas["ruta_ultima_corrida"].write_text("{", encoding="utf-8")  # a medio escribir
        assert puente_mod.leer_instantanea(HOY, **rutas)["corrida"] is None
        assert leidos.count("corrida.json") == 2


class TestCopiasHuerfanas:
    @staticmethod
    def _carpeta(base, nombre, minutos):
        carpeta = base / nombre
        carpeta.mkdir()
        (carpeta / "ruta_causas.json").write_text("{}", encoding="utf-8")
        cuando = time.time() - minutos * 60
        os.utime(carpeta, (cuando, cuando))
        return carpeta

    def test_borra_solo_las_propias_y_viejas(self):
        base = Path(tempfile.gettempdir())
        vieja = self._carpeta(base, "oficina-puente-vieja", 11)
        nueva = self._carpeta(base, "oficina-puente-nueva", 9)
        ajena = self._carpeta(base, "puente-ajeno", 60)
        archivo = base / "oficina-puente-archivo"
        archivo.write_text("x", encoding="utf-8")
        os.utime(archivo, (0, 0))
        puente_mod.limpiar_huerfanas()
        assert not vieja.exists()
        assert nueva.exists() and ajena.exists() and archivo.exists()

    def test_no_sigue_enlaces_simbolicos(self, tmp_path):
        destino = self._carpeta(tmp_path, "importante", 60)
        enlace = Path(tempfile.gettempdir()) / "oficina-puente-enlace"
        try:
            enlace.symlink_to(destino, target_is_directory=True)
        except OSError:
            pytest.skip("sin permiso para crear enlaces")
        puente_mod.limpiar_huerfanas()
        assert (destino / "ruta_causas.json").exists() and enlace.is_symlink()

    def test_un_fallo_al_borrar_no_lanza(self, monkeypatch):
        self._carpeta(Path(tempfile.gettempdir()), "oficina-puente-vieja", 11)

        def lanzar(*args, **kwargs):
            raise PermissionError

        monkeypatch.setattr(puente_mod.shutil, "rmtree", lanzar)
        puente_mod.limpiar_huerfanas()
        monkeypatch.setattr(puente_mod.os, "scandir", lanzar)
        puente_mod.limpiar_huerfanas()

    def test_la_instantanea_usa_el_prefijo(self, monkeypatch, tmp_path):
        causas = tmp_path / "causas.json"
        causas.write_text("{}", encoding="utf-8")
        vistas = []

        def mirar(hoy, **rutas):
            vistas.append(rutas["ruta_causas"].parent.name)

        monkeypatch.setattr(puente_mod.oficina_mod, "estado_oficina", mirar)
        puente_mod.leer_instantanea(HOY, ruta_causas=causas, ruta_pedidos=tmp_path / "p",
                                    ruta_seguimiento=tmp_path / "s", ruta_ultima_corrida=tmp_path / "c")
        assert vistas[0].startswith("oficina-puente-")

    @pytest.mark.parametrize("demo,limpiezas", [(False, 1), (True, 0)])
    def test_se_limpia_al_arrancar_salvo_en_demo(self, falso, monkeypatch, demo, limpiezas):
        hechas = []
        monkeypatch.setattr(puente_mod, "limpiar_huerfanas", lambda: hechas.append(1))
        monkeypatch.setattr(puente_mod, "_leer_oficina", lambda: _estado())
        assert puente_mod.main(["--una-vez", "--url", falso.url] + (["--demo"] if demo else [])) == 0
        assert len(hechas) == limpiezas


class TestInstanciaUnica:
    @pytest.fixture
    def arranques(self, monkeypatch):
        hechos = []
        monkeypatch.setattr(puente_mod.Puente, "correr", lambda self, intervalo: hechos.append(1) or 0)
        monkeypatch.setattr(puente_mod, "_leer_oficina", lambda: _estado())
        return hechos

    @pytest.fixture
    def ocupado(self, monkeypatch):
        otro = puente_mod.tomar_instancia()
        monkeypatch.setattr(puente_mod, "PUERTO_INSTANCIA", otro.getsockname()[1])
        yield otro
        otro.close()

    def test_el_segundo_sale_con_mensaje(self, ocupado, arranques, capsys):
        assert puente_mod.main([]) not in (0, 1, 2)
        assert arranques == [] and "otro puente" in capsys.readouterr().out

    def test_al_soltarla_se_puede_arrancar_y_no_queda_tomada(self, ocupado, arranques):
        ocupado.close()
        assert puente_mod.main([]) == 0 and puente_mod.main([]) == 0
        assert arranques == [1, 1]

    def test_demo_y_una_vez_no_se_bloquean(self, ocupado, arranques, falso):
        assert puente_mod.main(["--demo"]) == 0
        assert puente_mod.main(["--una-vez", "--url", falso.url]) == 0
        assert arranques == [1] and len(falso.empujes()) == 1

    def test_solo_loopback(self):
        with puente_mod.tomar_instancia() as s:
            assert s.getsockname()[0] == "127.0.0.1"

    def test_se_libera_si_el_proceso_muere(self, monkeypatch):
        codigo = ("import sys; from gestion_causas import phonebox_puente as p; p.PUERTO_INSTANCIA = 0; "
                  "s = p.tomar_instancia(); print(s.getsockname()[1], flush=True); sys.stdin.read()")
        hijo = subprocess.Popen([sys.executable, "-B", "-c", codigo], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                cwd=Path(__file__).parent.parent, text=True)
        try:
            monkeypatch.setattr(puente_mod, "PUERTO_INSTANCIA", int(hijo.stdout.readline()))
            assert puente_mod.tomar_instancia() is None
        finally:
            hijo.kill()
            hijo.communicate()
        with puente_mod.tomar_instancia() as s:
            assert s is not None


class TestCli:
    @pytest.fixture
    def oficina_vacia(self, monkeypatch):
        monkeypatch.setattr(puente_mod, "_leer_oficina", lambda: _estado())

    def test_una_vez_ok(self, falso, oficina_vacia):
        assert puente_mod.main(["--una-vez", "--url", falso.url]) == 0
        assert len(falso.empujes()) == 1

    def test_una_vez_sin_poder_enviar(self, falso, oficina_vacia):
        falso.codigo = {"/api/push/": 500}
        assert puente_mod.main(["--una-vez", "--url", falso.url]) != 0

    def test_url_por_variable_de_entorno(self, falso, oficina_vacia, monkeypatch):
        monkeypatch.setenv("PHONEBOX_URL", falso.url)
        assert puente_mod.main(["--una-vez"]) == 0
        assert len(falso.empujes()) == 1

    def test_url_externa_se_rechaza(self, capsys):
        with pytest.raises(SystemExit) as e:
            puente_mod.main(["--url", "http://ejemplo.invalid", "--una-vez"])
        assert e.value.code == 2 and "loopback" in capsys.readouterr().err

    @pytest.mark.parametrize("intervalo", ["0", "-5", "151", "300", "nan"])
    def test_intervalo_fuera_de_rango(self, intervalo):
        with pytest.raises(SystemExit):
            puente_mod.main(["--intervalo", intervalo, "--una-vez"])

    @pytest.mark.parametrize("con_nombres", [False, True])
    def test_demo_cubre_todo_sin_leer_registros(self, falso, con_nombres):
        argv = ["--demo", "--una-vez", "--url", falso.url] + (["--con-nombres"] if con_nombres else [])
        assert puente_mod.main(argv) == 0
        (cuerpo,) = falso.empujes()
        assert cuerpo["error"] is None and cuerpo["hoy"] == date.today().isoformat()
        assert {p["estado"] for p in cuerpo["personajes"]} == {"ok", "error", "sin_datos", "no_aplica"}
        items = cuerpo["decisiones"]["items"]
        assert {d["tipo"] for d in items} == set(puente_mod.TEXTOS)
        assert {d["urgencia"] for d in items} == {"alta", "media", "baja"}
        assert {a["tipo"] for a in cuerpo["audiencias"]["items"]} == {"Juicio", "Única", "Preparatoria", "Audiencia"}
        assert all(("caratula" in d) == con_nombres for d in items)
