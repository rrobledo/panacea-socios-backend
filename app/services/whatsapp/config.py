"""Lectura de la configuración de WhatsApp (fila única) con los secretos descifrados."""
from dataclasses import dataclass, field

from fastapi import status
from sqlalchemy.orm import Session

from app.config import settings
from app.models.whatsapp import WhatsappConfiguracion
from app.services.puntos import error
from app.services.whatsapp.cifrado import descifrar

CONFIG_ID = 1
MAX_LOTE = 500
HORARIO_DEFECTO = {"dias": [1, 2, 3, 4, 5], "desde": "09:00", "hasta": "18:00"}


@dataclass
class ConfigWhatsapp:
    graph_api_version: str = "v21.0"
    access_token: str | None = None
    app_secret: str | None = None
    webhook_verify_token: str | None = None
    phone_number_id: str | None = None
    waba_id: str | None = None
    app_id: str | None = None
    idioma_defecto: str = "es_AR"
    prefijo_pais: str = "549"
    numero_prueba: str | None = None
    tamanio_lote: int = 50
    pausa_lotes_seg: int = 0
    palabras_baja: list[str] = field(default_factory=lambda: ["BAJA", "STOP"])
    codigos_invalidan: list[int] = field(default_factory=lambda: [131026])
    tarifas: dict = field(default_factory=dict)
    activo: bool = False
    ventana_atribucion_horas: int = 72
    cierre_inactividad_horas: int = 48
    agente_global_activo: bool = False
    horario_atencion: dict = field(default_factory=lambda: dict(HORARIO_DEFECTO))
    existe: bool = False

    @property
    def configurado(self) -> bool:
        return bool(self.existe and self.access_token and self.phone_number_id and self.waba_id)


def webhook_url() -> str:
    return f"{settings.base_url.rstrip('/')}/whatsapp/webhook"


def fila(db: Session, bloquear: bool = False) -> WhatsappConfiguracion | None:
    q = db.query(WhatsappConfiguracion).filter(WhatsappConfiguracion.id == CONFIG_ID)
    if bloquear:
        q = q.with_for_update()
    return q.one_or_none()


def obtener_config(db: Session) -> ConfigWhatsapp:
    f = fila(db)
    if f is None:
        return ConfigWhatsapp()
    return ConfigWhatsapp(
        graph_api_version=f.graph_api_version,
        access_token=descifrar(f.access_token_cifrado),
        app_secret=descifrar(f.app_secret_cifrado),
        webhook_verify_token=descifrar(f.webhook_verify_token_cifrado),
        phone_number_id=f.phone_number_id,
        waba_id=f.waba_id,
        app_id=f.app_id,
        idioma_defecto=f.idioma_defecto,
        prefijo_pais=f.prefijo_pais,
        numero_prueba=f.numero_prueba,
        tamanio_lote=f.tamanio_lote,
        pausa_lotes_seg=f.pausa_lotes_seg,
        palabras_baja=list(f.palabras_baja or []),
        codigos_invalidan=[int(c) for c in (f.codigos_invalidan or [])],
        tarifas=dict(f.tarifas or {}),
        activo=f.activo,
        ventana_atribucion_horas=f.ventana_atribucion_horas,
        cierre_inactividad_horas=f.cierre_inactividad_horas,
        agente_global_activo=f.agente_global_activo,
        horario_atencion=dict(f.horario_atencion or HORARIO_DEFECTO),
        existe=True,
    )


def requerir_config_activa(db: Session) -> ConfigWhatsapp:
    cfg = obtener_config(db)
    if not cfg.configurado or not cfg.activo:
        raise error("WHATSAPP_NO_CONFIGURADO",
                    "La integración con WhatsApp no está configurada o está desactivada", status.HTTP_409_CONFLICT)
    return cfg
