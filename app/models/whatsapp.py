"""Campañas y mensajes de WhatsApp (WhatsApp Cloud API de Meta)."""
from datetime import datetime

from sqlalchemy import (
    Boolean, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


class EstadoSocioWhatsapp:
    DESCONOCIDO = "DESCONOCIDO"
    VALIDO = "VALIDO"
    INVALIDO = "INVALIDO"
    BAJA = "BAJA"
    TODOS = (DESCONOCIDO, VALIDO, INVALIDO, BAJA)


class EstadoPlantilla:
    BORRADOR = "BORRADOR"
    PENDIENTE = "PENDIENTE"
    APROBADA = "APROBADA"
    RECHAZADA = "RECHAZADA"
    PAUSADA = "PAUSADA"
    DESACTIVADA = "DESACTIVADA"


class EstadoCampania:
    BORRADOR = "BORRADOR"
    PROGRAMADA = "PROGRAMADA"
    EN_CURSO = "EN_CURSO"
    PAUSADA = "PAUSADA"
    FINALIZADA = "FINALIZADA"
    CANCELADA = "CANCELADA"


class TipoCampania:
    CAMPANIA = "CAMPANIA"
    MASIVO = "MASIVO"
    PRUEBA = "PRUEBA"


class EstadoMensaje:
    PENDIENTE = "PENDIENTE"
    ENVIADO = "ENVIADO"
    ENTREGADO = "ENTREGADO"
    LEIDO = "LEIDO"
    FALLIDO = "FALLIDO"
    CANCELADO = "CANCELADO"
    TODOS = (PENDIENTE, ENVIADO, ENTREGADO, LEIDO, FALLIDO, CANCELADO)


class WhatsappConfiguracion(Base):
    """Una sola fila (id = 1). Los secretos se guardan cifrados (Fernet)."""
    __tablename__ = "whatsapp_configuracion"

    id: Mapped[int] = mapped_column(primary_key=True)
    graph_api_version: Mapped[str] = mapped_column(String(10), nullable=False, default="v21.0")
    access_token_cifrado: Mapped[str | None] = mapped_column(Text)
    app_secret_cifrado: Mapped[str | None] = mapped_column(Text)
    webhook_verify_token_cifrado: Mapped[str | None] = mapped_column(Text)
    phone_number_id: Mapped[str | None] = mapped_column(String(40))
    waba_id: Mapped[str | None] = mapped_column(String(40))
    app_id: Mapped[str | None] = mapped_column(String(40))
    idioma_defecto: Mapped[str] = mapped_column(String(10), nullable=False, default="es_AR")
    prefijo_pais: Mapped[str] = mapped_column(String(5), nullable=False, default="549")
    numero_prueba: Mapped[str | None] = mapped_column(String(30))
    tamanio_lote: Mapped[int] = mapped_column(Integer, nullable=False, default=50)
    pausa_lotes_seg: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    palabras_baja: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=lambda: ["BAJA", "STOP"])
    codigos_invalidan: Mapped[list[int]] = mapped_column(JSONB, nullable=False, default=lambda: [131026])
    tarifas: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    activo: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    actualizado_por: Mapped[str | None] = mapped_column(String(200))
    actualizado_en: Mapped[datetime | None] = mapped_column(DateTime)


class WhatsappPlantilla(Base):
    __tablename__ = "whatsapp_plantillas"
    __table_args__ = (UniqueConstraint("nombre_meta", "idioma", name="ux_whatsapp_plantilla_nombre_idioma"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    nombre_meta: Mapped[str] = mapped_column(String(512), nullable=False)
    nombre: Mapped[str] = mapped_column(String(200), nullable=False)
    categoria: Mapped[str] = mapped_column(String(20), nullable=False, default="MARKETING")
    idioma: Mapped[str] = mapped_column(String(10), nullable=False, default="es_AR")
    encabezado: Mapped[str | None] = mapped_column(String(60))
    cuerpo: Mapped[str] = mapped_column(Text, nullable=False)
    pie: Mapped[str | None] = mapped_column(String(60))
    botones: Mapped[list[dict]] = mapped_column(JSONB, nullable=False, default=list)
    # [{n, en: "cuerpo"|"encabezado", origen: "campo"|"texto_fijo", campo, texto, ejemplo, defecto}]
    variables: Mapped[list[dict]] = mapped_column(JSONB, nullable=False, default=list)
    estado: Mapped[str] = mapped_column(String(15), nullable=False, default=EstadoPlantilla.BORRADOR, index=True)
    motivo_rechazo: Mapped[str | None] = mapped_column(String(500))
    meta_template_id: Mapped[str | None] = mapped_column(String(40))
    origen: Mapped[str] = mapped_column(String(10), nullable=False, default="LOCAL")
    archivada: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    creado_por: Mapped[str | None] = mapped_column(String(200))
    creado_en: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
    actualizado_en: Mapped[datetime | None] = mapped_column(DateTime)


class WhatsappCampania(Base):
    __tablename__ = "whatsapp_campanias"

    id: Mapped[int] = mapped_column(primary_key=True)
    nombre: Mapped[str] = mapped_column(String(200), nullable=False)
    descripcion: Mapped[str | None] = mapped_column(Text)
    tipo: Mapped[str] = mapped_column(String(10), nullable=False, default=TipoCampania.CAMPANIA)
    plantilla_id: Mapped[int] = mapped_column(ForeignKey("whatsapp_plantillas.id"), nullable=False, index=True)
    # {tipo, q, incluir_resumen, lugar, desde, hasta, socio_ids, excluidos}
    audiencia: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    valores_fijos: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    estado: Mapped[str] = mapped_column(String(12), nullable=False, default=EstadoCampania.BORRADOR, index=True)
    motivo_estado: Mapped[str | None] = mapped_column(String(300))
    programada_para: Mapped[datetime | None] = mapped_column(DateTime)
    iniciada_en: Mapped[datetime | None] = mapped_column(DateTime)
    finalizada_en: Mapped[datetime | None] = mapped_column(DateTime)
    total_destinatarios: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    excluidos: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    creado_por: Mapped[str | None] = mapped_column(String(200))
    creado_en: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
    actualizado_en: Mapped[datetime | None] = mapped_column(DateTime)

    plantilla: Mapped[WhatsappPlantilla] = relationship()


class WhatsappMensaje(Base):
    __tablename__ = "whatsapp_mensajes"
    __table_args__ = (
        UniqueConstraint("campania_id", "socio_id", name="ux_whatsapp_mensaje_campania_socio"),
        Index("ix_whatsapp_mensajes_campania_estado", "campania_id", "estado"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    campania_id: Mapped[int | None] = mapped_column(ForeignKey("whatsapp_campanias.id", ondelete="CASCADE"))
    socio_id: Mapped[int | None] = mapped_column(ForeignKey("socios.id", ondelete="SET NULL"), index=True)
    telefono: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    plantilla_id: Mapped[int | None] = mapped_column(ForeignKey("whatsapp_plantillas.id"))
    # Parámetros ya resueltos: {"encabezado": [..], "cuerpo": [..]}
    parametros: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    texto: Mapped[str | None] = mapped_column(Text)
    estado: Mapped[str] = mapped_column(String(10), nullable=False, default=EstadoMensaje.PENDIENTE)
    intentos: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    wamid: Mapped[str | None] = mapped_column(String(120), unique=True)
    creado_en: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now(), index=True)
    enviado_en: Mapped[datetime | None] = mapped_column(DateTime)
    entregado_en: Mapped[datetime | None] = mapped_column(DateTime)
    leido_en: Mapped[datetime | None] = mapped_column(DateTime)
    fallido_en: Mapped[datetime | None] = mapped_column(DateTime)
    error_codigo: Mapped[int | None] = mapped_column(Integer)
    error_titulo: Mapped[str | None] = mapped_column(String(200))
    error_detalle: Mapped[str | None] = mapped_column(String(500))
    pricing_categoria: Mapped[str | None] = mapped_column(String(30))
    facturable: Mapped[bool | None] = mapped_column(Boolean)
    respuesta_texto: Mapped[str | None] = mapped_column(Text)
    respuesta_en: Mapped[datetime | None] = mapped_column(DateTime)


class WhatsappEvento(Base):
    """Notificación cruda del webhook (auditoría y reproceso)."""
    __tablename__ = "whatsapp_eventos"

    id: Mapped[int] = mapped_column(primary_key=True)
    tipo: Mapped[str] = mapped_column(String(20), nullable=False)
    wamid: Mapped[str | None] = mapped_column(String(120), index=True)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    recibido_en: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now(), index=True)
    procesado: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    error: Mapped[str | None] = mapped_column(String(500))
