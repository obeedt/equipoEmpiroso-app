import httpx
from fastapi.testclient import TestClient

from app.config import Config
from app.main import crear_app, dinero, fecha
from tests.conftest import ServiciosFalsos


def comprar(cliente, cantidad=2):
    return cliente.post("/carrito", data={"evento_id": 1, "seccion": "Preferente", "cantidad": cantidad})


# ── Formato ──────────────────────────────────────────────────────────
def test_formatos():
    assert dinero("1800.00") == "$1,800.00"
    assert fecha("2027-01-23T21:00:00-06:00") == "sáb 23 ene 2027 · 21:00"


# ── Catálogo y evento ────────────────────────────────────────────────
def test_catalogo(cliente):
    r = cliente.get("/")
    assert r.status_code == 200
    assert "Humbe" in r.text and "Enjambre" in r.text
    assert "¡Últimos boletos!" in r.text                       # Humbe tiene 92 % vendido
    assert "Desde $1,200.00" in r.text


def test_filtro_por_ciudad(cliente):
    r = cliente.get("/", params={"ciudad": "Monterrey"})
    assert "Enjambre" in r.text and "Humbe" not in r.text


def test_pagina_de_evento(cliente):
    r = cliente.get("/evento/1")
    assert r.status_code == 200
    assert "Preferente" in r.text and "$1,800.00" in r.text
    assert '<option value="General"' not in r.text            # General está agotado: no se ofrece


def test_evento_inexistente(cliente):
    assert cliente.get("/evento/999").status_code == 404


# ── Flujo de compra: catálogo → carrito → pedido ─────────────────────
def test_compra_completa(cliente, servicios):
    r = comprar(cliente)
    assert r.status_code == 303 and r.headers["location"] == "/carrito"
    assert cliente.cookies.get("reservacion")
    assert cliente.cookies.get("sesion")

    carrito = cliente.get("/carrito")
    assert "Fila" in carrito.text and "$3,600.00" in carrito.text

    r = cliente.post("/pagar", data={"cliente_nombre": "Ana Prueba", "cliente_email": "ana@ejemplo.com"})
    assert r.status_code == 303 and r.headers["location"] == "/orden/500"
    assert not cliente.cookies.get("reservacion")              # el carrito se vacía

    orden = cliente.get("/orden/500")
    assert "Pedido #500" in orden.text and "¡Listo, Ana Prueba!" in orden.text


def test_sin_lugares_muestra_cuantos_quedan(cliente):
    r = comprar(cliente, cantidad=8)
    assert r.status_code == 409
    assert "quedan 5" in r.text


def test_cancelar_vacia_el_carrito(cliente, servicios):
    comprar(cliente)
    r = cliente.post("/carrito/cancelar")
    assert r.status_code == 303
    assert all(x["estado"] == "cancelada" for x in servicios.reservaciones.values())
    assert "Tu carrito está vacío" in cliente.get("/carrito").text


def test_carrito_vencido(cliente, servicios):
    comprar(cliente)
    servicios.estado_pago = "vencida"
    r = cliente.post("/pagar", data={"cliente_nombre": "Ana", "cliente_email": "ana@ejemplo.com"})
    assert r.status_code == 409
    assert "Tiempo excedido" in r.text


# ── Un servicio caído: página de error con folio ─────────────────────
def test_servicio_caido_da_503_con_folio(cliente, servicios):
    servicios.caido = "svc-eventos"
    r = cliente.get("/")
    assert r.status_code == 503
    assert "Folio de error" in r.text
    texto = cliente.get("/metrics").text
    assert 'boletera_llamadas_backend_total{resultado="sin_respuesta",servicio="svc-eventos"} 1.0' in texto
    assert 'http_requests_total{method="GET",route="/",status="503"} 1.0' in texto


def test_health_no_depende_de_los_otros_servicios(cliente, servicios):
    servicios.caido = "svc-eventos"
    assert cliente.get("/health").status_code == 200


def test_error_rate():
    app = crear_app(Config(version="prueba", error_rate=1.0), transporte=httpx.MockTransport(ServiciosFalsos()))
    with TestClient(app) as c:
        assert c.get("/").status_code == 503
        assert c.get("/health").status_code == 200


def test_banner_y_version():
    app = crear_app(Config(version="abc1234", banner="¡Preventa Rels B!"),
                    transporte=httpx.MockTransport(ServiciosFalsos()))
    with TestClient(app) as c:
        texto = c.get("/").text
        assert "¡Preventa Rels B!" in texto and "versión abc1234" in texto


def test_formatos_de_tarjeta():
    from datetime import datetime, timedelta, timezone

    from app.main import cuando, dia, fecha_corta, mes, sin_acentos
    assert fecha_corta("2027-01-23T21:00:00-06:00") == "sáb 23 ene · 21:00"
    assert dia("2027-01-09T20:30:00-06:00") == "09" and mes("2027-01-09T20:30:00-06:00") == "ene"
    ahora = datetime(2026, 12, 1, 12, 0, tzinfo=timezone(timedelta(hours=-6)))
    assert cuando("2026-12-01T21:00:00-06:00", ahora) == "Hoy"
    assert cuando("2026-12-02T21:00:00-06:00", ahora) == "Mañana"
    assert cuando("2026-12-04T21:00:00-06:00", ahora) == "Esta semana"
    assert cuando("2027-01-23T21:00:00-06:00", ahora) == ""
    assert sin_acentos("Ciudad de MÉXICO") == "ciudad de mexico"


def test_busqueda_por_texto(cliente):
    r = cliente.get("/?q=enjámbre")                            # sin importar acentos ni mayúsculas
    assert r.status_code == 200
    assert "Enjambre" in r.text and "Humbe" not in r.text
    assert "1 concierto" in r.text
    vacio = cliente.get("/?q=nadie-toca-aqui")
    assert "No hay conciertos con esos filtros." in vacio.text


def test_portada_con_secciones(cliente):
    texto = cliente.get("/").text
    assert "Lo más vendido" in texto and "Próximas fechas" in texto and "Explora por género" in texto
    assert 'href="/?genero=Rock%20alternativo"' in texto


def test_secciones_agotadas_no_se_ofrecen(cliente):
    texto = cliente.get("/evento/1").text
    assert 'name="seccion" value="Preferente"' in texto
    assert 'name="seccion" value="General"' not in texto         # General está agotado


def test_varias_secciones_en_una_sola_orden(cliente, servicios):
    r = cliente.post("/carrito", data={"evento_id": 1, "seccion": ["VIP", "Preferente"], "cantidad": [1, 2]})
    assert r.status_code == 303
    assert len(cliente.cookies.get("reservacion").split(".")) == 1      # un carrito = una reservación
    carrito = cliente.get("/carrito").text
    assert "VIP" in carrito and "Preferente" in carrito and "Tus 3 boletos" in carrito
    r = cliente.post("/pagar", data={"cliente_nombre": "Ana Prueba", "cliente_email": "ana@ejemplo.com",
                                     "boletos": 3})
    assert r.status_code == 303 and r.headers["location"] == "/orden/500"     # una sola orden
    orden = cliente.get("/orden/500").text
    assert "Pedido #500" in orden and "3 de 3" in orden


def test_si_una_seccion_falla_no_se_aparta_nada(cliente, servicios):
    r = cliente.post("/carrito", data={"evento_id": 1, "seccion": ["VIP", "Preferente"], "cantidad": [2, 7]})
    assert r.status_code == 409 and "quedan 5" in r.text
    assert not servicios.reservaciones                     # svc-reservaciones no apartó nada


def test_apartar_otra_vez_agrega_al_mismo_carrito(cliente, servicios):
    comprar(cliente, cantidad=2)
    id_carrito = cliente.cookies.get("reservacion")
    assert "Ya tienes 2 boletos" in cliente.get("/evento/1").text   # se ve en la página del concierto
    comprar(cliente, cantidad=2)
    assert cliente.cookies.get("reservacion") == id_carrito          # mismo carrito, no uno nuevo
    reservacion = servicios.reservaciones[id_carrito]
    assert reservacion["estado"] == "activa" and reservacion["cantidad"] == 4
    assert len({a["id"] for a in reservacion["asientos"]}) == 4      # los nuevos son otros lugares
    assert "Tus 4 boletos" in cliente.get("/carrito").text

    # Agregar no reinicia el reloj: la página usa lo que queda, no 10 minutos nuevos
    reservacion["segundos_restantes"] = 371
    assert 'data-segundos="371"' in cliente.get("/carrito").text
    assert 'data-vence="371"' in cliente.get("/evento/1").text


def test_reloj_del_carrito_con_la_hora_del_servidor(cliente):
    """El simulador tiene expira_en en el pasado (18 nov 2026), como un clúster
    con la hora atrasada; con 600 s restantes el carrito debe contar 10:00."""
    comprar(cliente)
    carrito = cliente.get("/carrito").text
    assert 'data-segundos="600"' in carrito and ">10:00</span>" in carrito
    assert "data-expira" not in carrito


def test_el_carrito_es_de_un_solo_concierto(cliente):
    comprar(cliente)
    assert "Tienes boletos apartados de Humbe" in cliente.get("/evento/2").text
    r = cliente.post("/carrito", data={"evento_id": 2, "seccion": "VIP", "cantidad": 1})
    assert r.status_code == 409 and "otro concierto" in r.text


def test_no_pasa_de_10_sumando_lo_ya_apartado(cliente):
    cliente.post("/carrito", data={"evento_id": 1, "seccion": ["VIP", "Preferente"], "cantidad": [4, 4]})
    r = comprar(cliente, cantidad=3)
    assert r.status_code == 422 and "puedes agregar hasta 2 más" in r.text


def test_tiempo_excedido(cliente, servicios):
    comprar(cliente)
    next(iter(servicios.reservaciones.values()))["estado"] = "expirada"
    r = cliente.get("/carrito")
    assert "Tiempo excedido" in r.text and "vuelve a seleccionar tus boletos" in r.text
    assert 'href="/evento/1"' in r.text
    assert not cliente.cookies.get("reservacion")                    # el carrito vencido se descarta


def test_pagar_si_el_carrito_cambio_en_otra_pestana(cliente):
    comprar(cliente, cantidad=2)
    comprar(cliente, cantidad=1)                                     # otra pestaña agregó uno
    r = cliente.post("/pagar", data={"cliente_nombre": "Ana", "cliente_email": "ana@ejemplo.com", "boletos": 2})
    assert r.status_code == 409 and "cambió en otra pestaña" in r.text


def test_pie_de_pagina(cliente):
    assert "Más que comprar un boleto, compras una experiencia" in cliente.get("/").text


def test_sin_boletos_o_demasiados(cliente):
    assert cliente.post("/carrito", data={"evento_id": 1, "seccion": ["VIP"], "cantidad": [0]}).status_code == 422
    r = cliente.post("/carrito", data={"evento_id": 1, "seccion": ["VIP", "Preferente"], "cantidad": [6, 5]})
    assert r.status_code == 422 and "hasta 10 boletos" in r.text
