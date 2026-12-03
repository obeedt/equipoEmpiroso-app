"""frontend · el sitio web de la boletera.

Páginas (HTML generado en el servidor con Jinja2):
  GET  /                   catálogo de conciertos (filtros: ?ciudad= & ?genero=)
  GET  /evento/{id}        un concierto con sus secciones; formulario "agregar al carrito"
  POST /carrito            aparta lugares (svc-reservaciones) y lleva al carrito
  GET  /carrito            la reservación actual con su cuenta regresiva y el formulario de pago
  POST /carrito/cancelar   libera los lugares
  POST /pagar              paga la reservación (svc-ordenes) y lleva a la confirmación
  GET  /orden/{id}         confirmación del pedido
  GET  /health, /health/vivo, /metrics

El carrito vive en dos cookies: "sesion" (identifica el navegador) y
"reservacion" (el id de la reservación activa: una sola por carrito, con
lugares de varias secciones si hace falta). No hay base de datos aquí.

Se arranca con:  uvicorn --factory app.main:crear_app
"""
import logging
import random
import time
import unicodedata
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from fastapi import FastAPI, Form, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from opentelemetry import trace
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, generate_latest

from .backends import Backends, ServicioNoDisponible
from .config import Config
from .observabilidad import MetricasHTTP, configurar_logs, configurar_trazas

log = logging.getLogger("frontend")

RUTAS_SIN_LOG = ("/health", "/health/vivo", "/metrics")
COOKIE_SESION = "sesion"
COOKIE_RESERVACION = "reservacion"

DIAS = ["lun", "mar", "mié", "jue", "vie", "sáb", "dom"]
MESES = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]


# ── Formato para las plantillas ──────────────────────────────────────
def dinero(valor) -> str:
    return f"${Decimal(str(valor)):,.2f}"


def fecha(valor) -> str:
    """'2027-01-23T21:00:00-06:00' → 'sáb 23 ene 2027 · 21:00' (hora del recinto)."""
    f = datetime.fromisoformat(str(valor))
    return f"{DIAS[f.weekday()]} {f.day} {MESES[f.month - 1]} {f.year} · {f:%H:%M}"


def hora(valor) -> str:
    return f"{datetime.fromisoformat(str(valor)):%H:%M}"


def fecha_corta(valor) -> str:
    """'2027-01-23T21:00:00-06:00' → 'sáb 23 ene · 21:00' (tarjetas)."""
    f = datetime.fromisoformat(str(valor))
    return f"{DIAS[f.weekday()]} {f.day} {MESES[f.month - 1]} · {f:%H:%M}"


def dia(valor) -> str:
    return f"{datetime.fromisoformat(str(valor)).day:02d}"


def mes(valor) -> str:
    return MESES[datetime.fromisoformat(str(valor)).month - 1]


def cuando(valor, ahora: datetime | None = None) -> str:
    """'Hoy', 'Mañana' o 'Esta semana' si el concierto es pronto; si no, ''.
    Se compara en la zona horaria del recinto."""
    f = datetime.fromisoformat(str(valor))
    hoy = (ahora or datetime.now(f.tzinfo)).astimezone(f.tzinfo).date()
    dias = (f.date() - hoy).days
    if dias == 0:
        return "Hoy"
    if dias == 1:
        return "Mañana"
    if 1 < dias <= 7:
        return "Esta semana"
    return ""


def sin_acentos(texto: str) -> str:
    normal = unicodedata.normalize("NFD", texto.casefold())
    return "".join(c for c in normal if unicodedata.category(c) != "Mn")


def trace_id_actual() -> str | None:
    contexto = trace.get_current_span().get_span_context()
    return format(contexto.trace_id, "032x") if contexto.is_valid else None


def crear_app(config: Config | None = None, transporte=None) -> FastAPI:
    config = config or Config.desde_entorno()
    configurar_logs(config.servicio, config.log_level)
    configurar_trazas(config.servicio, config.version, config.otlp_endpoint)

    registro = CollectorRegistry()
    metricas = MetricasHTTP(registro, config.servicio, config.version)
    llamadas = Counter(
        "boletera_llamadas_backend_total", "Llamadas del frontend a los otros servicios",
        ["servicio", "resultado"], registry=registro,     # resultado: ok | error_5xx | sin_respuesta
    )
    backends = Backends(config, llamadas, transporte)

    plantillas = Jinja2Templates(directory=Path(__file__).parent / "plantillas")
    plantillas.env.filters.update(dinero=dinero, fecha=fecha, hora=hora, fecha_corta=fecha_corta,
                                  dia=dia, mes=mes, cuando=cuando)
    plantillas.env.globals.update(version=config.version, banner=config.banner)

    @asynccontextmanager
    async def ciclo_de_vida(app: FastAPI):
        log.info("Servicio iniciado", extra={"datos": {
            "version": config.version, "eventos": config.eventos_url,
            "reservaciones": config.reservaciones_url, "ordenes": config.ordenes_url,
        }})
        yield
        backends.cerrar()
        log.info("Servicio detenido")

    app = FastAPI(title="frontend", version=config.version, lifespan=ciclo_de_vida,
                  docs_url=None, redoc_url=None, openapi_url=None)

    def pagina(request: Request, nombre: str, contexto: dict | None = None, codigo: int = 200):
        return plantillas.TemplateResponse(request, nombre, contexto or {}, status_code=codigo)

    def falla_inyectada() -> None:
        if config.error_rate > 0 and random.random() < config.error_rate:
            log.error("Falla inyectada para la demo", extra={"datos": {"error_rate": config.error_rate}})
            raise ServicioNoDisponible("frontend", "error inyectado (ERROR_RATE)")

    # ── Middleware: métricas y log de cada petición ──────────────────
    @app.middleware("http")
    async def observar(request: Request, call_next):
        inicio = time.perf_counter()
        respuesta = await call_next(request)
        codigo = respuesta.status_code
        segundos = time.perf_counter() - inicio
        ruta_ = request.scope.get("route")
        ruta = ruta_.path if ruta_ else "desconocida"
        if request.url.path != "/metrics":
            metricas.registrar(request.method, ruta, codigo, segundos)
        if request.url.path not in RUTAS_SIN_LOG or codigo >= 500:
            nivel = logging.ERROR if codigo >= 500 else logging.WARNING if codigo >= 400 else logging.INFO
            log.log(nivel, "%s %s %s", request.method, request.url.path, codigo, extra={"datos": {
                "metodo": request.method, "ruta": ruta, "path": request.url.path,
                "codigo": codigo, "duracion_ms": round(segundos * 1000, 1),
            }})
        return respuesta

    # ── Un servicio no responde → página de error con su folio ───────
    @app.exception_handler(ServicioNoDisponible)
    async def servicio_caido(request: Request, error: ServicioNoDisponible):
        folio = trace_id_actual()
        log.error("Servicio no disponible", extra={"datos": {
            "servicio_caido": error.servicio, "detalle": error.detalle, "path": request.url.path,
        }})
        return pagina(request, "error.html", {
            "titulo": "Algo salió mal",
            "mensaje": "Uno de nuestros servicios no responde en este momento. Intenta de nuevo en unos minutos.",
            "folio": folio,
        }, codigo=503)

    @app.exception_handler(HTTPException)
    async def no_encontrado(request: Request, error: HTTPException):
        return pagina(request, "error.html", {"titulo": "No encontrado", "mensaje": error.detail,
                                              "folio": None}, codigo=error.status_code)

    # ── Catálogo ─────────────────────────────────────────────────────
    @app.get("/", response_class=HTMLResponse)
    def catalogo(request: Request, ciudad: str | None = None, genero: str | None = None,
                 q: str | None = None):
        falla_inyectada()
        eventos = sorted(backends.llamar("svc-eventos", "GET", "/eventos").json(), key=lambda e: e["fecha"])
        ciudades = sorted({e["ciudad"] for e in eventos})
        generos = sorted({e["genero"] for e in eventos})
        busqueda = sin_acentos((q or "").strip())

        def coincide(e: dict) -> bool:
            texto = sin_acentos(" ".join((e["artista"], e["nombre"], e["recinto"], e["ciudad"], e["genero"])))
            return (ciudad in (None, "", e["ciudad"]) and genero in (None, "", e["genero"])
                    and busqueda in texto)

        visibles = [e for e in eventos if coincide(e)]
        con_boletos = [e for e in eventos if e["disponibles"] > 0]
        return pagina(request, "catalogo.html", {
            "eventos": visibles, "ciudades": ciudades, "generos": generos,
            "ciudad": ciudad or "", "genero": genero or "", "q": (q or "").strip(),
            "filtrando": bool(ciudad or genero or busqueda),
            # Portada: los más vendidos (mosaico) y las fechas más cercanas
            "destacados": sorted(con_boletos, key=lambda e: float(e["porcentaje_vendido"]), reverse=True)[:5],
            "proximos": con_boletos[:10],
        })

    # ── Carrito ──────────────────────────────────────────────────────
    # El carrito es UNA reservación de svc-reservaciones (cookie "reservacion"):
    # lugares de una o varias secciones del mismo concierto. Apartar más boletos
    # los AGREGA a esa reservación, con su misma hora de vencimiento: los lugares
    # que ya están en el carrito no se vuelven a ofrecer, hay un solo reloj y al
    # pagar se crea una sola orden. (Los carritos anteriores guardaban varios
    # ids separados por puntos; se siguen leyendo.)
    MAX_BOLETOS = 10            # por compra, sumando todas las secciones

    def ids_del_carrito(request: Request) -> list[str]:
        return [i for i in (request.cookies.get(COOKIE_RESERVACION) or "").split(".") if i]

    def liberar(ids: list[str]) -> None:
        for rid in ids:
            backends.llamar("svc-reservaciones", "DELETE", f"/reservaciones/{rid}")

    def juntar(partes: list[dict], **extra) -> dict:
        """Una sola vista de varias reservaciones (u órdenes): suma boletos y total."""
        total = sum(Decimal(str(p["total"])) for p in partes)
        return {**partes[0], **extra,
                "cantidad": sum(p["cantidad"] for p in partes), "total": str(total),
                "asientos": [a for p in partes for a in p["asientos"]]}

    def segundos_restantes(r: dict) -> int:
        """Los calcula svc-reservaciones con el reloj de PostgreSQL. El reloj del
        carrito cuenta desde este número y no compara expira_en con la hora del
        navegador: si el clúster y la computadora de quien compra no tienen la
        misma hora, el carrito no aparece vencido antes de tiempo."""
        if r.get("segundos_restantes") is not None:
            return max(0, int(r["segundos_restantes"]))
        vence = datetime.fromisoformat(str(r["expira_en"]))       # respaldo: reloj del frontend
        return max(0, int((vence - datetime.now(timezone.utc)).total_seconds()))

    def estado_carrito(request: Request) -> tuple[dict | None, dict | None]:
        """(carrito activo, carrito vencido). El vencido sirve para avisar
        "tiempo excedido" en vez de mostrar un carrito vacío sin explicación."""
        activas, vencida = [], None
        for rid in ids_del_carrito(request):
            respuesta = backends.llamar("svc-reservaciones", "GET", f"/reservaciones/{rid}")
            if respuesta.status_code != 200:
                continue
            r = respuesta.json()
            if r["estado"] == "activa":
                activas.append(r)
            elif r["estado"] == "expirada":
                vencida = r
        if activas:
            return juntar(activas, expira_en=min(r["expira_en"] for r in activas),
                          segundos_restantes=min(segundos_restantes(r) for r in activas),
                          ids=[r["id"] for r in activas]), None
        return None, vencida

    def ver_evento(request: Request, evento_id: int, error: str | None = None, codigo: int = 200):
        respuesta = backends.llamar("svc-eventos", "GET", f"/eventos/{evento_id}")
        if respuesta.status_code == 404:
            raise HTTPException(404, "Ese concierto no existe o ya no está a la venta.")
        carrito_, _ = estado_carrito(request)
        otro = None
        if carrito_ and carrito_["evento_id"] != evento_id:
            otro_ = backends.llamar("svc-eventos", "GET", f"/eventos/{carrito_['evento_id']}")
            otro = otro_.json() if otro_.status_code == 200 else {"artista": "otro concierto"}
        return pagina(request, "evento.html", {
            "evento": respuesta.json(), "error": error, "carrito": carrito_, "otro_evento": otro,
            "maximo": MAX_BOLETOS - (carrito_["cantidad"] if carrito_ and not otro else 0),
        }, codigo=codigo)

    @app.get("/evento/{evento_id}", response_class=HTMLResponse)
    def evento(request: Request, evento_id: int):
        falla_inyectada()
        return ver_evento(request, evento_id)

    def mensaje_de_rechazo(detalle: dict, cantidades: dict[str, int]) -> str:
        motivo = detalle.get("motivo")
        if motivo == "limite":
            quedan = detalle.get("maximo", MAX_BOLETOS) - detalle.get("apartados", 0)
            return (f"Ya tienes {detalle.get('apartados')} boletos en tu carrito: "
                    f"puedes agregar hasta {quedan} más.")
        sec = detalle.get("seccion") or next(iter(cantidades), "esa sección")
        quedan = detalle.get("disponibles", 0)
        if quedan == 0:
            return f"Ya no quedan boletos de {sec}."
        return (f"Ya no hay {cantidades.get(sec, '')} lugares juntos en {sec}: quedan {quedan}. "
                "Prueba con menos boletos u otra sección.")

    @app.post("/carrito")
    def agregar_al_carrito(request: Request, evento_id: int = Form(),
                           seccion: list[str] = Form(default=[]), cantidad: list[int] = Form(default=[])):
        falla_inyectada()
        # Sección → cantidad; las secciones en 0 no se apartan
        cantidades: dict[str, int] = {}
        for s, c in zip(seccion, cantidad):
            if c > 0:
                cantidades[s] = cantidades.get(s, 0) + c
        if not cantidades:
            return ver_evento(request, evento_id, "Elige al menos un boleto.", 422)

        actual, _ = estado_carrito(request)
        if actual and actual["evento_id"] != evento_id:
            return ver_evento(request, evento_id,
                              "Ya tienes boletos apartados de otro concierto. Págalos o cancélalos "
                              "en tu carrito antes de elegir este.", 409)
        ya = actual["cantidad"] if actual else 0
        if ya + sum(cantidades.values()) > MAX_BOLETOS:
            mensaje = (f"Ya tienes {ya} boletos en tu carrito: puedes agregar hasta {MAX_BOLETOS - ya} más."
                       if ya else f"Puedes apartar hasta {MAX_BOLETOS} boletos por compra.")
            return ver_evento(request, evento_id, mensaje, 422)

        sesion = request.cookies.get(COOKIE_SESION) or uuid.uuid4().hex
        secciones = [{"seccion": s, "cantidad": c} for s, c in cantidades.items()]
        respuesta = None
        if actual:
            # Al mismo carrito: los lugares nuevos vencen a la misma hora que los que ya tiene
            respuesta = backends.llamar("svc-reservaciones", "POST",
                                        f"/reservaciones/{actual['ids'][0]}/asientos",
                                        json={"secciones": secciones})
            if respuesta.status_code == 409 and respuesta.json().get("motivo") in ("expirada", "cancelada",
                                                                                    "confirmada"):
                actual, respuesta = None, None        # venció justo ahora: se empieza un carrito nuevo
        if respuesta is None:
            respuesta = backends.llamar("svc-reservaciones", "POST", "/reservaciones", json={
                "evento_id": evento_id, "sesion": sesion, "secciones": secciones,
            })
        if respuesta.status_code not in (200, 201):
            mensaje = (mensaje_de_rechazo(respuesta.json(), cantidades) if respuesta.status_code == 409
                       else "No se pudo apartar: revisa las secciones y las cantidades.")
            return ver_evento(request, evento_id, mensaje, respuesta.status_code)

        reservacion = respuesta.json()
        ids = actual["ids"] if actual else [reservacion["id"]]
        log.info("Lugares apartados", extra={"datos": {
            "reservacion_id": reservacion["id"], "evento_id": evento_id, "secciones": cantidades,
            "boletos_en_carrito": reservacion["cantidad"], "agregados": actual is not None,
        }})
        redireccion = RedirectResponse("/carrito", status_code=303)
        redireccion.set_cookie(COOKIE_SESION, sesion, max_age=30 * 24 * 3600, httponly=True, samesite="lax")
        redireccion.set_cookie(COOKIE_RESERVACION, ".".join(ids), max_age=3600, httponly=True, samesite="lax")
        return redireccion

    def ver_carrito(request: Request, error: str | None = None, codigo: int = 200,
                    nombre: str = "", email: str = ""):
        reservacion, vencida = estado_carrito(request)
        evento_ = None
        if reservacion or vencida:
            evento_id = (reservacion or vencida)["evento_id"]
            respuesta = backends.llamar("svc-eventos", "GET", f"/eventos/{evento_id}")
            evento_ = respuesta.json() if respuesta.status_code == 200 else None
        respuesta_html = pagina(request, "carrito.html", {
            "reservacion": reservacion, "vencida": vencida, "evento": evento_, "error": error,
            "nombre": nombre, "email": email,
        }, codigo=codigo)
        if not reservacion and ids_del_carrito(request):
            respuesta_html.delete_cookie(COOKIE_RESERVACION)      # vencido o cancelado: ya no sirve
        return respuesta_html

    @app.get("/carrito", response_class=HTMLResponse)
    def carrito(request: Request):
        falla_inyectada()
        return ver_carrito(request)

    @app.post("/carrito/cancelar")
    def cancelar(request: Request):
        ids = ids_del_carrito(request)
        if ids:
            liberar(ids)
            log.info("Carrito cancelado", extra={"datos": {"reservaciones": ids}})
        redireccion = RedirectResponse("/", status_code=303)
        redireccion.delete_cookie(COOKIE_RESERVACION)
        return redireccion

    # ── Pago ─────────────────────────────────────────────────────────
    # Un carrito = una reservación = UNA orden con todos sus boletos, aunque
    # sean de varias secciones. (Un carrito anterior con varias reservaciones
    # da una orden por reservación; la confirmación las muestra juntas.)
    @app.post("/pagar")
    def pagar(request: Request, cliente_nombre: str = Form(), cliente_email: str = Form(),
              boletos: int | None = Form(default=None)):
        falla_inyectada()
        actual, _ = estado_carrito(request)
        if not actual:
            # Venció (aviso "tiempo excedido") o se canceló mientras llenaba sus datos
            return ver_carrito(request, codigo=409)
        if boletos is not None and boletos != actual["cantidad"]:
            return ver_carrito(request, "Tu carrito cambió en otra pestaña: revisa tus boletos antes de pagar.",
                               409, cliente_nombre, cliente_email)
        pagadas: list[int] = []
        for rid in actual["ids"]:
            respuesta = backends.llamar("svc-ordenes", "POST", "/ordenes", json={
                "reservacion_id": rid, "cliente_nombre": cliente_nombre, "cliente_email": cliente_email,
            })
            if respuesta.status_code == 201:
                orden_ = respuesta.json()
                pagadas.append(orden_["id"])
                log.info("Compra completada", extra={"datos": {
                    "orden_id": orden_["id"], "evento_id": orden_["evento_id"],
                    "cantidad": orden_["cantidad"], "total": orden_["total"],
                }})
                continue
            detalle = respuesta.json()
            if respuesta.status_code == 409 and detalle.get("motivo") == "ya_pagada" and detalle.get("orden_id"):
                pagadas.append(detalle["orden_id"])
                continue
            if pagadas:
                break        # lo que sí se pagó se muestra; lo demás quedó liberado
            if respuesta.status_code == 422:
                return ver_carrito(request, "Revisa tu nombre y tu correo.", 422, cliente_nombre, cliente_email)
            mensajes = {
                "vencida": "Tiempo excedido. Por favor vuelve a seleccionar tus boletos.",
                "cancelada": "Este carrito se canceló. Elige tus boletos de nuevo.",
            }
            respuesta_html = ver_carrito(request, mensajes.get(detalle.get("motivo"), "No se pudo completar el pago."),
                                         respuesta.status_code)
            respuesta_html.delete_cookie(COOKIE_RESERVACION)
            return respuesta_html
        redireccion = RedirectResponse("/orden/" + ",".join(str(i) for i in pagadas), status_code=303)
        redireccion.delete_cookie(COOKIE_RESERVACION)
        return redireccion

    @app.get("/orden/{ordenes}", response_class=HTMLResponse)
    def orden(request: Request, ordenes: str):
        falla_inyectada()
        try:
            ids = [int(i) for i in ordenes.split(",") if i][:MAX_BOLETOS]
        except ValueError:
            raise HTTPException(404, "No encontramos ese pedido.") from None
        partes = []
        for oid in ids:
            respuesta = backends.llamar("svc-ordenes", "GET", f"/ordenes/{oid}")
            if respuesta.status_code == 404:
                raise HTTPException(404, "No encontramos ese pedido.")
            partes.append(respuesta.json())
        if not partes:
            raise HTTPException(404, "No encontramos ese pedido.")
        return pagina(request, "orden.html", {"orden": juntar(partes, ids=[p["id"] for p in partes])})

    # ── Salud y métricas ─────────────────────────────────────────────
    # /health no depende de los otros servicios: si uno se cae, el sitio
    # sigue arriba y muestra su página de error (con folio) en vez de
    # desaparecer del Ingress.
    @app.get("/health")
    def salud():
        return {"estado": "ok", "servicio": config.servicio, "version": config.version}

    @app.get("/health/vivo")
    def vivo():
        return {"estado": "ok"}

    @app.get("/metrics")
    def exportar_metricas():
        return Response(generate_latest(registro), media_type=CONTENT_TYPE_LATEST)

    FastAPIInstrumentor.instrument_app(app, excluded_urls="health,metrics")
    return app
