from datetime import datetime, timedelta

import pytest

from gestion_causas.fases import incidentes

AHORA = datetime(2026, 12, 16, 9, 0)


@pytest.fixture
def ruta(tmp_path):
    return tmp_path / "inc.json"


def _fases(error="KeyError: 'fecha'", **extra):
    return {"goteo": {"fase": "goteo", "error": error}, "agenda": {"fase": "agenda", "titular": "ok", "acciones": []}, **extra}


def test_recolecta_errores_de_fase_y_excepciones_en_acciones():
    fases = {
        "goteo": {"fase": "goteo", "error": "KeyError: 'x'"},
        "agenda": {"fase": "agenda", "acciones": [
            {"que": "No se pudo redactar: ValueError: boom"},
            {"que": "El Excel está bloqueado, escríbelo a mano"},
        ]},
    }
    problemas = incidentes.recolectar(fases, {})
    assert [(p["fase"], p["tipo"]) for p in problemas] == [("goteo", "codigo"), ("agenda", "codigo")]


def test_tokens_caidos_son_credenciales_y_no_se_envian(ruta):
    ctx = {"tokens": {"calendar": {"ok": False, "error": "RefreshError invalid_grant"}}}
    problemas = incidentes.recolectar({}, ctx)
    assert problemas[0]["tipo"] == "credenciales" and problemas[0]["fase"] == "contexto"
    incidentes.registrar_problemas(problemas, AHORA, ruta)
    llamadas = []
    r = incidentes.enviar_pendientes(ahora=AHORA, enviar=lambda p, rama: llamadas.append(p), ruta=ruta)
    assert llamadas == [] and r["enviados"] == []


def test_deduplica_por_huella_ignorando_numeros(ruta):
    incidentes.registrar_problemas([{"fase": "goteo", "mensaje": "KeyError 12", "tipo": "codigo"}], AHORA, ruta)
    incidentes.registrar_problemas([{"fase": "goteo", "mensaje": "KeyError 99", "tipo": "codigo"}], AHORA, ruta)
    reg = incidentes.cargar_incidentes(ruta)
    assert len(reg) == 1 and next(iter(reg.values()))["veces"] == 2


def test_autorresuelve_cuando_la_fase_corre_sin_repetirlo(ruta):
    incidentes.correr(_fases(), {}, ahora=AHORA, ruta=ruta)
    r = incidentes.correr({"goteo": {"fase": "goteo", "titular": "ok"}}, {}, ahora=AHORA, ruta=ruta)
    assert r["titular"].startswith("0 incidente(s) abierto(s), 1 resuelto")
    assert incidentes.cargar_incidentes(ruta) and all(i["estado"] == "resuelto" for i in incidentes.cargar_incidentes(ruta).values())


def test_fase_que_no_corrio_no_autorresuelve(ruta):
    incidentes.correr(_fases(), {}, ahora=AHORA, ruta=ruta)
    incidentes.correr({"goteo": {"fase": "goteo", "resultado": "No aplica"}}, {}, ahora=AHORA, ruta=ruta)
    assert all(i["estado"] == "abierto" for i in incidentes.cargar_incidentes(ruta).values())


def test_sin_autoreparar_no_envia_y_ofrece_el_comando(ruta):
    llamadas = []
    r = incidentes.correr(_fases(), {}, ahora=AHORA, enviar=lambda p, rama: llamadas.append(p), ruta=ruta)
    assert llamadas == []
    assert "incidentes-enviar" in r["acciones"][0]["que"]


def test_con_autoreparar_manda_todo_en_una_sola_sesion(ruta, monkeypatch):
    monkeypatch.setenv("GESTION_CAUSAS_AUTOREPARAR", "1")
    llamadas = []
    fases = _fases(smu={"fase": "smu", "error": "ValueError: otro"})
    r = incidentes.correr(fases, {}, ahora=AHORA, enviar=lambda p, rama: llamadas.append((p, rama)) or "listo", ruta=ruta)
    assert len(llamadas) == 1
    prompt, rama = llamadas[0]
    assert "KeyError" in prompt and "ValueError" in prompt and rama == "claude/incidente-20261216-0900"
    assert "NO hagas push" in prompt
    assert all(i["estado"] == "enviado" and i["intentos"] == 1 for i in incidentes.cargar_incidentes(ruta).values())
    assert r["metricas"][3]["valor"] == 2


def test_cooldown_e_intentos_maximos(ruta):
    incidentes.registrar_problemas([{"fase": "goteo", "mensaje": "KeyError", "tipo": "codigo"}], AHORA, ruta)
    ok = lambda p, rama: "x"
    assert incidentes.enviar_pendientes(ahora=AHORA, enviar=ok, ruta=ruta)["enviados"]
    assert not incidentes.enviar_pendientes(ahora=AHORA + timedelta(hours=1), enviar=ok, ruta=ruta)["enviados"]
    assert incidentes.enviar_pendientes(ahora=AHORA + timedelta(hours=25), enviar=ok, ruta=ruta)["enviados"]
    assert not incidentes.enviar_pendientes(ahora=AHORA + timedelta(hours=60), enviar=ok, ruta=ruta)["enviados"]
    assert incidentes.enviar_pendientes(ahora=AHORA + timedelta(hours=60), forzar=True, enviar=ok, ruta=ruta)["enviados"]


def test_fallo_al_enviar_no_lanza_y_queda_abierto(ruta):
    incidentes.registrar_problemas([{"fase": "goteo", "mensaje": "KeyError", "tipo": "codigo"}], AHORA, ruta)

    def falla(p, rama):
        raise RuntimeError("sin claude")

    r = incidentes.enviar_pendientes(ahora=AHORA, enviar=falla, ruta=ruta)
    assert "sin claude" in r["error"]
    assert next(iter(incidentes.cargar_incidentes(ruta).values()))["estado"] == "abierto"


def test_resolver_a_mano_y_reaparicion_reabre(ruta):
    incidentes.registrar_problemas([{"fase": "goteo", "mensaje": "KeyError", "tipo": "codigo"}], AHORA, ruta)
    fp = next(iter(incidentes.cargar_incidentes(ruta)))
    incidentes.resolver_incidente(fp, "arreglado", ruta)
    assert incidentes.cargar_incidentes(ruta)[fp]["estado"] == "resuelto"
    incidentes.registrar_problemas([{"fase": "goteo", "mensaje": "KeyError", "tipo": "codigo"}], AHORA, ruta)
    assert incidentes.cargar_incidentes(ruta)[fp]["estado"] == "abierto"


def test_activo_por_defecto_y_se_apaga_con_cero(monkeypatch):
    monkeypatch.delenv("GESTION_CAUSAS_AUTOREPARAR", raising=False)
    assert incidentes._autoreparar_activo() is True
    monkeypatch.setenv("GESTION_CAUSAS_AUTOREPARAR", "0")
    assert incidentes._autoreparar_activo() is False
