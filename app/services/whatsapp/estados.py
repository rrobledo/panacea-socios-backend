"""Reglas sobre el estado de WhatsApp del socio (válido / inválido / baja) según los resultados de Meta."""
from datetime import datetime

from sqlalchemy.orm import Session

from app.models.socio import Socio
from app.models.whatsapp import EstadoSocioWhatsapp
from app.services.whatsapp.telefonos import normalizar

# Errores que nunca invalidan el número (no dependen de él)
NO_INVALIDAN = {131049, 131047, 130429, 131056, 131000, 131016, 2, 4, 80007}
# El usuario frenó los mensajes de marketing desde WhatsApp
CODIGO_OPT_OUT_MARKETING = 131050


def ahora() -> datetime:
    return datetime.utcnow()


def _cambiar(socio: Socio, estado: str, motivo: str | None) -> bool:
    if socio.whatsapp_estado == estado and socio.whatsapp_estado_motivo == motivo:
        return False
    socio.whatsapp_estado = estado
    socio.whatsapp_estado_motivo = (motivo or "")[:300] or None
    socio.whatsapp_estado_actualizado_en = ahora()
    return True


def cambiar(socio: Socio, estado: str, motivo: str | None) -> bool:
    """Cambio manual del estado (revisión de un admin)."""
    return _cambiar(socio, estado, motivo)


def marcar_valido(db: Session, socio_id: int | None) -> None:
    if not socio_id:
        return
    socio = db.get(Socio, socio_id)
    if socio and socio.whatsapp_estado in (EstadoSocioWhatsapp.DESCONOCIDO, EstadoSocioWhatsapp.INVALIDO):
        _cambiar(socio, EstadoSocioWhatsapp.VALIDO, "Mensaje entregado")


def aplicar_error(db: Session, socio_id: int | None, codigo: int | None, titulo: str | None,
                  codigos_invalidan: list[int]) -> str | None:
    """Aplica la regla del código de error al socio. Devuelve el nuevo estado si cambió."""
    if not socio_id or codigo is None:
        return None
    socio = db.get(Socio, socio_id)
    if socio is None:
        return None
    if codigo == CODIGO_OPT_OUT_MARKETING:
        if _cambiar(socio, EstadoSocioWhatsapp.BAJA, f"{codigo} {titulo or 'El usuario frenó los mensajes de marketing'}"):
            return EstadoSocioWhatsapp.BAJA
        return None
    if codigo in NO_INVALIDAN or codigo not in set(codigos_invalidan):
        return None
    if socio.whatsapp_estado == EstadoSocioWhatsapp.BAJA:
        return None
    if _cambiar(socio, EstadoSocioWhatsapp.INVALIDO, f"{codigo} {titulo or ''}".strip()):
        return EstadoSocioWhatsapp.INVALIDO
    return None


def marcar_baja(db: Session, socio: Socio, motivo: str) -> None:
    _cambiar(socio, EstadoSocioWhatsapp.BAJA, motivo)


def al_cambiar_telefono(socio: Socio, prefijo: str = "549") -> None:
    """Recalcula el número normalizado; si el socio estaba INVALIDO vuelve a DESCONOCIDO."""
    socio.whatsapp_telefono_normalizado = normalizar(socio.telefono, prefijo)
    if socio.whatsapp_estado == EstadoSocioWhatsapp.INVALIDO:
        _cambiar(socio, EstadoSocioWhatsapp.DESCONOCIDO, "Teléfono actualizado")
