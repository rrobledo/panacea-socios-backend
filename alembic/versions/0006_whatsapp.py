"""campañas y mensajes de WhatsApp (Cloud API de Meta)

Revision ID: 0006
Revises: 0005
Create Date: 2026-11-17 00:00:00.000000
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

from app.services.whatsapp.telefonos import normalizar

revision: str = "0006"
down_revision: Union[str, None] = "0005"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("socios", sa.Column("whatsapp_estado", sa.String(12), nullable=False, server_default="DESCONOCIDO"))
    op.add_column("socios", sa.Column("whatsapp_estado_motivo", sa.String(300), nullable=True))
    op.add_column("socios", sa.Column("whatsapp_estado_actualizado_en", sa.DateTime(), nullable=True))
    op.add_column("socios", sa.Column("whatsapp_telefono_normalizado", sa.String(20), nullable=True))
    op.create_index("ix_socios_whatsapp_telefono_normalizado", "socios", ["whatsapp_telefono_normalizado"])

    op.create_table(
        "whatsapp_configuracion",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("graph_api_version", sa.String(10), nullable=False, server_default="v21.0"),
        sa.Column("access_token_cifrado", sa.Text(), nullable=True),
        sa.Column("app_secret_cifrado", sa.Text(), nullable=True),
        sa.Column("webhook_verify_token_cifrado", sa.Text(), nullable=True),
        sa.Column("phone_number_id", sa.String(40), nullable=True),
        sa.Column("waba_id", sa.String(40), nullable=True),
        sa.Column("app_id", sa.String(40), nullable=True),
        sa.Column("idioma_defecto", sa.String(10), nullable=False, server_default="es_AR"),
        sa.Column("prefijo_pais", sa.String(5), nullable=False, server_default="549"),
        sa.Column("numero_prueba", sa.String(30), nullable=True),
        sa.Column("tamanio_lote", sa.Integer(), nullable=False, server_default="50"),
        sa.Column("pausa_lotes_seg", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("palabras_baja", JSONB(), nullable=False, server_default='["BAJA", "STOP"]'),
        sa.Column("codigos_invalidan", JSONB(), nullable=False, server_default="[131026]"),
        sa.Column("tarifas", JSONB(), nullable=False, server_default="{}"),
        sa.Column("activo", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("actualizado_por", sa.String(200), nullable=True),
        sa.Column("actualizado_en", sa.DateTime(), nullable=True),
    )
    op.create_table(
        "whatsapp_plantillas",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("nombre_meta", sa.String(512), nullable=False),
        sa.Column("nombre", sa.String(200), nullable=False),
        sa.Column("categoria", sa.String(20), nullable=False, server_default="MARKETING"),
        sa.Column("idioma", sa.String(10), nullable=False, server_default="es_AR"),
        sa.Column("encabezado", sa.String(60), nullable=True),
        sa.Column("cuerpo", sa.Text(), nullable=False),
        sa.Column("pie", sa.String(60), nullable=True),
        sa.Column("botones", JSONB(), nullable=False, server_default="[]"),
        sa.Column("variables", JSONB(), nullable=False, server_default="[]"),
        sa.Column("estado", sa.String(15), nullable=False, server_default="BORRADOR"),
        sa.Column("motivo_rechazo", sa.String(500), nullable=True),
        sa.Column("meta_template_id", sa.String(40), nullable=True),
        sa.Column("origen", sa.String(10), nullable=False, server_default="LOCAL"),
        sa.Column("archivada", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("creado_por", sa.String(200), nullable=True),
        sa.Column("creado_en", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("actualizado_en", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("nombre_meta", "idioma", name="ux_whatsapp_plantilla_nombre_idioma"),
    )
    op.create_index("ix_whatsapp_plantillas_estado", "whatsapp_plantillas", ["estado"])
    op.create_table(
        "whatsapp_campanias",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("nombre", sa.String(200), nullable=False),
        sa.Column("descripcion", sa.Text(), nullable=True),
        sa.Column("tipo", sa.String(10), nullable=False, server_default="CAMPANIA"),
        sa.Column("plantilla_id", sa.Integer(), sa.ForeignKey("whatsapp_plantillas.id"), nullable=False),
        sa.Column("audiencia", JSONB(), nullable=False, server_default="{}"),
        sa.Column("valores_fijos", JSONB(), nullable=False, server_default="{}"),
        sa.Column("estado", sa.String(12), nullable=False, server_default="BORRADOR"),
        sa.Column("motivo_estado", sa.String(300), nullable=True),
        sa.Column("programada_para", sa.DateTime(), nullable=True),
        sa.Column("iniciada_en", sa.DateTime(), nullable=True),
        sa.Column("finalizada_en", sa.DateTime(), nullable=True),
        sa.Column("total_destinatarios", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("excluidos", JSONB(), nullable=False, server_default="{}"),
        sa.Column("creado_por", sa.String(200), nullable=True),
        sa.Column("creado_en", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("actualizado_en", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_whatsapp_campanias_plantilla_id", "whatsapp_campanias", ["plantilla_id"])
    op.create_index("ix_whatsapp_campanias_estado", "whatsapp_campanias", ["estado"])
    op.create_table(
        "whatsapp_mensajes",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("campania_id", sa.Integer(), sa.ForeignKey("whatsapp_campanias.id", ondelete="CASCADE"), nullable=True),
        sa.Column("socio_id", sa.Integer(), sa.ForeignKey("socios.id", ondelete="SET NULL"), nullable=True),
        sa.Column("telefono", sa.String(20), nullable=False),
        sa.Column("plantilla_id", sa.Integer(), sa.ForeignKey("whatsapp_plantillas.id"), nullable=True),
        sa.Column("parametros", JSONB(), nullable=False, server_default="{}"),
        sa.Column("texto", sa.Text(), nullable=True),
        sa.Column("estado", sa.String(10), nullable=False, server_default="PENDIENTE"),
        sa.Column("intentos", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("wamid", sa.String(120), nullable=True, unique=True),
        sa.Column("creado_en", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("enviado_en", sa.DateTime(), nullable=True),
        sa.Column("entregado_en", sa.DateTime(), nullable=True),
        sa.Column("leido_en", sa.DateTime(), nullable=True),
        sa.Column("fallido_en", sa.DateTime(), nullable=True),
        sa.Column("error_codigo", sa.Integer(), nullable=True),
        sa.Column("error_titulo", sa.String(200), nullable=True),
        sa.Column("error_detalle", sa.String(500), nullable=True),
        sa.Column("pricing_categoria", sa.String(30), nullable=True),
        sa.Column("facturable", sa.Boolean(), nullable=True),
        sa.Column("respuesta_texto", sa.Text(), nullable=True),
        sa.Column("respuesta_en", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("campania_id", "socio_id", name="ux_whatsapp_mensaje_campania_socio"),
    )
    op.create_index("ix_whatsapp_mensajes_campania_estado", "whatsapp_mensajes", ["campania_id", "estado"])
    op.create_index("ix_whatsapp_mensajes_socio_id", "whatsapp_mensajes", ["socio_id"])
    op.create_index("ix_whatsapp_mensajes_telefono", "whatsapp_mensajes", ["telefono"])
    op.create_index("ix_whatsapp_mensajes_creado_en", "whatsapp_mensajes", ["creado_en"])
    op.create_table(
        "whatsapp_eventos",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tipo", sa.String(20), nullable=False),
        sa.Column("wamid", sa.String(120), nullable=True),
        sa.Column("payload", JSONB(), nullable=False),
        sa.Column("recibido_en", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("procesado", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("error", sa.String(500), nullable=True),
    )
    op.create_index("ix_whatsapp_eventos_wamid", "whatsapp_eventos", ["wamid"])
    op.create_index("ix_whatsapp_eventos_recibido_en", "whatsapp_eventos", ["recibido_en"])

    # Backfill del teléfono normalizado
    conn = op.get_bind()
    filas = conn.execute(sa.text("SELECT id, telefono FROM socios WHERE telefono IS NOT NULL")).all()
    for socio_id, telefono in filas:
        numero = normalizar(telefono)
        if numero:
            conn.execute(sa.text("UPDATE socios SET whatsapp_telefono_normalizado = :n WHERE id = :id"),
                         {"n": numero, "id": socio_id})


def downgrade() -> None:
    op.drop_table("whatsapp_eventos")
    op.drop_table("whatsapp_mensajes")
    op.drop_table("whatsapp_campanias")
    op.drop_table("whatsapp_plantillas")
    op.drop_table("whatsapp_configuracion")
    op.drop_index("ix_socios_whatsapp_telefono_normalizado", table_name="socios")
    op.drop_column("socios", "whatsapp_telefono_normalizado")
    op.drop_column("socios", "whatsapp_estado_actualizado_en")
    op.drop_column("socios", "whatsapp_estado_motivo")
    op.drop_column("socios", "whatsapp_estado")
