"""conversaciones de WhatsApp, agente con IA y respuestas por botón

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-03 00:00:00.000000
"""
import json
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0007"
down_revision: Union[str, None] = "0006"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

PROMPT_DEFECTO = (
    "Sos el asistente de Panacea por WhatsApp. Respondé con amabilidad y en pocas líneas las consultas de los "
    "socios sobre el club de beneficios, los puntos y las promociones."
)
HORARIO_DEFECTO = {"dias": [1, 2, 3, 4, 5], "desde": "09:00", "hasta": "18:00"}


def upgrade() -> None:
    op.create_table(
        "whatsapp_agentes",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("nombre", sa.String(200), nullable=False),
        sa.Column("prompt_sistema", sa.Text(), nullable=False, server_default=""),
        sa.Column("faq", JSONB(), nullable=False, server_default="[]"),
        sa.Column("reglas_derivacion", JSONB(), nullable=False, server_default="[]"),
        sa.Column("max_respuestas", sa.Integer(), nullable=False, server_default="5"),
        sa.Column("modelo", sa.String(60), nullable=False, server_default="claude-opus-5-5"),
        sa.Column("mensaje_derivacion", sa.Text(), nullable=True),
        sa.Column("activo", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("por_defecto", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("creado_por", sa.String(200), nullable=True),
        sa.Column("creado_en", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("actualizado_en", sa.DateTime(), nullable=True),
    )
    op.create_index("ux_whatsapp_agente_por_defecto", "whatsapp_agentes", ["por_defecto"], unique=True,
                    postgresql_where=sa.text("por_defecto"))

    op.create_table(
        "whatsapp_conversaciones",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("telefono", sa.String(20), nullable=False),
        sa.Column("socio_id", sa.Integer(), sa.ForeignKey("socios.id", ondelete="SET NULL"), nullable=True),
        sa.Column("direccion", sa.String(10), nullable=False),
        sa.Column("campania_id", sa.Integer(), sa.ForeignKey("whatsapp_campanias.id", ondelete="SET NULL"), nullable=True),
        sa.Column("mensaje_origen_id", sa.Integer(), sa.ForeignKey("whatsapp_mensajes.id", ondelete="SET NULL"), nullable=True),
        sa.Column("agente_id", sa.Integer(), sa.ForeignKey("whatsapp_agentes.id", ondelete="SET NULL"), nullable=True),
        sa.Column("estado", sa.String(20), nullable=False, server_default="ABIERTA"),
        sa.Column("responsable", sa.String(10), nullable=False, server_default="AGENTE"),
        sa.Column("asignado_a", sa.Integer(), sa.ForeignKey("socios.id", ondelete="SET NULL"), nullable=True),
        sa.Column("etiquetas", JSONB(), nullable=False, server_default="[]"),
        sa.Column("motivo_derivacion", sa.String(300), nullable=True),
        sa.Column("derivada_en", sa.DateTime(), nullable=True),
        sa.Column("primera_respuesta_humana_en", sa.DateTime(), nullable=True),
        sa.Column("respuestas_agente", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("no_leidos", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("ultimo_entrante_en", sa.DateTime(), nullable=True),
        sa.Column("ultimo_mensaje_en", sa.DateTime(), nullable=True),
        sa.Column("abierta_en", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("cerrada_en", sa.DateTime(), nullable=True),
        sa.Column("motivo_cierre", sa.String(20), nullable=True),
    )
    op.create_index("ux_whatsapp_conversacion_viva", "whatsapp_conversaciones", ["telefono"], unique=True,
                    postgresql_where=sa.text("estado <> 'CERRADA'"))
    op.create_index("ix_whatsapp_conversaciones_listado", "whatsapp_conversaciones",
                    ["direccion", "estado", "ultimo_mensaje_en"])
    op.create_index("ix_whatsapp_conversaciones_socio_id", "whatsapp_conversaciones", ["socio_id"])
    op.create_index("ix_whatsapp_conversaciones_campania_id", "whatsapp_conversaciones", ["campania_id"])

    op.create_table(
        "whatsapp_conversacion_mensajes",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("conversacion_id", sa.Integer(),
                  sa.ForeignKey("whatsapp_conversaciones.id", ondelete="CASCADE"), nullable=False),
        sa.Column("direccion", sa.String(10), nullable=False),
        sa.Column("autor", sa.String(10), nullable=False),
        sa.Column("usuario_id", sa.Integer(), sa.ForeignKey("socios.id", ondelete="SET NULL"), nullable=True),
        sa.Column("tipo", sa.String(15), nullable=False, server_default="texto"),
        sa.Column("texto", sa.Text(), nullable=True),
        sa.Column("payload_boton", sa.String(100), nullable=True),
        sa.Column("contexto_wamid", sa.String(120), nullable=True),
        sa.Column("media", JSONB(), nullable=True),
        sa.Column("wamid", sa.String(120), nullable=True, unique=True),
        sa.Column("estado", sa.String(10), nullable=True),
        sa.Column("error_codigo", sa.Integer(), nullable=True),
        sa.Column("whatsapp_mensaje_id", sa.Integer(),
                  sa.ForeignKey("whatsapp_mensajes.id", ondelete="SET NULL"), nullable=True),
        sa.Column("agente_meta", JSONB(), nullable=True),
        sa.Column("creado_en", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_whatsapp_conv_mensajes_conv", "whatsapp_conversacion_mensajes", ["conversacion_id", "id"])
    op.create_index("ix_whatsapp_conversacion_mensajes_whatsapp_mensaje_id", "whatsapp_conversacion_mensajes",
                    ["whatsapp_mensaje_id"])

    op.add_column("whatsapp_campanias", sa.Column(
        "agente_id", sa.Integer(), sa.ForeignKey("whatsapp_agentes.id", ondelete="SET NULL"), nullable=True))
    op.add_column("whatsapp_campanias", sa.Column("contexto_agente", sa.Text(), nullable=True))
    op.add_column("whatsapp_campanias", sa.Column("acciones_botones", JSONB(), nullable=False, server_default="{}"))
    op.add_column("whatsapp_campanias", sa.Column("agente_activo", sa.Boolean(), nullable=False, server_default=sa.true()))

    op.add_column("whatsapp_configuracion", sa.Column("ventana_atribucion_horas", sa.Integer(), nullable=False, server_default="72"))
    op.add_column("whatsapp_configuracion", sa.Column("cierre_inactividad_horas", sa.Integer(), nullable=False, server_default="48"))
    op.add_column("whatsapp_configuracion", sa.Column("agente_global_activo", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("whatsapp_configuracion", sa.Column(
        "horario_atencion", JSONB(), nullable=False, server_default=json.dumps(HORARIO_DEFECTO)))

    conn = op.get_bind()

    # Perfil de agente por defecto (el agente queda apagado en la configuración hasta que se active)
    conn.execute(sa.text(
        "INSERT INTO whatsapp_agentes (nombre, prompt_sistema, por_defecto, activo) VALUES (:n, :p, true, true)"
    ), {"n": "Asistente general", "p": PROMPT_DEFECTO})

    # payload estable por botón QUICK_REPLY (btn_<posición>)
    for pid, botones in conn.execute(sa.text("SELECT id, botones FROM whatsapp_plantillas")).fetchall():
        nuevos = []
        for i, b in enumerate(botones or []):
            b = dict(b)
            if b.get("tipo") == "QUICK_REPLY" and not b.get("payload"):
                b["payload"] = f"btn_{i + 1}"
            nuevos.append(b)
        if nuevos != (botones or []):
            conn.execute(sa.text("UPDATE whatsapp_plantillas SET botones = CAST(:b AS jsonb) WHERE id = :id"),
                         {"b": json.dumps(nuevos), "id": pid})

    # Historial: una conversación cerrada por cada mensaje de campaña que tuvo respuesta
    conn.execute(sa.text("""
        CREATE TEMP TABLE _conv_backfill ON COMMIT DROP AS
        SELECT m.id AS mensaje_id, nextval(pg_get_serial_sequence('whatsapp_conversaciones', 'id')) AS conv_id,
               m.telefono, m.socio_id, m.campania_id, m.texto, m.enviado_en, m.creado_en,
               m.respuesta_texto, m.respuesta_en
        FROM whatsapp_mensajes m
        WHERE m.respuesta_texto IS NOT NULL AND m.wamid IS NOT NULL
    """))
    conn.execute(sa.text("""
        INSERT INTO whatsapp_conversaciones
            (id, telefono, socio_id, direccion, campania_id, mensaje_origen_id, estado, responsable,
             ultimo_entrante_en, ultimo_mensaje_en, abierta_en, cerrada_en, motivo_cierre)
        SELECT conv_id, telefono, socio_id, 'OUTBOUND', campania_id, mensaje_id, 'CERRADA', 'AGENTE',
               respuesta_en, respuesta_en, COALESCE(enviado_en, creado_en), COALESCE(respuesta_en, now()), 'HISTORICO'
        FROM _conv_backfill
    """))
    conn.execute(sa.text("""
        INSERT INTO whatsapp_conversacion_mensajes
            (conversacion_id, direccion, autor, tipo, texto, whatsapp_mensaje_id, creado_en)
        SELECT conv_id, 'SALIENTE', 'CAMPANIA', 'plantilla', texto, mensaje_id, COALESCE(enviado_en, creado_en)
        FROM _conv_backfill
    """))
    conn.execute(sa.text("""
        INSERT INTO whatsapp_conversacion_mensajes (conversacion_id, direccion, autor, tipo, texto, creado_en)
        SELECT conv_id, 'ENTRANTE', 'SOCIO', 'texto', respuesta_texto, COALESCE(respuesta_en, now())
        FROM _conv_backfill
    """))


def downgrade() -> None:
    op.drop_column("whatsapp_configuracion", "horario_atencion")
    op.drop_column("whatsapp_configuracion", "agente_global_activo")
    op.drop_column("whatsapp_configuracion", "cierre_inactividad_horas")
    op.drop_column("whatsapp_configuracion", "ventana_atribucion_horas")
    op.drop_column("whatsapp_campanias", "agente_activo")
    op.drop_column("whatsapp_campanias", "acciones_botones")
    op.drop_column("whatsapp_campanias", "contexto_agente")
    op.drop_column("whatsapp_campanias", "agente_id")
    op.drop_table("whatsapp_conversacion_mensajes")
    op.drop_table("whatsapp_conversaciones")
    op.drop_table("whatsapp_agentes")
    conn = op.get_bind()
    for pid, botones in conn.execute(sa.text("SELECT id, botones FROM whatsapp_plantillas")).fetchall():
        limpios = [{k: v for k, v in dict(b).items() if k not in ("payload", "accion")} for b in botones or []]
        conn.execute(sa.text("UPDATE whatsapp_plantillas SET botones = CAST(:b AS jsonb) WHERE id = :id"),
                     {"b": json.dumps(limpios), "id": pid})
