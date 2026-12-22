# Orquestador de causas

Driver Python del proyecto "Gestión automática de causas nuevas desde la casilla del
trabajo" — migración del flujo original de subagentes de Claude Code (que sigue viviendo
en el repo `Scripts-varios`, carpeta `Actualizador de informes/gestion_causas/subagentes/`)
a un driver Python puro que invoca Claude solo para los pasos que de verdad requieren
razonamiento sobre texto libre.

Ver `docs/superpowers/specs/2026-09-15-driver-python-gestion-causas-design.md` para el
diseño completo, y `docs/superpowers/plans/` para el historial de planes de implementación.

## Estado de la migración

| Fase | Estado |
|---|---|
| `goteo` | ✅ migrada, validada en vivo |
| `smu` | ✅ migrada (ingesta + borrador de documentos), validada en vivo |
| `agenda` | ✅ migrada (Plan A: borrador de ofrecimiento; Plan B: invocación de `/minuta-laboral`) |
| `seguimiento` | ✅ migrada |
| `calendario` | ✅ migrada |
| `post_audiencia` | ✅ nueva: pregunta qué pasó tras cada audiencia de juicio/única |

Las 5 fases están migradas y la tarea programada corre este driver
(`python -m gestion_causas.ciclo`, ver `gestion_causas/orquestador/SKILL.md`).
`gestion_causas/subagentes/*.md` se conservan como referencia histórica de las
reglas de negocio de cada fase — ya no los ejecuta nadie.

## Fase `post_audiencia` (¿qué pasó en la audiencia?)

Cuando pasa la fecha de una audiencia **de juicio o única** de una causa **vigente**
(no cerrada y sin `etapa_procesal`), el panel muestra cada corrida una acción de
urgencia alta preguntando qué pasó, hasta que respondas:

```bash
python -m gestion_causas.cli responder-audiencia --rit O-1-2026 --resultado <opción> [--nueva-fecha AAAA-MM-DD] [--nota "..."]
```

| `--resultado` | Efecto |
|---|---|
| `espera_audiencia` | Hay que esperar nueva audiencia; deja de preguntar por esa fecha y retoma cuando aparezca otra en el calendario |
| `suspendida` | Idem, anotada como suspendida |
| `reprogramada` | Con `--nueva-fecha` actualiza `fecha_audiencia`; sin ella la toma del calendario |
| `acuerdo` | `estado_acuerdo = pendiente_pago` (lo sigue goteo) |

`python -m gestion_causas.cli audiencias-pendientes` lista lo que falta responder.
La fase guarda fecha y tipo de las audiencias futuras (`audiencia_seguimiento`),
así que solo pregunta por audiencias vistas en el calendario desde su primera corrida.

### ¿Qué pasó con la causa?

El Relator también pregunta, una vez por causa, por las causas vigentes con pedidos
abiertos del Insistidor. Se responde desde la oficina o con:

```bash
python -m gestion_causas.cli responder-causa --rit O-1-2026 --respuesta <opción> [--nota "..."]
```

| `--respuesta` | Efecto |
|---|---|
| `sigue_pendiente` | Se sigue insistiendo; no vuelve a preguntar por 14 días |
| `recibido` | Cierra los pedidos abiertos de la causa |
| `no_insistir` | `sin_insistencia: true`; se siguen leyendo las respuestas |
| `terminada` | `causa_cerrada: true` |
| `acuerdo` | `estado_acuerdo = pendiente_pago` |

El Insistidor no toma pedidos de causas terminadas: cerradas, con `etapa_procesal`
o con `estado_acuerdo`.

## Trabajador `incidentes` (los errores van a una sesión de Claude)

Al final de cada ciclo reúne los problemas técnicos (fases con error, excepciones en
acciones, fallos de los mapas de la corrida, tokens caídos), los deduplica en
`registro_incidentes.json` y los muestra en el panel. Si el problema desaparece en una
corrida posterior, se cierra solo.

- **Credenciales** (tokens vencidos): no se envían a Claude; salen como acción de urgencia alta.
- **Errores de código**: se mandan **todos juntos en una sola sesión** de `claude -p`, que
  trabaja en un `git worktree` nuevo y una rama `claude/incidente-*` (el código que usa la
  tarea programada no se toca). Escribe un test por incidente, arregla, commitea en esa
  rama y **no hace push, merge ni toca registros, tokens ni correos**. Máx. 2 envíos por
  incidente, con 24 h entre envíos.
- **Envío automático activo por defecto** (modifica código y gasta tokens, de ahí los
  límites de arriba). Apágalo con `export GESTION_CAUSAS_AUTOREPARAR=0`; también puedes
  dispararlo a mano:

```bash
python -m gestion_causas.cli incidentes            # lista los abiertos (--todos incluye resueltos)
python -m gestion_causas.cli incidentes-enviar     # manda los pendientes a Claude ahora (--forzar ignora límites)
python -m gestion_causas.cli resolver-incidente --id <id> --nota "..."
```

## Setup

```bash
pip install -r requirements.txt
```

Requiere Python 3.11+.

### Credenciales y estado en tiempo de ejecución (no van en git)

`gestion_causas/.gitignore` ya excluye lo siguiente — hay que provisionarlo a mano en
cada máquina donde corra esto:

- `token_gmail_trabajo.json`, `token_calendar_trabajo.json`, `token_gmail_personal.json`
  — tokens OAuth de Gmail/Calendar.
- `registro_causas.json`, `registro_ceco.json`, `registro_seguimiento.json`,
  `registro_pedidos.json`, `bitacora.md` — estado real de causas/clientes.

### Variables de entorno opcionales

- `GESTION_CAUSAS_MODELO_CLASIFICACION` — modelo que usan las dos
  clasificaciones acotadas (`goteo.acuerdo_y_pago`,
  `seguimiento.clasificar_pedido`). Por defecto `claude-haiku-4-5-20251001`;
  ponela en vacío (`""`) para volver al modelo por defecto del CLI. Las
  llamadas que leen un PDF de demanda siempre usan el default.

El consumo real de cada llamada queda en `gestion_causas/uso_tokens.jsonl`
(una línea JSON por llamada). Para verlo sumado:

```bash
python -c "from gestion_causas import uso_tokens; import json; print(json.dumps(uso_tokens.resumen(), indent=2))"
```

### Dependencia con `actualizar_informe_juicios.py` (repo `Scripts-varios`)

Las fases `smu` y `calendario` escriben filas en el Excel "Informe de Juicios Vigentes"
reusando `agregar_causa`/`RUTA_EXCEL_JUICIOS` de `actualizar_informe_juicios.py`, que vive
en el otro repo (`Scripts-varios/Actualizador de informes/`). `gestion_causas/fases/smu.py`
agrega esa carpeta a `sys.path` en vez de duplicar la lógica de escritura de Excel —
por defecto asume la ruta de siempre en esta máquina; en otra máquina, seteá:

```bash
export RUTA_ACTUALIZADOR_INFORMES="/ruta/a/Scripts-varios/Actualizador de informes"
```

## Tests

```bash
pytest -q
```
