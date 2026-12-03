"""Procesamiento de las notificaciones del webhook de WhatsApp (estados, mensajes entrantes, plantillas)."""
import hashlib
import hmac
import logging
import unicodedata
from datetime import datetime

from sqlalchemy.orm import Session

from app.models.socio import Socio
from app.models.whatsapp import (
    EstadoMensaje, WhatsappConversacionMensaje, WhatsappEvento, WhatsappMensaje, WhatsappPlantilla,
)
from app.services.whatsapp import conversaciones, estados
from app.services.whatsapp.config import ConfigWhatsapp
from app.services.whatsapp.plantillas import ESTADOS_META
from app.services.whatsapp.telefonos import variantes_ar

logger = logging.getLogger(__name__)

RANK = {EstadoMensaje.PENDIENTE: 0, EstadoMensaje.FALLIDO: 1, EstadoMensaje.ENVIADO: 1,
        EstadoMensaje.ENTREGADO: 2, EstadoMensaje.LEIDO: 3, EstadoMensaje.CANCELADO: 0}


def firma_valida(cuerpo: bytes, firma: str | None, app_secret: str) -> bool:
    if not firma or not firma.startswith("sha256="):
        return False
    esperado = hmac.new(app_secret.encode(), cuerpo, hashlib.sha256).hexdigest()
    return hmac.compare_digest(esperado, firma[len("sha256="):])


def _ts(valor) -> datetime:
    try:
        return datetime.utcfromtimestamp(int(valor))
    except (TypeError, ValueError):
        return datetime.utcnow()


def normalizar_palabra(texto: str | None) -> str:
    s = unicodedata.normalize("NFKD", texto or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    return " ".join(s.upper().split()).strip(" .!¡?¿")


# ── Estados de mensajes ───────────────────────────────────────────────────────

def aplicar_estado(db: Session, st: dict, cfg: ConfigWhatsapp) -> str | None:
    """Aplica un `statuses[]` al mensaje. Devuelve un error (texto) si no se pudo procesar."""
    m = db.query(WhatsappMensaje).filter(WhatsappMensaje.wamid == st.get("id")).with_for_update().one_or_none()
    if m is None:
        return aplicar_estado_conversacion(db, st)
    estado, cuando = st.get("status"), _ts(st.get("timestamp"))
    if estado == "sent":
        m.enviado_en = m.enviado_en or cuando
        if RANK.get(m.estado, 0) < 1:
            m.estado = EstadoMensaje.ENVIADO
    elif estado == "delivered":
        m.entregado_en = m.entregado_en or cuando
        if RANK.get(m.estado, 0) < 2:
            m.estado = EstadoMensaje.ENTREGADO
        estados.marcar_valido(db, m.socio_id)
    elif estado == "read":
        m.entregado_en = m.entregado_en or cuando
        m.leido_en = m.leido_en or cuando
        m.estado = EstadoMensaje.LEIDO
        estados.marcar_valido(db, m.socio_id)
    elif estado == "failed":
        if RANK.get(m.estado, 0) < 2:
            err = (st.get("errors") or [{}])[0]
            m.estado = EstadoMensaje.FALLIDO
            m.fallido_en = m.fallido_en or cuando
            m.error_codigo = err.get("code")
            m.error_titulo = (err.get("title") or err.get("message") or "")[:200] or None
            m.error_detalle = ((err.get("error_data") or {}).get("details") or "")[:500] or None
            estados.aplicar_error(db, m.socio_id, m.error_codigo, m.error_titulo, cfg.codigos_invalidan)
    else:
        return f"estado desconocido: {estado}"
    pricing = st.get("pricing") or {}
    if pricing:
        m.pricing_categoria = pricing.get("category") or m.pricing_categoria
        if "billable" in pricing:
            m.facturable = bool(pricing.get("billable"))
    return None


def aplicar_estado_conversacion(db: Session, st: dict) -> str | None:
    """Estados de los mensajes que mandaron el agente o un operador (no son envíos de campaña)."""
    m = (db.query(WhatsappConversacionMensaje).filter(WhatsappConversacionMensaje.wamid == st.get("id"))
         .with_for_update().one_or_none())
    if m is None:
        return "wamid desconocido"
    nuevo = {"sent": EstadoMensaje.ENVIADO, "delivered": EstadoMensaje.ENTREGADO,
             "read": EstadoMensaje.LEIDO, "failed": EstadoMensaje.FALLIDO}.get(st.get("status"))
    if nuevo is None:
        return f"estado desconocido: {st.get('status')}"
    if nuevo == EstadoMensaje.FALLIDO:
        if RANK.get(m.estado, 0) < 2:
            m.estado = nuevo
            m.error_codigo = ((st.get("errors") or [{}])[0]).get("code")
    elif RANK.get(nuevo, 0) > RANK.get(m.estado, 0):
        m.estado = nuevo
    return None


# ── Mensajes entrantes ────────────────────────────────────────────────────────

def _texto_entrante(msg: dict) -> str:
    return conversaciones.tipo_y_texto(msg)[1]


def aplicar_entrante(db: Session, msg: dict, cfg: ConfigWhatsapp, pendientes: list | None = None) -> str | None:
    """Registra el mensaje en su conversación, completa la respuesta del último envío de campaña y aplica la
    baja por palabra clave. Si hay que responder, agrega (conversación, mensaje) a `pendientes`: la respuesta
    se envía después del commit (ver respuestas.despachar)."""
    numeros = variantes_ar(msg.get("from"))
    if not numeros:
        return "mensaje sin remitente"
    cuando = _ts(msg.get("timestamp"))
    asignado = conversaciones.asignar_entrante(db, msg, cfg, cuando)
    if asignado is None:
        return None  # reintento de Meta: ya se registró
    conv, registrado = asignado
    texto = _texto_entrante(msg)
    ultimo = (db.query(WhatsappMensaje)
              .filter(WhatsappMensaje.telefono.in_(numeros), WhatsappMensaje.wamid.isnot(None))
              .order_by(WhatsappMensaje.enviado_en.desc().nullslast(), WhatsappMensaje.id.desc())
              .first())
    if ultimo is not None:
        ultimo.respuesta_texto = texto[:2000]
        ultimo.respuesta_en = cuando
    palabras = {normalizar_palabra(p) for p in cfg.palabras_baja}
    if normalizar_palabra(texto) in palabras:
        socios = db.query(Socio).filter(Socio.whatsapp_telefono_normalizado.in_(numeros)).all()
        if not socios and ultimo is not None and ultimo.socio_id:
            socios = [db.get(Socio, ultimo.socio_id)]
        for s in socios:
            estados.marcar_baja(db, s, f"Respondió \"{texto.strip()[:50]}\" por WhatsApp")
        conversaciones.cerrar(conv, "BAJA")
        if not socios:
            return "baja de un número sin socio"
        return None
    if pendientes is not None:
        pendientes.append((conv.id, registrado.id))
    return None


# ── Plantillas ────────────────────────────────────────────────────────────────

def aplicar_estado_plantilla(db: Session, v: dict) -> str | None:
    q = db.query(WhatsappPlantilla)
    p = None
    if v.get("message_template_id"):
        p = q.filter(WhatsappPlantilla.meta_template_id == str(v["message_template_id"])).first()
    if p is None and v.get("message_template_name"):
        p = q.filter(WhatsappPlantilla.nombre_meta == v["message_template_name"],
                     WhatsappPlantilla.idioma == (v.get("message_template_language") or WhatsappPlantilla.idioma)).first()
    if p is None:
        return "plantilla desconocida"
    nuevo = ESTADOS_META.get(v.get("event"))
    if nuevo:
        p.estado = nuevo
        p.motivo_rechazo = (v.get("reason") if v.get("reason") not in (None, "NONE") else None)
        p.actualizado_en = datetime.utcnow()
    return None


# ── Entrada ───────────────────────────────────────────────────────────────────

def procesar(db: Session, payload: dict, cfg: ConfigWhatsapp, pendientes: list | None = None) -> int:
    """Guarda cada cambio como evento y lo procesa. Devuelve la cantidad de eventos.
    Los mensajes entrantes que esperan respuesta se agregan a `pendientes` como (conversación, mensaje)."""
    n = 0
    for entry in payload.get("entry") or []:
        for change in entry.get("changes") or []:
            campo, valor = change.get("field"), change.get("value") or {}
            items: list[tuple[str, str | None, dict, callable]] = []
            if campo == "messages":
                for st in valor.get("statuses") or []:
                    items.append(("status", st.get("id"), st, lambda d=st: aplicar_estado(db, d, cfg)))
                for msg in valor.get("messages") or []:
                    items.append(("message", msg.get("id"), msg, lambda d=msg: aplicar_entrante(db, d, cfg, pendientes)))
            elif campo == "message_template_status_update":
                items.append(("template_status", None, valor, lambda d=valor: aplicar_estado_plantilla(db, d)))
            else:
                items.append(("otro", None, change, lambda: "campo no procesado"))
            for tipo, wamid, datos, fn in items:
                evento = WhatsappEvento(tipo=tipo, wamid=wamid, payload=datos)
                db.add(evento)
                db.flush()
                try:
                    with db.begin_nested():
                        err = fn()
                    evento.procesado = err is None
                    evento.error = err
                except Exception as e:  # noqa: BLE001 — se registra y se sigue
                    logger.exception("Webhook WhatsApp: error al procesar %s", tipo)
                    evento.procesado = False
                    evento.error = str(e)[:500]
                n += 1
    db.commit()
    return n
