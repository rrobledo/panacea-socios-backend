"""Conversaciones de WhatsApp: agrupan los mensajes enviados y recibidos con un número.

Reglas:
- hay como máximo una conversación no cerrada por número (índice único parcial);
- un envío nuestro a un número sin conversación viva abre una conversación OUTBOUND;
- un mensaje entrante va a la conversación viva del número; si no hay, a una OUTBOUND nueva de la última
  campaña enviada dentro de la ventana de atribución, y si no, a una INBOUND nueva.
"""
from datetime import datetime, timedelta

from fastapi import status
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.socio import Socio
from app.models.whatsapp import (
    AutorMensaje, DireccionConversacion, DireccionMensaje, EstadoConversacion, EstadoMensaje, Responsable,
    WhatsappConversacion, WhatsappConversacionMensaje, WhatsappMensaje,
)
from app.services.puntos import error
from app.services.whatsapp.config import ConfigWhatsapp
from app.services.whatsapp.telefonos import variantes_ar

VENTANA_SERVICIO = timedelta(hours=24)
TIPOS_LEGIBLES = {"texto", "boton"}


def ahora() -> datetime:
    return datetime.utcnow()


def canonico(numero: str | None) -> str | None:
    """Forma con la que se guarda el número: la variante argentina con 9 (549…) si existe."""
    variantes = variantes_ar(numero)
    if not variantes:
        return None
    return next((v for v in variantes if v.startswith("549")), variantes[0])


# ── Búsqueda y alta ───────────────────────────────────────────────────────────

def conversacion_viva(db: Session, telefono: str | None, bloquear: bool = False) -> WhatsappConversacion | None:
    numeros = variantes_ar(telefono)
    if not numeros:
        return None
    q = db.query(WhatsappConversacion).filter(
        WhatsappConversacion.telefono.in_(numeros), WhatsappConversacion.estado != EstadoConversacion.CERRADA)
    if bloquear:
        q = q.with_for_update()
    return q.first()


def _crear(db: Session, **campos) -> WhatsappConversacion:
    """Crea la conversación; si otra request ganó la carrera por el mismo número, devuelve la existente."""
    conv = WhatsappConversacion(**campos)
    try:
        with db.begin_nested():
            db.add(conv)
            db.flush()
    except IntegrityError:
        existente = conversacion_viva(db, campos["telefono"], bloquear=True)
        if existente is None:
            raise
        return existente
    return conv


def _socio_del_numero(db: Session, numeros: list[str]) -> int | None:
    s = (db.query(Socio.id).filter(Socio.whatsapp_telefono_normalizado.in_(numeros))
         .order_by(Socio.id).first())
    return s[0] if s else None


def _agregar(db: Session, conv: WhatsappConversacion, **campos) -> WhatsappConversacionMensaje:
    m = WhatsappConversacionMensaje(conversacion_id=conv.id, **campos)
    db.add(m)
    conv.ultimo_mensaje_en = campos.get("creado_en") or ahora()
    db.flush()
    return m


# ── Salientes ─────────────────────────────────────────────────────────────────

def abrir_outbound(db: Session, mensaje: WhatsappMensaje) -> WhatsappConversacion:
    """Registra un envío de campaña en la conversación del número (la crea OUTBOUND si no hay una viva)."""
    telefono = canonico(mensaje.telefono) or mensaje.telefono
    conv = conversacion_viva(db, telefono, bloquear=True)
    if conv is None:
        conv = _crear(db, telefono=telefono, socio_id=mensaje.socio_id, direccion=DireccionConversacion.OUTBOUND,
                      campania_id=mensaje.campania_id, mensaje_origen_id=mensaje.id,
                      estado=EstadoConversacion.ABIERTA, responsable=Responsable.AGENTE, abierta_en=ahora())
    elif conv.socio_id is None and mensaje.socio_id:
        conv.socio_id = mensaje.socio_id
    _agregar(db, conv, direccion=DireccionMensaje.SALIENTE, autor=AutorMensaje.CAMPANIA, tipo="plantilla",
             texto=mensaje.texto, whatsapp_mensaje_id=mensaje.id, estado=mensaje.estado, creado_en=ahora())
    return conv


def registrar_saliente(db: Session, conv: WhatsappConversacion, autor: str, texto: str | None, wamid: str | None,
                       usuario_id: int | None = None, tipo: str = "texto", agente_meta: dict | None = None,
                       whatsapp_mensaje_id: int | None = None) -> WhatsappConversacionMensaje:
    return _agregar(db, conv, direccion=DireccionMensaje.SALIENTE, autor=autor, usuario_id=usuario_id, tipo=tipo,
                    texto=texto, wamid=wamid, estado=EstadoMensaje.ENVIADO if wamid else None,
                    agente_meta=agente_meta, whatsapp_mensaje_id=whatsapp_mensaje_id, creado_en=ahora())


# ── Entrantes ─────────────────────────────────────────────────────────────────

def tipo_y_texto(msg: dict) -> tuple[str, str, str | None, dict | None]:
    """(tipo, texto, payload del botón, media) de un `messages[]` del webhook."""
    tipo = msg.get("type")
    if tipo == "text":
        return "texto", (msg.get("text") or {}).get("body") or "", None, None
    if tipo == "button":
        b = msg.get("button") or {}
        return "boton", b.get("text") or b.get("payload") or "", b.get("payload"), None
    if tipo == "interactive":
        inter = msg.get("interactive") or {}
        r = inter.get("button_reply") or inter.get("list_reply") or {}
        return "boton", r.get("title") or "", r.get("id"), None
    if tipo in ("image", "audio", "video", "document", "sticker", "voice"):
        datos = msg.get(tipo) or {}
        nombre = {"image": "imagen", "audio": "audio", "voice": "audio", "video": "video",
                  "document": "documento", "sticker": "sticker"}[tipo]
        return nombre, datos.get("caption") or f"[{nombre}]", None, {
            "id": datos.get("id"), "mime_type": datos.get("mime_type"), "filename": datos.get("filename")}
    return "otro", f"[{tipo}]", None, None


def _campania_atribuible(db: Session, numeros: list[str], horas: int) -> WhatsappMensaje | None:
    desde = ahora() - timedelta(hours=horas)
    return (db.query(WhatsappMensaje)
            .filter(WhatsappMensaje.telefono.in_(numeros), WhatsappMensaje.wamid.isnot(None),
                    WhatsappMensaje.campania_id.isnot(None), WhatsappMensaje.enviado_en >= desde)
            .order_by(WhatsappMensaje.enviado_en.desc(), WhatsappMensaje.id.desc())
            .first())


def asignar_entrante(db: Session, msg: dict, cfg: ConfigWhatsapp, cuando: datetime | None = None
                     ) -> tuple[WhatsappConversacion, WhatsappConversacionMensaje] | None:
    """Registra un mensaje entrante en su conversación. None si es un reintento (wamid repetido)."""
    wamid = msg.get("id")
    if wamid and db.query(WhatsappConversacionMensaje.id).filter(WhatsappConversacionMensaje.wamid == wamid).first():
        return None
    numeros = variantes_ar(msg.get("from"))
    if not numeros:
        return None
    cuando = cuando or ahora()
    conv = conversacion_viva(db, numeros[0], bloquear=True)
    if conv is None:
        telefono = canonico(numeros[0])
        origen = _campania_atribuible(db, numeros, cfg.ventana_atribucion_horas)
        socio_id = (origen.socio_id if origen and origen.socio_id else None) or _socio_del_numero(db, numeros)
        if origen is not None:
            conv = _crear(db, telefono=telefono, socio_id=socio_id, direccion=DireccionConversacion.OUTBOUND,
                          campania_id=origen.campania_id, mensaje_origen_id=origen.id,
                          estado=EstadoConversacion.ABIERTA, responsable=Responsable.AGENTE, abierta_en=cuando)
        else:
            conv = _crear(db, telefono=telefono, socio_id=socio_id, direccion=DireccionConversacion.INBOUND,
                          estado=EstadoConversacion.ABIERTA, responsable=Responsable.AGENTE, abierta_en=cuando)
    tipo, texto_, payload, media = tipo_y_texto(msg)
    contexto = (msg.get("context") or {}).get("id")
    m = _agregar(db, conv, direccion=DireccionMensaje.ENTRANTE, autor=AutorMensaje.SOCIO, tipo=tipo,
                 texto=texto_[:4000], payload_boton=(payload or None) and payload[:100], media=media, wamid=wamid,
                 creado_en=cuando, contexto_wamid=contexto)
    if conv.estado == EstadoConversacion.ABIERTA:
        conv.estado = EstadoConversacion.ACTIVA
    conv.ultimo_entrante_en = cuando
    conv.no_leidos = (conv.no_leidos or 0) + 1
    return conv, m


# ── Estados ───────────────────────────────────────────────────────────────────

def en_ventana(conv: WhatsappConversacion, momento: datetime | None = None) -> bool:
    if conv.ultimo_entrante_en is None:
        return False
    return (momento or ahora()) - conv.ultimo_entrante_en < VENTANA_SERVICIO


def derivar(conv: WhatsappConversacion, motivo: str) -> None:
    conv.estado = EstadoConversacion.PENDIENTE_HUMANO
    conv.responsable = Responsable.HUMANO
    conv.motivo_derivacion = (motivo or "")[:300] or None
    conv.derivada_en = ahora()
    conv.primera_respuesta_humana_en = None


def _requerir_abierta(conv: WhatsappConversacion) -> None:
    if conv.estado == EstadoConversacion.CERRADA:
        raise error("CONVERSACION_CERRADA", "La conversación está cerrada", status.HTTP_409_CONFLICT)


def tomar(conv: WhatsappConversacion, usuario_id: int) -> None:
    _requerir_abierta(conv)
    conv.responsable = Responsable.HUMANO
    conv.asignado_a = usuario_id


def devolver_agente(conv: WhatsappConversacion) -> None:
    _requerir_abierta(conv)
    conv.responsable = Responsable.AGENTE
    conv.estado = EstadoConversacion.ACTIVA if conv.ultimo_entrante_en else EstadoConversacion.ABIERTA
    conv.asignado_a = None
    conv.respuestas_agente = 0
    conv.motivo_derivacion = None


def cerrar(conv: WhatsappConversacion, motivo: str) -> None:
    if conv.estado == EstadoConversacion.CERRADA:
        return
    conv.estado = EstadoConversacion.CERRADA
    conv.cerrada_en = ahora()
    conv.motivo_cierre = motivo


def marcar_respuesta_humana(conv: WhatsappConversacion, usuario_id: int) -> None:
    """Una respuesta manual deja la conversación activa y a cargo de quien respondió."""
    if conv.primera_respuesta_humana_en is None and conv.derivada_en is not None:
        conv.primera_respuesta_humana_en = ahora()
    conv.estado = EstadoConversacion.ACTIVA
    conv.responsable = Responsable.HUMANO
    conv.asignado_a = usuario_id
    conv.no_leidos = 0


def cerrar_inactivas(db: Session, horas: int) -> int:
    """Cierra (INACTIVIDAD) las conversaciones sin mensajes hace más de `horas`; nunca las pendientes de humano."""
    n = db.execute(text("""
        UPDATE whatsapp_conversaciones
        SET estado = 'CERRADA', cerrada_en = :ahora, motivo_cierre = 'INACTIVIDAD'
        WHERE estado IN ('ABIERTA', 'ACTIVA') AND COALESCE(ultimo_mensaje_en, abierta_en) < :limite
    """), {"ahora": ahora(), "limite": ahora() - timedelta(hours=horas)}).rowcount
    db.commit()
    return n


def cerrar_por_baja(db: Session, numeros: list[str]) -> None:
    conv = conversacion_viva(db, numeros[0] if numeros else None)
    if conv is not None:
        cerrar(conv, "BAJA")
