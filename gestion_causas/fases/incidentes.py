"""Trabajador 'incidentes': reúne los problemas técnicos de cada corrida y los
manda a una sesión de Claude para que los arregle.

Flujo (Python puro; Claude solo interviene en el paso 4, y solo si se activa):

1. Recolecta: fases que terminaron con `error`, acciones con una excepción
   técnica, fallos del mapa de audiencias/hilos y tokens caídos del contexto.
2. Registra en `registro_incidentes.json`, deduplicado por huella (fase +
   mensaje sin números), contando cuántas veces se repite.
3. Autorresuelve: un incidente abierto cuya fase corrió bien sin repetirlo
   pasa a 'resuelto'.
4. Envía a Claude TODOS los incidentes de código pendientes en una sola
   sesión (`claude -p` dentro de un `git worktree` nuevo, en una rama
   `claude/incidente-*`: el código que usa la tarea programada no se toca).
   Activo por defecto; se apaga con `GESTION_CAUSAS_AUTOREPARAR=0` (también se
   puede disparar a mano con el comando `incidentes-enviar`). Modifica código
   y cuesta tokens, por eso el límite: máx. `MAX_INTENTOS` envíos por incidente, con `COOLDOWN_HORAS`
   entre envíos.

Los problemas de credenciales (tokens vencidos, login) NO se envían a Claude:
requieren a una persona y salen como acción en el panel. La sesión de Claude
nunca hace push, merge, ni toca registros, tokens ni correos; deja la rama
local para que la revises."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

from gestion_causas import bitacora as bitacora_mod
from gestion_causas import registro as registro_mod

MAX_INTENTOS = 2
COOLDOWN_HORAS = 24
TIMEOUT_SESION_SEGUNDOS = 1800
RAIZ_REPO = Path(__file__).resolve().parents[2]

_PATRON_TECNICO = re.compile(
    r"\b\w+(Error|Exception)\b|Traceback|no devolvi[óo] JSON|JSON válido", re.IGNORECASE
)
_PATRON_CREDENCIALES = re.compile(
    r"RefreshError|invalid_grant|token|credencial|login|autoriz|PermissionError|bloqueado", re.IGNORECASE
)

# Herramientas que se le entregan a la sesión (sin --dangerously-skip-permissions).
_HERRAMIENTAS_SESION = "Read,Grep,Glob,Edit,Write,Bash(git:*),Bash(python -m pytest:*)"


def _ruta(ruta) -> Path:
    return Path(ruta) if ruta else registro_mod.RUTA_REGISTRO_INCIDENTES


def huella(fase: str, mensaje: str) -> str:
    normal = re.sub(r"\d+", "N", f"{fase}|{mensaje}")[:300]
    return hashlib.sha1(normal.encode("utf-8")).hexdigest()[:10]


def _tipo(mensaje: str) -> str:
    return "credenciales" if _PATRON_CREDENCIALES.search(mensaje) else "codigo"


def recolectar(fases: dict, contexto_corrida: dict) -> list[dict]:
    """Lista de problemas {fase, mensaje, tipo} de esta corrida."""
    problemas = []
    for nombre, resultado in fases.items():
        if nombre == "incidentes":
            continue
        if resultado.get("error"):
            problemas.append({"fase": nombre, "mensaje": str(resultado["error"])})
        for accion in resultado.get("acciones") or []:
            if _PATRON_TECNICO.search(accion.get("que", "")):
                problemas.append({"fase": nombre, "mensaje": accion["que"]})
    for nombre, estado in (contexto_corrida.get("tokens") or {}).items():
        if not estado.get("ok", True):
            problemas.append({
                "fase": "contexto", "tipo": "credenciales",
                "mensaje": f"Token '{nombre}' no disponible: {estado.get('error', 'sin detalle')}",
            })
    for mapa in ("mapa_audiencias", "mapa_hilos"):
        info = contexto_corrida.get(mapa) or {}
        if info.get("error"):
            problemas.append({"fase": "contexto", "mensaje": f"{mapa}: {info['error']}"})
    for p in problemas:
        p.setdefault("tipo", _tipo(p["mensaje"]))
    return problemas


def registrar_problemas(problemas: list[dict], ahora: datetime, ruta=None) -> list[str]:
    """Da de alta/actualiza cada incidente. Devuelve las huellas vistas."""
    ruta = _ruta(ruta)
    vistas = []
    with registro_mod._lock(ruta):
        registro = registro_mod._cargar(ruta)
        for p in problemas:
            fp = huella(p["fase"], p["mensaje"])
            vistas.append(fp)
            inc = registro.get(fp) or {
                "id": fp, "fase": p["fase"], "tipo": p["tipo"], "veces": 0,
                "intentos": 0, "primera_vez": ahora.isoformat(), "estado": "abierto",
            }
            inc.update({"mensaje": p["mensaje"][:1500], "ultima_vez": ahora.isoformat()})
            inc["veces"] += 1
            if inc["estado"] == "resuelto":  # reapareció
                inc.update({"estado": "abierto", "intentos": 0, "ultimo_envio": None})
            registro[fp] = inc
        registro_mod._guardar(ruta, registro)
    return vistas


def autorresolver(fases_que_corrieron: set, vistas: list[str], ahora: datetime, ruta=None) -> list[str]:
    """Cierra los incidentes abiertos cuya fase corrió bien y no los repitió."""
    ruta = _ruta(ruta)
    resueltos = []
    with registro_mod._lock(ruta):
        registro = registro_mod._cargar(ruta)
        for fp, inc in registro.items():
            if inc["estado"] == "resuelto" or fp in vistas or inc["fase"] not in fases_que_corrieron:
                continue
            inc.update({"estado": "resuelto", "resuelto_en": ahora.isoformat()})
            resueltos.append(fp)
        registro_mod._guardar(ruta, registro)
    return resueltos


def cargar_incidentes(ruta=None) -> dict:
    return registro_mod._cargar(_ruta(ruta))


def resolver_incidente(incidente_id: str, nota: str = "", ruta=None) -> dict:
    ruta = _ruta(ruta)
    with registro_mod._lock(ruta):
        registro = registro_mod._cargar(ruta)
        if incidente_id not in registro:
            raise KeyError(f"No existe el incidente {incidente_id}")
        registro[incidente_id].update(
            {"estado": "resuelto", "resuelto_en": datetime.now().isoformat(), "nota": nota}
        )
        registro_mod._guardar(ruta, registro)
        return registro[incidente_id]


def _pendientes_de_envio(registro: dict, ahora: datetime, forzar: bool) -> list[dict]:
    pendientes = []
    for inc in registro.values():
        if inc["estado"] == "resuelto" or inc["tipo"] != "codigo":
            continue
        if not forzar and inc["intentos"] >= MAX_INTENTOS:
            continue
        ultimo = inc.get("ultimo_envio")
        if ultimo and not forzar and ahora - datetime.fromisoformat(ultimo) < timedelta(hours=COOLDOWN_HORAS):
            continue
        pendientes.append(inc)
    return sorted(pendientes, key=lambda i: i["primera_vez"])


def armar_prompt(incidentes: list[dict], rama: str) -> str:
    lista = "\n".join(
        f"{n}. [{i['id']}] fase '{i['fase']}', {i['veces']} vez/veces, última {i['ultima_vez'][:16]}\n"
        f"   {i['mensaje']}"
        for n, i in enumerate(incidentes, 1)
    )
    return f"""Eres el mantenedor del repo "Orquestador de causas" (driver Python que corre gestion causas laborales). \
El ciclo automático registró estos problemas técnicos. Diagnostícalos y corrígelos en el código.

Incidentes:
{lista}

Reglas:
- Estás en un git worktree en la rama `{rama}`. Lee README.md y los docstrings antes de tocar nada.
- Reproduce cada problema con un test (carpeta tests/) antes de arreglarlo; arreglo mínimo, sin refactors ajenos.
- Corre `python -m pytest -q` y compara con el estado previo: hay tests que ya fallaban por falta de tokens/repo externo; no los "arregles" ni los saltes.
- Haz un commit por incidente en esta rama. NO hagas push, merge ni cambies de rama.
- NO envíes correos, NO toques Gmail/Calendar, NO leas ni edites tokens (token_*.json) ni registro_*.json ni bitacora.md.
- Si un incidente no es un bug de código (datos, credenciales, servicio externo caído), no cambies código: explícalo.
Termina con un resumen corto: por cada id, "arreglado (commit)", "no es de código" o "no pude" y por qué."""


def _ejecutar_sesion_claude(prompt: str, rama: str, *, timeout: int = TIMEOUT_SESION_SEGUNDOS) -> str:
    """Crea un worktree nuevo en `rama` (el árbol principal no se toca) y corre
    `claude -p` ahí con herramientas acotadas. Devuelve la salida de Claude."""
    ejecutable = shutil.which("claude")
    if ejecutable is None:
        raise RuntimeError("No se encontró el ejecutable 'claude' en el PATH.")
    carpeta = RAIZ_REPO.parent / "incidentes-worktrees" / rama.split("/", 1)[-1]
    carpeta.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "worktree", "add", "-b", rama, str(carpeta)],
        cwd=RAIZ_REPO, check=True, capture_output=True, text=True, encoding="utf-8",
    )
    resultado = subprocess.run(
        [ejecutable, "-p", "--allowedTools", _HERRAMIENTAS_SESION, "--strict-mcp-config"],
        cwd=carpeta, input=prompt, capture_output=True, text=True, encoding="utf-8",
        timeout=timeout, check=False,
    )
    if resultado.returncode != 0:
        raise RuntimeError(f"claude -p terminó con código {resultado.returncode}: "
                           f"{(resultado.stderr or resultado.stdout)[:500]}")
    return f"[worktree {carpeta}]\n{resultado.stdout}"


def enviar_pendientes(
    *, ahora: datetime | None = None, forzar: bool = False, enviar=None, ruta=None
) -> dict:
    """Manda a Claude, en UNA sesión, los incidentes de código pendientes.
    `enviar(prompt, rama)` es inyectable para tests. Nunca lanza."""
    ahora = ahora or datetime.now()
    ruta = _ruta(ruta)
    registro = registro_mod._cargar(ruta)
    pendientes = _pendientes_de_envio(registro, ahora, forzar)
    if not pendientes:
        return {"enviados": [], "rama": None, "error": None}
    rama = f"claude/incidente-{ahora:%Y%m%d-%H%M}"
    ids = [i["id"] for i in pendientes]
    error, salida = None, ""
    try:
        salida = (enviar or _ejecutar_sesion_claude)(armar_prompt(pendientes, rama), rama)
    except Exception as e:  # noqa: BLE001 - un fallo externo no debe tumbar la corrida
        error = f"{type(e).__name__}: {e}"
    with registro_mod._lock(ruta):
        registro = registro_mod._cargar(ruta)
        for fp in ids:
            registro[fp].update({
                "intentos": registro[fp]["intentos"] + 1, "ultimo_envio": ahora.isoformat(),
                "estado": "abierto" if error else "enviado", "rama": rama,
                "resultado_sesion": error or salida[-1500:],
            })
        registro_mod._guardar(ruta, registro)
    bitacora_mod.registrar(
        f"incidentes: {len(ids)} incidente(s) {'NO pudieron enviarse' if error else 'enviados'} "
        f"a Claude (rama {rama}){f' — {error}' if error else ''}"
    )
    return {"enviados": ids, "rama": rama, "error": error}


def _autoreparar_activo() -> bool:
    """Activo por defecto; `GESTION_CAUSAS_AUTOREPARAR=0` lo apaga."""
    return os.environ.get("GESTION_CAUSAS_AUTOREPARAR", "1").strip().lower() not in ("0", "false", "no")


def correr(
    fases: dict, contexto_corrida: dict, *, ahora: datetime | None = None, enviar=None, ruta=None
) -> dict:
    """Recolecta, registra, autorresuelve y (si está activo) envía a Claude."""
    ahora = ahora or datetime.now()
    problemas = recolectar(fases, contexto_corrida)
    vistas = registrar_problemas(problemas, ahora, ruta)
    corrieron = {n for n, r in fases.items() if n != "incidentes" and not r.get("resultado")}
    corrieron.add("contexto")
    resueltos = autorresolver(corrieron, vistas, ahora, ruta)

    envio = {"enviados": [], "rama": None, "error": None}
    if _autoreparar_activo():
        envio = enviar_pendientes(ahora=ahora, enviar=enviar, ruta=ruta)

    abiertos = [i for i in cargar_incidentes(ruta).values() if i["estado"] != "resuelto"]
    acciones, items, notas = [], [], []
    for i in sorted(abiertos, key=lambda i: i["primera_vez"]):
        titulo = f"[{i['id']}] {i['fase']}: {i['mensaje'][:140]}"
        items.append({"rit": "", "titulo": titulo, "detalle": f"{i['veces']} vez/veces, estado {i['estado']}"})
        if i["tipo"] == "credenciales":
            que, urg = f"Reautorizar/revisar credenciales — {titulo}", "alta"
        elif i["estado"] == "enviado":
            que, urg = f"Incidente enviado a Claude, revisar la rama {i.get('rama')} — {titulo}", "media"
        elif _autoreparar_activo():
            que, urg = f"Incidente técnico sin resolver (intentos: {i['intentos']}) — {titulo}", "media"
        else:
            que, urg = (f"Incidente técnico — envíalo a Claude con `python -m gestion_causas.cli "
                        f"incidentes-enviar` — {titulo}"), "media"
        acciones.append({"rit": "", "que": que, "urgencia": urg})
    if envio["error"]:
        notas.append({"tipo": "envio_fallido", "detalle": f"No se pudo abrir la sesión de Claude: {envio['error']}"})

    return {
        "fase": "incidentes",
        "titular": f"{len(abiertos)} incidente(s) abierto(s), {len(resueltos)} resuelto(s) solos" if abiertos or resueltos
        else "Sin incidentes técnicos",
        "metricas": [
            {"etiqueta": "Incidentes abiertos", "valor": len(abiertos)},
            {"etiqueta": "Detectados en esta corrida", "valor": len(vistas)},
            {"etiqueta": "Autorresueltos", "valor": len(resueltos)},
            {"etiqueta": "Enviados a Claude", "valor": len(envio["enviados"])},
        ],
        "items": items, "acciones": acciones, "notas": notas, "error": None,
    }
