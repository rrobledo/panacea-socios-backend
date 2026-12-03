"""Campañas de WhatsApp: configuración, plantillas, audiencias, envío por lotes, webhook y reportes."""
import hashlib
import hmac
import json
import time

import pytest
from fastapi import Depends
from sqlalchemy import text

from app.database import get_db
from app.main import app
from app.models.socio import Socio
from app.models.whatsapp import WhatsappCampania, WhatsappMensaje, WhatsappPlantilla
from app.services.whatsapp.config import obtener_config
from app.services.whatsapp.meta_client import MetaError, get_meta_client
from app.services.whatsapp.telefonos import normalizar, variantes_ar
from tests.conftest import auth
from tests.test_perfiles import cargar_perfil

APP_SECRET = "secreto-app"
VERIFY = "verify-123"


# ── Meta falso ────────────────────────────────────────────────────────────────

class FakeMeta:
    def __init__(self):
        self.cfg = None
        self.enviados: list[tuple] = []
        self.textos: list[tuple] = []
        self.errores: dict[str, list[MetaError]] = {}  # teléfono -> errores a lanzar en orden
        self.plantillas_remotas: list[dict] = []
        self.crear_resp: dict | MetaError = {"id": "999", "status": "PENDING"}
        self.info: dict | MetaError = {"display_phone_number": "+54 9 351 000-0000", "verified_name": "Panacea",
                                       "quality_rating": "GREEN"}

    def info_numero(self):
        if isinstance(self.info, MetaError):
            raise self.info
        return self.info

    def enviar_plantilla(self, telefono, nombre, idioma, components):
        errs = self.errores.get(telefono)
        if errs:
            raise errs.pop(0)
        self.enviados.append((telefono, nombre, idioma, components))
        return f"wamid.{len(self.enviados)}.{telefono}"

    def enviar_texto(self, telefono, texto):
        errs = self.errores.get(telefono)
        if errs:
            raise errs.pop(0)
        self.textos.append((telefono, texto))
        return f"wamid.txt.{len(self.textos)}.{telefono}"

    def crear_plantilla(self, payload):
        self.ultimo_payload = payload
        if isinstance(self.crear_resp, MetaError):
            raise self.crear_resp
        return self.crear_resp

    def listar_plantillas(self):
        return self.plantillas_remotas


@pytest.fixture
def meta():
    fake = FakeMeta()

    def _dep(db=Depends(get_db)):
        fake.cfg = obtener_config(db)
        return fake

    app.dependency_overrides[get_meta_client] = _dep
    yield fake
    app.dependency_overrides.pop(get_meta_client, None)


CONFIG = {
    "graph_api_version": "v21.0", "access_token": "EAAGtokenlargo1234abcd", "app_secret": APP_SECRET,
    "webhook_verify_token": VERIFY, "phone_number_id": "111", "waba_id": "222", "app_id": "333",
    "numero_prueba": "351 5551234", "tamanio_lote": 50, "palabras_baja": ["BAJA", "STOP"],
    "codigos_invalidan": [131026], "tarifas": {"marketing": 0.0618, "moneda": "USD"}, "activo": True,
}


@pytest.fixture
def configurado(client, admin):
    r = client.put("/whatsapp/configuracion", json=CONFIG, headers=auth(admin))
    assert r.status_code == 200, r.text
    return r.json()


PLANTILLA = {
    "nombre_meta": "promo_puntos", "nombre": "Promo puntos", "categoria": "MARKETING", "idioma": "es_AR",
    "cuerpo": "Hola {{1}}, tenés {{2}} puntos para canjear.", "pie": "Respondé BAJA para no recibir más",
    "variables": [
        {"n": 1, "en": "cuerpo", "origen": "campo", "campo": "primer_nombre", "ejemplo": "Ana", "defecto": "socio"},
        {"n": 2, "en": "cuerpo", "origen": "campo", "campo": "saldo_puntos", "ejemplo": "350", "defecto": "0"},
    ],
}


def crear_plantilla(client, admin, db, aprobada=True, **cambios):
    r = client.post("/whatsapp/plantillas", json={**PLANTILLA, **cambios}, headers=auth(admin))
    assert r.status_code == 201, r.text
    if aprobada:
        db.execute(text("UPDATE whatsapp_plantillas SET estado = 'APROBADA' WHERE id = :id"), {"id": r.json()["id"]})
        db.commit()
    return r.json()


def socio_con(db, crear_socio, telefono="351 555-1000", nombre=None, estado=None):
    s = crear_socio()
    s.telefono = telefono
    if nombre:
        s.nombre_apellido = nombre
    s.whatsapp_telefono_normalizado = normalizar(telefono)
    if estado:
        s.whatsapp_estado = estado
    db.commit()
    db.refresh(s)
    return s


def firmar(cuerpo: bytes) -> dict:
    return {"X-Hub-Signature-256": "sha256=" + hmac.new(APP_SECRET.encode(), cuerpo, hashlib.sha256).hexdigest(),
            "Content-Type": "application/json"}


def webhook(client, value: dict, field="messages"):
    cuerpo = json.dumps({"object": "whatsapp_business_account",
                         "entry": [{"id": "222", "changes": [{"field": field, "value": value}]}]}).encode()
    return client.post("/whatsapp/webhook", content=cuerpo, headers=firmar(cuerpo))


def estado_wh(wamid, status, codigo=None, ts=None, pricing=None):
    st = {"id": wamid, "status": status, "timestamp": str(ts or int(time.time())), "recipient_id": "549"}
    if codigo:
        st["errors"] = [{"code": codigo, "title": f"Error {codigo}"}]
    if pricing:
        st["pricing"] = pricing
    return {"messaging_product": "whatsapp", "statuses": [st]}


# ── Teléfonos ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("entrada,esperado", [
    ("011 15-4444-5555", "5491144445555"),
    ("+54 9 351 555-1234", "5493515551234"),
    ("0351 155551234", "5493515551234"),
    ("351 5551234", "5493515551234"),
    ("5493515551234", "5493515551234"),
    ("4444", None),
    ("", None),
    (None, None),
])
def test_normalizar_telefono(entrada, esperado):
    assert normalizar(entrada) == esperado


def test_variantes_sin_9():
    assert variantes_ar("5493515551234") == ["5493515551234", "543515551234"]
    assert variantes_ar("543515551234") == ["543515551234", "5493515551234"]


# ── Configuración ─────────────────────────────────────────────────────────────

def test_configuracion_enmascara_y_conserva_secretos(client, admin, configurado):
    assert configurado["access_token_cargado"] is True
    assert configurado["access_token_final"] == "…abcd"
    assert "EAAG" not in json.dumps(configurado)
    assert configurado["webhook_url"].endswith("/whatsapp/webhook")
    assert configurado["configurado"] is True

    r = client.put("/whatsapp/configuracion", json={**CONFIG, "access_token": "", "tamanio_lote": 10}, headers=auth(admin))
    assert r.status_code == 200
    assert r.json()["tamanio_lote"] == 10 and r.json()["access_token_final"] == "…abcd"


def test_configuracion_sin_datos_y_solo_admin(client, admin, crear_socio):
    r = client.get("/whatsapp/configuracion", headers=auth(admin))
    assert r.status_code == 200 and r.json()["configurado"] is False
    otro = crear_socio()
    assert client.get("/whatsapp/configuracion", headers=auth(otro)).status_code == 403
    assert client.put("/whatsapp/configuracion", json=CONFIG, headers=auth(otro)).status_code == 403


def test_secretos_cifrados_en_la_base(db, configurado):
    fila = db.execute(text("SELECT access_token_cifrado FROM whatsapp_configuracion")).scalar()
    assert fila and "EAAG" not in fila


def test_probar_conexion(client, admin, configurado, meta):
    r = client.post("/whatsapp/configuracion/probar", headers=auth(admin)).json()
    assert r["ok"] is True and r["quality_rating"] == "GREEN"
    meta.info = MetaError(190, "Invalid OAuth access token")
    r = client.post("/whatsapp/configuracion/probar", headers=auth(admin)).json()
    assert r == {"ok": False, "codigo": 190, "subcodigo": None, "mensaje": "Invalid OAuth access token", "detalle": None}


def test_mensaje_de_prueba(client, admin, configurado, meta, db):
    r = client.post("/whatsapp/configuracion/mensaje-prueba", json={}, headers=auth(admin)).json()
    assert r["ok"] and r["telefono"] == "5493515551234"
    assert meta.enviados[0][1:3] == ("hello_world", "en_US")
    m = db.query(WhatsappMensaje).one()
    assert m.campania_id is None and m.estado == "ENVIADO" and m.wamid == r["wamid"]


# ── Plantillas ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("cambios,texto", [
    ({"nombre_meta": "Promo Navidad"}, "minúsculas"),
    ({"cuerpo": "Hola {{1}}, tenés {{2}}"}, "terminar con una variable"),
    ({"cuerpo": "{{1}} hola {{2}} puntos."}, "empezar con una variable"),
    ({"cuerpo": "Hola {{1}} {{2}} puntos."}, "pegadas"),
    ({"variables": PLANTILLA["variables"][:1]}, "Falta definir la variable {{2}}"),
    ({"cuerpo": "Hola {{1}}, tenés {{3}} puntos."}, "consecutivas"),
])
def test_validaciones_de_plantilla(client, admin, cambios, texto):
    r = client.post("/whatsapp/plantillas", json={**PLANTILLA, **cambios}, headers=auth(admin))
    assert r.status_code == 422
    assert texto in r.json()["detail"]["message"]


def test_vista_previa_con_datos_y_por_defecto(client, admin, db, crear_socio):
    p = crear_plantilla(client, admin, db, aprobada=False)
    ana = crear_socio()
    ana.nombre_apellido = "ana pérez"
    ana.saldo_puntos = 350
    db.commit()
    r = client.post(f"/whatsapp/plantillas/{p['id']}/vista-previa", json={"socio_id": ana.id}, headers=auth(admin)).json()
    assert r["texto"].startswith("Hola Ana, tenés 350 puntos")
    sin_nombre = crear_socio()
    sin_nombre.nombre_apellido = " "
    db.commit()
    r = client.post(f"/whatsapp/plantillas/{p['id']}/vista-previa", json={"socio_id": sin_nombre.id}, headers=auth(admin)).json()
    assert r["texto"].startswith("Hola socio,")
    r = client.post(f"/whatsapp/plantillas/{p['id']}/vista-previa", json={}, headers=auth(admin)).json()
    assert r["texto"].startswith("Hola Ana, tenés 350")


def test_plantilla_aprobada_no_editable(client, admin, db):
    p = crear_plantilla(client, admin, db)
    r = client.put(f"/whatsapp/plantillas/{p['id']}", json={**PLANTILLA, "cuerpo": "Hola {{1}}, ahora {{2}} puntos."},
                   headers=auth(admin))
    assert r.status_code == 409 and r.json()["detail"]["code"] == "PLANTILLA_NO_EDITABLE"
    # Pero sí se puede cambiar el mapeo de variables
    vars_ = [{**PLANTILLA["variables"][0], "campo": "nombre_completo"}, PLANTILLA["variables"][1]]
    r = client.put(f"/whatsapp/plantillas/{p['id']}", json={**PLANTILLA, "variables": vars_}, headers=auth(admin))
    assert r.status_code == 200 and r.json()["variables"][0]["campo"] == "nombre_completo"


def test_enviar_aprobacion(client, admin, db, configurado, meta):
    p = crear_plantilla(client, admin, db, aprobada=False)
    r = client.post(f"/whatsapp/plantillas/{p['id']}/enviar-aprobacion", headers=auth(admin))
    assert r.status_code == 200 and r.json()["estado"] == "PENDIENTE" and r.json()["meta_template_id"] == "999"
    body = next(c for c in meta.ultimo_payload["components"] if c["type"] == "BODY")
    assert body["example"] == {"body_text": [["Ana", "350"]]}


def test_enviar_aprobacion_nombre_duplicado(client, admin, db, configurado, meta):
    p = crear_plantilla(client, admin, db, aprobada=False)
    meta.crear_resp = MetaError(100, "Invalid parameter", "Content in this language already exists", 2388024, 400)
    r = client.post(f"/whatsapp/plantillas/{p['id']}/enviar-aprobacion", headers=auth(admin))
    assert r.status_code == 409
    assert db.get(WhatsappPlantilla, p["id"]).estado == "BORRADOR"


def test_sincronizar_actualiza_e_importa(client, admin, db, configurado, meta):
    p = crear_plantilla(client, admin, db, aprobada=False)
    db.execute(text("UPDATE whatsapp_plantillas SET estado = 'PENDIENTE' WHERE id = :id"), {"id": p["id"]})
    db.commit()
    meta.plantillas_remotas = [
        {"id": "1", "name": "promo_puntos", "language": "es_AR", "status": "APPROVED", "category": "MARKETING"},
        {"id": "2", "name": "promo_mensual", "language": "es_AR", "status": "APPROVED", "category": "MARKETING",
         "components": [{"type": "BODY", "text": "Hola {{1}}, mirá la promo.", "example": {"body_text": [["Juan"]]}}]},
        {"id": "3", "name": "con_imagen", "language": "es_AR", "status": "APPROVED", "category": "MARKETING",
         "components": [{"type": "HEADER", "format": "IMAGE"}, {"type": "BODY", "text": "Hola"}]},
    ]
    r = client.post("/whatsapp/plantillas/sincronizar", headers=auth(admin)).json()
    assert r == {"remotas": 3, "actualizadas": 1, "importadas": 1, "omitidas": 1}
    db.expire_all()
    assert db.get(WhatsappPlantilla, p["id"]).estado == "APROBADA"
    imp = db.query(WhatsappPlantilla).filter_by(nombre_meta="promo_mensual").one()
    assert imp.origen == "IMPORTADA" and imp.variables[0]["origen"] == "texto_fijo" and imp.variables[0]["ejemplo"] == "Juan"


# ── Audiencias ────────────────────────────────────────────────────────────────

def previa(client, admin, plantilla_id, audiencia, grupo="excluidos"):
    r = client.post("/whatsapp/campanias/audiencia-previa",
                    json={"plantilla_id": plantilla_id, "audiencia": audiencia, "grupo": grupo, "limit": 500},
                    headers=auth(admin))
    assert r.status_code == 200, r.text
    return r.json()


def test_audiencia_motivos_de_exclusion(client, admin, db, crear_socio):
    p = crear_plantilla(client, admin, db)
    ok = socio_con(db, crear_socio, "351 555-1001")
    sin_tel = socio_con(db, crear_socio, "")
    tel_malo = socio_con(db, crear_socio, "4444")
    invalido = socio_con(db, crear_socio, "351 555-1002", estado="INVALIDO")
    baja = socio_con(db, crear_socio, "351 555-1003", estado="BAJA")
    dup = socio_con(db, crear_socio, "0351 15 555-1001")
    manual = socio_con(db, crear_socio, "351 555-1004")
    r = previa(client, admin, p["id"], {"tipo": "TODOS", "excluidos": [manual.id]})
    motivos = {e["socio_id"]: e["motivo"] for e in r["destinatarios"]}
    assert motivos == {sin_tel.id: "SIN_TELEFONO", tel_malo.id: "TELEFONO_INVALIDO", invalido.id: "NUMERO_INVALIDO",
                       baja.id: "BAJA", dup.id: "DUPLICADO", manual.id: "EXCLUIDO_MANUAL", admin.id: "SIN_TELEFONO"}
    assert r["enviables"] == 1
    assert r["costo_estimado"] is None  # sin tarifas configuradas
    enviables = previa(client, admin, p["id"], {"tipo": "TODOS", "excluidos": [manual.id]}, grupo="enviables")["destinatarios"]
    assert [e["socio_id"] for e in enviables] == [ok.id]


def test_costo_estimado(client, admin, db, crear_socio, configurado):
    p = crear_plantilla(client, admin, db)
    for i in range(3):
        socio_con(db, crear_socio, f"351 555-11{i:02d}")
    r = previa(client, admin, p["id"], {"tipo": "TODOS"})
    assert r["costo_estimado"] == {"monto": 0.19, "moneda": "USD", "tarifa": 0.0618}
    assert len(r["muestras"]) == 3


def test_baja_solo_excluye_marketing(client, admin, db, crear_socio):
    p = crear_plantilla(client, admin, db, nombre_meta="aviso_horario", categoria="UTILITY")
    baja = socio_con(db, crear_socio, "351 555-1003", estado="BAJA")
    r = previa(client, admin, p["id"], {"tipo": "MANUAL", "socio_ids": [baja.id]})
    assert r["enviables"] == 1


def test_audiencia_por_preferencia(client, admin, db, crear_socio):
    p = crear_plantilla(client, admin, db)
    a = socio_con(db, crear_socio, "351 555-2001")
    b = socio_con(db, crear_socio, "351 555-2002")
    c = socio_con(db, crear_socio, "351 555-2003")
    cargar_perfil(db, a, etiquetas=["sin tacc"])
    cargar_perfil(db, b, etiquetas=["sin tacc", "chocolate"])
    cargar_perfil(db, c, etiquetas=["chocolate"])
    r = previa(client, admin, p["id"], {"tipo": "PREFERENCIA", "q": "sin tacc", "excluidos": [b.id]}, grupo="enviables")
    assert [d["socio_id"] for d in r["destinatarios"]] == [a.id]
    assert r["excluidos_por_motivo"] == {"EXCLUIDO_MANUAL": 1}


# ── Campañas y envío ──────────────────────────────────────────────────────────

def crear_campania(client, admin, plantilla_id, audiencia, nombre="Promo"):
    r = client.post("/whatsapp/campanias", json={"nombre": nombre, "plantilla_id": plantilla_id, "audiencia": audiencia},
                    headers=auth(admin))
    assert r.status_code == 201, r.text
    return r.json()


def test_campania_requiere_plantilla_aprobada(client, admin, db):
    p = crear_plantilla(client, admin, db, aprobada=False)
    r = client.post("/whatsapp/campanias", json={"nombre": "X", "plantilla_id": p["id"], "audiencia": {"tipo": "TODOS"}},
                    headers=auth(admin))
    assert r.status_code == 422 and r.json()["detail"]["code"] == "PLANTILLA_NO_APROBADA"


def test_envio_requiere_configuracion_activa(client, admin, db, crear_socio, meta):
    p = crear_plantilla(client, admin, db)
    socio_con(db, crear_socio)
    c = crear_campania(client, admin, p["id"], {"tipo": "TODOS"})
    r = client.post(f"/whatsapp/campanias/{c['id']}/enviar", json={}, headers=auth(admin))
    assert r.status_code == 409 and r.json()["detail"]["code"] == "WHATSAPP_NO_CONFIGURADO"
    assert db.get(WhatsappCampania, c["id"]).estado == "BORRADOR"


def test_envio_por_lotes_hasta_finalizar(client, admin, db, crear_socio, configurado, meta, service_tokens):
    client.put("/whatsapp/configuracion", json={**CONFIG, "tamanio_lote": 2}, headers=auth(admin))
    p = crear_plantilla(client, admin, db)
    socios = [socio_con(db, crear_socio, f"351 555-30{i:02d}", nombre=f"socio{i} apellido") for i in range(5)]
    c = crear_campania(client, admin, p["id"], {"tipo": "TODOS"})
    r = client.post(f"/whatsapp/campanias/{c['id']}/enviar", json={}, headers=auth(admin)).json()
    assert r["estado"] == "EN_CURSO" and r["lote"]["enviados"] == 2
    assert r["metricas"]["pendientes"] == 3 and r["total_destinatarios"] == 5
    assert r["excluidos"] == {"SIN_TELEFONO": 1}  # el admin no tiene teléfono
    # el mensaje lleva las variables resueltas
    assert meta.enviados[0][3] == [{"type": "body", "parameters": [{"type": "text", "text": "Socio0"}, {"type": "text", "text": "0"}]}]
    # doble inicio
    assert client.post(f"/whatsapp/campanias/{c['id']}/enviar", json={}, headers=auth(admin)).status_code == 409
    # invocación remota
    r = client.post("/whatsapp/lotes/procesar", headers={"Authorization": f"Bearer {TOKEN_A}"}).json()
    assert r["enviados"] == 2
    r = client.post(f"/whatsapp/campanias/{c['id']}/procesar", headers=auth(admin)).json()
    assert r["estado"] == "FINALIZADA" and r["metricas"]["enviados"] == 5
    assert len({e[0] for e in meta.enviados}) == 5
    assert len(socios) == 5


def test_audiencia_vacia(client, admin, db, configurado, meta):
    p = crear_plantilla(client, admin, db)
    c = crear_campania(client, admin, p["id"], {"tipo": "TODOS"})
    r = client.post(f"/whatsapp/campanias/{c['id']}/enviar", json={}, headers=auth(admin))
    assert r.status_code == 422 and r.json()["detail"]["code"] == "AUDIENCIA_VACIA"
    assert db.get(WhatsappCampania, c["id"]).estado == "BORRADOR"


def test_reintento_por_limite_de_tasa_y_falla_definitiva(client, admin, db, crear_socio, configurado, meta):
    p = crear_plantilla(client, admin, db)
    a = socio_con(db, crear_socio, "351 555-4001")
    b = socio_con(db, crear_socio, "351 555-4002")
    meta.errores["5493515554001"] = [MetaError(130429, "Rate limit hit", http_status=400)]
    meta.errores["5493515554002"] = [MetaError(131026, "Message undeliverable", http_status=400)]
    c = crear_campania(client, admin, p["id"], {"tipo": "TODOS"})
    r = client.post(f"/whatsapp/campanias/{c['id']}/enviar", json={}, headers=auth(admin)).json()
    assert r["lote"] == {"enviados": 0, "fallidos": 1, "reintentar": 1, "campanias_pausadas": 0, "finalizadas": 0}
    db.expire_all()
    ma = db.query(WhatsappMensaje).filter_by(socio_id=a.id).one()
    assert ma.estado == "PENDIENTE" and ma.intentos == 1
    assert db.get(Socio, b.id).whatsapp_estado == "INVALIDO"
    r = client.post(f"/whatsapp/campanias/{c['id']}/procesar", headers=auth(admin)).json()
    assert r["estado"] == "FINALIZADA" and r["metricas"]["enviados"] == 1 and r["metricas"]["fallidos"] == 1


def test_token_vencido_pausa_campanias(client, admin, db, crear_socio, configurado, meta):
    p = crear_plantilla(client, admin, db)
    socio_con(db, crear_socio, "351 555-5001")
    meta.errores["5493515555001"] = [MetaError(190, "Error validating access token", http_status=401)]
    c = crear_campania(client, admin, p["id"], {"tipo": "TODOS"})
    r = client.post(f"/whatsapp/campanias/{c['id']}/enviar", json={}, headers=auth(admin)).json()
    assert r["estado"] == "PAUSADA" and "Token" in r["motivo_estado"]
    assert r["metricas"]["pendientes"] == 1
    r = client.post(f"/whatsapp/campanias/{c['id']}/reanudar", headers=auth(admin)).json()
    assert r["estado"] == "EN_CURSO"


def test_cancelar_a_mitad(client, admin, db, crear_socio, configurado, meta):
    client.put("/whatsapp/configuracion", json={**CONFIG, "tamanio_lote": 1}, headers=auth(admin))
    p = crear_plantilla(client, admin, db)
    for i in range(3):
        socio_con(db, crear_socio, f"351 555-60{i:02d}")
    c = crear_campania(client, admin, p["id"], {"tipo": "TODOS"})
    client.post(f"/whatsapp/campanias/{c['id']}/enviar", json={}, headers=auth(admin))
    r = client.post(f"/whatsapp/campanias/{c['id']}/cancelar", headers=auth(admin)).json()
    assert r["estado"] == "CANCELADA"
    assert r["metricas"]["cancelados"] == 2 and r["metricas"]["enviados"] == 1


def test_programada(client, admin, db, crear_socio, configurado, meta, service_tokens):
    p = crear_plantilla(client, admin, db)
    socio_con(db, crear_socio)
    c = crear_campania(client, admin, p["id"], {"tipo": "TODOS"})
    r = client.post(f"/whatsapp/campanias/{c['id']}/enviar", json={"programada_para": "2999-01-01T10:00:00Z"},
                    headers=auth(admin)).json()
    assert r["estado"] == "PROGRAMADA" and not meta.enviados
    db.execute(text("UPDATE whatsapp_campanias SET programada_para = now() - interval '1 minute'"))
    db.commit()
    r = client.post("/whatsapp/lotes/procesar", headers={"Authorization": f"Bearer {TOKEN_A}"}).json()
    assert r["programadas_iniciadas"] == 1 and r["enviados"] == 1


def test_envio_masivo(client, admin, db, crear_socio, configurado, meta):
    p = crear_plantilla(client, admin, db, nombre_meta="aviso", cuerpo="Hola, {{1}} hoy.",
                        variables=[{"n": 1, "origen": "texto_fijo", "texto": "", "ejemplo": "abrimos a las 10"}])
    socio_con(db, crear_socio)
    r = client.post("/whatsapp/envios-masivos", json={
        "plantilla_id": p["id"], "audiencia": {"tipo": "TODOS"}, "valores_fijos": {"cuerpo:1": "cerramos a las 18"},
    }, headers=auth(admin))
    assert r.status_code == 200, r.text
    r = r.json()
    assert r["tipo"] == "MASIVO" and r["nombre"].startswith("Envío masivo")
    assert meta.enviados[0][3][0]["parameters"][0]["text"] == "cerramos a las 18"
    # Sin destinatarios no deja borradores huérfanos
    antes = db.query(WhatsappCampania).count()
    r = client.post("/whatsapp/envios-masivos", json={"plantilla_id": p["id"], "audiencia": {"tipo": "MANUAL", "socio_ids": [admin.id]}},
                    headers=auth(admin))
    assert r.status_code == 422 and db.query(WhatsappCampania).count() == antes


# ── Webhook ───────────────────────────────────────────────────────────────────

def test_verificacion_webhook(client, configurado):
    ok = client.get("/whatsapp/webhook", params={"hub.mode": "subscribe", "hub.verify_token": VERIFY, "hub.challenge": "123"})
    assert ok.status_code == 200 and ok.text == "123"
    mal = client.get("/whatsapp/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "x", "hub.challenge": "123"})
    assert mal.status_code == 403


def test_webhook_firma_invalida(client, configurado, db):
    cuerpo = b'{"entry": []}'
    r = client.post("/whatsapp/webhook", content=cuerpo, headers={"X-Hub-Signature-256": "sha256=00", "Content-Type": "application/json"})
    assert r.status_code == 401
    assert db.execute(text("SELECT count(*) FROM whatsapp_eventos")).scalar() == 0


def enviar_uno(client, admin, db, crear_socio, telefono="351 555-7001", estado=None):
    p = crear_plantilla(client, admin, db)
    s = socio_con(db, crear_socio, telefono, estado=estado)
    c = crear_campania(client, admin, p["id"], {"tipo": "MANUAL", "socio_ids": [s.id]})
    client.post(f"/whatsapp/campanias/{c['id']}/enviar", json={}, headers=auth(admin))
    db.expire_all()
    return s, db.query(WhatsappMensaje).filter_by(socio_id=s.id).one()


def test_estados_en_orden_fuera_de_orden_y_duplicados(client, admin, db, crear_socio, configurado, meta):
    s, m = enviar_uno(client, admin, db, crear_socio)
    assert webhook(client, estado_wh(m.wamid, "read", ts=2000)).status_code == 200
    webhook(client, estado_wh(m.wamid, "delivered", ts=1000, pricing={"billable": True, "category": "marketing"}))
    webhook(client, estado_wh(m.wamid, "delivered", ts=1000))
    db.expire_all()
    m = db.get(WhatsappMensaje, m.id)
    assert m.estado == "LEIDO" and m.leido_en is not None and m.entregado_en is not None
    assert m.facturable is True and m.pricing_categoria == "marketing"
    assert db.get(Socio, s.id).whatsapp_estado == "VALIDO"
    assert db.execute(text("SELECT count(*) FROM whatsapp_eventos WHERE tipo = 'status'")).scalar() == 3


def test_falla_131026_invalida_el_numero(client, admin, db, crear_socio, configurado, meta):
    s, m = enviar_uno(client, admin, db, crear_socio)
    webhook(client, estado_wh(m.wamid, "failed", codigo=131026))
    db.expire_all()
    assert db.get(WhatsappMensaje, m.id).estado == "FALLIDO"
    socio = db.get(Socio, s.id)
    assert socio.whatsapp_estado == "INVALIDO" and socio.whatsapp_estado_motivo.startswith("131026")
    # Al corregir el teléfono vuelve a DESCONOCIDO
    r = client.put(f"/socios/{s.id}", json={"telefono": "351 555-9999"}, headers=auth(admin))
    assert r.json()["whatsapp_estado"] == "DESCONOCIDO"
    db.expire_all()
    assert db.get(Socio, s.id).whatsapp_telefono_normalizado == "5493515559999"


def test_falla_131049_no_invalida(client, admin, db, crear_socio, configurado, meta):
    s, m = enviar_uno(client, admin, db, crear_socio)
    webhook(client, estado_wh(m.wamid, "failed", codigo=131049))
    db.expire_all()
    assert db.get(WhatsappMensaje, m.id).estado == "FALLIDO"
    assert db.get(Socio, s.id).whatsapp_estado == "DESCONOCIDO"


def test_wamid_desconocido_responde_200(client, configurado, db):
    assert webhook(client, estado_wh("wamid.x", "delivered")).status_code == 200
    ev = db.execute(text("SELECT procesado, error FROM whatsapp_eventos")).one()
    assert ev == (False, "wamid desconocido")


def test_baja_por_mensaje_entrante(client, admin, db, crear_socio, configurado, meta):
    s, m = enviar_uno(client, admin, db, crear_socio)
    # Meta informa el número argentino sin el 9
    webhook(client, {"messages": [{"from": "543515557001", "id": "wamid.in1", "timestamp": "1", "type": "text",
                                   "text": {"body": " Baja! "}}]})
    db.expire_all()
    assert db.get(Socio, s.id).whatsapp_estado == "BAJA"
    assert db.get(WhatsappMensaje, m.id).respuesta_texto == " Baja! "


def test_respuesta_comun_no_da_de_baja(client, admin, db, crear_socio, configurado, meta):
    s, m = enviar_uno(client, admin, db, crear_socio)
    webhook(client, {"messages": [{"from": "5493515557001", "id": "wamid.in2", "timestamp": "1", "type": "text",
                                   "text": {"body": "Gracias!"}}]})
    db.expire_all()
    assert db.get(Socio, s.id).whatsapp_estado == "DESCONOCIDO"
    assert db.get(WhatsappMensaje, m.id).respuesta_texto == "Gracias!"


def test_estado_de_plantilla_por_webhook(client, admin, db, configurado):
    p = crear_plantilla(client, admin, db, aprobada=False)
    db.execute(text("UPDATE whatsapp_plantillas SET estado = 'PENDIENTE', meta_template_id = '777' WHERE id = :id"), {"id": p["id"]})
    db.commit()
    webhook(client, {"event": "REJECTED", "message_template_id": 777, "reason": "INVALID_FORMAT"},
            field="message_template_status_update")
    db.expire_all()
    pl = db.get(WhatsappPlantilla, p["id"])
    assert pl.estado == "RECHAZADA" and pl.motivo_rechazo == "INVALID_FORMAT"


# ── Reportes ──────────────────────────────────────────────────────────────────

def test_resumen_tasas_y_costos(client, admin, db, configurado):
    p = crear_plantilla(client, admin, db)
    c = WhatsappCampania(nombre="Mes", plantilla_id=p["id"], audiencia={"tipo": "TODOS"}, estado="FINALIZADA")
    db.add(c)
    db.commit()
    filas = ([("ENVIADO", None)] * 50 + [("ENTREGADO", True)] * 300 + [("LEIDO", True)] * 600 + [("FALLIDO", None)] * 50)
    db.execute(text("""
        INSERT INTO whatsapp_mensajes (campania_id, telefono, estado, facturable, pricing_categoria, parametros)
        VALUES (:c, :t, :e, :f, :pc, '{}')
    """), [{"c": c.id, "t": f"549351{i:07d}", "e": e, "f": f, "pc": "marketing" if f else None} for i, (e, f) in enumerate(filas)])
    db.commit()
    r = client.get("/whatsapp/reportes/resumen", headers=auth(admin)).json()
    m = r["metricas"]
    assert (m["enviados"], m["entregados"], m["leidos"], m["fallidos"]) == (950, 900, 600, 50)
    assert (m["tasa_entrega"], m["tasa_lectura"], m["tasa_falla"]) == (94.7, 66.7, 5.0)
    assert r["costos"]["items"][0] == {"categoria": "marketing", "facturables": 900, "tarifa": 0.0618, "costo": 55.62}
    assert r["top_campanias"][0]["tasa_lectura"] == 66.7
    assert len(r["serie"]) == 30


def test_no_contactables_y_restablecer(client, admin, db, crear_socio):
    inv = socio_con(db, crear_socio, "351 555-8001", estado="INVALIDO")
    socio_con(db, crear_socio, "351 555-8002", estado="BAJA")
    socio_con(db, crear_socio, "351 555-8003")
    r = client.get("/whatsapp/reportes/socios-no-contactables", headers=auth(admin)).json()
    # admin (sin teléfono) + inválido + baja
    assert r["total"] == 3 and r["por_motivo"] == {"INVALIDO": 1, "BAJA": 1, "SIN_TELEFONO": 1}
    r = client.get("/whatsapp/reportes/socios-no-contactables", params={"motivo": "INVALIDO"}, headers=auth(admin)).json()
    assert [i["socio_id"] for i in r["items"]] == [inv.id]
    r = client.put(f"/whatsapp/socios/{inv.id}/estado", json={"estado": "DESCONOCIDO", "motivo": "Número verificado"},
                   headers=auth(admin))
    assert r.status_code == 200 and r.json()["whatsapp_estado"] == "DESCONOCIDO"


def test_historial_de_un_socio(client, admin, db, crear_socio, configurado, meta):
    s, m = enviar_uno(client, admin, db, crear_socio)
    r = client.get("/whatsapp/mensajes", params={"socio_id": s.id}, headers=auth(admin)).json()
    assert r["total"] == 1 and r["items"][0]["campania_nombre"] == "Promo" and r["items"][0]["estado"] == "ENVIADO"


# ── Procesamiento remoto con service token ────────────────────────────────────

TOKEN_A = "tok-a-" + "x" * 40
TOKEN_B = "tok-b-" + "y" * 40


@pytest.fixture
def service_tokens(monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "service_tokens", f"{TOKEN_A}, {TOKEN_B}")


def test_service_token_sin_configurar_cierra_el_endpoint(client, monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "service_tokens", "")
    r = client.post("/whatsapp/lotes/procesar", headers={"Authorization": f"Bearer {TOKEN_A}"})
    assert r.status_code == 503
    # Un token demasiado corto no cuenta como configurado
    monkeypatch.setattr(settings, "service_tokens", "corto")
    assert client.post("/whatsapp/lotes/procesar", headers={"Authorization": "Bearer corto"}).status_code == 503


@pytest.mark.parametrize("headers", [
    {},
    {"Authorization": "Bearer otro-token-que-no-es-valido-xxxxxxxxxxxxxx"},
    {"X-Service-Token": "otro-token-que-no-es-valido-xxxxxxxxxxxxxx"},
    {"Authorization": TOKEN_A},  # sin "Bearer"
])
def test_service_token_invalido(client, service_tokens, headers):
    r = client.post("/whatsapp/lotes/procesar", headers=headers)
    assert r.status_code == 401


def test_service_token_jwt_de_admin_no_alcanza(client, admin, service_tokens):
    assert client.post("/whatsapp/lotes/procesar", headers=auth(admin)).status_code == 401


def test_procesar_lotes_con_service_token(client, admin, db, crear_socio, configurado, meta, service_tokens):
    client.put("/whatsapp/configuracion", json={**CONFIG, "tamanio_lote": 2}, headers=auth(admin))
    p = crear_plantilla(client, admin, db)
    for i in range(5):
        socio_con(db, crear_socio, f"351 555-90{i:02d}")
    c = crear_campania(client, admin, p["id"], {"tipo": "TODOS"})
    client.post(f"/whatsapp/campanias/{c['id']}/enviar", json={}, headers=auth(admin))  # primer lote: 2

    r = client.post("/whatsapp/lotes/procesar", headers={"Authorization": f"Bearer {TOKEN_A}"})
    assert r.status_code == 200 and r.json()["enviados"] == 2 and r.json()["pendientes"] == 1
    # El segundo token también vale (rotación), por el header X-Service-Token
    r = client.post("/whatsapp/lotes/procesar", params={"campania_id": c["id"]}, headers={"X-Service-Token": TOKEN_B})
    assert r.json()["enviados"] == 1 and r.json()["pendientes"] == 0 and r.json()["finalizadas"] == 1
    assert len(meta.enviados) == 5


def test_procesar_lotes_campania_inexistente_e_inactivo(client, admin, configurado, meta, service_tokens):
    h = {"Authorization": f"Bearer {TOKEN_A}"}
    assert client.post("/whatsapp/lotes/procesar", params={"campania_id": 999}, headers=h).status_code == 404
    client.put("/whatsapp/configuracion", json={**CONFIG, "activo": False}, headers=auth(admin))
    r = client.post("/whatsapp/lotes/procesar", headers=h).json()
    assert r["activo"] is False


def test_ya_no_hay_cron_de_whatsapp(client):
    assert client.get("/jobs/whatsapp", headers={"Authorization": "Bearer cron-test"}).status_code == 404


def test_usuario_comun_usa_whatsapp_pero_no_la_configuracion(client, admin, db, crear_socio, configurado, meta):
    p = crear_plantilla(client, admin, db)
    usuario = crear_socio()  # no está en ADMIN_EMAILS
    socio_con(db, crear_socio, "351 555-9501")
    h = auth(usuario)
    for ruta in ("/whatsapp/plantillas", "/whatsapp/campanias", "/whatsapp/mensajes",
                 "/whatsapp/reportes/resumen", "/whatsapp/reportes/socios-no-contactables", "/whatsapp/plantillas/campos"):
        assert client.get(ruta, headers=h).status_code == 200, ruta
    c = client.post("/whatsapp/campanias", json={"nombre": "X", "plantilla_id": p["id"], "audiencia": {"tipo": "TODOS"}}, headers=h)
    assert c.status_code == 201 and c.json()["creado_por"] == usuario.email
    assert client.post(f"/whatsapp/campanias/{c.json()['id']}/enviar", json={}, headers=h).json()["estado"] == "FINALIZADA"
    # La configuración (tokens de Meta) sigue siendo solo para admins
    assert client.get("/whatsapp/configuracion", headers=h).status_code == 403
    assert client.put("/whatsapp/configuracion", json=CONFIG, headers=h).status_code == 403
    assert client.post("/whatsapp/configuracion/probar", headers=h).status_code == 403
    # Sin sesión, nada
    assert client.get("/whatsapp/campanias").status_code == 401
