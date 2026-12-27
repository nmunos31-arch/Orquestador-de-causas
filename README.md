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

## La oficina en una tablet (PhoneBox)

[PhoneBox](https://github.com/ersinkoc/phonebox) convierte una tablet Android en un panel fijo. El puente
`gestion_causas/phonebox_puente.py` le manda cada 60 s un resumen de la oficina, que muestra el widget
`gestion_causas/oficina_tablet.html`. Es **solo lectura**: las decisiones se siguen resolviendo en la oficina.

Todo se instala en el computador donde corre el ciclo, que es donde están los registros:

1. **Instala PhoneBox** desde sus [releases oficiales](https://github.com/ersinkoc/phonebox/releases/latest) y déjalo
   en el **puerto 8770**, porque su puerto por defecto (8765) es el de la oficina. Con la oficina cerrada, abre
   <http://127.0.0.1:8765>, cambia *Settings › System › Local port* a `8770`, pulsa **Save** y **Restart to apply**.
   Desde ahí su configuración queda en <http://127.0.0.1:8770>.
2. **Conecta la tablet.** Por USB, con la depuración USB activa, usa *General › Install the phone app* (requiere `adb`:
   `winget install Google.PlatformTools`). Para usarla sin cable, activa después el Wi-Fi en *General › Wi-Fi &
   Tailscale*, pulsa **Save** y **Restart to apply**, y conéctala una vez por USB.
   Si aparece "WebView desactualizado", actualiza *Android System WebView* y *Chrome* desde Play Store: el widget de la
   oficina funciona desde la versión 81, pero los demás widgets de PhoneBox necesitan la 105 para verse bien.
3. **Agrega el widget.** En *Pages*, crea una página, agrega un widget **Custom HTML**, agrándalo a toda la página,
   pega en su HTML el contenido completo de `gestion_causas/oficina_tablet.html` y guarda.
4. **Prueba con datos inventados:** `python -m gestion_causas.phonebox_puente --demo --una-vez`.
5. **Déjalo andando** con doble clic en `Abrir puente tablet.bat`. Para que arranque solo, pon un acceso directo a ese
   archivo en la carpeta de Inicio de Windows (`Win+R`, `shell:startup`).

Si el puente o el computador se detienen, el widget dice "Sin datos recientes" (o "Esperando datos…" si la tablet se
abrió después). Los avisos de decisiones nuevas solo llegan si la tablet está conectada en ese momento; la decisión
aparece igual en el widget al reconectar.

**Privacidad:** el resumen lleva RIT, fechas y tipos de decisión, pero no nombres, empresas, destinatarios ni correos.
PhoneBox guarda en el computador lo último que recibe (`%APPDATA%\PhoneBox\data.json`) y la tablet conserva los últimos
avisos, que llevan RIT. `--con-nombres` agrega las carátulas; úsalo solo si nadie más ve la
tablet. El puente se niega a enviar a otra máquina.

| Opción | Efecto |
|---|---|
| `--url` o `PHONEBOX_URL` | Dirección local de PhoneBox (por defecto `http://127.0.0.1:8770`) |
| `--intervalo 60` | Segundos entre envíos (5 a 150) |
| `--sin-avisos` | No avisa en la tablet cuando aparece una decisión nueva |
| `--con-nombres` | Agrega las carátulas |

## La oficina completa en la tablet (sin PhoneBox)

La tablet abre la oficina de siempre por USB, sin tener que abrirla en el computador. Requiere Platform Tools
(`winget install Google.PlatformTools`) y la depuración USB activa en la tablet.

1. Conecta la tablet, acepta **¿Permitir depuración por USB?** y haz doble clic en `Instalar tablet.bat`.
2. En el Chrome de la tablet abre `http://127.0.0.1:8765` y, en el menú **⋮**, *Agregar a pantalla principal*.

Desde ahí arranca oculto con Windows, reconecta la tablet al enchufarla y la página se actualiza cada minuto. Se quita
con `python -m gestion_causas.tablet --desinstalar`. Para ver qué está pasando, ejecuta `python -m gestion_causas.tablet`
sin opciones (con el proceso oculto finalizado).

**Ojo:** es la oficina entera, muestra nombres y desde la tablet se pueden cerrar causas.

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
