"""Consultas de socios compartidas por los reportes y las audiencias de campañas de WhatsApp."""
from datetime import date

from sqlalchemy import text
from sqlalchemy.orm import Session

# Sucursal principal de un socio (alias `s`): donde registró más compras; empate → la de compra más reciente.
LUGAR_PRINCIPAL = """(
    SELECT min(trim(rv.lugar)) FROM registro_ventas rv
    WHERE rv.socio_id = s.id AND trim(coalesce(rv.lugar, '')) <> ''
    GROUP BY unaccent(lower(trim(rv.lugar)))
    ORDER BY count(*) DESC, max(rv.fecha) DESC
    LIMIT 1
)"""


def filtro_lugar(columna: str) -> str:
    """Filtro opcional por sucursal sobre una columna de texto (parámetro :lugar)."""
    return f"(CAST(:lugar AS text) IS NULL OR unaccent(lower(trim({columna}))) = unaccent(lower(trim(CAST(:lugar AS text)))))"


def lugar(valor: str | None) -> str | None:
    return valor.strip() or None if valor else None


def patron_like(q_normalizado: str) -> str:
    return "%" + q_normalizado.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


# ── Cumpleaños ────────────────────────────────────────────────────────────────

CUMPLEANIOS_SQL = text(f"""
    SELECT * FROM (
    WITH dias AS (
        SELECT d::date AS dia
        FROM generate_series(CAST(:desde AS date), CAST(:hasta AS date), INTERVAL '1 day') AS d
    )
    SELECT dias.dia AS fecha_cumple, s.id AS socio_id, s.nombre_apellido, s.dni, s.telefono, s.email, s.fecha_nacimiento,
           {LUGAR_PRINCIPAL} AS lugar_principal
    FROM dias
        JOIN socios s ON s.fecha_nacimiento IS NOT NULL AND (
            (EXTRACT(MONTH FROM s.fecha_nacimiento) = EXTRACT(MONTH FROM dias.dia)
             AND EXTRACT(DAY FROM s.fecha_nacimiento) = EXTRACT(DAY FROM dias.dia))
            OR (EXTRACT(MONTH FROM s.fecha_nacimiento) = 2 AND EXTRACT(DAY FROM s.fecha_nacimiento) = 29
                AND EXTRACT(MONTH FROM dias.dia) = 2 AND EXTRACT(DAY FROM dias.dia) = 28
                AND EXTRACT(DAY FROM make_date(EXTRACT(YEAR FROM dias.dia)::int, 3, 1) - INTERVAL '1 day') = 28)
        )
    ) t
    WHERE {filtro_lugar("t.lugar_principal")}
    ORDER BY fecha_cumple, nombre_apellido
""")


def cumpleanios(db: Session, desde: date, hasta: date, lugar_: str | None):
    return db.execute(CUMPLEANIOS_SQL, {"desde": desde, "hasta": hasta, "lugar": lugar(lugar_)}).mappings().all()


# ── Socios por preferencia ────────────────────────────────────────────────────

_COINCIDE = "EXISTS (SELECT 1 FROM jsonb_array_elements_text(p.{col}) x WHERE unaccent(lower(x)) LIKE :patron)"

_PREFERENCIA_SQL = f"""
    SELECT * FROM (
        SELECT s.id AS socio_id, s.nombre_apellido, s.dni, s.telefono, s.email,
               p.etiquetas, p.productos_favoritos, p.categorias_favoritas, p.resumen,
               p.generado_en AS perfil_generado_en,
               {LUGAR_PRINCIPAL} AS lugar_principal,
               GREATEST(
                   CASE WHEN {_COINCIDE.format(col="etiquetas")} THEN 4 ELSE 0 END,
                   CASE WHEN {_COINCIDE.format(col="productos_favoritos")} THEN 3 ELSE 0 END,
                   CASE WHEN {_COINCIDE.format(col="categorias_favoritas")} THEN 2 ELSE 0 END,
                   CASE WHEN :incluir_resumen AND unaccent(lower(p.resumen)) LIKE :patron THEN 1 ELSE 0 END
               ) AS relevancia
        FROM perfiles_socio p
            JOIN socios s ON s.id = p.socio_id
    ) t
    WHERE relevancia > 0 AND {filtro_lugar("t.lugar_principal")}
    ORDER BY relevancia DESC, nombre_apellido, socio_id
"""

SOCIOS_POR_PREFERENCIA_SQL = text(_PREFERENCIA_SQL + "\n    OFFSET :skip LIMIT :limit")
SOCIOS_POR_PREFERENCIA_TODOS_SQL = text(_PREFERENCIA_SQL)


def socios_por_preferencia(db: Session, q_normalizado: str, incluir_resumen: bool, lugar_: str | None,
                           skip: int | None = None, limit: int | None = None):
    params = {"patron": patron_like(q_normalizado), "incluir_resumen": incluir_resumen, "lugar": lugar(lugar_)}
    if limit is None:
        return db.execute(SOCIOS_POR_PREFERENCIA_TODOS_SQL, params).mappings().all()
    return db.execute(SOCIOS_POR_PREFERENCIA_SQL, {**params, "skip": skip or 0, "limit": limit}).mappings().all()
