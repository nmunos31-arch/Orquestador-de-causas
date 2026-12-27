"""La oficina completa en una tablet por USB, sin abrir nada en el computador.

Uso:
    python -m gestion_causas.tablet               # sirve y conecta (queda corriendo)
    python -m gestion_causas.tablet --instalar    # que arranque oculto con Windows
    python -m gestion_causas.tablet --desinstalar

Levanta el servidor de la oficina en 127.0.0.1 y repite `adb reverse` cada
pocos segundos, para que la tablet vuelva a conectarse sola al enchufarla. La
tablet la abre en Chrome como http://127.0.0.1:8765.

Es la oficina entera: muestra nombres y permite cerrar causas.
"""

from __future__ import annotations

import argparse
import os
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import oficina_servidor
from . import phonebox_puente as puente_mod

INTERVALO_SEG = 5
# Reserva mientras corre: dos copias pelearían por el mismo puerto.
PUERTO_INSTANCIA = 47812
NOMBRE_ACCESO = "Oficina en la tablet.lnk"
_SERIAL = re.compile(r"[A-Za-z0-9._:-]{1,64}")
_SIN_VENTANA = getattr(subprocess, "CREATE_NO_WINDOW", 0)  # solo existe en Windows


def _adb(*args: str) -> str:
    return subprocess.run(
        ["adb", *args], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20,
        check=True, creationflags=_SIN_VENTANA,
    ).stdout


def _arrancar_adb() -> None:
    """El demonio de adb hereda las salidas de quien lo arranca; si fueran
    tuberías, la llamada que las lee podría no terminar nunca."""
    try:
        subprocess.run(["adb", "start-server"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=30, creationflags=_SIN_VENTANA)
    except (OSError, subprocess.SubprocessError):
        pass


def _autorizados(adb) -> list:
    lineas = [linea.split("\t") for linea in adb("devices").splitlines()]
    return [p[0] for p in lineas if len(p) == 2 and p[1].strip() == "device" and _SERIAL.fullmatch(p[0])]


def conectar(adb, puerto: int, dispositivo: str | None = None) -> list | None:
    """Enlaza el puerto en cada tablet autorizada. Devuelve cuáles quedaron,
    o None si adb no está o falló."""
    try:
        series = [s for s in _autorizados(adb) if dispositivo in (None, s)]
        for serie in series:
            adb("-s", serie, "reverse", f"tcp:{puerto}", f"tcp:{puerto}")
    except (OSError, subprocess.SubprocessError):
        return None
    return series


def levantar_servidor(puerto: int):
    """El servidor de la oficina en segundo plano, o None si el puerto ya está
    en uso (por ejemplo, con `Abrir oficina.bat` abierto). Se pregunta antes de
    abrirlo porque Windows deja que dos procesos escuchen el mismo puerto."""
    try:
        with socket.create_connection(("127.0.0.1", puerto), timeout=1):
            return None
    except OSError:
        pass
    try:
        # Lee copias tomadas con el lock: queda encendido todo el día junto al ciclo.
        servidor, _ = oficina_servidor.crear_servidor(puerto, leer_estado=puente_mod.leer_instantanea)
    except OSError:
        return None
    threading.Thread(target=servidor.serve_forever, daemon=True).start()
    return servidor


def correr(puerto: int, dispositivo: str | None, *, anotar=puente_mod._anotar) -> int:
    reserva = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            reserva.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        reserva.bind(("127.0.0.1", PUERTO_INSTANCIA))
    except OSError:
        reserva.close()
        anotar("Ya está corriendo.")
        return puente_mod.CODIGO_YA_CORRIENDO
    puente_mod.limpiar_huerfanas()
    _arrancar_adb()
    servidor, anterior = None, ...
    try:
        while True:
            servidor = servidor or levantar_servidor(puerto)
            series = conectar(_adb, puerto, dispositivo)
            if series != anterior:
                anotar("No se pudo usar adb (¿está instalado Platform Tools?)" if series is None
                       else f"Tablet conectada: {', '.join(series)}" if series else "Esperando la tablet…")
                anterior = series
            time.sleep(INTERVALO_SEG)
    except KeyboardInterrupt:
        return 0
    finally:
        reserva.close()


# ── Arranque con Windows ──────────────────────────────────────────────────
def argumentos_inicio(adb) -> str:
    """Si al instalar hay una sola tablet, queda fijada: otro Android que se
    enchufe al computador no recibe la oficina."""
    try:
        series = _autorizados(adb)
    except (OSError, subprocess.SubprocessError):
        series = []
    fijar = f" --dispositivo {series[0]}" if len(series) == 1 else ""
    return "-m gestion_causas.tablet" + fijar


def _ruta_acceso() -> Path:
    return Path(os.environ["APPDATA"]) / "Microsoft/Windows/Start Menu/Programs/Startup" / NOMBRE_ACCESO


def instalar() -> int:
    if os.name != "nt":
        print("La instalación automática es solo para Windows.")
        return 1
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    carpeta = Path(__file__).resolve().parent.parent
    _arrancar_adb()
    argumentos = argumentos_inicio(_adb)
    # Las rutas van por variables de entorno: así los espacios o comillas no se interpretan.
    guion = ("$a = (New-Object -ComObject WScript.Shell).CreateShortcut($env:OF_ACCESO);"
             "$a.TargetPath = $env:OF_PYTHON; $a.Arguments = $env:OF_ARGS;"
             "$a.WorkingDirectory = $env:OF_CARPETA; $a.Save()")
    entorno = {**os.environ, "OF_ACCESO": str(_ruta_acceso()), "OF_PYTHON": str(pythonw),
               "OF_ARGS": argumentos, "OF_CARPETA": str(carpeta)}
    subprocess.run(["powershell", "-NoProfile", "-Command", guion], env=entorno, check=True)
    subprocess.Popen([str(pythonw), *argumentos.split()], cwd=carpeta,
                     creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
    fijada = "con esta tablet" if "--dispositivo" in argumentos else "sin fijar una tablet"
    print(f"Listo ({fijada}). Arranca solo al iniciar Windows y ya quedó corriendo.")
    return 0


def desinstalar() -> int:
    if os.name != "nt":
        print("La instalación automática es solo para Windows.")
        return 1
    _ruta_acceso().unlink(missing_ok=True)
    print("Quitado del inicio. Para detenerlo ahora, finaliza pythonw en el Administrador de tareas.")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="La oficina en una tablet por USB")
    parser.add_argument("--puerto", type=int, default=oficina_servidor.PUERTO_DEFAULT)
    parser.add_argument("--dispositivo", help="número de serie de la tablet (ver `adb devices`)")
    parser.add_argument("--instalar", action="store_true", help="arrancar oculto con Windows")
    parser.add_argument("--desinstalar", action="store_true", help="quitar del inicio de Windows")
    args = parser.parse_args(argv)
    if args.instalar:
        return instalar()
    if args.desinstalar:
        return desinstalar()
    return correr(args.puerto, args.dispositivo)


if __name__ == "__main__":
    raise SystemExit(main())
