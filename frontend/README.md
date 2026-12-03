# frontend

El sitio web de la boletera: **catálogo → carrito → pedido**. Páginas HTML
generadas en el servidor (FastAPI + Jinja2) que llaman a los otros tres
servicios por HTTP. No usa la base de datos.

Imagen: `docker.io/obeedt/devops-frontend:<SHA corto del commit>`
En el clúster: **http://tienda.100.103.221.107.nip.io** (desde la tailnet).

## Páginas

| Ruta | Qué muestra | Llama a |
|---|---|---|
| `GET /` | Portada: buscador (ciudad, género y texto), lo más vendido, próximas fechas, géneros y todos los conciertos; "¡Últimos boletos!" arriba del 90 % | svc-eventos |
| `GET /evento/{id}` | Secciones con precio y lugares; panel "Tu compra" para elegir **una o varias secciones** y cuántos boletos de cada una, con total y avisos de boletos agotados. Si ya hay boletos apartados de ese concierto, lo dice y el botón **agrega** al mismo carrito | svc-eventos, svc-reservaciones |
| `POST /carrito` | Aparta los mejores lugares de las secciones elegidas en **una sola reservación** (todo o nada). Si el carrito ya existe, los agrega a esa reservación, con su misma hora de vencimiento. Máximo 10 boletos y un concierto por carrito | svc-reservaciones |
| `GET /carrito` | Asientos, total, cuenta regresiva y formulario de pago. Si venció: aviso **"Tiempo excedido"** con el enlace para volver a elegir | svc-reservaciones, svc-eventos |
| `POST /carrito/cancelar` | Libera los lugares | svc-reservaciones |
| `POST /pagar` | Paga el carrito: **una sola orden** con todos sus boletos, aunque sean de varias secciones. Si el carrito cambió en otra pestaña, pide revisarlo antes | svc-ordenes |
| `GET /orden/{id}[,{id}…]` | Confirmación del pedido (varios ids solo para carritos anteriores a este cambio) | svc-ordenes |
| `GET /health`, `/health/vivo`, `/metrics` | Salud y métricas | — |

El carrito vive en dos cookies: `sesion` (identifica el navegador) y
`reservacion` (el id de su reservación). Todas las pestañas del mismo navegador
comparten el carrito: apartar en otra pestaña **suma** boletos (otros asientos,
porque los ya apartados siguen bloqueados) y el reloj es uno solo: agregar boletos **no lo reinicia**. Al llegar a
cero, la página avisa "Tiempo excedido" sin recargarse, así nunca muestra el
reloj de otra compra.

El reloj cuenta desde `segundos_restantes`, que calcula PostgreSQL con su propia
hora, y no compara `expira_en` con la hora de la computadora de quien compra. Si
las dos horas no coinciden, el carrito no aparece vencido antes de tiempo. Eso
pasó el 3 dic: al despertar la laptop, k8s-w1 iba 20 min atrasado y los carritos
se veían vencidos al instante. "Hasta las HH:MM" también se calcula en el
navegador a partir de esos segundos.

## Trazas y errores

Las llamadas a los otros servicios van instrumentadas con OpenTelemetry
(httpx) y llevan el encabezado `traceparent`. El servicio que la recibe
continúa **la misma traza**: frontend → svc-ordenes → PostgreSQL.

Si un servicio no responde o responde 5xx, la página dice "Algo salió mal" con
un **folio de error**, que es el `trace_id` de la petición. Con ese folio se
encuentra la traza en Jaeger y su log de error (demo 3).

`/health` no depende de los otros servicios: si uno se cae, la tienda sigue en
el Ingress y muestra su página de error en vez de desaparecer.

## Métricas

| Métrica | Qué mide |
|---|---|
| `http_requests_total`, `http_request_duration_seconds` | Peticiones por código y latencia |
| `boletera_llamadas_backend_total{servicio,resultado}` | Llamadas a cada servicio: `ok`, `error_5xx`, `sin_respuesta` |

## Configuración

| Variable | Valor en el clúster |
|---|---|
| `EVENTOS_URL`, `RESERVACIONES_URL`, `ORDENES_URL` | `http://svc-eventos`, `http://svc-reservaciones`, `http://svc-ordenes` |
| `TIMEOUT_SEGUNDOS` | `5` |
| `ERROR_RATE` | 0 a 1: fracción de páginas que fallan a propósito (demo 3) |
| `BANNER` | Aviso arriba de todas las páginas (vacío = sin aviso) |
| `LOG_LEVEL`, `OTEL_SERVICE_NAME`, `OTEL_EXPORTER_OTLP_ENDPOINT` | Igual que en los otros servicios |

## Pruebas

```bash
pip install -r requirements-dev.txt
python -m pytest
```

Los otros servicios se reemplazan con `httpx.MockTransport`.
