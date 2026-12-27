"""Puente entre la oficina y PhoneBox (solo biblioteca estándar).

Uso:
    python -m gestion_causas.phonebox_puente [--url URL] [--intervalo 60]
        [--una-vez] [--con-nombres] [--sin-avisos] [--demo]

Cada `intervalo` segundos arma un resumen de `oficina.estado_oficina()` y lo
empuja a PhoneBox (`/api/push/oficina`), y avisa (`/api/notify`) cuando
aparece una decisión nueva. Solo lee los registros, nunca los modifica, y lee
una copia (ver `leer_instantanea`) para no estorbarle las escrituras al ciclo.

PRIVACIDAD: el resumen se arma campo por campo (lista blanca). Nunca salen
nombres, carátulas (salvo `--con-nombres`), empresas, destinatarios, correos,
thread_id, montos, titulares ni mensajes de excepción, y solo se puede
enviar a una dirección de este mismo equipo (loopback).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from . import oficina as oficina_mod
from . import registro as registro_mod

URL_DEFAULT = "http://127.0.0.1:8770"
CLAVE_PUSH = "oficina"
TTL_SEG = 300
INTERVALO_DEFAULT = 60.0
# Con un intervalo de a lo más la mitad del ttl, perder un envío no alcanza
# para que PhoneBox borre la clave.
INTERVALO_MIN = 5.0
INTERVALO_MAX = TTL_SEG / 2
TIMEOUT_SEG = 10.0

MAX_DECISIONES = 30
MAX_AUDIENCIAS = 20
MAX_BYTES = 64 * 1024
MAX_CARATULA = 120
MAX_RITS_EN_AVISO = 5

PREFIJO_COPIAS = "oficina-puente-"
EDAD_HUERFANA_SEG = 600  # una lectura en curso dura mucho menos
# Puerto de 127.0.0.1 que se toma mientras corre el bucle (instancia única).
PUERTO_INSTANCIA = 47811
CODIGO_YA_CORRIENDO = 3

ERROR_LECTURA = "No se pudo leer la oficina"
TITULO_AVISO = "Oficina de causas"

# `texto` sale de acá según el tipo, nunca de `que`/`detalle`.
TEXTOS = {
    "cierre": "Confirmar cierre",
    "pedido": "Pedido en gestión manual",
    "insistencia": "Insistencia pendiente",
    "audiencia": "Informar resultado de audiencia",
    "novedad": "Informar novedad de la causa",
    "info": "Aviso de la última corrida",
}
_ESTADOS_PERSONAJE = ("ok", "error", "sin_datos", "no_aplica")
_ORDEN_URGENCIA = {"alta": 0, "media": 1, "baja": 2}
_TURNOS = ("manana", "resto")  # los que arma cli contexto-corrida
_PATRON_RIT = re.compile(r"[A-Z]{1,3}-[0-9]{1,6}-[0-9]{4}")


# ── Resumen (funciones puras) ─────────────────────────────────────────────
def _rit(valor) -> str:
    """El RIT del registro es texto libre: solo sale si parece un RIT."""
    if not isinstance(valor, str) or len(valor) > 40:
        return ""
    rit = registro_mod.normalizar_rit(valor)
    # Un salto de línea en medio delata texto pegado, no un RIT.
    if "\n" in valor.strip():
        return ""
    return rit if _PATRON_RIT.fullmatch(rit) else ""


def _tipo_audiencia(valor) -> str:
    """El tipo viene del título del evento de calendario: lista cerrada."""
    texto = oficina_mod._sin_tildes(valor[:200]) if isinstance(valor, str) else ""
    for buscado, tipo in (("juicio", "Juicio"), ("unica", "Única"), ("preparatoria", "Preparatoria")):
        if buscado in texto:
            return tipo
    return "Audiencia"


def _fecha(valor) -> date | None:
    try:
        return date.fromisoformat(str(valor)[:10])
    except ValueError:
        return None


def _caratula(valor) -> str:
    """Recortada y sin caracteres de control ni sustitutos sueltos (que no
    se pueden codificar en UTF-8)."""
    if not isinstance(valor, str):
        return ""
    return "".join(c for c in valor[:MAX_CARATULA] if c.isprintable())


def _entero(valor) -> int:
    return min(max(valor, 0), 9999) if isinstance(valor, int) else 0


def _corrida(corrida: dict | None) -> dict | None:
    if not corrida:
        return None
    try:
        generado = datetime.fromisoformat(str(corrida.get("generado_en"))).isoformat(timespec="seconds")
    except ValueError:
        generado = None
    turno = corrida.get("corrida")
    return {"generado_en": generado, "turno": turno if turno in _TURNOS else ""}


def serializar(cuerpo: dict) -> bytes:
    return json.dumps(cuerpo, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def resumen(estado: dict, *, con_nombres: bool = False) -> dict:
    """El cuerpo que se empuja a PhoneBox, armado desde `estado_oficina`
    eligiendo los campos uno por uno. No modifica `estado`."""
    hoy = _fecha(estado.get("hoy")) or date.today()

    por_clave = {p.get("clave"): p for p in estado["personajes"]}
    personajes = []
    for personaje in oficina_mod.PERSONAJES:
        datos = por_clave.get(personaje["clave"]) or {}
        estado_personaje = datos.get("estado")
        personajes.append({
            "clave": personaje["clave"],
            "nombre": personaje["nombre"],
            "estado": estado_personaje if estado_personaje in _ESTADOS_PERSONAJE else "sin_datos",
            "pendientes": _entero(datos.get("pendientes")),
        })

    decisiones = []
    for d in estado["decisiones"]:
        accionable = bool(d.get("accionable"))
        tipo = d.get("tipo") if accionable and d.get("tipo") in tuple(TEXTOS) else "info"
        urgencia = d.get("urgencia") if d.get("urgencia") in tuple(_ORDEN_URGENCIA) else "media"
        item = {"rit": _rit(d.get("rit")), "tipo": tipo, "texto": TEXTOS[tipo], "urgencia": urgencia}
        if con_nombres:
            item["caratula"] = _caratula(d.get("caratula"))
        decisiones.append(((not accionable, _ORDEN_URGENCIA[urgencia]), item))
    decisiones.sort(key=lambda par: par[0])

    audiencias = []
    for a in estado["audiencias"]:
        fecha = _fecha(a.get("fecha"))
        if fecha is None or fecha < hoy:
            continue
        item = {"rit": _rit(a.get("rit")), "fecha": fecha.isoformat(), "tipo": _tipo_audiencia(a.get("tipo"))}
        if con_nombres:
            item["caratula"] = _caratula(a.get("caratula"))
        audiencias.append(item)
    audiencias.sort(key=lambda a: (a["fecha"], a["rit"]))

    cuerpo = {
        "v": 1,
        "hoy": hoy.isoformat(),
        "corrida": _corrida(estado.get("corrida")),
        "error": None,
        "personajes": personajes,
        "decisiones": {
            "total": len(decisiones),
            "accionables": sum(1 for d in estado["decisiones"] if d.get("accionable")),
            "items": [item for _, item in decisiones[:MAX_DECISIONES]],
        },
        "audiencias": {"total": len(audiencias), "items": audiencias[:MAX_AUDIENCIAS]},
    }
    # Red de seguridad: con los recortes de arriba no debería hacer falta.
    while len(serializar(cuerpo)) >= MAX_BYTES:
        lista = max((cuerpo["decisiones"]["items"], cuerpo["audiencias"]["items"]), key=len)
        lista.pop()
    return cuerpo


def resumen_error(hoy: date | None = None) -> dict:
    """Cuerpo cuando no se pudo leer la oficina: genérico, sin la excepción."""
    return {
        "v": 1,
        "hoy": (hoy or date.today()).isoformat(),
        "corrida": None,
        "error": ERROR_LECTURA,
        "personajes": [],
        "decisiones": {"total": 0, "accionables": 0, "items": []},
        "audiencias": {"total": 0, "items": []},
    }


# ── Instantánea de los archivos ───────────────────────────────────────────
# En Windows, `os.replace` falla si otro proceso tiene abierto el archivo de
# destino: leer un registro mientras el ciclo lo guarda podría hacerle perder
# la escritura. Por eso cada archivo se copia y la oficina trabaja sobre las
# copias.
_cache_sin_lock: dict = {}  # ruta -> (firma, bytes)


def _leer_registro(ruta: Path) -> bytes | None:
    """Bytes del registro, leídos con su lock (el mismo de los escritores) y
    soltado enseguida. None si no existe: ahí no se crea ningún lock."""
    if not ruta.exists():
        return None
    with registro_mod._lock(ruta):
        try:
            return ruta.read_bytes()
        except FileNotFoundError:
            return None


def _leer_sin_lock(ruta: Path) -> bytes | None:
    """Para los archivos que se escriben sin lock: solo se abren cuando
    cambiaron (mirar fecha y tamaño no estorba al escritor)."""
    try:
        info = ruta.stat()
    except FileNotFoundError:
        return None
    firma = (info.st_mtime_ns, info.st_size, info.st_ino)
    guardado = _cache_sin_lock.get(str(ruta))
    if guardado and guardado[0] == firma:
        return guardado[1]
    datos = ruta.read_bytes()
    _cache_sin_lock[str(ruta)] = (firma, datos)
    return datos


def _copiar_mapa(corrida: bytes, destino: Path) -> bytes:
    """La corrida nombra el mapa de audiencias por su ruta: se copia también
    y la copia de la corrida pasa a apuntar a esa copia."""
    try:
        datos = json.loads(corrida.decode("utf-8"))
        original = datos.get("mapa_audiencias_ruta")
    except (ValueError, AttributeError):
        return corrida  # a medio escribir o con otra forma: la oficina decide
    if not original:
        return corrida
    try:
        mapa = _leer_sin_lock(Path(original))
    except OSError:
        mapa = None  # la oficina también sigue sin mapa si no puede leerlo
    if mapa is not None:
        destino.write_bytes(mapa)
    datos["mapa_audiencias_ruta"] = str(destino)
    return json.dumps(datos).encode("utf-8")


def leer_instantanea(
    hoy: date | None = None,
    *,
    ruta_causas: Path = registro_mod.RUTA_REGISTRO_CAUSAS,
    ruta_pedidos: Path = registro_mod.RUTA_REGISTRO_PEDIDOS,
    ruta_seguimiento: Path = registro_mod.RUTA_REGISTRO_SEGUIMIENTO,
    ruta_ultima_corrida: Path = oficina_mod.RUTA_ULTIMA_CORRIDA,
) -> dict:
    """`estado_oficina` sobre copias temporales. Los locks se toman de a uno,
    nunca dos a la vez, para no poder interbloquearse con el ciclo.

    Sin registro de causas lanza: mostrar 0 decisiones se leería como "todo
    al día". Pedidos y seguimiento pueden no existir."""
    # mkdtemp crea la carpeta privada (solo el usuario actual).
    with tempfile.TemporaryDirectory(prefix=PREFIJO_COPIAS, ignore_cleanup_errors=True) as carpeta:
        copias = {}
        for nombre, ruta in (("ruta_causas", ruta_causas), ("ruta_pedidos", ruta_pedidos),
                             ("ruta_seguimiento", ruta_seguimiento)):
            copias[nombre] = Path(carpeta) / f"{nombre}.json"
            datos = _leer_registro(Path(ruta))
            if datos is None and nombre == "ruta_causas":
                raise FileNotFoundError("no está el registro de causas")
            if datos is not None:
                copias[nombre].write_bytes(datos)
        copias["ruta_ultima_corrida"] = Path(carpeta) / "corrida.json"
        corrida = _leer_sin_lock(Path(ruta_ultima_corrida))
        if corrida is not None:
            copias["ruta_ultima_corrida"].write_bytes(_copiar_mapa(corrida, Path(carpeta) / "mapa.json"))
        return oficina_mod.estado_oficina(hoy or date.today(), **copias)


def limpiar_huerfanas() -> None:
    """Borra las copias que dejó un puente matado a la fuerza (traen nombres).
    Solo carpetas reales con nuestro prefijo, sin seguir enlaces; ningún
    fallo impide arrancar."""
    limite = time.time() - EDAD_HUERFANA_SEG
    try:
        with os.scandir(tempfile.gettempdir()) as entradas:
            candidatas = [e for e in entradas if e.name.startswith(PREFIJO_COPIAS)]
    except OSError:
        return
    for entrada in candidatas:
        try:
            if not entrada.is_dir(follow_symlinks=False):
                continue
            info = entrada.stat(follow_symlinks=False)
            # 0x400: punto de reanálisis de Windows (una unión no es un symlink).
            if getattr(info, "st_file_attributes", 0) & 0x400 or info.st_mtime > limite:
                continue
            shutil.rmtree(entrada.path, ignore_errors=True)
        except OSError:
            continue


# ── Instancia única ───────────────────────────────────────────────────────
def tomar_instancia() -> socket.socket | None:
    """Reserva un puerto de 127.0.0.1 mientras corre el bucle: dos puentes
    duplicarían los avisos. El sistema lo libera solo si el proceso muere.
    None si ya está tomado."""
    reserva = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        # En Windows, sin esto otro proceso podría tomar el mismo puerto.
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            reserva.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        reserva.bind(("127.0.0.1", PUERTO_INSTANCIA))
    except OSError:
        reserva.close()
        return None
    return reserva


# ── Cliente HTTP ──────────────────────────────────────────────────────────
def validar_url(url: str) -> str:
    """Solo `http://` hacia este mismo equipo. Devuelve la URL base rearmada
    desde sus partes, para que se conecte a lo mismo que se validó."""
    rechazo = ValueError(
        "URL de PhoneBox no permitida: solo se acepta http de loopback "
        "(127.0.0.1 o localhost), para no mandar datos fuera del equipo."
    )
    try:
        partes = urlsplit(url)
        puerto = partes.port
    except ValueError:
        raise rechazo from None
    host = partes.hostname
    # Sin ::1: PhoneBox responde 403 a ese Host.
    if (partes.scheme != "http" or host not in ("127.0.0.1", "localhost") or "@" in partes.netloc
            or partes.path not in ("", "/") or partes.query or partes.fragment or puerto == 0):
        raise rechazo
    return f"http://{host}" + (f":{puerto}" if puerto else "")


class _SinRedirecciones(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # el 3xx queda como HTTPError
        return None


class Cliente:
    def __init__(self, url: str = URL_DEFAULT, *, timeout: float = TIMEOUT_SEG):
        self.url = validar_url(url)
        self.timeout = timeout
        # ProxyHandler vacío: ignora los proxies del entorno y del sistema.
        self._abridor = urllib.request.build_opener(urllib.request.ProxyHandler({}), _SinRedirecciones)

    def _post(self, ruta: str, datos: bytes) -> None:
        peticion = urllib.request.Request(
            self.url + ruta, data=datos, method="POST", headers={"Content-Type": "application/json"}
        )
        with self._abridor.open(peticion, timeout=self.timeout) as respuesta:
            respuesta.read()

    def empujar(self, cuerpo: dict) -> None:
        self._post(f"/api/push/{CLAVE_PUSH}?ttl={TTL_SEG}", serializar(cuerpo))

    def avisar(self, texto: str) -> None:
        self._post("/api/notify", serializar({"title": TITULO_AVISO, "text": texto, "level": "warn"}))


# ── Ciclo ─────────────────────────────────────────────────────────────────
def _anotar(mensaje: str) -> None:
    """Imprimir nunca puede botar el proceso (consola de Windows sin UTF-8,
    salida cerrada o inexistente con pythonw)."""
    linea = f"{datetime.now():%H:%M:%S} {mensaje}"
    try:
        try:
            print(linea, flush=True)
        except UnicodeError:
            print(linea.encode("ascii", "replace").decode("ascii"), flush=True)
    except Exception:
        pass


def _nombre_error(e: Exception) -> str:
    if isinstance(e, urllib.error.HTTPError):
        return f"HTTP {e.code}"
    return type(e).__name__


def _identidades(estado: dict) -> dict:
    """Decisiones accionables -> RIT. La identidad usa thread_id y fecha (dos
    pedidos de un mismo RIT son dos decisiones), pero vive solo en memoria."""
    return {
        tuple(str(d.get(k) or "") for k in ("tipo", "rit", "thread_id", "fecha")): _rit(d.get("rit"))
        for d in estado["decisiones"] if d.get("accionable")
    }


def texto_aviso(nuevas: dict) -> str:
    rits = list(dict.fromkeys(rit for rit in nuevas.values() if rit))
    if len(nuevas) == 1:
        tipo = next(iter(nuevas))[0]
        texto = f"Nueva decisión pendiente: {TEXTOS.get(tipo, TEXTOS['info'])}"
        return f"{texto} ({rits[0]})" if rits else texto
    texto = f"{len(nuevas)} decisiones nuevas pendientes"
    if rits:
        texto += ": " + ", ".join(rits[:MAX_RITS_EN_AVISO])
        if len(rits) > MAX_RITS_EN_AVISO:
            texto += f" y {len(rits) - MAX_RITS_EN_AVISO} más"
    return texto


class Puente:
    def __init__(self, cliente: Cliente, leer_estado, *, con_nombres: bool = False, avisar: bool = True,
                 anotar=_anotar):
        self.cliente = cliente
        self.leer_estado = leer_estado
        self.con_nombres = con_nombres
        self.avisar = avisar
        self.anotar = anotar
        self._avisadas: set | None = None  # None: todavía no hay línea base
        self._fallas: dict = {}

    def _situacion(self, paso: str, falla: str | None, al_fallar: str, al_volver: str) -> None:
        """Anota solo cuando cambia la situación de ese paso."""
        if self._fallas.get(paso) == falla:
            return
        self._fallas[paso] = falla
        self.anotar(f"{al_fallar} ({falla})" if falla else al_volver)

    def ciclo(self) -> bool:
        """Lee, empuja y avisa. Devuelve si el empuje llegó a PhoneBox."""
        actuales = None
        try:
            estado = self.leer_estado()
            cuerpo = resumen(estado, con_nombres=self.con_nombres)
            actuales = _identidades(estado)
            falla = None
        except Exception as e:
            cuerpo = resumen_error()
            falla = _nombre_error(e)
        self._situacion("lectura", falla, ERROR_LECTURA, "La oficina se volvió a leer")

        try:
            self.cliente.empujar(cuerpo)
            enviado, falla = True, None
        except Exception as e:
            enviado, falla = False, _nombre_error(e)
        self._situacion("envio", falla, "No se pudo enviar a PhoneBox", "PhoneBox vuelve a recibir")

        if actuales is not None:  # una lectura fallida no altera lo conocido
            self._avisar_nuevas(actuales)
        return enviado

    def _avisar_nuevas(self, actuales: dict) -> None:
        if self._avisadas is None:
            self._avisadas = set(actuales)
            return
        self._avisadas &= set(actuales)  # lo resuelto se olvida: si vuelve, avisa
        nuevas = {k: v for k, v in actuales.items() if k not in self._avisadas}
        if not nuevas or not self.avisar:
            return
        try:
            self.cliente.avisar(texto_aviso(nuevas))
        except Exception as e:  # quedan sin marcar: se reintenta en el ciclo siguiente
            self._situacion("aviso", _nombre_error(e), "No se pudo enviar el aviso", "")
            return
        self._avisadas |= set(nuevas)
        self._situacion("aviso", None, "", "Los avisos vuelven a llegar")

    def correr(self, intervalo: float, *, esperar=time.sleep) -> int:
        """Ciclos hasta Ctrl+C."""
        try:
            while True:
                try:
                    self.ciclo()
                except Exception as e:  # nada debe matar el bucle
                    self._situacion("ciclo", _nombre_error(e), "Falló el ciclo", "")
                esperar(intervalo)
        except KeyboardInterrupt:
            self.anotar("Puente detenido")
        return 0


# ── Demo ──────────────────────────────────────────────────────────────────
def estado_demo(hoy: date | None = None) -> dict:
    """Datos inventados con la forma de `estado_oficina`, con todos los
    estados y tipos representados. No lee ningún registro."""
    hoy = hoy or date.today()
    estados = ("ok", "ok", "error", "no_aplica", "ok", "sin_datos", "ok")
    decisiones = [
        {"tipo": tipo, "accionable": tipo is not None, "urgencia": urgencia, "rit": f"O-{900 + i}-{hoy.year}",
         "thread_id": f"demo-{i}", "caratula": f"Persona Ficticia {i} con Empresa Inventada"}
        for i, (tipo, urgencia) in enumerate((
            ("cierre", "alta"), ("pedido", "alta"), ("audiencia", "alta"),
            ("insistencia", "media"), ("novedad", "media"), (None, "baja"),
        ), start=1)
    ]
    audiencias = [
        {"rit": f"{letra}-{950 + i}-{hoy.year}", "fecha": (hoy + timedelta(days=dias)).isoformat(), "tipo": tipo,
         "caratula": f"Persona Ficticia {i} con Empresa Inventada"}
        for i, (letra, dias, tipo) in enumerate(
            (("O", 0, "Juicio"), ("M", 3, "Única"), ("T", 8, "Preparatoria"), ("O", 21, "Ambiguo")), start=1
        )
    ]
    return {
        "hoy": hoy.isoformat(),
        "corrida": {"corrida": "manana", "generado_en": f"{hoy.isoformat()}T09:05:00"},
        "personajes": [
            {"clave": p["clave"], "estado": estado, "pendientes": int(estado == "ok")}
            for p, estado in zip(oficina_mod.PERSONAJES, estados)
        ],
        "decisiones": decisiones,
        "audiencias": audiencias,
    }


# ── CLI ───────────────────────────────────────────────────────────────────
def _leer_oficina() -> dict:
    return leer_instantanea()


def main(argv=None) -> int:
    for flujo in (sys.stdout, sys.stderr):  # tildes en una consola que no las soporta
        try:
            flujo.reconfigure(errors="replace")
        except Exception:
            pass
    parser = argparse.ArgumentParser(description="Puente entre la oficina y PhoneBox")
    parser.add_argument("--url", default=os.environ.get("PHONEBOX_URL") or URL_DEFAULT,
                        help=f"PhoneBox en este equipo (PHONEBOX_URL; por defecto {URL_DEFAULT})")
    parser.add_argument("--intervalo", type=float, default=INTERVALO_DEFAULT,
                        help=f"segundos entre envíos ({INTERVALO_MIN:g} a {INTERVALO_MAX:g})")
    parser.add_argument("--una-vez", action="store_true", help="un solo envío (no genera avisos) y salir")
    parser.add_argument("--con-nombres", action="store_true", help="incluir carátulas (apagado por defecto)")
    parser.add_argument("--sin-avisos", action="store_true", help="no avisar decisiones nuevas")
    parser.add_argument("--demo", action="store_true", help="datos inventados, sin leer registros")
    args = parser.parse_args(argv)

    if not INTERVALO_MIN <= args.intervalo <= INTERVALO_MAX:  # también rechaza nan
        parser.error(f"--intervalo debe estar entre {INTERVALO_MIN:g} y {INTERVALO_MAX:g} "
                     f"segundos (el dato vence a los {TTL_SEG})")
    try:
        cliente = Cliente(args.url)
    except ValueError as e:
        parser.error(str(e))

    puente = Puente(cliente, estado_demo if args.demo else _leer_oficina,
                    con_nombres=args.con_nombres, avisar=not args.sin_avisos)
    reserva = None
    if not (args.una_vez or args.demo):
        reserva = tomar_instancia()
        if reserva is None:
            _anotar(f"Ya hay otro puente corriendo (o el puerto {PUERTO_INSTANCIA} de 127.0.0.1 está "
                    "ocupado por otro programa); este no arranca.")
            return CODIGO_YA_CORRIENDO
    try:
        if not args.demo:
            limpiar_huerfanas()
        if args.una_vez:
            return 0 if puente.ciclo() else 1
        _anotar(f"Puente hacia {cliente.url} cada {args.intervalo:g} s  (Ctrl+C para cerrar)")
        return puente.correr(args.intervalo)
    finally:
        if reserva is not None:
            reserva.close()


if __name__ == "__main__":
    raise SystemExit(main())
