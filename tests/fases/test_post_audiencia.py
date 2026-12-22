import json

import pytest

from gestion_causas import registro as registro_mod
from gestion_causas.fases import post_audiencia


def _contexto(tmp_path, mapa, hoy="2026-12-16"):
    ruta = tmp_path / "mapa.json"
    ruta.write_text(json.dumps({"rit_a_audiencia": mapa}))
    return {"fecha_hoy": hoy, "mapa_audiencias": {"ruta": str(ruta)}}


def _causa(ruta, rit, **extra):
    registro_mod.registrar_causa(rit, {"empresa": "Alvi", "demandante": "Perez", **extra}, ruta=ruta)


@pytest.fixture
def ruta(tmp_path):
    return tmp_path / "causas.json"


def test_guarda_audiencia_futura_y_no_pregunta_todavia(tmp_path, ruta):
    _causa(ruta, "O-1-2026")
    ctx = _contexto(tmp_path, {"O-1-2026": {"fecha": "2026-12-20", "tipo": "Juicio", "resumen": "x"}})
    r = post_audiencia.correr(ctx, ruta_registro_causas=ruta)
    assert r["acciones"] == []
    assert registro_mod.obtener_causa("O-1-2026", ruta)["audiencia_seguimiento"] == {"fecha": "2026-12-20", "tipo": "Juicio"}


def test_pregunta_cuando_la_fecha_ya_paso(tmp_path, ruta):
    _causa(ruta, "O-1-2026", audiencia_seguimiento={"fecha": "2026-12-10", "tipo": "Única"})
    r = post_audiencia.correr(_contexto(tmp_path, {}), ruta_registro_causas=ruta)
    assert len(r["acciones"]) == 1
    assert r["acciones"][0]["rit"] == "O-1-2026" and r["acciones"][0]["urgencia"] == "alta"
    assert "Perez con Alvi" in r["acciones"][0]["que"]


def test_no_pregunta_por_preparatoria(tmp_path, ruta):
    _causa(ruta, "O-1-2026", audiencia_seguimiento={"fecha": "2026-12-10", "tipo": "Preparatoria"})
    assert post_audiencia.correr(_contexto(tmp_path, {}), ruta_registro_causas=ruta)["acciones"] == []


def test_solo_causas_vigentes(tmp_path, ruta):
    seg = {"audiencia_seguimiento": {"fecha": "2026-12-10", "tipo": "Juicio"}}
    _causa(ruta, "O-1-2026", causa_cerrada=True, **seg)
    _causa(ruta, "O-2-2026", etapa_procesal="recurso_nulidad", **seg)
    _causa(ruta, "O-3-2026", **seg)
    r = post_audiencia.correr(_contexto(tmp_path, {}), ruta_registro_causas=ruta)
    assert [a["rit"] for a in r["acciones"]] == ["O-3-2026"]


def test_no_sincroniza_causas_no_vigentes(tmp_path, ruta):
    _causa(ruta, "O-1-2026", causa_cerrada=True)
    ctx = _contexto(tmp_path, {"O-1-2026": {"fecha": "2026-12-20", "tipo": "Juicio"}})
    post_audiencia.correr(ctx, ruta_registro_causas=ruta)
    assert "audiencia_seguimiento" not in registro_mod.obtener_causa("O-1-2026", ruta)


def test_deja_de_preguntar_tras_responder(tmp_path, ruta):
    _causa(ruta, "O-1-2026", audiencia_seguimiento={"fecha": "2026-12-10", "tipo": "Juicio"})
    registro_mod.registrar_resultado_audiencia("O-1-2026", "suspendida", ruta=ruta)
    assert post_audiencia.correr(_contexto(tmp_path, {}), ruta_registro_causas=ruta)["acciones"] == []


def test_nueva_audiencia_vuelve_a_preguntar_cuando_pasa(tmp_path, ruta):
    _causa(ruta, "O-1-2026", audiencia_seguimiento={"fecha": "2026-12-10", "tipo": "Juicio"})
    registro_mod.registrar_resultado_audiencia("O-1-2026", "espera_audiencia", ruta=ruta)
    post_audiencia.correr(_contexto(tmp_path, {"O-1-2026": {"fecha": "2027-01-05", "tipo": "Juicio"}}), ruta_registro_causas=ruta)
    r = post_audiencia.correr(_contexto(tmp_path, {}, hoy="2027-01-06"), ruta_registro_causas=ruta)
    assert len(r["acciones"]) == 1


def test_acuerdo_marca_pendiente_pago(ruta):
    _causa(ruta, "O-1-2026", audiencia_seguimiento={"fecha": "2026-12-10", "tipo": "Juicio"})
    registro_mod.registrar_resultado_audiencia("O-1-2026", "acuerdo", nota="$1.000.000", ruta=ruta)
    causa = registro_mod.obtener_causa("O-1-2026", ruta)
    assert causa["estado_acuerdo"] == "pendiente_pago"
    assert causa["audiencia_resultados"][0]["nota"] == "$1.000.000"


def test_reprogramada_actualiza_fecha(ruta):
    _causa(ruta, "O-1-2026", audiencia_seguimiento={"fecha": "2026-12-10", "tipo": "Juicio"})
    registro_mod.registrar_resultado_audiencia("O-1-2026", "reprogramada", nueva_fecha="2027-02-01", ruta=ruta)
    causa = registro_mod.obtener_causa("O-1-2026", ruta)
    assert causa["fecha_audiencia"] == "2027-02-01"
    assert causa["audiencia_seguimiento"] == {"fecha": "2027-02-01", "tipo": "Juicio"}


def test_resultado_invalido_o_causa_inexistente(ruta):
    _causa(ruta, "O-1-2026", audiencia_seguimiento={"fecha": "2026-12-10", "tipo": "Juicio"})
    with pytest.raises(ValueError):
        registro_mod.registrar_resultado_audiencia("O-1-2026", "otra", ruta=ruta)
    with pytest.raises(KeyError):
        registro_mod.registrar_resultado_audiencia("O-9-2026", "suspendida", ruta=ruta)
