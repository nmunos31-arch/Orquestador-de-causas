import subprocess
import threading
import urllib.request

import pytest

from gestion_causas import oficina_servidor, tablet


class AdbFalso:
    def __init__(self, salida="List of devices attached\nAAA\tdevice\nBBB\tunauthorized\nCCC\tdevice\n\n"):
        self.salida = salida
        self.llamadas = []

    def __call__(self, *args):
        self.llamadas.append(args)
        return self.salida if args == ("devices",) else ""


class TestConexion:
    def test_solo_dispositivos_autorizados(self):
        adb = AdbFalso()
        assert tablet.conectar(adb, 8765) == ["AAA", "CCC"]
        assert ("-s", "AAA", "reverse", "tcp:8765", "tcp:8765") in adb.llamadas
        assert not any("BBB" in ll for ll in adb.llamadas)

    def test_con_dispositivo_fijado_ignora_los_demas(self):
        adb = AdbFalso()
        assert tablet.conectar(adb, 8765, "CCC") == ["CCC"]
        assert not any("AAA" in ll for ll in adb.llamadas)

    @pytest.mark.parametrize("error", [OSError("no está adb"), subprocess.TimeoutExpired("adb", 1),
                                       subprocess.CalledProcessError(1, "adb")])
    def test_si_adb_falla_no_lanza(self, error):
        def adb(*args):
            raise error
        assert tablet.conectar(adb, 8765) is None


class TestServidor:
    def test_usa_el_lector_entregado(self):
        servidor, _ = oficina_servidor.crear_servidor(0, token="t", leer_estado=lambda: {"marca": 1})
        threading.Thread(target=servidor.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{servidor.server_address[1]}/api/estado"
            with urllib.request.urlopen(url, timeout=5) as r:
                assert r.read() == b'{"marca": 1}'
        finally:
            servidor.shutdown()
            servidor.server_close()

    def test_no_levanta_un_segundo_servidor_en_un_puerto_ocupado(self):
        servidor, _ = oficina_servidor.crear_servidor(0, token="t")
        threading.Thread(target=servidor.serve_forever, daemon=True).start()
        try:
            assert tablet.levantar_servidor(servidor.server_address[1]) is None
        finally:
            servidor.shutdown()
            servidor.server_close()


class TestInstalar:
    def test_el_acceso_directo_fija_la_tablet_conectada(self):
        adb = AdbFalso("List of devices attached\nAAA\tdevice\n")
        assert tablet.argumentos_inicio(adb) == "-m gestion_causas.tablet --dispositivo AAA"

    def test_sin_una_unica_tablet_no_fija_ninguna(self):
        assert tablet.argumentos_inicio(AdbFalso()) == "-m gestion_causas.tablet"

    def test_un_serial_raro_no_llega_a_la_linea_de_comandos(self):
        adb = AdbFalso('List of devices attached\nA" & calc\tdevice\n')
        assert tablet.argumentos_inicio(adb) == "-m gestion_causas.tablet"
