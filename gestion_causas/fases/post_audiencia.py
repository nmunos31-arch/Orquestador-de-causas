"""Fase 'post_audiencia': el trabajador que pregunta qué pasó con una audiencia
de juicio o única una vez que su fecha ya pasó.

Python puro, sin Claude ni Gmail: solo lee el mapa de audiencias de la corrida
y el registro de causas.

1. Sincroniza: para cada causa VIGENTE con una audiencia futura en el
   calendario, guarda su fecha y tipo en `audiencia_seguimiento`. El
   calendario solo trae audiencias futuras, así que esta foto es lo que
   permite saber, cuando la fecha pasa, de qué audiencia se trataba.
2. Pregunta: toda causa vigente cuya audiencia de Juicio/Única ya pasó y no
   tiene respuesta para esa fecha queda como acción de urgencia alta en el
   panel, cada corrida, hasta que Nico responda con
   `python -m gestion_causas.cli responder-audiencia ...`.

Solo causas vigentes (no cerradas y sin `etapa_procesal`); las audiencias
preparatorias no se preguntan. Nunca modifica el calendario ni envía correos."""

from __future__ import annotations

from datetime import date
from pathlib import Path

from gestion_causas import bitacora as bitacora_mod
from gestion_causas import registro as registro_mod
from gestion_causas.mapas import leer_mapa_audiencias

TIPOS_QUE_SE_PREGUNTAN = ("Juicio", "Única")


def _sincronizar_audiencias(mapa: dict, ruta_registro_causas: Path) -> int:
    """Guarda `audiencia_seguimiento` {fecha, tipo} de las causas vigentes
    cuya próxima audiencia (según el calendario) cambió. Devuelve cuántas
    actualizó."""
    actualizadas = 0
    for causa in registro_mod.cargar_registro_causas(ruta_registro_causas).values():
        if not registro_mod.causa_vigente(causa):
            continue
        audiencia = mapa.get(causa.get("rit", ""))
        if not audiencia or not audiencia.get("fecha"):
            continue
        nueva = {"fecha": audiencia["fecha"], "tipo": audiencia.get("tipo")}
        if causa.get("audiencia_seguimiento") == nueva:
            continue
        registro_mod.registrar_causa(
            causa["rit"], {"audiencia_seguimiento": nueva}, ruta=ruta_registro_causas
        )
        actualizadas += 1
    return actualizadas


def _formato(fecha_iso: str) -> str:
    anio, mes, dia = fecha_iso.split("-")
    return f"{dia}-{mes}-{anio}"


def correr(contexto_corrida: dict, *, ruta_registro_causas: Path = registro_mod.RUTA_REGISTRO_CAUSAS) -> dict:
    hoy = date.fromisoformat(contexto_corrida["fecha_hoy"]) if contexto_corrida.get("fecha_hoy") else date.today()
    mapa = leer_mapa_audiencias(contexto_corrida).get("rit_a_audiencia", {})

    sincronizadas = _sincronizar_audiencias(mapa, ruta_registro_causas)
    pendientes = registro_mod.audiencias_sin_resultado(hoy=hoy, ruta=ruta_registro_causas)

    opciones = "|".join(registro_mod.RESULTADOS_AUDIENCIA)
    items, acciones = [], []
    for a in pendientes:
        caratula = " con ".join(x for x in (a["demandante"], a["empresa"]) if x)
        que = (
            f"¿Qué pasó en la audiencia {a['tipo'].lower()} del {_formato(a['fecha'])}"
            f"{f' ({caratula})' if caratula else ''}? Opciones: esperar nueva audiencia, "
            f"suspendida, reprogramada o llamado a acuerdo. Responde con: "
            f"responder-audiencia --rit {a['rit']} --resultado <{opciones}> "
            f"[--nueva-fecha AAAA-MM-DD] [--nota \"...\"]"
        )
        acciones.append({"rit": a["rit"], "que": que, "urgencia": "alta"})
        items.append({
            "rit": a["rit"],
            "titulo": caratula,
            "detalle": f"Audiencia {a['tipo']} del {_formato(a['fecha'])}, hace {a['dias']} día(s), sin respuesta",
        })

    if pendientes:
        bitacora_mod.registrar(
            f"post_audiencia: {len(pendientes)} audiencia(s) vencida(s) esperando respuesta de Nico"
        )

    return {
        "fase": "post_audiencia",
        "titular": (
            f"{len(pendientes)} audiencia(s) vencida(s) sin resultado informado"
            if pendientes else "Ninguna audiencia vencida pendiente de respuesta"
        ),
        "metricas": [
            {"etiqueta": "Audiencias por responder", "valor": len(pendientes)},
            {"etiqueta": "Audiencias futuras seguidas", "valor": sincronizadas},
        ],
        "items": items,
        "acciones": acciones,
        "notas": [],
        "error": None,
    }
