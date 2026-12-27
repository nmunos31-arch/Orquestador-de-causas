import json
import threading
import urllib.error
import urllib.request
from datetime import date

import pytest

from gestion_causas import oficina, oficina_servidor
from gestion_causas import registro as registro_mod

HOY = date(2026, 12, 9)


@pytest.fixture
def rutas(tmp_path, monkeypatch):
    monkeypatch.setattr(oficina.bitacora_mod, "registrar", lambda *a, **k: None)
    causas = tmp_path / "registro_causas.json"
    pedidos = tmp_path / "registro_pedidos.json"
    seguimiento = tmp_path / "registro_seguimiento.json"
    corrida = tmp_path / "_ultima_corrida.json"
    registro_mod.registrar_causa("O-1-2026", {
        "empresa": "Salcobrand", "demandante": "Perez", "estado_acuerdo": "pago_recibido_pendiente_confirmar",
    }, ruta=causas)
    registro_mod.registrar_causa("O-2-2026", {"empresa": "SMU", "demandante": "Soto", "tiene_demanda": True}, ruta=causas)
    registro_mod.registrar_pedido("hilo-1", {
        "rit": "O-2-2026", "tipo": "documentos", "estado": "gestion_manual", "fecha_envio": "2026-11-20",
    }, ruta=pedidos)
    corrida.write_text(json.dumps({
        "fecha_hoy": "2026-12-09", "corrida": "manana", "generado_en": "2026-12-09T09:05:00",
        "fases": [
            {"fase": "calendario", "titular": "Sin novedades", "metricas": [], "items": [], "acciones": [], "notas": []},
            {"fase": "smu", "error": "boom"},
            {"fase": "goteo", "titular": "1 acuerdo", "metricas": [{"etiqueta": "x", "valor": 1}], "items": [],
             "acciones": [{"rit": "O-1-2026", "que": "Otra cosa", "urgencia": "media"}], "notas": []},
            {"fase": "agenda", "resultado": "No aplica: solo corre en la corrida de la mañana.", "error": None},
        ],
        "borradores_pendientes": [],
    }), encoding="utf-8")
    return {"ruta_causas": causas, "ruta_pedidos": pedidos, "ruta_seguimiento": seguimiento, "ruta_ultima_corrida": corrida}


class TestEstadoOficina:
    def test_personajes_y_estados(self, rutas):
        e = oficina.estado_oficina(HOY, **rutas)
        estados = {p["clave"]: p["estado"] for p in e["personajes"]}
        assert estados == {"calendario": "ok", "smu": "error", "goteo": "ok", "agenda": "no_aplica", "seguimiento": "sin_datos",
                           "post_audiencia": "sin_datos", "incidentes": "sin_datos"}

    def test_decisiones_accionables_primero(self, rutas):
        e = oficina.estado_oficina(HOY, **rutas)
        assert [d["tipo"] for d in e["decisiones"] if d["accionable"]] == ["cierre", "pedido"]
        assert e["decisiones"][-1]["accionable"] is False  # la acción informativa de goteo
        assert sum(d["rit"] == "O-1-2026" and d["accionable"] for d in e["decisiones"]) == 1  # sin duplicar

    def test_al_resolver_sus_decisiones_el_trabajador_deja_de_esperar(self, rutas):
        oficina.confirmar_cierre("O-1-2026", ruta_causas=rutas["ruta_causas"])
        e = oficina.estado_oficina(HOY, **rutas)
        goteo = next(p for p in e["personajes"] if p["clave"] == "goteo")
        assert goteo["pendientes"] == 0  # queda el aviso informativo, que no se puede resolver
        assert any(d["origen"] == "goteo" and not d["accionable"] for d in e["decisiones"])

    def test_pedido_en_gestion_manual_indica_cual_es(self, rutas):
        registro_mod.registrar_pedido("hilo-1", {
            "rit": "o-2-2026", "destinatario": "roman@x.cl", "items_pedidos": ["EERR"],
        }, ruta=rutas["ruta_pedidos"])
        pedido = next(d for d in oficina.estado_oficina(HOY, **rutas)["decisiones"] if d["tipo"] == "pedido")
        assert pedido["caratula"] == "Soto con SMU"
        assert "Destinatario: roman@x.cl" in pedido["detalle"]
        assert "Enviado: 2026-11-20" in pedido["detalle"]
        assert "Pedido: EERR" in pedido["detalle"]

    def test_audiencias_para_el_calendario(self, rutas, tmp_path):
        registro_mod.registrar_causa("O-2-2026", {"fecha_audiencia": "2026-12-15"}, ruta=rutas["ruta_causas"])
        registro_mod.registrar_causa("O-3-2026", {
            "empresa": "SMU", "demandante": "Rojas", "fecha_audiencia": "2026-12-10", "etapa_procesal": "recurso_nulidad",
        }, ruta=rutas["ruta_causas"])
        registro_mod.registrar_causa("O-4-2026", {
            "empresa": "SMU", "demandante": "Lara", "fecha_audiencia": "2026-12-01", "causa_cerrada": True,
        }, ruta=rutas["ruta_causas"])
        e = oficina.estado_oficina(HOY, **rutas)
        assert [(a["rit"], a["fecha"]) for a in e["audiencias"]] == [("O-2-2026", "2026-12-15")]  # etapa y cerrada quedan fuera
        assert e["audiencias"][0]["caratula"] == "Soto con SMU"

    def test_el_mapa_vivo_de_la_corrida_manda_sobre_el_registro(self, rutas, tmp_path):
        mapa = tmp_path / "mapa.json"
        mapa.write_text(json.dumps({"rit_a_audiencia": {"O-2-2026": {"fecha": "2026-12-20", "tipo": "Única"}}}), encoding="utf-8")
        corrida = json.loads(rutas["ruta_ultima_corrida"].read_text(encoding="utf-8"))
        corrida["mapa_audiencias_ruta"] = str(mapa)
        rutas["ruta_ultima_corrida"].write_text(json.dumps(corrida), encoding="utf-8")
        registro_mod.registrar_causa("O-2-2026", {"fecha_audiencia": "2026-12-15"}, ruta=rutas["ruta_causas"])
        e = oficina.estado_oficina(HOY, **rutas)
        assert e["audiencias"] == [{"rit": "O-2-2026", "caratula": "Soto con SMU", "fecha": "2026-12-20", "tipo": "Única"}]

    def test_pedidos_abiertos_incluyen_la_caratula(self, rutas):
        e = oficina.estado_oficina(HOY, **rutas)
        assert e["pedidos"][0]["caratula"] == "Soto con SMU"

    def test_sin_corrida_guardada(self, rutas):
        rutas["ruta_ultima_corrida"].unlink()
        e = oficina.estado_oficina(HOY, **rutas)
        assert e["corrida"] is None
        assert len(e["decisiones"]) == 2  # las accionables salen del registro vivo


class TestConfirmarCierre:
    def test_cierra_la_causa(self, rutas):
        oficina.confirmar_cierre("O-1-2026", ruta_causas=rutas["ruta_causas"])
        assert registro_mod.obtener_causa("O-1-2026", ruta=rutas["ruta_causas"])["causa_cerrada"] is True
        e = oficina.estado_oficina(HOY, **rutas)
        assert not any(d["tipo"] == "cierre" for d in e["decisiones"])

    def test_rechaza_causa_en_otro_estado(self, rutas):
        with pytest.raises(oficina.DecisionInvalida):
            oficina.confirmar_cierre("O-2-2026", ruta_causas=rutas["ruta_causas"])
        assert not registro_mod.obtener_causa("O-2-2026", ruta=rutas["ruta_causas"]).get("causa_cerrada")

    def test_rechaza_rit_inexistente_y_ya_cerrada(self, rutas):
        with pytest.raises(oficina.DecisionInvalida):
            oficina.confirmar_cierre("O-99-2026", ruta_causas=rutas["ruta_causas"])
        oficina.confirmar_cierre("O-1-2026", ruta_causas=rutas["ruta_causas"])
        with pytest.raises(oficina.DecisionInvalida):
            oficina.confirmar_cierre("O-1-2026", ruta_causas=rutas["ruta_causas"])


class TestCerrarPedidoManual:
    def test_cierra_y_quita_etiqueta(self, rutas, monkeypatch):
        registro_mod.registrar_pedido("hilo-1", {"label_id": "L1"}, ruta=rutas["ruta_pedidos"])
        quitadas = []
        monkeypatch.setattr("gestion_causas.cli.gmail_client.quitar_etiqueta_de_hilo", lambda t, l: quitadas.append((t, l)))
        oficina.cerrar_pedido_manual("hilo-1", ruta_pedidos=rutas["ruta_pedidos"])
        assert registro_mod.obtener_pedido("hilo-1", ruta=rutas["ruta_pedidos"])["estado"] == "completo"
        assert quitadas == [("hilo-1", "L1")]

    def test_rechaza_pedido_que_no_esta_en_gestion_manual(self, rutas):
        registro_mod.registrar_pedido("hilo-2", {"rit": "O-2-2026", "estado": "esperando"}, ruta=rutas["ruta_pedidos"])
        with pytest.raises(oficina.DecisionInvalida):
            oficina.cerrar_pedido_manual("hilo-2", ruta_pedidos=rutas["ruta_pedidos"])
        with pytest.raises(oficina.DecisionInvalida):
            oficina.cerrar_pedido_manual("no-existe", ruta_pedidos=rutas["ruta_pedidos"])


class TestServidor:
    @pytest.fixture
    def url(self, rutas):
        servidor, token = oficina_servidor.crear_servidor(0, token="tok", rutas=rutas)
        threading.Thread(target=servidor.serve_forever, daemon=True).start()
        yield f"http://127.0.0.1:{servidor.server_address[1]}"
        servidor.shutdown()
        servidor.server_close()

    def _post(self, url, ruta, cuerpo, token=None):
        req = urllib.request.Request(url + ruta, data=json.dumps(cuerpo).encode(), method="POST",
                                     headers={"Content-Type": "application/json", **({"X-Token-Oficina": token} if token else {})})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_estado_y_pagina(self, url):
        with urllib.request.urlopen(url + "/api/estado") as r:
            assert len(json.loads(r.read())["personajes"]) == 7
        with urllib.request.urlopen(url + "/") as r:
            html = r.read().decode()
        assert 'const TOKEN = "tok"' in html

    def test_post_sin_token_se_rechaza(self, url, rutas):
        codigo, _ = self._post(url, "/api/confirmar-cierre", {"rit": "O-1-2026"})
        assert codigo == 403
        assert not registro_mod.obtener_causa("O-1-2026", ruta=rutas["ruta_causas"]).get("causa_cerrada")

    def test_confirmar_cierre_con_token(self, url, rutas):
        codigo, cuerpo = self._post(url, "/api/confirmar-cierre", {"rit": "O-1-2026"}, token="tok")
        assert codigo == 200 and cuerpo["ok"]
        assert registro_mod.obtener_causa("O-1-2026", ruta=rutas["ruta_causas"])["causa_cerrada"] is True
        codigo, _ = self._post(url, "/api/confirmar-cierre", {"rit": "O-2-2026"}, token="tok")
        assert codigo == 409


class TestAudienciasEnLaOficina:
    def _causa(self, ruta, **extra):
        registro_mod.registrar_causa("O-1-2026", {
            "empresa": "Alvi", "demandante": "Perez",
            "audiencia_seguimiento": {"fecha": "2026-12-10", "tipo": "Juicio"}, **extra,
        }, ruta=ruta)

    def test_personajes_incluyen_relator_y_mecanico(self):
        assert [p["clave"] for p in oficina.PERSONAJES][-2:] == ["post_audiencia", "incidentes"]

    def test_audiencia_vencida_es_una_decision_accionable_con_opciones(self, tmp_path):
        ruta = tmp_path / "causas.json"
        self._causa(ruta)
        estado = oficina.estado_oficina(
            date(2026, 12, 16), ruta_ultima_corrida=tmp_path / "x.json", ruta_causas=ruta,
            ruta_pedidos=tmp_path / "p.json", ruta_seguimiento=tmp_path / "s.json",
        )
        d = [x for x in estado["decisiones"] if x["tipo"] == "audiencia"]
        assert len(d) == 1 and d[0]["accionable"] and d[0]["rit"] == "O-1-2026"
        assert set(d[0]["opciones"]) == {"espera_audiencia", "espera_sentencia", "suspendida", "reprogramada", "acuerdo"}

    def test_responder_audiencia_la_quita_de_las_decisiones(self, tmp_path):
        ruta = tmp_path / "causas.json"
        self._causa(ruta)
        oficina.responder_audiencia("O-1-2026", "suspendida", ruta_causas=ruta)
        estado = oficina.estado_oficina(
            date(2026, 12, 16), ruta_ultima_corrida=tmp_path / "x.json", ruta_causas=ruta,
            ruta_pedidos=tmp_path / "p.json", ruta_seguimiento=tmp_path / "s.json",
        )
        assert not [x for x in estado["decisiones"] if x["tipo"] == "audiencia"]

    def test_responder_audiencia_invalida_levanta_decision_invalida(self, tmp_path):
        with pytest.raises(oficina.DecisionInvalida):
            oficina.responder_audiencia("O-9-2026", "suspendida", ruta_causas=tmp_path / "causas.json")


class TestInsistenciaPendiente:
    @pytest.fixture
    def con_borrador(self, rutas):
        registro_mod.registrar_pedido("hilo-2", {
            "rit": "O-2-2026", "tipo": "documentos", "estado": "esperando", "fecha_envio": "2026-11-20",
        }, ruta=rutas["ruta_pedidos"])
        registro_mod.sincronizar_avisos(
            "hilo-2", [], "documentos", "O-2-2026", {"fecha": "2026-12-03"}, ruta=rutas["ruta_seguimiento"]
        )
        return rutas

    def _insistencias(self, rutas):
        e = oficina.estado_oficina(HOY, **rutas)
        return [d for d in e["decisiones"] if d["tipo"] == "insistencia"]

    def test_aparece_como_accionable(self, con_borrador):
        (d,) = self._insistencias(con_borrador)
        assert d["accionable"] and d["thread_id"] == "hilo-2" and d["origen"] == "seguimiento"

    def test_ya_insisti_reinicia_el_contador(self, con_borrador):
        oficina.resolver_insistencia("hilo-2", "insistido", hoy=HOY, ruta_seguimiento=con_borrador["ruta_seguimiento"])
        assert self._insistencias(con_borrador) == []
        entrada = registro_mod.obtener_seguimiento("hilo-2", con_borrador["ruta_seguimiento"])
        assert entrada["borrador_pendiente"] == {"fecha": "2026-12-09"} and entrada["insistido_manual"] == "2026-12-09"

    def test_posponer_oculta_hasta_la_fecha(self, con_borrador):
        oficina.resolver_insistencia("hilo-2", "posponer", dias=2, hoy=HOY, ruta_seguimiento=con_borrador["ruta_seguimiento"])
        assert self._insistencias(con_borrador) == []
        entrada = registro_mod.obtener_seguimiento("hilo-2", con_borrador["ruta_seguimiento"])
        assert registro_mod.insistencia_pospuesta(entrada, HOY)
        assert not registro_mod.insistencia_pospuesta(entrada, entrada["pospuesto_hasta"])

    def test_hilo_sin_borrador_pendiente_se_rechaza(self, rutas):
        with pytest.raises(oficina.DecisionInvalida):
            oficina.resolver_insistencia("no-existe", "insistido", hoy=HOY, ruta_seguimiento=rutas["ruta_seguimiento"])
