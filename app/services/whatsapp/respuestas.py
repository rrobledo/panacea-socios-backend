"""Respuestas automáticas a los mensajes entrantes: acción del botón o agente con IA.

Se ejecuta después de que el webhook guardó y confirmó los mensajes (commit), de a una conversación,
con commit por respuesta. Ante cualquier problema la conversación pasa a una persona (PENDIENTE_HUMANO).
"""
import logging

from sqlalchemy.orm import Session

from app.models.socio import Socio
from app.models.whatsapp import (
    AutorMensaje, EstadoConversacion, Responsable, WhatsappCampania, WhatsappConversacion,
    WhatsappConversacionMensaje,
)
from app.services.whatsapp import acciones_botones, agente, conversaciones, estados
from app.services.whatsapp.config import ConfigWhatsapp
from app.services.whatsapp.meta_client import MetaClient, MetaError

logger = logging.getLogger(__name__)

TEXTO_NO_LEGIBLE = "Por ahora no puedo ver ni escuchar archivos, audios o imágenes."


def enviar_texto(db: Session, conv: WhatsappConversacion, client: MetaClient, texto: str, autor: str,
                 meta: dict | None = None, usuario_id: int | None = None) -> bool:
    """Envía un texto libre dentro de la ventana de 24 h y lo registra. False si no se pudo."""
    if not conversaciones.en_ventana(conv):
        return False
    try:
        wamid = client.enviar_texto(conv.telefono, texto)
    except MetaError as e:
        logger.warning("WhatsApp: no se pudo enviar la respuesta a la conversación %s: %s", conv.id, e)
        return False
    conversaciones.registrar_saliente(db, conv, autor, texto, wamid, usuario_id=usuario_id, agente_meta=meta)
    return True


def _derivar(db: Session, conv: WhatsappConversacion, client: MetaClient, motivo: str, aviso: str | None) -> None:
    if aviso:
        enviar_texto(db, conv, client, aviso, AutorMensaje.AGENTE, {"derivacion": motivo})
    conversaciones.derivar(conv, motivo)


def _responder_con_agente(db: Session, conv: WhatsappConversacion, client: MetaClient, agente_client,
                          cfg: ConfigWhatsapp, instruccion: str | None = None) -> None:
    r = agente.responder(db, conv, agente_client, cfg, instruccion)
    if r.derivar:
        campania = db.get(WhatsappCampania, conv.campania_id) if conv.campania_id else None
        perfil = agente.perfil_para(db, campania)
        aviso = None if r.meta.get("sin_llamada") else agente.mensaje_derivacion(perfil, cfg)
        _derivar(db, conv, client, r.motivo or "Derivado por el agente", aviso)
        return
    if enviar_texto(db, conv, client, r.texto, AutorMensaje.AGENTE, r.meta):
        conv.respuestas_agente = (conv.respuestas_agente or 0) + 1
    else:
        conversaciones.derivar(conv, "No se pudo enviar la respuesta del agente")


def _clic(db: Session, conv: WhatsappConversacion, m: WhatsappConversacionMensaje, client: MetaClient,
          agente_client, cfg: ConfigWhatsapp) -> bool:
    """Ejecuta la acción del botón. False si el clic no corresponde a un botón conocido."""
    accion, boton, _ = acciones_botones.resolver_accion(db, conv, m, cfg)
    if accion is None:
        return False
    acciones_botones.etiquetar(conv, accion)
    tipo = accion.get("tipo")
    if conv.responsable == Responsable.HUMANO and tipo != "BAJA":
        return True  # la conversación la lleva una persona: solo queda registrado
    if tipo == "TEXTO":
        texto = acciones_botones.renderizar_texto(db, accion.get("texto") or "", conv.socio_id)
        if not texto or not enviar_texto(db, conv, client, texto, AutorMensaje.AGENTE,
                                         {"accion": "TEXTO", "boton": boton.get("texto")}):
            conversaciones.derivar(conv, f"No se pudo enviar la respuesta del botón \"{boton.get('texto')}\"")
    elif tipo == "AGENTE":
        instruccion = f"El socio tocó el botón \"{boton.get('texto')}\"."
        if (accion.get("instruccion") or "").strip():
            instruccion += " " + accion["instruccion"].strip()
        _responder_con_agente(db, conv, client, agente_client, cfg, instruccion)
    elif tipo == "DERIVAR":
        aviso = acciones_botones.renderizar_texto(db, accion.get("texto") or acciones_botones.TEXTO_ESPERA, conv.socio_id)
        _derivar(db, conv, client, f"Botón: {boton.get('texto')}", aviso)
    elif tipo == "BAJA":
        socio = db.get(Socio, conv.socio_id) if conv.socio_id else None
        if socio is not None:
            estados.marcar_baja(db, socio, f"Tocó el botón \"{boton.get('texto')}\" por WhatsApp")
        enviar_texto(db, conv, client, accion.get("texto") or acciones_botones.TEXTO_BAJA, AutorMensaje.AGENTE,
                     {"accion": "BAJA", "boton": boton.get("texto")})
        conversaciones.cerrar(conv, "BAJA")
    return True


def responder_mensaje(db: Session, conv_id: int, mensaje_id: int, client: MetaClient, agente_client,
                      cfg: ConfigWhatsapp) -> None:
    conv = db.query(WhatsappConversacion).filter(WhatsappConversacion.id == conv_id).with_for_update().one_or_none()
    m = db.get(WhatsappConversacionMensaje, mensaje_id)
    if conv is None or m is None or conv.estado == EstadoConversacion.CERRADA:
        return
    if m.tipo == "boton" and _clic(db, conv, m, client, agente_client, cfg):
        return
    if conv.responsable == Responsable.HUMANO:
        return  # la responde una persona desde el monitor
    if m.tipo not in conversaciones.TIPOS_LEGIBLES:
        inactivo = agente.motivo_inactivo(cfg, agente.perfil_por_defecto(db), None, agente_client)
        aviso = None if inactivo else f"{TEXTO_NO_LEGIBLE} {agente.mensaje_derivacion(None, cfg)}"
        _derivar(db, conv, client, f"El socio envió un {m.tipo}", aviso)
        return
    _responder_con_agente(db, conv, client, agente_client, cfg)


def despachar(db: Session, pendientes: list[tuple[int, int]], client: MetaClient, agente_client,
              cfg: ConfigWhatsapp) -> None:
    """Responde los mensajes entrantes ya guardados. Cada respuesta se confirma por separado."""
    client.cfg = cfg
    for conv_id, mensaje_id in pendientes:
        try:
            responder_mensaje(db, conv_id, mensaje_id, client, agente_client, cfg)
            db.commit()
        except Exception:  # noqa: BLE001 — una falla no frena las demás respuestas
            logger.exception("WhatsApp: error al responder la conversación %s", conv_id)
            db.rollback()
            conv = db.get(WhatsappConversacion, conv_id)
            if conv is not None and conv.estado != EstadoConversacion.CERRADA:
                conversaciones.derivar(conv, "Error al generar la respuesta automática")
                db.commit()
