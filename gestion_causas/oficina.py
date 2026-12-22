"""Datos y acciones de la "oficina": la vista interactiva que en el futuro
reemplaza al correo del panel de estado.

Cada fase del ciclo es un personaje con su último reporte (leído de
`_ultima_corrida.json`, que escribe `ciclo.correr_y_enviar_panel`). Las
decisiones de Nico que hoy se hacen a mano en los JSON o por CLI se
resuelven con un clic:

- confirmar el cierre de una causa con pago recibido
  (`estado_acuerdo: pago_recibido_pendiente_confirmar` -> `causa_cerrada: true`);
- cerrar un pedido que quedó en `gestion_manual` (misma lógica que
  `cli cerrar-pedido --estado completo`).

No calcula nada nuevo: reutiliza las funciones de `panel.py` que ya arman
el correo, para que la oficina y el correo muestren lo mismo.
"""

from __future__ import annotations

import json
import unicodedata
from datetime import date
from pathlib import Path

from . import bitacora as bitacora_mod
from . import panel as panel_mod
from . import registro as registro_mod
from .fases.post_audiencia import resumen_pedido

RUTA_ULTIMA_CORRIDA = Path(__file__).parent / "_ultima_corrida.json"

ESTADO_PAGO_PENDIENTE_CONFIRMAR = "pago_recibido_pendiente_confirmar"

# Un personaje por fase, en el mismo orden en que el correo muestra el
# resumen (ciclo.ORDEN_PANEL). `nombre` es el apodo del personaje; `rol` es
# la misma etiqueta que usa el correo (panel._FASE_ETIQUETAS).
PERSONAJES = (
    {"clave": "calendario", "nombre": "Vigía", "rol": panel_mod._FASE_ETIQUETAS["calendario"]},
    {"clave": "smu", "nombre": "Recepción", "rol": panel_mod._FASE_ETIQUETAS["smu"]},
    {"clave": "goteo", "nombre": "Archivista", "rol": panel_mod._FASE_ETIQUETAS["goteo"]},
    {"clave": "agenda", "nombre": "Redactora", "rol": panel_mod._FASE_ETIQUETAS["agenda"]},
    {"clave": "seguimiento", "nombre": "Insistidor", "rol": panel_mod._FASE_ETIQUETAS["seguimiento"]},
    {"clave": "post_audiencia", "nombre": "Relator", "rol": panel_mod._FASE_ETIQUETAS["post_audiencia"]},
    {"clave": "incidentes", "nombre": "Mecánico", "rol": panel_mod._FASE_ETIQUETAS["incidentes"]},
)


class DecisionInvalida(ValueError):
    """La decisión pedida no corresponde al estado actual del registro
    (causa inexistente, ya cerrada, pedido que no está en gestión manual...)."""


def _sin_tildes(texto: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFD", texto or "") if unicodedata.category(c) != "Mn"
    ).lower()


def cargar_ultima_corrida(ruta: Path = RUTA_ULTIMA_CORRIDA) -> dict | None:
    ruta = Path(ruta)
    if not ruta.exists():
        return None
    try:
        return json.loads(ruta.read_text(encoding="utf-8"))
    except ValueError:
        return None


def _estado_personaje(reporte: dict | None) -> str:
    if reporte is None:
        return "sin_datos"
    if reporte.get("error"):
        return "error"
    if not reporte.get("titular") and str(reporte.get("resultado", "")).startswith("No aplica"):
        return "no_aplica"
    return "ok"


def _decisiones_accionables(causas_registro: dict, pedidos_registro: dict, rits_terminados: set) -> list:
    """Lee el estado vivo de los registros (no el de la última corrida), para
    que una decisión ya tomada desaparezca apenas se confirma."""
    decisiones = []
    for causa in causas_registro.values():
        if causa.get("causa_cerrada") or causa.get("estado_acuerdo") != ESTADO_PAGO_PENDIENTE_CONFIRMAR:
            continue
        demandante = causa.get("demandante") or causa.get("trabajador_demandado") or ""
        decisiones.append({
            "tipo": "cierre",
            "accionable": True,
            "origen": "goteo",
            "rit": causa.get("rit", ""),
            "caratula": panel_mod._caratula(demandante, causa.get("empresa", "")),
            "que": f"Pago recibido para {demandante} — confirmar cierre de la causa",
            "urgencia": "alta",
        })
    for thread_id, pedido in pedidos_registro.items():
        if pedido.get("estado") != "gestion_manual" or (
                pedido.get("rit") and registro_mod.normalizar_rit(pedido["rit"]) in rits_terminados):
            continue
        rit = pedido.get("rit") or ""
        causa = causas_registro.get(registro_mod.normalizar_rit(rit)) if rit else None
        caratula = ""
        if causa:
            caratula = panel_mod._caratula(
                causa.get("demandante") or causa.get("trabajador_demandado") or "", causa.get("empresa", "")
            )
        detalle = []
        if pedido.get("destinatario"):
            detalle.append(f"Destinatario: {pedido['destinatario']}")
        if pedido.get("fecha_envio"):
            detalle.append(f"Enviado: {pedido['fecha_envio']}")
        if pedido.get("items_pedidos"):
            detalle.append("Pedido: " + ", ".join(str(i) for i in pedido["items_pedidos"]))
        decisiones.append({
            "tipo": "pedido",
            "accionable": True,
            "origen": "seguimiento",
            "rit": rit,
            "thread_id": pedido.get("thread_id") or thread_id,
            "caratula": caratula,
            "que": (
                f"Causa sin audiencia agendada, sin respuesta ({pedido.get('tipo', '')}) — "
                "requiere gestión manual. Al resolverla, márcala como cerrada."
            ),
            "detalle": detalle,
            "urgencia": "alta",
        })
    return decisiones


UMBRAL_DIAS_HABILES_INSISTENCIA_PENDIENTE = 2  # igual que fases.seguimiento
DIAS_POSPONER_DEFAULT = 2  # días hábiles


def _decisiones_insistencia(
    seguimiento_registro: dict, pedidos_registro: dict, causas_registro: dict, rits_terminados: set, hoy: date
) -> list:
    """Borradores de insistencia sin enviar (estado vivo del registro de
    seguimiento), para marcarlos como ya insistidos o posponerlos."""
    from . import agenda as dias_mod

    decisiones = []
    for thread_id, entrada in seguimiento_registro.items():
        pendiente = entrada.get("borrador_pendiente")
        if not pendiente or registro_mod.insistencia_pospuesta(entrada, hoy):
            continue
        pedido = pedidos_registro.get(thread_id)
        if pedido is None or pedido.get("estado", "esperando") not in registro_mod.ESTADOS_PEDIDO_ABIERTO:
            continue
        rit = entrada.get("rit") or pedido.get("rit") or ""
        if rit and registro_mod.normalizar_rit(rit) in rits_terminados:
            continue
        try:
            dias = dias_mod.dias_habiles_entre(pendiente["fecha"], hoy.isoformat())
        except (KeyError, ValueError):
            continue
        if dias < UMBRAL_DIAS_HABILES_INSISTENCIA_PENDIENTE:
            continue
        causa = causas_registro.get(registro_mod.normalizar_rit(rit)) if rit else None
        caratula = panel_mod._caratula(
            (causa or {}).get("demandante") or (causa or {}).get("trabajador_demandado") or "", (causa or {}).get("empresa", "")
        ) if causa else ""
        decisiones.append({
            "tipo": "insistencia",
            "accionable": True,
            "origen": "seguimiento",
            "rit": rit,
            "thread_id": thread_id,
            "caratula": caratula,
            "que": f"Insistencia pendiente de enviar hace {dias} días hábiles",
            "urgencia": "media",
        })
    return decisiones


def _audiencias(causas_registro: dict, mapa_audiencias: dict, caratulas: dict) -> list:
    """Audiencias para el calendario. Misma prioridad que `panel._proximo_evento`:
    una causa cerrada o con `etapa_procesal` (ej. recurso de nulidad) no tiene
    audiencia próxima; si no, manda el mapa vivo de la corrida y el
    `fecha_audiencia` del registro es el respaldo. Ordenadas por fecha."""
    filas = []
    for causa in causas_registro.values():
        if causa.get("causa_cerrada") or causa.get("etapa_procesal"):
            continue
        rit = causa.get("rit", "")
        audiencia = mapa_audiencias.get(rit) or {}
        fecha = str(audiencia.get("fecha") or causa.get("fecha_audiencia") or "")[:10]
        try:
            date.fromisoformat(fecha)
        except ValueError:
            continue
        filas.append({
            "rit": rit,
            "caratula": caratulas.get(registro_mod.normalizar_rit(rit), ""),
            "fecha": fecha,
            "tipo": audiencia.get("tipo") or "",
        })
    filas.sort(key=lambda f: (f["fecha"], f["rit"]))
    return filas


def _es_cubierta_por_accionable(accion: dict) -> bool:
    que = _sin_tildes(accion.get("que", ""))
    return any(f in que for f in (
        "confirmar cierre", "gestion manual", "que paso en la audiencia", "que paso con la causa",
        "insistencia pendiente de enviar",
    ))


def estado_oficina(
    hoy: date | None = None,
    *,
    ruta_ultima_corrida: Path = RUTA_ULTIMA_CORRIDA,
    ruta_causas: Path = registro_mod.RUTA_REGISTRO_CAUSAS,
    ruta_pedidos: Path = registro_mod.RUTA_REGISTRO_PEDIDOS,
    ruta_seguimiento: Path = registro_mod.RUTA_REGISTRO_SEGUIMIENTO,
) -> dict:
    """Todo lo que la oficina muestra, como un dict serializable a JSON."""
    if hoy is None:
        hoy = date.today()
    corrida = cargar_ultima_corrida(ruta_ultima_corrida)
    fases = (corrida or {}).get("fases") or []
    reportes = {f.get("fase"): f for f in fases if isinstance(f, dict)}

    mapa_ruta = (corrida or {}).get("mapa_audiencias_ruta")
    causas = panel_mod.estado_causas(
        hoy=hoy, ruta=ruta_causas, ruta_mapa_audiencias=Path(mapa_ruta) if mapa_ruta else None
    )
    for c in causas:
        c["caratula"] = panel_mod._caratula(c.get("demandante", ""), c.get("empresa", ""))
    mapa_caratulas = {c["rit"]: c["caratula"] for c in causas if c.get("rit")}
    pedidos = panel_mod.pedidos_abiertos_para_panel(
        hoy=hoy, ruta_pedidos=ruta_pedidos, ruta_seguimiento=ruta_seguimiento, ruta_causas=ruta_causas
    )

    causas_registro = registro_mod.cargar_registro_causas(ruta_causas)
    rits_terminados = {
        registro_mod.normalizar_rit(c["rit"])
        for c in causas_registro.values() if c.get("rit") and registro_mod.causa_terminada(c)
    }
    accionables = _decisiones_accionables(
        causas_registro, registro_mod.cargar_registro_pedidos(ruta_pedidos), rits_terminados
    )
    accionables += _decisiones_insistencia(
        registro_mod.cargar_registro_seguimiento(ruta_seguimiento),
        registro_mod.cargar_registro_pedidos(ruta_pedidos), causas_registro, rits_terminados, hoy,
    )
    for d in accionables:
        d["caratula"] = d["caratula"] or mapa_caratulas.get(d["rit"], "")

    for a in registro_mod.audiencias_sin_resultado(hoy=hoy, ruta=ruta_causas):
        causa = causas_registro.get(registro_mod.normalizar_rit(a["rit"])) or {}
        accionables.append({
            "tipo": "audiencia",
            "accionable": True,
            "origen": "post_audiencia",
            "rit": a["rit"],
            "caratula": mapa_caratulas.get(a["rit"], "") or panel_mod._caratula(a["demandante"], a["empresa"]),
            "que": f"¿Qué pasó en la audiencia {a['tipo'].lower()} del {panel_mod._formato_fecha(a['fecha'])}?",
            "detalle": [f"Hace {a['dias']} día(s)"],
            "fecha": a["fecha"],
            "urgencia": "alta",
            "opciones": registro_mod.RESULTADOS_AUDIENCIA,
        })

    for c in registro_mod.causas_por_preguntar(hoy=hoy, ruta_causas=ruta_causas, ruta_pedidos=ruta_pedidos):
        accionables.append({
            "tipo": "novedad",
            "accionable": True,
            "origen": "post_audiencia",
            "rit": c["rit"],
            "caratula": mapa_caratulas.get(c["rit"], "") or panel_mod._caratula(c["demandante"], c["empresa"]),
            "que": "¿Qué pasó con esta causa?",
            "detalle": [resumen_pedido(p) for p in c["pedidos"]],
            "urgencia": "media",
            "opciones": registro_mod.RESPUESTAS_CAUSA,
        })

    informativas = []
    for a in panel_mod.acciones_consolidadas(fases, causas, pedidos, (corrida or {}).get("borradores_pendientes")):
        if _es_cubierta_por_accionable(a):
            continue
        informativas.append({**a, "tipo": None, "accionable": False, "caratula": mapa_caratulas.get(a.get("rit", ""), "")})

    orden_urgencia = {"alta": 0, "media": 1, "baja": 2}
    decisiones = sorted(
        accionables + informativas,
        key=lambda d: (not d["accionable"], orden_urgencia.get(d.get("urgencia"), 1), d.get("rit") or ""),
    )

    personajes = []
    for p in PERSONAJES:
        reporte = reportes.get(p["clave"])
        personajes.append({
            **p,
            "estado": _estado_personaje(reporte),
            "reporte": reporte,
            # Solo las accionables: las informativas salen de la foto de la
            # última corrida y no hay cómo resolverlas desde la oficina.
            "pendientes": sum(1 for d in accionables if d.get("origen") == p["clave"]),
        })

    caratulas = {registro_mod.normalizar_rit(c["rit"]): c["caratula"] for c in causas if c.get("rit")}
    for pedido in pedidos:
        pedido["caratula"] = caratulas.get(registro_mod.normalizar_rit(pedido.get("rit", "")), "")
    audiencias = _audiencias(
        causas_registro, panel_mod._cargar_mapa_audiencias(Path(mapa_ruta) if mapa_ruta else None), caratulas
    )

    return {
        "hoy": hoy.isoformat(),
        "corrida": (
            {k: corrida.get(k) for k in ("fecha_hoy", "corrida", "generado_en")} if corrida else None
        ),
        "personajes": personajes,
        "decisiones": decisiones,
        "causas": [c for c in causas if c.get("fase") != "Cerrada"],
        "pedidos": pedidos,
        "audiencias": audiencias,
    }


def confirmar_cierre(rit: str, *, ruta_causas: Path = registro_mod.RUTA_REGISTRO_CAUSAS) -> dict:
    """Marca `causa_cerrada: true` en una causa con pago recibido pendiente
    de confirmar. Rechaza cualquier otro estado, para que un clic nunca
    cierre una causa que el ciclo no propuso cerrar."""
    causa = registro_mod.obtener_causa(rit, ruta=ruta_causas)
    if causa is None:
        raise DecisionInvalida(f"No existe la causa {rit} en el registro.")
    if causa.get("causa_cerrada"):
        raise DecisionInvalida(f"La causa {rit} ya está cerrada.")
    if causa.get("estado_acuerdo") != ESTADO_PAGO_PENDIENTE_CONFIRMAR:
        raise DecisionInvalida(f"La causa {rit} no tiene un pago recibido pendiente de confirmar.")
    entrada = registro_mod.registrar_causa(causa.get("rit") or rit, {"causa_cerrada": True}, ruta=ruta_causas)
    bitacora_mod.registrar("Oficina: Nico confirmó el cierre de la causa", rit=entrada.get("rit"))
    return entrada


def responder_audiencia(
    rit: str, resultado: str, *, fecha: str | None = None, nueva_fecha: str | None = None, nota: str = "",
    ruta_causas: Path = registro_mod.RUTA_REGISTRO_CAUSAS,
) -> dict:
    """Informa qué pasó en una audiencia de juicio/única vencida (misma lógica
    que `cli responder-audiencia`)."""
    try:
        entrada = registro_mod.registrar_resultado_audiencia(
            rit, resultado, fecha=fecha, nueva_fecha=nueva_fecha or None, nota=nota, ruta=ruta_causas
        )
    except (KeyError, ValueError) as e:
        raise DecisionInvalida(str(e.args[0]) if e.args else str(e)) from e
    bitacora_mod.registrar(f"Oficina: Nico informó el resultado de la audiencia del {entrada['fecha']}: {resultado}", rit=rit)
    return entrada


def responder_causa(
    rit: str, respuesta: str, *, nota: str = "",
    ruta_causas: Path = registro_mod.RUTA_REGISTRO_CAUSAS,
    ruta_pedidos: Path = registro_mod.RUTA_REGISTRO_PEDIDOS,
) -> dict:
    """Informa qué pasó con una causa con pedidos abiertos (misma lógica que
    `cli responder-causa`)."""
    from . import cli as cli_mod  # import diferido: cli arrastra los clientes de Google

    try:
        entrada = cli_mod.responder_causa(rit, respuesta, nota=nota, ruta_causas=ruta_causas, ruta_pedidos=ruta_pedidos)
    except (KeyError, ValueError) as e:
        raise DecisionInvalida(str(e.args[0]) if e.args else str(e)) from e
    bitacora_mod.registrar(f"Oficina: Nico informó la novedad de la causa: {respuesta}", rit=rit)
    return entrada


def resolver_insistencia(
    thread_id: str, accion: str, *, dias: int = DIAS_POSPONER_DEFAULT, hoy: date | None = None,
    ruta_seguimiento: Path = registro_mod.RUTA_REGISTRO_SEGUIMIENTO,
) -> dict:
    """"Ya insistí" (`accion="insistido"`) o posponer `dias` días hábiles
    (`accion="posponer"`) un borrador de insistencia sin enviar."""
    from . import agenda as dias_mod

    hoy = hoy or date.today()
    hasta = None
    if accion == "posponer":
        if dias < 1:
            raise DecisionInvalida("Los días para posponer deben ser al menos 1.")
        hasta = dias_mod.dias_habiles_despues(hoy, dias)
    try:
        entrada = registro_mod.resolver_insistencia_pendiente(
            thread_id, accion, hoy=hoy, hasta=hasta, ruta=ruta_seguimiento
        )
    except (KeyError, ValueError) as e:
        raise DecisionInvalida(str(e.args[0]) if e.args else str(e)) from e
    texto = "ya insistió" if accion == "insistido" else f"pospuso la insistencia hasta {entrada['pospuesto_hasta']}"
    bitacora_mod.registrar(f"Oficina: Nico {texto}", rit=entrada.get("rit"))
    return entrada


def cerrar_pedido_manual(thread_id: str, *, ruta_pedidos: Path = registro_mod.RUTA_REGISTRO_PEDIDOS) -> dict:
    """Cierra (estado `completo`) un pedido que estaba en `gestion_manual`,
    con la misma lógica que `cli cerrar-pedido` (incluye quitar la etiqueta
    Esperando-Respuesta en Gmail si el pedido vino por etiqueta)."""
    from . import cli as cli_mod  # import diferido: cli arrastra los clientes de Google

    pedido = registro_mod.obtener_pedido(thread_id, ruta=ruta_pedidos)
    if pedido is None:
        raise DecisionInvalida(f"No existe el pedido {thread_id} en el registro.")
    if pedido.get("estado") != "gestion_manual":
        raise DecisionInvalida(f"El pedido {thread_id} no está en gestión manual.")
    entrada = cli_mod.cerrar_pedido(thread_id, "completo", ruta=ruta_pedidos)
    bitacora_mod.registrar("Oficina: Nico cerró un pedido en gestión manual", rit=entrada.get("rit"))
    return entrada
