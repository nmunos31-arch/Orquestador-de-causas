"""El Relator pregunta qué pasó con las causas vigentes que tienen pedidos
abiertos del Insistidor, y el Insistidor deja de tomar las terminadas."""

import json
from datetime import date

import pytest

from gestion_causas import oficina
from gestion_causas import registro as registro_mod
from gestion_causas.fases import post_audiencia

HOY = date(2026, 12, 16)


@pytest.fixture
def rutas(tmp_path, monkeypatch):
    monkeypatch.setattr(oficina.bitacora_mod, "registrar", lambda *a, **k: None)
    monkeypatch.setattr(post_audiencia.bitacora_mod, "registrar", lambda *a, **k: None)
    return {"causas": tmp_path / "causas.json", "pedidos": tmp_path / "pedidos.json"}


def _causa(rutas, rit="O-1-2026", **extra):
    registro_mod.registrar_causa(rit, {"empresa": "Alvi", "demandante": "Perez", **extra}, ruta=rutas["causas"])


def _pedido(rutas, hilo="h1", rit="O-1-2026", **extra):
    registro_mod.registrar_pedido(hilo, {
        "rit": rit, "tipo": "documentos", "estado": "esperando", "fecha_envio": "2026-11-02",
        "destinatario": "rrhh@alvi.cl", "items_pedidos": ["Contrato"], **extra,
    }, ruta=rutas["pedidos"])


def _abiertos(rutas):
    return [p["thread_id"] for p in registro_mod.pedidos_abiertos(ruta=rutas["pedidos"], ruta_causas=rutas["causas"])]


def _por_preguntar(rutas, hoy=HOY):
    return registro_mod.causas_por_preguntar(hoy=hoy, ruta_causas=rutas["causas"], ruta_pedidos=rutas["pedidos"])


def _responder(rutas, respuesta, hoy=HOY, **kw):
    return registro_mod.registrar_novedad_causa(
        "O-1-2026", respuesta, hoy=hoy, ruta_causas=rutas["causas"], ruta_pedidos=rutas["pedidos"], **kw
    )


@pytest.mark.parametrize("fin", [
    {"causa_cerrada": True},
    {"etapa_procesal": "a_la_espera_de_sentencia"},
    {"estado_acuerdo": "pendiente_pago"},
])
def test_insistidor_no_toma_causas_terminadas(rutas, fin):
    _causa(rutas, **fin)
    _pedido(rutas)
    assert _abiertos(rutas) == []


def test_insistidor_sigue_tomando_vigentes_y_pedidos_sin_rit(rutas):
    _causa(rutas)
    _pedido(rutas)
    _pedido(rutas, "h2", rit=None)
    assert _abiertos(rutas) == ["h1", "h2"]


def test_pregunta_una_vez_por_causa_con_sus_pedidos(rutas):
    _causa(rutas)
    _pedido(rutas)
    _pedido(rutas, "h2", tipo="acuerdo", fecha_envio="2026-12-01")
    [causa] = _por_preguntar(rutas)
    assert causa["rit"] == "O-1-2026"
    assert [p["thread_id"] for p in causa["pedidos"]] == ["h1", "h2"]


def test_no_pregunta_sin_pedidos_ni_si_no_se_debe_insistir(rutas):
    _causa(rutas, "O-2-2026")
    _causa(rutas, sin_insistencia=True)
    _pedido(rutas)
    assert _por_preguntar(rutas) == []


def test_no_duplica_gestion_manual_ni_audiencia_pendiente(rutas):
    _causa(rutas, "O-2-2026", audiencia_seguimiento={"fecha": "2026-12-10", "tipo": "Juicio"})
    _causa(rutas)
    _pedido(rutas, "h1", estado="gestion_manual")
    _pedido(rutas, "h2", rit="O-2-2026")
    assert _por_preguntar(rutas) == []


def test_sigue_pendiente_calla_14_dias(rutas):
    _causa(rutas)
    _pedido(rutas)
    _responder(rutas, "sigue_pendiente", nota="llamé a RRHH")
    assert _por_preguntar(rutas, date(2026, 12, 29)) == []
    assert len(_por_preguntar(rutas, date(2026, 12, 30))) == 1
    assert _abiertos(rutas) == ["h1"]
    assert registro_mod.obtener_causa("O-1-2026", rutas["causas"])["novedades"][0]["nota"] == "llamé a RRHH"


@pytest.mark.parametrize("respuesta, campo, valor", [
    ("no_insistir", "sin_insistencia", True),
    ("terminada", "causa_cerrada", True),
    ("acuerdo", "estado_acuerdo", "pendiente_pago"),
])
def test_respuestas_que_marcan_la_causa(rutas, respuesta, campo, valor):
    _causa(rutas)
    _pedido(rutas)
    _responder(rutas, respuesta)
    assert registro_mod.obtener_causa("O-1-2026", rutas["causas"])[campo] == valor
    assert _por_preguntar(rutas, date(2027, 3, 1)) == []


def test_respuesta_invalida_o_causa_inexistente(rutas):
    _causa(rutas)
    with pytest.raises(ValueError):
        _responder(rutas, "otra")
    with pytest.raises(KeyError):
        registro_mod.registrar_novedad_causa("O-9-2026", "terminada", ruta_causas=rutas["causas"], ruta_pedidos=rutas["pedidos"])


def test_relator_pregunta_en_el_panel(rutas, tmp_path):
    _causa(rutas)
    _pedido(rutas)
    mapa = tmp_path / "mapa.json"
    mapa.write_text(json.dumps({"rit_a_audiencia": {}}))
    contexto = {"fecha_hoy": "2026-12-16", "mapa_audiencias": {"ruta": str(mapa)}}
    r = post_audiencia.correr(contexto, ruta_registro_causas=rutas["causas"], ruta_registro_pedidos=rutas["pedidos"])
    [accion] = r["acciones"]
    assert accion["rit"] == "O-1-2026"
    assert "¿Qué pasó con la causa" in accion["que"] and "responder-causa --rit O-1-2026" in accion["que"]
    assert [i["rit"] for i in r["items"]] == ["O-1-2026"]


def _oficina(rutas, tmp_path):
    return oficina.estado_oficina(
        HOY, ruta_ultima_corrida=tmp_path / "x.json", ruta_causas=rutas["causas"],
        ruta_pedidos=rutas["pedidos"], ruta_seguimiento=tmp_path / "s.json",
    )


def test_oficina_muestra_la_pregunta_con_opciones(rutas, tmp_path):
    _causa(rutas)
    _pedido(rutas)
    [d] = [x for x in _oficina(rutas, tmp_path)["decisiones"] if x["tipo"] == "novedad"]
    assert d["accionable"] and d["origen"] == "post_audiencia" and d["rit"] == "O-1-2026"
    assert set(d["opciones"]) == {"sigue_pendiente", "recibido", "no_insistir", "terminada", "acuerdo"}
    assert any("rrhh@alvi.cl" in linea and "Contrato" in linea for linea in d["detalle"])


def test_oficina_no_ofrece_cerrar_gestion_manual_de_causa_terminada(rutas, tmp_path):
    _causa(rutas, etapa_procesal="recurso_nulidad")
    _pedido(rutas, estado="gestion_manual")
    assert _oficina(rutas, tmp_path)["decisiones"] == []


def test_recibido_cierra_los_pedidos_y_quita_la_etiqueta(rutas, monkeypatch):
    from gestion_causas import gmail_client

    quitadas = []
    monkeypatch.setattr(gmail_client, "quitar_etiqueta_de_hilo", lambda hilo, etiqueta: quitadas.append((hilo, etiqueta)))
    _causa(rutas)
    _pedido(rutas, label_id="L1")
    _pedido(rutas, "h2")
    oficina.responder_causa("O-1-2026", "recibido", ruta_causas=rutas["causas"], ruta_pedidos=rutas["pedidos"])
    assert _abiertos(rutas) == []
    assert quitadas == [("h1", "L1")]


def test_oficina_respuesta_invalida(rutas):
    with pytest.raises(oficina.DecisionInvalida):
        oficina.responder_causa("O-9-2026", "terminada", ruta_causas=rutas["causas"], ruta_pedidos=rutas["pedidos"])
