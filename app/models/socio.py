from datetime import date, datetime

from sqlalchemy import Boolean, Date, DateTime, Integer, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


class Socio(Base):
    __tablename__ = "socios"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    nombre_apellido: Mapped[str] = mapped_column(String(200), nullable=False)
    telefono: Mapped[str | None] = mapped_column(String(30))
    email: Mapped[str] = mapped_column(String(200), unique=True, nullable=False, index=True)
    fecha_nacimiento: Mapped[date | None] = mapped_column(Date)
    dni: Mapped[str] = mapped_column(String(20), unique=True, nullable=False, index=True)
    password_hash: Mapped[str | None] = mapped_column(String(200))
    email_verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Saldo cacheado del ledger movimientos_puntos (se actualiza en la misma transacción)
    saldo_puntos: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # WhatsApp: DESCONOCIDO / VALIDO / INVALIDO / BAJA (ver app.models.whatsapp.EstadoSocioWhatsapp)
    whatsapp_estado: Mapped[str] = mapped_column(String(12), nullable=False, default="DESCONOCIDO", server_default="DESCONOCIDO")
    whatsapp_estado_motivo: Mapped[str | None] = mapped_column(String(300))
    whatsapp_estado_actualizado_en: Mapped[datetime | None] = mapped_column(DateTime)
    whatsapp_telefono_normalizado: Mapped[str | None] = mapped_column(String(20), index=True)

    preguntas: Mapped[list["PreguntaPorSocio"]] = relationship(  # noqa: F821
        "PreguntaPorSocio", back_populates="socio", cascade="all, delete-orphan"
    )
    ventas: Mapped[list["RegistroVenta"]] = relationship(  # noqa: F821
        "RegistroVenta", back_populates="socio"
    )
