"""Driver Python de la fase 'seguimiento' (ver plan de implementación
docs/superpowers/plans/2026-09-17-driver-python-seguimiento.md): los 5 pasos
de subagentes/seguimiento.md.

Dos fuentes dan de alta pedidos nuevos en cada corrida (borradores de
documentos que Nico ya envió, correos etiquetados a mano con
Esperando-Respuesta). Sobre los pedidos abiertos, revisa si hubo respuesta
real (descartando acuses de recibo), aplica la cadencia de insistencia y
deja un borrador cuando corresponde. Nunca envía correos (solo deja
borradores) ni borra ni cierra nada sin que Nico lo revise."""

from __future__ import annotations

import html as html_mod
from datetime import date, datetime
from email.utils import getaddresses
from pathlib import Path

from gestion_causas import agenda as dias_mod
from gestion_causas import bitacora as bitacora_mod
from gestion_causas import gmail_client
from gestion_causas import mapas as mapas_mod
from gestion_causas import reasoning
from gestion_causas import registro as registro_mod
from gestion_causas import seguimiento as seguimiento_mod

CUENTA_TRABAJO = "nmunoz@gomezyriesco.cl"
CUENTA_ACUERDO_DANIELA = "dsanchezv@smu.cl"
DOMINIO_INTERNO = "@gomezyriesco.cl"

UMBRAL_DIAS_HABILES_INSISTENCIA_DOCUMENTOS = 4
UMBRAL_DIAS_HABILES_BORRADOR_PENDIENTE = 2

TEXTO_A_DOCUMENTOS = "los documentos solicitados"
TEXTO_A_ACUERDO = "el correo anterior"

SCHEMA_CLASIFICAR_PEDIDO = {
    "type": "object",
    "properties": {
        "estado": {"type": "string", "enum": ["completo", "parcial", "sin_respuesta_real"]},
        "items_recibidos": {"type": "array", "items": {"type": "string"}},
        "motivo": {"type": "string"},
    },
    "required": ["estado", "items_recibidos", "motivo"],
}


def _clasificar_pedido(pedido: dict, mensajes_posteriores_reales: list[dict]) -> dict:
    """Le pide a Claude que interprete los mensajes posteriores reales (ya
    descartados los acuses de recibo por `parece_cierre_sin_pedido`) contra
    lo pedido. Comparar texto libre de un correo/adjunto contra una lista de
    ítems en español natural no es mecanizable con regex de forma confiable
    — mismo tipo de juicio que ya usan `smu.py`/`agenda.py` para leer una
    demanda. Devuelve 'sin_respuesta_real' tanto si nada respondió lo
    pedido como si los mensajes son solo informativos y no cuentan como
    respuesta real (memoria
    gestion_causas_seguimiento_no_insistir_solo_informativo)."""
    tipo = pedido.get("tipo", "documentos")
    contexto = {
        "tipo": tipo,
        "items_pedidos": pedido.get("items_pedidos") or [],
        "mensajes_posteriores": [
            {
                "remitente": m.get("sender", ""),
                "asunto": m.get("subject", ""),
                "cuerpo_texto": (m.get("cuerpo_texto") or "")[:2000],
                "adjuntos": [a.get("filename", "") for a in m.get("adjuntos", [])],
            }
            for m in mensajes_posteriores_reales
        ],
    }
    if tipo == "documentos":
        tarea = (
            "Un abogado pidió los documentos listados en 'items_pedidos' (texto libre en "
            "español, ej. 'Últimas 6 liquidaciones de remuneraciones'). Los mensajes en "
            "'mensajes_posteriores' llegaron después de ese pedido (ya se descartaron "
            "acuses de recibo simples). Para cada item de 'items_pedidos', decidí si algún "
            "mensaje posterior lo cubre (por un adjunto cuyo nombre corresponda, o una "
            "respuesta explícita en el texto) y devolvé en 'items_recibidos' el texto "
            "EXACTO (copiado tal cual, sin modificarlo) de cada item de 'items_pedidos' "
            "que sí llegó. 'estado' es 'completo' si llegaron todos, 'parcial' si llegó al "
            "menos uno pero no todos, o 'sin_respuesta_real' si ninguno llegó y los "
            "mensajes posteriores son solo comentarios informativos que no aportan ningún "
            "documento pedido."
        )
    else:
        tarea = (
            "Un abogado envió una propuesta de acuerdo o una consulta puntual y espera la "
            "respuesta de la contraparte. Los mensajes en 'mensajes_posteriores' llegaron "
            "después (ya se descartaron acuses de recibo simples). Decidí: 'completo' si "
            "algún mensaje responde de verdad la propuesta/consulta (acepta, rechaza, "
            "contrapropone, contesta la pregunta); 'sin_respuesta_real' si los mensajes son "
            "solo informativos (un aviso, un 'para su conocimiento', algo que no responde "
            "lo pedido). 'items_recibidos' siempre vacío para este tipo."
        )
    return reasoning.preguntar(
        tarea, contexto, SCHEMA_CLASIFICAR_PEDIDO,
        etiqueta="seguimiento.clasificar_pedido", cachear=True,
        modelo=reasoning.MODELO_CLASIFICACION,
    )


def _momento_envio(pedido: dict, mensajes_hilo: list[dict]) -> datetime:
    """Hora exacta en que Nico envió el pedido. Prioridad: el `momento_envio`
    guardado al dar de alta; si falta (pedido legado), el mensaje del hilo
    con el `message_id` del pedido; y si tampoco, la medianoche de
    `fecha_envio` en America/Santiago."""
    if pedido.get("momento_envio"):
        return datetime.fromisoformat(pedido["momento_envio"])
    message_id = pedido.get("message_id")
    if message_id:
        for m in mensajes_hilo:
            if m.get("id") == message_id:
                return seguimiento_mod.momento(m)
    return seguimiento_mod.momento_desde_fecha(pedido["fecha_envio"])


def _mensajes_posteriores(
    thread_id: str, mensajes_hilo: list[dict], momento_envio: datetime, rit: str | None, mapa_hilos: dict
) -> list[dict]:
    """Mensajes enviados DESPUÉS de `momento_envio` por alguien que no es
    Nico: los del hilo original más los de otros hilos del mismo RIT que el
    barrido combinado de la corrida (mapa_hilos) haya encontrado (seguimiento.md
    paso 3b) — Gmail no siempre encadena por los headers reales, la respuesta
    puede llegar en un hilo que parece "separado" aunque el pedido esté en
    otro. Descarta borradores (aún no enviados) y los propios de Nico."""
    candidatos = list(mensajes_hilo)
    if rit:
        for otro_thread_id in mapa_hilos.get("rit_a_hilos", {}).get(rit, []):
            if otro_thread_id == thread_id:
                continue
            candidatos += mapa_hilos.get("hilos", {}).get(otro_thread_id, [])
    return [
        m for m in candidatos
        if not m.get("es_borrador", False)
        and seguimiento_mod.extraer_direccion(m.get("sender", "")) != CUENTA_TRABAJO
        and seguimiento_mod.momento(m) > momento_envio
    ]


def _nombre_para_saludo(destinatario: str) -> str:
    if not destinatario or "@" not in destinatario:
        return ""
    return destinatario.split("@")[0].capitalize()


def _destinatarios_pedido(pedido: dict, mensajes_hilo: list[dict]) -> dict:
    """Responder a todos el último correo que Nico envió: "Para" = destinatario
    registrado en el pedido (o, si viene vacío, el del último envío); "CC" =
    el resto de To y Cc de ese último envío, sin Nico ni repetir el "para".
    No suma participantes de mensajes anteriores del hilo."""
    propios = seguimiento_mod.enviados_propios(mensajes_hilo, CUENTA_TRABAJO)
    ultimo = seguimiento_mod.destinatarios_de_ultimo_propio(propios[-1], CUENTA_TRABAJO) if propios else {"para": "", "cc": []}
    para = pedido.get("destinatario") or ultimo["para"]
    para_normalizado = (para or "").strip().lower()
    todos = ([ultimo["para"]] if ultimo["para"] else []) + ultimo["cc"]
    cc = [d for d in todos if d != para_normalizado and d != CUENTA_TRABAJO]
    return {"para": para, "cc": ", ".join(cc)}


def _asunto_respuesta(mensajes_hilo: list[dict]) -> str:
    asunto_base = mensajes_hilo[-1].get("subject", "") if mensajes_hilo else ""
    asunto_normalizado = seguimiento_mod.normalizar_asunto(asunto_base)
    return f"Re: {asunto_normalizado}" if asunto_normalizado else "Re:"


def _nombre_para_saludo_desde_hilo(para: str, mensajes_hilo: list[dict]) -> str:
    """Nombre de pila con el que Nico escribió a `para` en su último envío
    (el nombre visible del "Para"); si no lo tiene, la parte antes de la @."""
    propios = seguimiento_mod.enviados_propios(mensajes_hilo, CUENTA_TRABAJO)
    if propios:
        for nombre, direccion in getaddresses([propios[-1].get("to", "") or ""]):
            if nombre.strip() and direccion.strip().lower() == (para or "").strip().lower():
                return seguimiento_mod.extraer_nombre_pila(f"{nombre} <{direccion}>")
    return _nombre_para_saludo(para)


def _citado_html(mensajes_hilo: list[dict]) -> str:
    """Bloque citado del último mensaje real de la cadena (sin borradores)."""
    no_borradores = [m for m in mensajes_hilo if not m.get("es_borrador")]
    return seguimiento_mod.bloque_citado_html(no_borradores[-1]) if no_borradores else ""


def _texto_plano_a_html(texto: str) -> str:
    return "<br>".join(html_mod.escape(linea) for linea in texto.splitlines())


def _texto_a_lista_html(items: list[str]) -> str:
    return "<ol>" + "".join(f"<li>{html_mod.escape(item)}</li>" for item in items) + "</ol>"


def _cuerpo_con_lista(cuerpo_texto: str, items: list[str]) -> str:
    antes, despues = cuerpo_texto.split("[[LISTA]]")
    antes_html = "<br>".join(html_mod.escape(l) for l in antes.splitlines())
    despues_html = "<br>".join(html_mod.escape(l) for l in despues.splitlines())
    return antes_html + _texto_a_lista_html(items) + despues_html


def _borradores_del_hilo(mensajes_hilo: list[dict]) -> list[dict]:
    """Borradores sin enviar que hay en la cadena (ya marcados en
    `gmail_client.aplanar_mensaje`)."""
    return [m for m in mensajes_hilo if m.get("es_borrador")]


def _crear_insistencia(pedido: dict, tipo: str, mensajes_hilo: list[dict]) -> tuple[bool, str | None]:
    """Crea el borrador de insistencia (texto A). El comando nunca duplica:
    si la cadena ya tiene otro borrador sin enviar, lo reusa."""
    thread_id = pedido["thread_id"]
    existentes = _borradores_del_hilo(mensajes_hilo)
    if existentes:
        return False, existentes[0]["id"]

    destinatarios = _destinatarios_pedido(pedido, mensajes_hilo)
    nombre = _nombre_para_saludo_desde_hilo(destinatarios["para"], mensajes_hilo)
    que_insistir = TEXTO_A_DOCUMENTOS if tipo == "documentos" else TEXTO_A_ACUERDO
    cuerpo = f"Estimado/a {nombre}:\n\nJunto con saludar, ruego tener presente {que_insistir}.\n\nAtentamente,"
    asunto = _asunto_respuesta(mensajes_hilo)
    borrador = gmail_client.crear_borrador(
        destinatarios["para"], asunto, _texto_plano_a_html(cuerpo) + _citado_html(mensajes_hilo),
        thread_id=thread_id, html=True, cc=destinatarios["cc"] or None,
    )
    return True, borrador["id"]


def _crear_recordatorio_faltantes(
    pedido: dict, faltantes: list[str], mensajes_hilo: list[dict]
) -> tuple[bool, str | None]:
    """Crea el borrador de recordatorio de faltantes (texto B, solo
    `tipo: documentos` con respuesta parcial). Mismo criterio de no
    duplicar que `_crear_insistencia`."""
    thread_id = pedido["thread_id"]
    existentes = _borradores_del_hilo(mensajes_hilo)
    if existentes:
        return False, existentes[0]["id"]

    destinatarios = _destinatarios_pedido(pedido, mensajes_hilo)
    nombre = _nombre_para_saludo_desde_hilo(destinatarios["para"], mensajes_hilo)
    cuerpo_base = (
        f"Estimado/a {nombre}:\n\nJunto con saludar, ruego tener presente que se "
        "encuentran pendiente los siguientes documentos:\n\n[[LISTA]]\n\nAtentamente,"
    )
    cuerpo_html = _cuerpo_con_lista(cuerpo_base, faltantes) + _citado_html(mensajes_hilo)
    asunto = _asunto_respuesta(mensajes_hilo)
    borrador = gmail_client.crear_borrador(
        destinatarios["para"], asunto, cuerpo_html,
        thread_id=thread_id, html=True, cc=destinatarios["cc"] or None,
    )
    return True, borrador["id"]


def _tipo_aviso(pedido: dict) -> str:
    """Solo informativo (no cambia la lógica de cadencia): "acuerdo-daniela"
    para el pedido de tipo acuerdo dirigido a Daniela (SMU), "causa-laboral"
    para cualquier otro acuerdo, "documentos" para tipo documentos."""
    if pedido.get("tipo") == "acuerdo":
        destinatario = (pedido.get("destinatario") or "").strip().lower()
        return "acuerdo-daniela" if destinatario == CUENTA_ACUERDO_DANIELA else "causa-laboral"
    return "documentos"


def describir_pedido(pedido: dict, fecha_hoy: str, mensajes_hilo: list[dict] | None = None) -> str:
    """Texto específico para identificar un pedido en el panel: qué se pidió
    (documentos / acuerdo), a quién, bajo qué asunto y hace cuánto sin
    respuesta. Sirve cuando el RIT viene vacío (p. ej. acuerdo con un cliente
    sin causa asociada) y hay que saber de qué hilo se trata."""
    etiqueta = "pedido de documentos" if pedido.get("tipo", "documentos") == "documentos" else "ofrecimiento de acuerdo"
    partes = [etiqueta]
    if pedido.get("destinatario"):
        partes.append(f"a {pedido['destinatario']}")
    asunto = ""
    for m in mensajes_hilo or []:
        asunto = (m.get("subject") or "").strip()
        if asunto:
            break
    if asunto:
        partes.append(f"asunto «{asunto}»")
    fecha_envio = pedido.get("fecha_envio")
    if fecha_envio:
        try:
            dias = dias_mod.dias_habiles_entre(fecha_envio, fecha_hoy)
            d = date.fromisoformat(fecha_envio)
            partes.append(f"enviado el {d.day:02d}-{d.month:02d} ({dias} días hábiles sin respuesta)")
        except ValueError:
            pass
    if not pedido.get("rit"):
        partes.append("sin RIT asociado")
    return ", ".join(partes)


def _evaluar_insistencia(
    pedido: dict,
    fecha_hoy: str,
    mensajes_hilo: list[dict],
    acciones: list[dict],
    items: list[dict],
    ruta_registro_pedidos: Path,
    ruta_registro_seguimiento: Path,
    ruta_registro_causas: Path,
    fechas_audiencia: dict | None = None,
) -> str:
    """Rama mecánica (sin mensajes posteriores reales que interpretar):
    umbral por tipo (4 días hábiles para documentos, 24 horas —aproximadas
    a "al menos un día corrido después"— para acuerdo) y cadencia de
    `puede_insistir`."""
    thread_id = pedido["thread_id"]
    tipo = pedido.get("tipo", "documentos")
    fecha_envio = pedido["fecha_envio"]
    rit = pedido.get("rit")

    # Los avisos salen de lo que Nico realmente envió después del pedido, no
    # de los borradores que creó el bot: un borrador borrado no cuenta, y una
    # insistencia escrita a mano sí. Un borrador sin enviar que sigue en la
    # cadena se muestra como acción si ya lleva varios días hábiles.
    momento_envio = _momento_envio(pedido, mensajes_hilo)
    enviados = seguimiento_mod.enviados_propios(mensajes_hilo, CUENTA_TRABAJO, desde=momento_envio)
    avisos = [{"fecha": str(seguimiento_mod.momento(m).date()), "message_id": m["id"]} for m in enviados]
    pendiente = None
    if _borradores_del_hilo(mensajes_hilo):
        entrada = registro_mod.obtener_seguimiento(thread_id, ruta_registro_seguimiento) or {}
        pendiente = entrada.get("borrador_pendiente") or {"fecha": fecha_hoy}
        dias_pendiente = dias_mod.dias_habiles_entre(pendiente["fecha"], fecha_hoy)
        if dias_pendiente >= UMBRAL_DIAS_HABILES_BORRADOR_PENDIENTE:
            acciones.append({
                "rit": rit,
                "que": (
                    f"Insistencia por {'documentos' if tipo == 'documentos' else 'acuerdo'} sin respuesta, "
                    f"borrador pendiente de enviar hace {dias_pendiente} días hábiles — "
                    f"{describir_pedido(pedido, fecha_hoy, mensajes_hilo)}"
                ),
                "urgencia": "media",
            })
    registro_mod.sincronizar_avisos(thread_id, avisos, _tipo_aviso(pedido), rit, pendiente, ruta=ruta_registro_seguimiento)

    if tipo == "documentos":
        corresponde = dias_mod.dias_habiles_entre(fecha_envio, fecha_hoy) >= UMBRAL_DIAS_HABILES_INSISTENCIA_DOCUMENTOS
    else:
        corresponde = date.fromisoformat(fecha_hoy) > date.fromisoformat(fecha_envio)
    if not corresponde:
        registro_mod.registrar_pedido(thread_id, {}, ruta=ruta_registro_pedidos)
        return "sin_novedad"

    # Un pedido que quedó en gestión manual por "sin audiencia agendada" vuelve a
    # seguimiento normal si ahora sí hay audiencia (o si ya puede insistir).
    datos_reapertura = {"estado": "esperando"} if pedido.get("estado") == "gestion_manual" else {}

    cadencia = registro_mod.puede_insistir(
        thread_id, hoy=fecha_hoy, ruta=ruta_registro_seguimiento, ruta_causas=ruta_registro_causas,
        fechas_audiencia=fechas_audiencia,
    )
    if not cadencia["puede"]:
        if "audiencia agendada" in cadencia.get("motivo", ""):
            registro_mod.registrar_pedido(thread_id, {"estado": "gestion_manual"}, ruta=ruta_registro_pedidos)
            acciones.append({
                "rit": rit,
                "que": (
                    f"Causa sin audiencia agendada, sin respuesta ({tipo}) — requiere gestión manual: "
                    f"{describir_pedido(pedido, fecha_hoy, mensajes_hilo)}"
                ),
                "urgencia": "alta",
            })
            bitacora_mod.registrar("Seguimiento: pedido pasa a gestión manual (sin audiencia agendada)", rit=rit)
            return "gestion_manual"
        registro_mod.registrar_pedido(thread_id, datos_reapertura, ruta=ruta_registro_pedidos)
        return "sin_novedad"

    creado, draft_id = _crear_insistencia(pedido, tipo, mensajes_hilo)
    registro_mod.registrar_pedido(thread_id, datos_reapertura, ruta=ruta_registro_pedidos)
    if not creado:
        return "sin_novedad"

    registro_mod.sincronizar_avisos(
        thread_id, avisos, _tipo_aviso(pedido), rit, {"fecha": fecha_hoy}, ruta=ruta_registro_seguimiento
    )
    items.append({
        "rit": rit, "titulo": pedido.get("destinatario", ""),
        "detalle": f"{cadencia['n_aviso']}º aviso de insistencia",
    })
    bitacora_mod.registrar(f"Seguimiento: insistencia creada (aviso {cadencia['n_aviso']})", rit=rit)
    return "insistencia"


def _procesar_pedido(
    pedido: dict,
    fecha_hoy: str,
    mapa_hilos: dict,
    ruta_registro_pedidos: Path,
    ruta_registro_seguimiento: Path,
    ruta_registro_causas: Path,
    acciones: list[dict],
    items: list[dict],
    cache_hilos: dict,
    fechas_audiencia: dict | None = None,
) -> str:
    """Ejecuta el paso 3 completo para un pedido abierto. Devuelve uno de:
    'completo', 'insistencia', 'recordatorio', 'gestion_manual',
    'sin_novedad'."""
    thread_id = pedido["thread_id"]
    rit = pedido.get("rit")
    tipo = pedido.get("tipo", "documentos")
    fecha_envio = pedido.get("fecha_envio")

    if not fecha_envio:
        registro_mod.registrar_pedido(thread_id, {}, ruta=ruta_registro_pedidos)
        return "sin_novedad"

    mensajes_hilo = _leer_hilo_cacheado(thread_id, cache_hilos)
    momento_envio = _momento_envio(pedido, mensajes_hilo)
    posteriores = _mensajes_posteriores(thread_id, mensajes_hilo, momento_envio, rit, mapa_hilos)
    posteriores_reales = [
        m for m in posteriores if not seguimiento_mod.parece_cierre_sin_pedido(m.get("cuerpo_texto", ""))
    ]
    if _es_acuerdo_con_externo(pedido):
        posteriores_reales = [m for m in posteriores_reales if not _es_remitente_interno(m)]

    if posteriores_reales:
        clasificacion = _clasificar_pedido(pedido, posteriores_reales)
        if clasificacion.get("error"):
            acciones.append({
                "rit": rit,
                "que": f"No se pudo interpretar la respuesta del pedido: {clasificacion['error']}",
                "urgencia": "media",
            })
            registro_mod.registrar_pedido(thread_id, {}, ruta=ruta_registro_pedidos)
            return "sin_novedad"

        estado = clasificacion.get("estado")
        if estado == "completo":
            registro_mod.registrar_pedido(thread_id, {"estado": "completo"}, ruta=ruta_registro_pedidos)
            if pedido.get("label_id"):
                gmail_client.quitar_etiqueta_de_hilo(thread_id, pedido["label_id"])
            bitacora_mod.registrar(f"Seguimiento: pedido completado ({tipo})", rit=rit)
            return "completo"

        if estado == "parcial" and tipo == "documentos":
            if not pedido.get("items_pedidos"):
                # Sin la lista de lo pedido no se sabe qué falta: no se cierra
                # ni se manda recordatorio, queda para revisar a mano.
                acciones.append({
                    "rit": rit,
                    "que": "Respuesta parcial a pedido sin lista de documentos — revisar",
                    "urgencia": "media",
                })
                registro_mod.registrar_pedido(thread_id, {}, ruta=ruta_registro_pedidos)
                return "sin_novedad"
            items_recibidos = sorted(
                set(pedido.get("items_recibidos") or []) | set(clasificacion.get("items_recibidos") or [])
            )
            items_pedidos = pedido.get("items_pedidos") or []
            faltantes = [i for i in items_pedidos if i not in items_recibidos]
            if not faltantes:
                registro_mod.registrar_pedido(
                    thread_id, {"estado": "completo", "items_recibidos": items_recibidos}, ruta=ruta_registro_pedidos
                )
                bitacora_mod.registrar("Seguimiento: pedido completado (documentos)", rit=rit)
                return "completo"

            creado, _draft_id = _crear_recordatorio_faltantes(pedido, faltantes, mensajes_hilo)
            registro_mod.registrar_pedido(
                thread_id, {"estado": "parcial", "items_recibidos": items_recibidos}, ruta=ruta_registro_pedidos
            )
            if not creado:
                return "sin_novedad"
            items.append({
                "rit": rit, "titulo": pedido.get("destinatario", ""),
                "detalle": f"Recordatorio de faltantes: {', '.join(faltantes)}",
            })
            bitacora_mod.registrar(f"Seguimiento: recordatorio de faltantes creado ({len(faltantes)} items)", rit=rit)
            return "recordatorio"

        # 'sin_respuesta_real' (o un 'parcial' inesperado en un pedido tipo
        # acuerdo): sigue el flujo mecánico de insistencia de más abajo,
        # igual que si no hubiera habido ningún mensaje posterior real —
        # justamente el caso que evita insistir sobre un mensaje solo
        # informativo (ver docstring de _clasificar_pedido).

    return _evaluar_insistencia(
        pedido, fecha_hoy, mensajes_hilo, acciones, items,
        ruta_registro_pedidos, ruta_registro_seguimiento, ruta_registro_causas,
        fechas_audiencia=fechas_audiencia,
    )


def _es_remitente_interno(mensaje: dict) -> bool:
    return seguimiento_mod.extraer_direccion(mensaje.get("sender", "")).endswith(DOMINIO_INTERNO)


def _es_acuerdo_con_externo(pedido: dict) -> bool:
    """True si el pedido es una propuesta/ofrecimiento (`tipo: acuerdo`)
    hecha a la otra parte (destinatario fuera de @gomezyriesco.cl). En ese
    caso solo cuenta como respuesta lo que escriba alguien externo: los
    comentarios internos del equipo en la misma cadena (ej. Diego
    respondiéndole solo a Nico en M-875-2026, 22.09.2026) no son la
    respuesta de la contraparte y no deben cerrar el pedido."""
    destinatario = (pedido.get("destinatario") or "").strip().lower()
    return pedido.get("tipo") == "acuerdo" and bool(destinatario) and not destinatario.endswith(DOMINIO_INTERNO)


def _leer_hilo_cacheado(thread_id: str, cache_hilos: dict) -> list[dict]:
    """Reusa el hilo ya traído por `_generar_mapa_hilos_por_rit` (paso 1 del
    ciclo, ver `mapas.leer_mapa_hilos`) en vez de volver a pedirle a Gmail el
    hilo completo — `threads().get(format="full")` es la llamada más cara
    (gestion_causas_seguimiento_quota_gmail, 2026-09-22: agotó la cuota
    "units per minute" pidiendo de nuevo, pedido por pedido, hilos que el
    barrido combinado ya había traído segundos antes). Cachea también los
    hilos que sí hay que traer de nuevo (ej. un pedido dado de alta por
    etiqueta, fuera del barrido por RIT) para no repetirlos dentro de la
    misma corrida."""
    if thread_id not in cache_hilos:
        cache_hilos[thread_id] = gmail_client.leer_hilo(thread_id)
    return cache_hilos[thread_id]


UMBRAL_DIAS_CORRIDOS_BUSCAR_ENVIO = 30


def _desde_borrador(causa: dict) -> datetime | None:
    """Momento desde el que se busca el envío del borrador de documentos: el de
    la búsqueda ya en curso, el de creación del borrador, o (causas viejas) el
    alta de la causa."""
    valor = (
        causa.get("borrador_documentos_buscar_envio_desde")
        or causa.get("borrador_documentos_creado")
        or causa.get("primera_vez_registrada")
    )
    if not valor:
        return None
    momento = datetime.fromisoformat(valor)
    return momento if momento.tzinfo else momento.replace(tzinfo=seguimiento_mod.ZONA_NEGOCIO)


def _buscar_envio_del_borrador(causa: dict, cache_hilos: dict, desde: datetime):
    """Último envío propio posterior a `desde` (hora exacta): primero en la
    cadena original de la causa; si no está, en los envíos de Gmail que
    mencionen el RIT (Nico pudo reescribir el borrador como correo nuevo).
    Devuelve (thread_id, mensaje) o None."""
    thread_id = causa.get("thread_id")
    if thread_id:
        propios = seguimiento_mod.enviados_propios(_leer_hilo_cacheado(thread_id, cache_hilos), CUENTA_TRABAJO, desde=desde)
        if propios:
            return thread_id, propios[-1]
    rit = causa.get("rit")
    if not rit:
        return None
    for resumen in gmail_client.buscar_hilos(f'in:sent after:{desde.strftime("%Y/%m/%d")} "{rit}"'):
        propios = seguimiento_mod.enviados_propios(_leer_hilo_cacheado(resumen["id"], cache_hilos), CUENTA_TRABAJO, desde=desde)
        if propios:
            return resumen["id"], propios[-1]
    return None


def _verificar_borradores_pendientes(
    ruta_registro_causas: Path, ruta_registro_pedidos: Path, cache_hilos: dict, acciones: list[dict]
) -> dict:
    """Paso 1a: para cada causa con un borrador de documentos registrado,
    revisa si Nico ya lo envió. Un envío anterior a la creación del borrador no
    cuenta. Si el borrador desapareció sin que se detecte el envío, queda
    pendiente de búsqueda (y se avisa) hasta encontrarlo o por
    UMBRAL_DIAS_CORRIDOS_BUSCAR_ENVIO días."""
    causas = (
        registro_mod.causas_con_borrador_pendiente(ruta=ruta_registro_causas)
        + registro_mod.causas_buscando_envio_borrador(ruta=ruta_registro_causas)
    )
    pendientes = []
    enviados = []
    descartados = []
    ahora = datetime.now(seguimiento_mod.ZONA_NEGOCIO)
    for causa in causas:
        draft_id = causa.get("borrador_documentos_draft_id")
        rit = causa.get("rit")
        if draft_id and gmail_client.borrador_existe(draft_id):
            pendientes.append({"rit": rit, "draft_id": draft_id, "thread_id": causa.get("thread_id")})
            continue

        desde = _desde_borrador(causa) or ahora
        hallazgo = _buscar_envio_del_borrador(causa, cache_hilos, desde)
        if hallazgo:
            hilo_id, ultimo = hallazgo
            destinatarios = seguimiento_mod.destinatarios_de_ultimo_propio(ultimo, CUENTA_TRABAJO)
            fecha_envio = str(seguimiento_mod.momento(ultimo).date())
            registro_mod.registrar_pedido(hilo_id, {
                "rit": rit, "tipo": "documentos", "message_id": ultimo["id"],
                "fecha_envio": fecha_envio, "momento_envio": seguimiento_mod.momento(ultimo).isoformat(),
                "destinatario": destinatarios["para"],
                "items_pedidos": causa.get("documentos_solicitados") or [],
                "estado": "esperando", "origen": "borrador_enviado",
            }, ruta=ruta_registro_pedidos)
            enviados.append({"rit": rit, "thread_id": hilo_id, "fecha_envio": fecha_envio})
            registro_mod.registrar_causa(rit, {
                "borrador_documentos_draft_id": None, "borrador_documentos_buscar_envio_desde": None,
            }, ruta=ruta_registro_causas)
            continue

        if (ahora - desde).days >= UMBRAL_DIAS_CORRIDOS_BUSCAR_ENVIO:
            descartados.append(rit)
            acciones.append({
                "rit": rit,
                "que": f"Borrador de documentos ya no está y no se detectó el envío en {UMBRAL_DIAS_CORRIDOS_BUSCAR_ENVIO} días — se dejó de buscar",
                "urgencia": "baja",
            })
            registro_mod.registrar_causa(rit, {
                "borrador_documentos_draft_id": None, "borrador_documentos_buscar_envio_desde": None,
            }, ruta=ruta_registro_causas)
            continue

        acciones.append({
            "rit": rit,
            "que": "Borrador de documentos ya no está y no se detectó el envío — revisar",
            "urgencia": "media",
        })
        registro_mod.registrar_causa(rit, {
            "borrador_documentos_draft_id": None,
            "borrador_documentos_buscar_envio_desde": desde.isoformat(),
        }, ruta=ruta_registro_causas)
    return {"pendientes": pendientes, "enviados": enviados, "descartados": descartados}


def _pedidos_desde_etiqueta(ruta_registro_pedidos: Path) -> dict:
    """Paso 1b: pedidos/propuestas que Nico mandó a mano, marcados con la
    etiqueta Esperando-Respuesta (mismo criterio que
    `cli.cmd_pedidos_desde_etiqueta`)."""
    label_id = gmail_client.obtener_o_crear_etiqueta(gmail_client.ETIQUETA_ESPERANDO_RESPUESTA)
    hilos = gmail_client.buscar_hilos(f"label:{gmail_client.ETIQUETA_ESPERANDO_RESPUESTA}")

    creados = []
    ya_registrados = []
    for hilo in hilos:
        thread_id = hilo["id"]
        existente = registro_mod.obtener_pedido(thread_id, ruta=ruta_registro_pedidos)
        if existente is not None and existente.get("estado", "esperando") in registro_mod.ESTADOS_PEDIDO_ABIERTO:
            ya_registrados.append(thread_id)
            continue
        mensajes = gmail_client.leer_hilo(thread_id)
        # Un pedido ya cerrado solo se reabre si Nico envió algo después de él
        # (re-etiquetó el hilo para un pedido nuevo); si no, sigue cerrado.
        desde = _momento_envio(existente, mensajes) if existente and (existente.get("momento_envio") or existente.get("fecha_envio")) else None
        propios = seguimiento_mod.enviados_propios(mensajes, CUENTA_TRABAJO, desde=desde)
        if not propios:
            if existente is not None:
                ya_registrados.append(thread_id)
            continue
        ultimo_propio = propios[-1]
        destinatarios = seguimiento_mod.destinatarios_de_ultimo_propio(ultimo_propio, CUENTA_TRABAJO)
        asunto_normalizado = seguimiento_mod.normalizar_asunto(ultimo_propio["subject"])
        items = seguimiento_mod.extraer_items_lista(ultimo_propio["cuerpo_texto"])
        datos = {
            "rit": registro_mod.extraer_rit(asunto_normalizado + " " + ultimo_propio["cuerpo_texto"]),
            "tipo": "documentos" if items else "acuerdo",
            "message_id": ultimo_propio["id"],
            "fecha_envio": str(seguimiento_mod.parsear_fecha(ultimo_propio["date"]).date()),
            "momento_envio": seguimiento_mod.momento(ultimo_propio).isoformat(),
            "destinatario": destinatarios["para"],
            "items_pedidos": items,
            "items_recibidos": [],
            "estado": "esperando",
            "origen": "etiqueta",
            "label_id": label_id,
        }
        registro_mod.registrar_pedido(thread_id, datos, ruta=ruta_registro_pedidos)
        creados.append({"thread_id": thread_id, **datos})
    return {"creados": creados, "ya_registrados": ya_registrados}


def _armar_titular(insistencias: int, gestion_manual: int) -> str:
    if insistencias == 0 and gestion_manual == 0:
        return "Sin novedades"
    partes = []
    if insistencias:
        plural = "s" if insistencias != 1 else ""
        partes.append(f"{insistencias} insistencia{plural} creada{plural}")
    if gestion_manual:
        plural = "s" if gestion_manual != 1 else ""
        verbo = "requieren" if gestion_manual != 1 else "requiere"
        partes.append(f"{gestion_manual} pedido{plural} {verbo} gestión manual")
    return ", ".join(partes)


def correr(
    contexto_corrida: dict,
    *,
    ruta_registro_pedidos: Path = registro_mod.RUTA_REGISTRO_PEDIDOS,
    ruta_registro_causas: Path = registro_mod.RUTA_REGISTRO_CAUSAS,
    ruta_registro_seguimiento: Path = registro_mod.RUTA_REGISTRO_SEGUIMIENTO,
) -> dict:
    fecha_hoy = contexto_corrida["fecha_hoy"]

    # Idempotente (ver docstring) — se corre sin condición en vez de intentar
    # detectar "primera corrida".
    registro_mod.migrar_pedidos_bootstrap(
        ruta_pedidos=ruta_registro_pedidos,
        ruta_seguimiento=ruta_registro_seguimiento,
        ruta_causas=ruta_registro_causas,
    )

    acciones: list[dict] = []
    notas: list[dict] = []
    items: list[dict] = []

    # Se lee acá (antes de usarlo recién más abajo para el cruce por RIT) para
    # poder cachear desde el arranque los hilos que el barrido combinado del
    # paso 1 del ciclo ya trajo — evita que el resto de esta fase le vuelva a
    # pedir a Gmail el hilo completo (gestion_causas_seguimiento_quota_gmail).
    mapa_hilos = mapas_mod.leer_mapa_hilos(contexto_corrida)
    cache_hilos: dict = dict(mapa_hilos.get("hilos") or {})
    fechas_audiencia = {
        rit: a["fecha"]
        for rit, a in mapas_mod.leer_mapa_audiencias(contexto_corrida).get("rit_a_audiencia", {}).items()
        if a.get("fecha")
    }

    verificacion = _verificar_borradores_pendientes(ruta_registro_causas, ruta_registro_pedidos, cache_hilos, acciones)
    etiqueta = _pedidos_desde_etiqueta(ruta_registro_pedidos)
    for creado in etiqueta["creados"]:
        if not creado.get("rit"):
            notas.append({
                "tipo": "pedido_sin_rit",
                "detalle": f"Pedido dado de alta sin RIT detectado (hilo {creado['thread_id']}) — revisar a mano.",
            })
    pedidos_nuevos = len(verificacion["enviados"]) + len(etiqueta["creados"])

    abiertos = registro_mod.pedidos_abiertos(ruta=ruta_registro_pedidos, ruta_causas=ruta_registro_causas)
    if not abiertos:
        return {
            "fase": "seguimiento",
            "titular": "Sin pedidos abiertos para revisar" if pedidos_nuevos == 0 else "Sin novedades",
            "metricas": [
                {"etiqueta": "Pedidos nuevos dados de alta", "valor": pedidos_nuevos},
                {"etiqueta": "Pedidos abiertos revisados", "valor": 0},
                {"etiqueta": "Completados", "valor": 0},
                {"etiqueta": "Insistencias creadas", "valor": 0},
                {"etiqueta": "Recordatorios de faltantes creados", "valor": 0},
            ],
            "items": [],
            "acciones": acciones,
            "notas": notas,
        }

    completados = 0
    insistencias = 0
    recordatorios = 0
    gestion_manual = 0

    for pedido in abiertos:
        resultado = _procesar_pedido(
            pedido, fecha_hoy, mapa_hilos,
            ruta_registro_pedidos, ruta_registro_seguimiento, ruta_registro_causas,
            acciones, items, cache_hilos,
            fechas_audiencia=fechas_audiencia,
        )
        if resultado == "completo":
            completados += 1
        elif resultado == "insistencia":
            insistencias += 1
        elif resultado == "recordatorio":
            recordatorios += 1
        elif resultado == "gestion_manual":
            gestion_manual += 1

    return {
        "fase": "seguimiento",
        "titular": _armar_titular(insistencias, gestion_manual),
        "metricas": [
            {"etiqueta": "Pedidos nuevos dados de alta", "valor": pedidos_nuevos},
            {"etiqueta": "Pedidos abiertos revisados", "valor": len(abiertos)},
            {"etiqueta": "Completados", "valor": completados},
            {"etiqueta": "Insistencias creadas", "valor": insistencias},
            {"etiqueta": "Recordatorios de faltantes creados", "valor": recordatorios},
        ],
        "items": items,
        "acciones": acciones,
        "notas": notas,
    }
