"""Acciones configuradas para los botones QUICK_REPLY de las plantillas (y su sobrescritura por campaña)."""
import re

from sqlalchemy.orm import Session

from app.models.whatsapp import (
    WhatsappCampania, WhatsappConversacion, WhatsappConversacionMensaje, WhatsappMensaje, WhatsappPlantilla,
)
from app.services.whatsapp.config import ConfigWhatsapp
from app.services.whatsapp.variables import CAMPOS_SOCIO, datos_socios

VAR_NOMBRE_RE = re.compile(r"\{\{\s*([a-z_]+)\s*\}\}")
TEXTO_BAJA = "Listo, no vas a recibir más mensajes de promociones de Panacea."
TEXTO_ESPERA = "Gracias. Una persona del equipo de Panacea te va a responder por acá."


def mensaje_respondido(db: Session, conv: WhatsappConversacion, m: WhatsappConversacionMensaje) -> WhatsappMensaje | None:
    """El envío de plantilla al que responde el clic: el que cita Meta (context.id) o el último de la conversación."""
    if m.contexto_wamid:
        original = db.query(WhatsappMensaje).filter(WhatsappMensaje.wamid == m.contexto_wamid).first()
        if original is not None:
            return original
    ultimo = (db.query(WhatsappMensaje)
              .join(WhatsappConversacionMensaje, WhatsappConversacionMensaje.whatsapp_mensaje_id == WhatsappMensaje.id)
              .filter(WhatsappConversacionMensaje.conversacion_id == conv.id)
              .order_by(WhatsappConversacionMensaje.id.desc()).first())
    if ultimo is not None:
        return ultimo
    return db.get(WhatsappMensaje, conv.mensaje_origen_id) if conv.mensaje_origen_id else None


def _buscar_boton(botones: list[dict], payload: str | None, texto: str | None) -> dict | None:
    rapidos = [b for b in botones or [] if b.get("tipo") == "QUICK_REPLY"]
    if payload:
        for b in rapidos:
            if b.get("payload") == payload:
                return b
    t = (texto or "").strip().casefold()
    for b in rapidos:
        if (b.get("texto") or "").strip().casefold() == t:
            return b
    return None


def resolver_accion(db: Session, conv: WhatsappConversacion, m: WhatsappConversacionMensaje, cfg: ConfigWhatsapp
                    ) -> tuple[dict | None, dict | None, WhatsappCampania | None]:
    """(acción, botón, campaña) para un clic. La acción de la campaña tiene prioridad sobre la de la plantilla;
    sin ninguna, AGENTE si el agente está activo para la campaña y NINGUNA si no."""
    original = mensaje_respondido(db, conv, m)
    if original is None or original.plantilla_id is None:
        return None, None, None
    plantilla = db.get(WhatsappPlantilla, original.plantilla_id)
    campania = db.get(WhatsappCampania, original.campania_id) if original.campania_id else None
    boton = _buscar_boton(plantilla.botones if plantilla else [], m.payload_boton, m.texto)
    if boton is None:
        return None, None, campania
    accion = None
    if campania is not None:
        accion = (campania.acciones_botones or {}).get(boton.get("payload") or "")
    accion = accion or boton.get("accion")
    if not accion:
        agente_activo = cfg.agente_global_activo and (campania is None or campania.agente_activo)
        accion = {"tipo": "AGENTE" if agente_activo else "NINGUNA"}
    return dict(accion), boton, campania


def renderizar_texto(db: Session, texto: str, socio_id: int | None) -> str:
    """Reemplaza {{campo}} por los datos del socio del catálogo de variables (vacío si no hay dato)."""
    campos = {c for c in VAR_NOMBRE_RE.findall(texto or "") if c in CAMPOS_SOCIO}
    if not campos:
        return texto
    fila = datos_socios(db, [socio_id], campos).get(socio_id) if socio_id else None

    def valor(mt: re.Match) -> str:
        campo = mt.group(1)
        if campo not in CAMPOS_SOCIO:
            return mt.group(0)
        if fila is None:
            return ""
        return str(CAMPOS_SOCIO[campo][2](fila) or "")

    return re.sub(r"\s{2,}", " ", VAR_NOMBRE_RE.sub(valor, texto)).replace(" ,", ",").strip()


def etiquetar(conv: WhatsappConversacion, accion: dict) -> None:
    etiqueta = (accion.get("etiqueta") or "").strip()
    if etiqueta and etiqueta not in (conv.etiquetas or []):
        conv.etiquetas = [*(conv.etiquetas or []), etiqueta]
