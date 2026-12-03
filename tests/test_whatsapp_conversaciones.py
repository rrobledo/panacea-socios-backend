"""Conversaciones de WhatsApp: asignación outbound/inbound, respuestas por botón, agente con IA, monitor y reportes."""
import time
from datetime import datetime, timedelta
from types import SimpleNamespace

import anthropic
import httpx
import pytest
from sqlalchemy import text

from app.main import app
from app.models.socio import Socio
from app.models.whatsapp import (
    WhatsappAgente, WhatsappConversacion, WhatsappConversacionMensaje, WhatsappMensaje,
)
from app.services.whatsapp import agente as agente_svc
from app.services.whatsapp.meta_client import MetaError
from tests.conftest import auth
from tests.test_whatsapp import (  # noqa: F401 — fixtures
    CONFIG, PLANTILLA, TOKEN_A, configurado, crear_campania, crear_plantilla, estado_wh, meta, service_tokens,
    socio_con, webhook,
)

BOTONES = [
    {"tipo": "QUICK_REPLY", "texto": "Quiero el cupón"},
    {"tipo": "QUICK_REPLY", "texto": "Hablar con alguien"},
    {"tipo": "URL", "texto": "Ver más", "url": "https://panacea.com"},
]


# ── Claude falso ──────────────────────────────────────────────────────────────

class FakeClaude:
    def __init__(self):
        self.llamadas: list[dict] = []
        self.respuestas: list = []  # SimpleNamespace o excepción, en orden
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def responde(self, texto=None, derivar=None, stop_reason="end_turn"):
        bloques = [SimpleNamespace(type="thinking", thinking="")]
        if texto:
            bloques.append(SimpleNamespace(type="text", text=texto))
        if derivar:
            bloques.append(SimpleNamespace(type="tool_use", name="derivar_a_humano", input={"motivo": derivar}))
        self.respuestas.append(SimpleNamespace(
            content=bloques, model="claude-opus-5-5", stop_reason=stop_reason,
            usage=SimpleNamespace(input_tokens=900, output_tokens=40)))

    def _create(self, **kwargs):
        self.llamadas.append(kwargs)
        r = self.respuestas.pop(0) if self.respuestas else None
        if isinstance(r, Exception):
            raise r
        if r is None:
            self.responde("Respuesta por defecto")
            r = self.respuestas.pop(0)
        return r


@pytest.fixture
def claude():
    fake = FakeClaude()
    app.dependency_overrides[agente_svc.get_agente_client] = lambda: fake
    yield fake
    app.dependency_overrides.pop(agente_svc.get_agente_client, None)


@pytest.fixture
def agente_on(client, admin, configurado):
    client.put("/whatsapp/configuracion", json={
        **CONFIG, "agente_global_activo": True,
        "horario_atencion": {"dias": [1, 2, 3, 4, 5, 6, 7], "desde": "00:00", "hasta": "23:59"},
    }, headers=auth(admin))
    r = client.post("/whatsapp/agentes", json={
        "nombre": "General", "prompt_sistema": "Promos del club.",
        "faq": [{"pregunta": "¿Horario?", "respuesta": "De 9 a 21 h"}],
        "reglas_derivacion": ["Reclamos de facturación"], "max_respuestas": 2,
    }, headers=auth(admin))
    assert r.status_code == 201, r.text
    assert r.json()["por_defecto"] is True
    return r.json()


def ahora_ts() -> str:
    return str(int(time.time()))


def entrante(numero, wamid, texto=None, boton=None, payload=None, contexto=None, tipo=None):
    msg = {"from": numero, "id": wamid, "timestamp": ahora_ts()}
    if boton is not None:
        msg.update(type="button", button={"text": boton, "payload": payload})
    elif tipo:
        msg.update(type=tipo, **{tipo: {"id": "media1", "mime_type": "audio/ogg"}})
    else:
        msg.update(type="text", text={"body": texto})
    if contexto:
        msg["context"] = {"from": "54911", "id": contexto}
    return {"messaging_product": "whatsapp", "messages": [msg]}


def enviar_campania(client, admin, db, crear_socio, telefono="351 555-7001", nombre="ana perez",
                    botones=None, **campania_extra):
    p = crear_plantilla(client, admin, db, botones=botones or [])
    s = socio_con(db, crear_socio, telefono, nombre=nombre)
    body = {"nombre": "Promo diciembre", "plantilla_id": p["id"], "audiencia": {"tipo": "MANUAL", "socio_ids": [s.id]},
            **campania_extra}
    r = client.post("/whatsapp/campanias", json=body, headers=auth(admin))
    assert r.status_code == 201, r.text
    c = r.json()
    client.post(f"/whatsapp/campanias/{c['id']}/enviar", json={}, headers=auth(admin))
    db.expire_all()
    m = db.query(WhatsappMensaje).filter_by(socio_id=s.id).one()
    return s, m, c, p


def conv_de(db, socio_id=None, telefono=None) -> WhatsappConversacion:
    db.expire_all()
    q = db.query(WhatsappConversacion)
    q = q.filter_by(socio_id=socio_id) if socio_id else q.filter_by(telefono=telefono)
    return q.order_by(WhatsappConversacion.id.desc()).first()


def mensajes_de(db, conv_id) -> list[WhatsappConversacionMensaje]:
    return db.query(WhatsappConversacionMensaje).filter_by(conversacion_id=conv_id).order_by(WhatsappConversacionMensaje.id).all()


# ── Conversaciones ────────────────────────────────────────────────────────────

def test_envio_abre_conversacion_outbound(client, admin, db, crear_socio, configurado, meta):
    s, m, c, _ = enviar_campania(client, admin, db, crear_socio)
    conv = conv_de(db, s.id)
    assert (conv.direccion, conv.estado, conv.campania_id, conv.mensaje_origen_id) == ("OUTBOUND", "ABIERTA", c["id"], m.id)
    ms = mensajes_de(db, conv.id)
    assert [(x.autor, x.whatsapp_mensaje_id) for x in ms] == [("CAMPANIA", m.id)]


def test_respuesta_pasa_a_activa_y_sin_agente_queda_pendiente(client, admin, db, crear_socio, configurado, meta, claude):
    s, m, _, _ = enviar_campania(client, admin, db, crear_socio)
    # Meta informa el número sin el 9
    assert webhook(client, entrante("543515557001", "wamid.in1", "Hola, ¿hasta cuándo vale?")).status_code == 200
    conv = conv_de(db, s.id)
    assert conv.estado == "PENDIENTE_HUMANO" and conv.responsable == "HUMANO"
    assert conv.motivo_derivacion == "Agente desactivado en la configuración"
    assert claude.llamadas == [] and meta.textos == []  # sin agente no se llama al modelo ni se envía nada
    assert db.get(WhatsappMensaje, m.id).respuesta_texto == "Hola, ¿hasta cuándo vale?"  # compatibilidad
    assert [x.autor for x in mensajes_de(db, conv.id)] == ["CAMPANIA", "SOCIO"]


def test_reintento_de_meta_no_duplica(client, admin, db, crear_socio, configurado, meta, agente_on, claude):
    s, *_ = enviar_campania(client, admin, db, crear_socio)
    claude.responde("¡Hola Ana!")
    webhook(client, entrante("5493515557001", "wamid.dup", "Hola"))
    webhook(client, entrante("5493515557001", "wamid.dup", "Hola"))
    conv = conv_de(db, s.id)
    assert len([x for x in mensajes_de(db, conv.id) if x.autor == "SOCIO"]) == 1
    assert len(claude.llamadas) == 1 and len(meta.textos) == 1


def test_inbound_numero_desconocido_y_vincular(client, admin, db, crear_socio, configurado, meta):
    webhook(client, entrante("5493519990000", "wamid.x1", "Hola, ¿a qué hora abren?"))
    conv = conv_de(db, telefono="5493519990000")
    assert (conv.direccion, conv.socio_id, conv.campania_id) == ("INBOUND", None, None)
    s = crear_socio()
    r = client.put(f"/whatsapp/conversaciones/{conv.id}/socio", json={"socio_id": s.id}, headers=auth(admin))
    assert r.status_code == 200 and r.json()["socio"]["id"] == s.id


def test_inbound_de_socio_conocido(client, admin, db, crear_socio, configurado, meta):
    s = socio_con(db, crear_socio, "351 555-8000")
    webhook(client, entrante("5493515558000", "wamid.k1", "Hola"))
    conv = conv_de(db, telefono="5493515558000")
    assert conv.direccion == "INBOUND" and conv.socio_id == s.id


def test_atribucion_outbound_tras_cierre_y_fuera_de_ventana(client, admin, db, crear_socio, configurado, meta):
    s, m, c, _ = enviar_campania(client, admin, db, crear_socio)
    conv = conv_de(db, s.id)
    client.post(f"/whatsapp/conversaciones/{conv.id}/cerrar", headers=auth(admin))
    webhook(client, entrante("5493515557001", "wamid.a1", "Me interesa"))
    nueva = conv_de(db, s.id)
    assert nueva.id != conv.id and (nueva.direccion, nueva.campania_id) == ("OUTBOUND", c["id"])
    # Fuera de la ventana de atribución (72 h) la respuesta es inbound
    client.post(f"/whatsapp/conversaciones/{nueva.id}/cerrar", headers=auth(admin))
    db.execute(text("UPDATE whatsapp_mensajes SET enviado_en = now() - interval '80 hours' WHERE id = :id"), {"id": m.id})
    db.commit()
    webhook(client, entrante("5493515557001", "wamid.a2", "Hola de nuevo"))
    otra = conv_de(db, s.id)
    assert otra.id != nueva.id and (otra.direccion, otra.campania_id) == ("INBOUND", None)


def test_conversacion_viva_recibe_campania_sin_cambiar_direccion(client, admin, db, crear_socio, configurado, meta):
    s = socio_con(db, crear_socio, "351 555-7001")
    webhook(client, entrante("5493515557001", "wamid.i1", "Hola"))
    conv = conv_de(db, s.id)
    assert conv.direccion == "INBOUND"
    p = crear_plantilla(client, admin, db)
    c = crear_campania(client, admin, p["id"], {"tipo": "MANUAL", "socio_ids": [s.id]})
    client.post(f"/whatsapp/campanias/{c['id']}/enviar", json={}, headers=auth(admin))
    db.expire_all()
    assert db.query(WhatsappConversacion).filter_by(socio_id=s.id).count() == 1
    assert conv_de(db, s.id).direccion == "INBOUND"
    assert [x.autor for x in mensajes_de(db, conv.id)] == ["SOCIO", "CAMPANIA"]


def test_una_sola_conversacion_viva_por_numero(db, crear_socio):
    db.add(WhatsappConversacion(telefono="5493510000000", direccion="INBOUND", estado="ACTIVA"))
    db.commit()
    db.add(WhatsappConversacion(telefono="5493510000000", direccion="INBOUND", estado="ABIERTA"))
    with pytest.raises(Exception):
        db.commit()
    db.rollback()


def test_baja_cierra_la_conversacion(client, admin, db, crear_socio, configurado, meta):
    s, *_ = enviar_campania(client, admin, db, crear_socio)
    webhook(client, entrante("5493515557001", "wamid.b1", "BAJA"))
    db.expire_all()
    assert db.get(Socio, s.id).whatsapp_estado == "BAJA"
    conv = conv_de(db, s.id)
    assert (conv.estado, conv.motivo_cierre) == ("CERRADA", "BAJA")


def test_cierre_por_inactividad(client, admin, db, crear_socio, configurado, meta, service_tokens):
    s, *_ = enviar_campania(client, admin, db, crear_socio)
    webhook(client, entrante("5493519990001", "wamid.p1", "Hola"))  # queda PENDIENTE_HUMANO (agente apagado)
    db.execute(text("UPDATE whatsapp_conversaciones SET ultimo_mensaje_en = now() - interval '50 hours'"))
    db.commit()
    r = client.post("/whatsapp/conversaciones/cerrar-inactivas", headers={"Authorization": f"Bearer {TOKEN_A}"})
    assert r.status_code == 200 and r.json() == {"cerradas": 1}
    assert conv_de(db, s.id).motivo_cierre == "INACTIVIDAD"
    assert conv_de(db, telefono="5493519990001").estado == "PENDIENTE_HUMANO"
    assert client.post("/whatsapp/conversaciones/cerrar-inactivas").status_code == 401


def test_estado_de_mensajes_del_agente(client, admin, db, crear_socio, configurado, meta, agente_on, claude):
    s, *_ = enviar_campania(client, admin, db, crear_socio)
    claude.responde("¡Hola!")
    webhook(client, entrante("5493515557001", "wamid.e1", "Hola"))
    wamid = meta.textos and f"wamid.txt.1.{meta.textos[0][0]}"
    webhook(client, estado_wh(wamid, "delivered"))
    webhook(client, estado_wh(wamid, "read"))
    db.expire_all()
    assert db.query(WhatsappConversacionMensaje).filter_by(wamid=wamid).one().estado == "LEIDO"


# ── Respuestas por botón ──────────────────────────────────────────────────────

def test_payload_estable_y_componente_de_boton(client, admin, db, crear_socio, configurado, meta):
    s, m, c, p = enviar_campania(client, admin, db, crear_socio, botones=BOTONES)
    assert [b.get("payload") for b in p["botones"]] == ["btn_1", "btn_2", None]
    botones_enviados = [x for x in meta.enviados[0][3] if x["type"] == "button"]
    assert botones_enviados == [
        {"type": "button", "sub_type": "quick_reply", "index": "0", "parameters": [{"type": "payload", "payload": "btn_1"}]},
        {"type": "button", "sub_type": "quick_reply", "index": "1", "parameters": [{"type": "payload", "payload": "btn_2"}]},
    ]


def test_accion_texto_con_variables_y_etiqueta(client, admin, db, crear_socio, configurado, meta):
    botones = [{**BOTONES[0], "accion": {"tipo": "TEXTO", "texto": "Hola {{primer_nombre}}, tu cupón es PROMO10",
                                         "etiqueta": "interesado"}}, BOTONES[1]]
    s, m, *_ = enviar_campania(client, admin, db, crear_socio, botones=botones)
    webhook(client, entrante("5493515557001", "wamid.c1", boton="Quiero el cupón", payload="btn_1", contexto=m.wamid))
    assert meta.textos == [("5493515557001", "Hola Ana, tu cupón es PROMO10")]
    conv = conv_de(db, s.id)
    assert conv.etiquetas == ["interesado"] and conv.estado == "ACTIVA" and conv.responsable == "AGENTE"
    assert [x.autor for x in mensajes_de(db, conv.id)] == ["CAMPANIA", "SOCIO", "AGENTE"]


def test_accion_derivar_y_sobrescritura_por_campania(client, admin, db, crear_socio, configurado, meta):
    botones = [{**BOTONES[0], "accion": {"tipo": "TEXTO", "texto": "Tu cupón: PROMO10"}}, BOTONES[1]]
    s, m, c, _ = enviar_campania(client, admin, db, crear_socio, botones=botones,
                                 acciones_botones={"btn_1": {"tipo": "DERIVAR", "texto": "Ya te escribe alguien"}})
    assert c["acciones_botones"]["btn_1"]["tipo"] == "DERIVAR"
    webhook(client, entrante("5493515557001", "wamid.c2", boton="Quiero el cupón", payload="btn_1"))
    assert meta.textos == [("5493515557001", "Ya te escribe alguien")]
    conv = conv_de(db, s.id)
    assert (conv.estado, conv.motivo_derivacion) == ("PENDIENTE_HUMANO", "Botón: Quiero el cupón")


def test_accion_baja(client, admin, db, crear_socio, configurado, meta):
    botones = [BOTONES[0], {**BOTONES[1], "texto": "No me interesa", "accion": {"tipo": "BAJA"}}]
    s, *_ = enviar_campania(client, admin, db, crear_socio, botones=botones)
    webhook(client, entrante("5493515557001", "wamid.c3", boton="No me interesa", payload="btn_2"))
    db.expire_all()
    assert db.get(Socio, s.id).whatsapp_estado == "BAJA"
    assert meta.textos and "no vas a recibir más" in meta.textos[0][1]
    assert conv_de(db, s.id).motivo_cierre == "BAJA"


def test_boton_sin_payload_se_busca_por_texto(client, admin, db, crear_socio, configurado, meta):
    botones = [{**BOTONES[0], "accion": {"tipo": "TEXTO", "texto": "Cupón PROMO10"}}]
    s, *_ = enviar_campania(client, admin, db, crear_socio, botones=botones)
    webhook(client, entrante("5493515557001", "wamid.c4", boton="quiero el CUPÓN", payload=None))
    assert meta.textos == [("5493515557001", "Cupón PROMO10")]


def test_sin_accion_y_sin_agente_solo_registra(client, admin, db, crear_socio, configurado, meta):
    s, *_ = enviar_campania(client, admin, db, crear_socio, botones=BOTONES)
    webhook(client, entrante("5493515557001", "wamid.c5", boton="Quiero el cupón", payload="btn_1"))
    assert meta.textos == []
    assert conv_de(db, s.id).estado == "ACTIVA"


def test_boton_con_operador_asignado_no_responde(client, admin, db, crear_socio, configurado, meta):
    botones = [{**BOTONES[0], "accion": {"tipo": "TEXTO", "texto": "Cupón PROMO10"}}]
    s, *_ = enviar_campania(client, admin, db, crear_socio, botones=botones)
    conv = conv_de(db, s.id)
    client.post(f"/whatsapp/conversaciones/{conv.id}/tomar", headers=auth(admin))
    webhook(client, entrante("5493515557001", "wamid.c6", boton="Quiero el cupón", payload="btn_1"))
    assert meta.textos == []
    assert [x.tipo for x in mensajes_de(db, conv.id)][-1] == "boton"


def test_validacion_de_acciones(client, admin, db):
    r = client.post("/whatsapp/plantillas", json={**PLANTILLA, "botones": [
        {**BOTONES[0], "accion": {"tipo": "TEXTO"}}]}, headers=auth(admin))
    assert r.status_code == 422 and "necesita el texto" in r.json()["detail"]["message"]
    p = crear_plantilla(client, admin, db, botones=BOTONES)
    r = client.post("/whatsapp/campanias", json={"nombre": "X", "plantilla_id": p["id"], "audiencia": {"tipo": "TODOS"},
                                                "acciones_botones": {"btn_9": {"tipo": "NINGUNA"}}}, headers=auth(admin))
    assert r.status_code == 422 and r.json()["detail"]["code"] == "ACCIONES_INVALIDAS"


def test_acciones_editables_en_plantilla_aprobada(client, admin, db):
    p = crear_plantilla(client, admin, db, botones=BOTONES)
    body = {**PLANTILLA, "botones": [{**BOTONES[0], "accion": {"tipo": "TEXTO", "texto": "Hola"}}, BOTONES[1], BOTONES[2]]}
    r = client.put(f"/whatsapp/plantillas/{p['id']}", json=body, headers=auth(admin))
    assert r.status_code == 200, r.text
    assert r.json()["botones"][0]["accion"]["texto"] == "Hola" and r.json()["botones"][0]["payload"] == "btn_1"
    # Cambiar el texto de un botón sí es estructura aprobada por Meta
    body["botones"][1] = {**BOTONES[1], "texto": "Otro"}
    assert client.put(f"/whatsapp/plantillas/{p['id']}", json=body, headers=auth(admin)).status_code == 409


# ── Agente ────────────────────────────────────────────────────────────────────

def test_agente_responde_con_contexto_y_faq(client, admin, db, crear_socio, configurado, meta, agente_on, claude):
    s, m, c, _ = enviar_campania(client, admin, db, crear_socio, contexto_agente="20% off hasta el 31/12.")
    claude.responde("¡Hola Ana! Vale hasta el 31/12.")
    webhook(client, entrante("5493515557001", "wamid.g1", "¿Hasta cuándo vale?"))
    assert meta.textos == [("5493515557001", "¡Hola Ana! Vale hasta el 31/12.")]
    llamada = claude.llamadas[0]
    assert llamada["model"] == "claude-opus-5-5" and llamada["tools"][0]["name"] == "derivar_a_humano"
    assert llamada["fallbacks"] == "default" and llamada["output_config"] == {"effort": "low"}
    sistema = llamada["system"]
    assert "20% off hasta el 31/12." in sistema and "De 9 a 21 h" in sistema and "Reclamos de facturación" in sistema
    assert "Primer nombre: Ana" in sistema
    # El texto de la campaña (mensaje nuestro previo) va al sistema: el primer mensaje de la API es del socio
    assert llamada["messages"] == [{"role": "user", "content": "¿Hasta cuándo vale?"}]
    assert "Hola Ana, tenés 0 puntos" in sistema
    conv = conv_de(db, s.id)
    assert conv.respuestas_agente == 1 and conv.estado == "ACTIVA"
    ag = [x for x in mensajes_de(db, conv.id) if x.autor == "AGENTE"][0]
    assert ag.agente_meta["tokens_entrada"] == 900


def test_prompt_sin_datos_sensibles(client, admin, db, crear_socio, configurado, meta, agente_on, claude):
    s, *_ = enviar_campania(client, admin, db, crear_socio)
    s = db.get(Socio, s.id)
    s.email = "ana.secreta@test.com"
    db.commit()
    webhook(client, entrante("5493515557001", "wamid.g2", "Hola"))
    sistema = claude.llamadas[0]["system"]
    assert s.dni not in sistema and "5557001" not in sistema and "ana.secreta" not in sistema


def test_agente_deriva_por_herramienta_con_horario(client, admin, db, crear_socio, configurado, meta, agente_on, claude):
    # Fuera de horario: atención de lunes a viernes de 9 a 9:01, casi nunca abierta
    client.put("/whatsapp/configuracion", json={**CONFIG, "agente_global_activo": True,
                                                 "horario_atencion": {"dias": [1], "desde": "03:00", "hasta": "03:01"}},
               headers=auth(admin))
    s, *_ = enviar_campania(client, admin, db, crear_socio)
    claude.responde(derivar="reclamo por un cobro")
    webhook(client, entrante("5493515557001", "wamid.g3", "Me cobraron dos veces"))
    conv = conv_de(db, s.id)
    assert (conv.estado, conv.responsable, conv.motivo_derivacion) == ("PENDIENTE_HUMANO", "HUMANO", "reclamo por un cobro")
    assert "los lunes de 3 a 3:01 h" in meta.textos[0][1]
    # Ya derivada, el agente no vuelve a responder
    webhook(client, entrante("5493515557001", "wamid.g4", "¿Hola?"))
    assert len(claude.llamadas) == 1 and len(meta.textos) == 1


@pytest.mark.parametrize("error", [
    anthropic.APITimeoutError(request=httpx.Request("POST", "https://api.anthropic.com")),
    anthropic.APIConnectionError(request=httpx.Request("POST", "https://api.anthropic.com")),
])
def test_falla_del_modelo_deriva(client, admin, db, crear_socio, configurado, meta, agente_on, claude, error):
    s, *_ = enviar_campania(client, admin, db, crear_socio)
    claude.respuestas.append(error)
    r = webhook(client, entrante("5493515557001", "wamid.g5", "Hola"))
    assert r.status_code == 200
    conv = conv_de(db, s.id)
    assert conv.estado == "PENDIENTE_HUMANO" and conv.motivo_derivacion in (
        "El agente tardó demasiado en responder", "Error del agente")


def test_rechazo_deriva(client, admin, db, crear_socio, configurado, meta, agente_on, claude):
    s, *_ = enviar_campania(client, admin, db, crear_socio)
    claude.responde(stop_reason="refusal")
    webhook(client, entrante("5493515557001", "wamid.g6", "..."))
    assert conv_de(db, s.id).estado == "PENDIENTE_HUMANO"


def test_tope_de_respuestas(client, admin, db, crear_socio, configurado, meta, agente_on, claude):
    s, *_ = enviar_campania(client, admin, db, crear_socio)
    for i in range(3):
        webhook(client, entrante("5493515557001", f"wamid.t{i}", f"Pregunta {i}"))
    conv = conv_de(db, s.id)
    assert len(claude.llamadas) == 2  # max_respuestas = 2
    assert conv.estado == "PENDIENTE_HUMANO" and "máximo de 2" in conv.motivo_derivacion
    # el historial llega a la API alternando socio / agente
    assert [x["role"] for x in claude.llamadas[1]["messages"]] == ["user", "assistant", "user"]


def test_audio_deriva(client, admin, db, crear_socio, configurado, meta, agente_on, claude):
    s, *_ = enviar_campania(client, admin, db, crear_socio)
    webhook(client, entrante("5493515557001", "wamid.au", tipo="audio"))
    conv = conv_de(db, s.id)
    assert conv.estado == "PENDIENTE_HUMANO" and claude.llamadas == []
    assert "no puedo ver ni escuchar" in meta.textos[0][1]


def test_agente_pausado_por_campania(client, admin, db, crear_socio, configurado, meta, agente_on, claude):
    s, *_ = enviar_campania(client, admin, db, crear_socio, agente_activo=False)
    webhook(client, entrante("5493515557001", "wamid.pz", "Hola"))
    assert claude.llamadas == [] and conv_de(db, s.id).motivo_derivacion == "El agente está pausado para esta campaña"


def test_boton_con_accion_agente(client, admin, db, crear_socio, configurado, meta, agente_on, claude):
    botones = [{**BOTONES[0], "accion": {"tipo": "AGENTE", "instruccion": "Explicá cómo canjear el cupón"}}]
    s, *_ = enviar_campania(client, admin, db, crear_socio, botones=botones)
    claude.responde("Mostrá el código en caja.")
    webhook(client, entrante("5493515557001", "wamid.ba", boton="Quiero el cupón", payload="btn_1"))
    sistema = claude.llamadas[0]["system"]
    assert "Tocó el botón" in claude.llamadas[0]["messages"][0]["content"]
    assert "Explicá cómo canjear el cupón" in sistema
    assert meta.textos == [("5493515557001", "Mostrá el código en caja.")]


def test_chat_de_prueba_no_envia(client, admin, db, crear_socio, configurado, meta, agente_on, claude):
    s = socio_con(db, crear_socio, "351 555-7001", nombre="ana perez")
    claude.responde("¡Hola Ana!")
    r = client.post(f"/whatsapp/agentes/{agente_on['id']}/probar", json={
        "mensajes": [{"rol": "socio", "texto": "Hola"}], "socio_id": s.id}, headers=auth(admin))
    assert r.status_code == 200 and r.json()["texto"] == "¡Hola Ana!"
    assert meta.textos == [] and db.query(WhatsappConversacion).count() == 0


def test_perfil_por_defecto_unico(client, admin, agente_on):
    r = client.post("/whatsapp/agentes", json={"nombre": "Otro", "por_defecto": True}, headers=auth(admin))
    assert r.json()["por_defecto"] is True
    lista = client.get("/whatsapp/agentes", headers=auth(admin)).json()
    assert [a["por_defecto"] for a in lista].count(True) == 1
    r = client.put(f"/whatsapp/agentes/{r.json()['id']}", json={"nombre": "Otro", "por_defecto": False}, headers=auth(admin))
    assert r.status_code == 409


def test_horario():
    h = {"dias": [1, 2, 3, 4, 5], "desde": "09:00", "hasta": "18:00"}
    assert agente_svc.describir_horario(h) == "de lunes a viernes de 9 a 18 h"
    # Lunes 1/12/2026 12:00 en Argentina = 15:00 UTC
    assert agente_svc.en_horario(datetime(2026, 12, 7, 15, 0), h)
    assert not agente_svc.en_horario(datetime(2026, 12, 7, 22, 0), h)
    assert not agente_svc.en_horario(datetime(2026, 12, 6, 15, 0), h)  # domingo


# ── Monitor ───────────────────────────────────────────────────────────────────

def test_monitor_listado_y_contadores(client, admin, db, crear_socio, configurado, meta):
    s, *_ = enviar_campania(client, admin, db, crear_socio)
    webhook(client, entrante("5493519990002", "wamid.l1", "Hola"))
    r = client.get("/whatsapp/conversaciones?direccion=OUTBOUND", headers=auth(admin)).json()
    assert r["total"] == 1 and r["items"][0]["socio"]["id"] == s.id
    assert r["items"][0]["campania"]["nombre"] == "Promo diciembre"
    assert r["contadores"] == {"OUTBOUND": 1, "INBOUND": 1, "PENDIENTE_HUMANO": 1, "OUTBOUND_CON_RESPUESTA": 0}
    r = client.get("/whatsapp/conversaciones?direccion=OUTBOUND&con_respuesta=true", headers=auth(admin)).json()
    assert r["total"] == 0
    r = client.get("/whatsapp/conversaciones?q=ana", headers=auth(admin)).json()
    assert r["total"] == 1


def test_respuesta_manual_dentro_y_fuera_de_ventana(client, admin, db, crear_socio, configurado, meta):
    s, m, c, p = enviar_campania(client, admin, db, crear_socio)
    webhook(client, entrante("5493515557001", "wamid.r1", "Necesito ayuda"))
    conv = conv_de(db, s.id)
    assert conv.estado == "PENDIENTE_HUMANO"
    r = client.post(f"/whatsapp/conversaciones/{conv.id}/mensajes", json={"texto": "Hola, te ayudo"}, headers=auth(admin))
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["estado"] == "ACTIVA" and d["responsable"] == "HUMANO" and d["asignado_a"]["id"] == admin.id
    assert d["mensajes"][-1]["autor"] == "OPERADOR" and d["mensajes"][-1]["usuario"]["id"] == admin.id
    assert meta.textos[-1] == ("5493515557001", "Hola, te ayudo")
    assert conv_de(db, s.id).primera_respuesta_humana_en is not None
    # 30 h después: solo plantilla
    db.execute(text("UPDATE whatsapp_conversaciones SET ultimo_entrante_en = now() - interval '30 hours'"))
    db.commit()
    r = client.post(f"/whatsapp/conversaciones/{conv.id}/mensajes", json={"texto": "¿Seguís ahí?"}, headers=auth(admin))
    assert r.status_code == 409 and r.json()["detail"]["code"] == "FUERA_DE_VENTANA"
    r = client.post(f"/whatsapp/conversaciones/{conv.id}/mensajes", json={"plantilla_id": p["id"]}, headers=auth(admin))
    assert r.status_code == 200 and r.json()["mensajes"][-1]["tipo"] == "plantilla"


def test_tomar_devolver_y_cerrar(client, admin, db, crear_socio, configurado, meta, agente_on, claude):
    s, *_ = enviar_campania(client, admin, db, crear_socio)
    conv = conv_de(db, s.id)
    r = client.post(f"/whatsapp/conversaciones/{conv.id}/tomar", headers=auth(admin)).json()
    assert r["responsable"] == "HUMANO" and r["asignado_a"]["id"] == admin.id
    webhook(client, entrante("5493515557001", "wamid.tm", "Hola"))
    assert claude.llamadas == []  # la tiene una persona
    r = client.post(f"/whatsapp/conversaciones/{conv.id}/devolver-agente", headers=auth(admin)).json()
    assert r["responsable"] == "AGENTE" and r["asignado_a"] is None
    webhook(client, entrante("5493515557001", "wamid.tm2", "¿Hola?"))
    assert len(claude.llamadas) == 1
    r = client.post(f"/whatsapp/conversaciones/{conv.id}/cerrar", headers=auth(admin)).json()
    assert r["estado"] == "CERRADA"
    assert client.post(f"/whatsapp/conversaciones/{conv.id}/tomar", headers=auth(admin)).status_code == 409


def test_pendientes_resumen_y_orden(client, admin, db, crear_socio, configurado, meta):
    webhook(client, entrante("5493519990010", "wamid.q1", "Primero"))
    webhook(client, entrante("5493519990011", "wamid.q2", "Segundo"))
    db.execute(text("UPDATE whatsapp_conversaciones SET derivada_en = now() - interval '2 hours' "
                    "WHERE telefono = '5493519990011'"))
    db.commit()
    r = client.get("/whatsapp/conversaciones/pendientes/resumen", headers=auth(admin)).json()
    assert r["pendientes"] == 2 and r["espera_max_seg"] >= 7000
    r = client.get("/whatsapp/conversaciones?estado=PENDIENTE_HUMANO&orden=espera", headers=auth(admin)).json()
    assert [i["telefono"] for i in r["items"]] == ["5493519990011", "5493519990010"]


def test_conversaciones_del_socio(client, admin, db, crear_socio, configurado, meta):
    s, *_ = enviar_campania(client, admin, db, crear_socio)
    r = client.get(f"/whatsapp/socios/{s.id}/conversaciones", headers=auth(admin)).json()
    assert len(r) == 1 and r[0]["direccion"] == "OUTBOUND"


def test_usuario_comun_puede_responder(client, admin, db, crear_socio, configurado, meta):
    s, *_ = enviar_campania(client, admin, db, crear_socio)
    webhook(client, entrante("5493515557001", "wamid.u1", "Hola"))
    comun = crear_socio()
    conv = conv_de(db, s.id)
    r = client.post(f"/whatsapp/conversaciones/{conv.id}/mensajes", json={"texto": "Hola!"}, headers=auth(comun))
    assert r.status_code == 200


def test_falla_de_meta_al_responder(client, admin, db, crear_socio, configurado, meta):
    s, *_ = enviar_campania(client, admin, db, crear_socio)
    webhook(client, entrante("5493515557001", "wamid.f1", "Hola"))
    meta.errores["5493515557001"] = [MetaError(131047, "Re-engagement message")]
    conv = conv_de(db, s.id)
    r = client.post(f"/whatsapp/conversaciones/{conv.id}/mensajes", json={"texto": "Hola"}, headers=auth(admin))
    assert r.status_code == 502


# ── Métricas y reportes ───────────────────────────────────────────────────────

def test_metricas_de_campania_y_clics(client, admin, db, crear_socio, configurado, meta, agente_on, claude):
    botones = [{**BOTONES[0], "accion": {"tipo": "TEXTO", "texto": "PROMO10"}}, BOTONES[1]]
    s, m, c, _ = enviar_campania(client, admin, db, crear_socio, botones=botones)
    webhook(client, estado_wh(m.wamid, "delivered"))
    webhook(client, entrante("5493515557001", "wamid.m1", boton="Quiero el cupón", payload="btn_1"))
    claude.responde(derivar="quiere hablar con alguien")
    webhook(client, entrante("5493515557001", "wamid.m2", "Quiero hablar con alguien"))
    d = client.get(f"/whatsapp/campanias/{c['id']}", headers=auth(admin)).json()
    assert d["conversaciones"]["con_respuesta"] == 1 and d["conversaciones"]["derivadas"] == 1
    assert d["conversaciones"]["respondidas_agente"] == 1
    assert d["botones"][0] == {"payload": "btn_1", "texto": "Quiero el cupón", "clics": 1, "pct": 100.0, "accion": "TEXTO"}
    assert d["botones"][1]["clics"] == 0


def test_reporte_de_atencion(client, admin, db, crear_socio, configurado, meta):
    webhook(client, entrante("5493519990020", "wamid.at1", "Hola"))
    webhook(client, entrante("5493519990021", "wamid.at2", "Hola"))
    conv = conv_de(db, telefono="5493519990020")
    db.execute(text("UPDATE whatsapp_conversaciones SET derivada_en = now() - interval '45 minutes' WHERE id = :id"),
               {"id": conv.id})
    db.commit()
    client.post(f"/whatsapp/conversaciones/{conv.id}/mensajes", json={"texto": "Hola"}, headers=auth(admin))
    r = client.get("/whatsapp/reportes/atencion", headers=auth(admin)).json()
    assert r["derivadas"] == 2 and r["respondidas"] == 1 and r["pendientes_ahora"] == 1
    assert 2600 <= r["mediana_primera_respuesta_seg"] <= 2800
    assert r["por_campania"][0]["nombre"] == "Sin campaña (inbound)"


def test_ventana_de_atribucion_configurable(client, admin, db, crear_socio, configurado, meta):
    client.put("/whatsapp/configuracion", json={**CONFIG, "ventana_atribucion_horas": 1}, headers=auth(admin))
    s, m, *_ = enviar_campania(client, admin, db, crear_socio)
    client.post(f"/whatsapp/conversaciones/{conv_de(db, s.id).id}/cerrar", headers=auth(admin))
    db.execute(text("UPDATE whatsapp_mensajes SET enviado_en = :t WHERE id = :id"),
               {"t": datetime.utcnow() - timedelta(hours=2), "id": m.id})
    db.commit()
    webhook(client, entrante("5493515557001", "wamid.v1", "Hola"))
    assert conv_de(db, s.id).direccion == "INBOUND"
    cfg = client.get("/whatsapp/configuracion", headers=auth(admin)).json()
    assert cfg["ventana_atribucion_horas"] == 1 and cfg["horario_atencion"]["dias"] == [1, 2, 3, 4, 5]

