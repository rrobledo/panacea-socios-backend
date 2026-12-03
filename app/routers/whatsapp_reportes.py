"""Historial de mensajes, tablero de campañas, socios no contactables y estado de WhatsApp del socio."""
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.auth import passport
from app.database import get_db
from app.models.socio import Socio
from app.models.whatsapp import EstadoMensaje
from app.schemas.whatsapp import EstadoSocioRequest, _utc
from app.services import audiencias as aud
from app.services.puntos import error
from app.services.whatsapp import metricas
from app.services.whatsapp.config import obtener_config
from app.services.whatsapp.estados import cambiar

router = APIRouter(prefix="/whatsapp", tags=["WhatsApp · Reportes"])

_TZ = ZoneInfo("America/Argentina/Cordoba")
# Los timestamps se guardan en UTC naive; Argentina es UTC-3 todo el año
_LOCAL = "({col} - INTERVAL '3 hours')"


def _rango(desde: date | None, hasta: date | None) -> tuple[date, date]:
    hoy = datetime.now(_TZ).date()
    hasta = hasta or hoy
    desde = desde or (hasta - timedelta(days=29))
    if hasta < desde:
        raise error("RANGO_INVALIDO", "'hasta' debe ser igual o posterior a 'desde'", status.HTTP_422_UNPROCESSABLE_ENTITY)
    return desde, hasta


# ── Historial de mensajes ─────────────────────────────────────────────────────

def consultar_mensajes(db: Session, socio_id: int | None = None, campania_id: int | None = None,
                       estado: str | None = None, error_codigo: int | None = None,
                       desde: date | None = None, hasta: date | None = None, q: str | None = None,
                       skip: int = 0, limit: int = 100) -> dict:
    filtros, params = ["TRUE"], {"skip": skip, "limit": limit}
    if socio_id is not None:
        filtros.append("m.socio_id = :socio_id")
        params["socio_id"] = socio_id
    if campania_id is not None:
        filtros.append("m.campania_id = :campania_id")
        params["campania_id"] = campania_id
    if estado:
        filtros.append("m.estado = :estado")
        params["estado"] = estado
    if error_codigo is not None:
        filtros.append("m.error_codigo = :error_codigo")
        params["error_codigo"] = error_codigo
    if desde:
        filtros.append(f"{_LOCAL.format(col='m.creado_en')}::date >= :desde")
        params["desde"] = desde
    if hasta:
        filtros.append(f"{_LOCAL.format(col='m.creado_en')}::date <= :hasta")
        params["hasta"] = hasta
    if q and q.strip():
        filtros.append("(unaccent(lower(s.nombre_apellido)) LIKE unaccent(lower(:q)) OR m.telefono LIKE :q OR s.dni LIKE :q)")
        params["q"] = f"%{q.strip()}%"
    where = " AND ".join(filtros)
    base = f"""
        FROM whatsapp_mensajes m
            LEFT JOIN socios s ON s.id = m.socio_id
            LEFT JOIN whatsapp_campanias c ON c.id = m.campania_id
        WHERE {where}
    """
    total = db.execute(text(f"SELECT count(*) {base}"), params).scalar()
    filas = db.execute(text(f"""
        SELECT m.id, m.campania_id, c.nombre AS campania_nombre, c.tipo AS campania_tipo, m.socio_id,
               s.nombre_apellido AS socio_nombre, s.dni AS socio_dni, m.telefono, m.estado, m.intentos, m.wamid, m.texto,
               m.creado_en, m.enviado_en, m.entregado_en, m.leido_en, m.fallido_en,
               m.error_codigo, m.error_titulo, m.error_detalle, m.pricing_categoria, m.facturable,
               m.respuesta_texto, m.respuesta_en
        {base}
        ORDER BY m.creado_en DESC, m.id DESC
        OFFSET :skip LIMIT :limit
    """), params).mappings().all()
    fechas = ("creado_en", "enviado_en", "entregado_en", "leido_en", "fallido_en", "respuesta_en")
    items = [{k: (_utc(v) if k in fechas else v) for k, v in f.items()} for f in filas]
    return {"total": total, "items": items}


@router.get("/mensajes", summary="Historial de mensajes de WhatsApp")
def mensajes(
    socio_id: int | None = None,
    campania_id: int | None = None,
    estado: str | None = None,
    error_codigo: int | None = None,
    desde: date | None = None,
    hasta: date | None = None,
    q: str | None = Query(None, max_length=100, description="Nombre, DNI o teléfono"),
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
    db: Session = Depends(get_db),
    _: Socio = passport.authenticate("jwt"),
):
    """Mensajes (campañas, masivos y pruebas), más recientes primero. Fechas en hora de Argentina."""
    return consultar_mensajes(db, socio_id, campania_id, estado, error_codigo, desde, hasta, q, skip, limit)


# ── Tablero ───────────────────────────────────────────────────────────────────

@router.get("/reportes/resumen", summary="Tablero de campañas y mensajes")
def resumen(
    desde: date | None = None,
    hasta: date | None = None,
    db: Session = Depends(get_db),
    _: Socio = passport.authenticate("jwt"),
):
    """Totales, tasas, campañas por estado, serie diaria, top campañas por lectura, top errores y costos
    del período (por defecto, los últimos 30 días)."""
    desde, hasta = _rango(desde, hasta)
    params = {"desde": desde, "hasta": hasta}
    en_rango = f"{_LOCAL.format(col='m.creado_en')}::date BETWEEN :desde AND :hasta"

    por_estado = {e: 0 for e in EstadoMensaje.TODOS}
    for estado, n in db.execute(text(f"SELECT m.estado, count(*) FROM whatsapp_mensajes m WHERE {en_rango} GROUP BY 1"), params):
        por_estado[estado] = n

    campanias = {r[0]: r[1] for r in db.execute(text(f"""
        SELECT estado, count(*) FROM whatsapp_campanias
        WHERE {_LOCAL.format(col='creado_en')}::date BETWEEN :desde AND :hasta AND tipo <> 'PRUEBA' GROUP BY 1
    """), params)}

    serie_filas = db.execute(text(f"""
        SELECT {_LOCAL.format(col='m.creado_en')}::date AS dia,
               count(*) FILTER (WHERE m.estado IN ('ENVIADO', 'ENTREGADO', 'LEIDO')) AS enviados,
               count(*) FILTER (WHERE m.estado IN ('ENTREGADO', 'LEIDO')) AS entregados,
               count(*) FILTER (WHERE m.estado = 'LEIDO') AS leidos,
               count(*) FILTER (WHERE m.estado = 'FALLIDO') AS fallidos
        FROM whatsapp_mensajes m WHERE {en_rango} GROUP BY 1 ORDER BY 1
    """), params).mappings().all()
    por_dia = {f["dia"]: dict(f) for f in serie_filas}
    serie = []
    d = desde
    while d <= hasta:
        f = por_dia.get(d) or {}
        serie.append({"dia": d, **{k: f.get(k, 0) for k in ("enviados", "entregados", "leidos", "fallidos")}})
        d += timedelta(days=1)

    top_campanias = [dict(f) for f in db.execute(text(f"""
        SELECT c.id, c.nombre, c.tipo,
               count(*) FILTER (WHERE m.estado IN ('ENTREGADO', 'LEIDO')) AS entregados,
               count(*) FILTER (WHERE m.estado = 'LEIDO') AS leidos,
               round(100.0 * count(*) FILTER (WHERE m.estado = 'LEIDO')
                     / NULLIF(count(*) FILTER (WHERE m.estado IN ('ENTREGADO', 'LEIDO')), 0), 1) AS tasa_lectura
        FROM whatsapp_mensajes m JOIN whatsapp_campanias c ON c.id = m.campania_id
        WHERE {en_rango}
        GROUP BY c.id, c.nombre, c.tipo
        HAVING count(*) FILTER (WHERE m.estado IN ('ENTREGADO', 'LEIDO')) > 0
        ORDER BY tasa_lectura DESC, entregados DESC LIMIT 5
    """), params).mappings()]
    for t in top_campanias:
        t["tasa_lectura"] = float(t["tasa_lectura"]) if t["tasa_lectura"] is not None else None

    top_errores = [dict(f) for f in db.execute(text(f"""
        SELECT m.error_codigo AS codigo, max(m.error_titulo) AS titulo, count(*) AS cantidad
        FROM whatsapp_mensajes m WHERE {en_rango} AND m.estado = 'FALLIDO' AND m.error_codigo IS NOT NULL
        GROUP BY m.error_codigo ORDER BY cantidad DESC LIMIT 5
    """), params).mappings()]

    cfg = obtener_config(db)
    tarifas = cfg.tarifas or {}
    costos = []
    for cat, n in db.execute(text(f"""
        SELECT lower(m.pricing_categoria), count(*) FROM whatsapp_mensajes m
        WHERE {en_rango} AND m.facturable IS TRUE AND m.pricing_categoria IS NOT NULL GROUP BY 1 ORDER BY 2 DESC
    """), params):
        tarifa = tarifas.get(cat)
        costos.append({"categoria": cat, "facturables": n, "tarifa": tarifa,
                       "costo": round(float(tarifa) * n, 2) if tarifa is not None else None})
    total_costo = sum(c["costo"] for c in costos if c["costo"] is not None) if any(c["costo"] is not None for c in costos) else None

    return {
        "desde": desde, "hasta": hasta,
        "metricas": metricas.resumen(por_estado),
        "campanias_por_estado": campanias,
        "serie": serie,
        "top_campanias": top_campanias,
        "top_errores": top_errores,
        "costos": {"items": costos, "total": round(total_costo, 2) if total_costo is not None else None,
                   "moneda": tarifas.get("moneda") or "USD"},
    }


# ── Socios no contactables ────────────────────────────────────────────────────

_MOTIVO_SQL = """CASE
    WHEN s.whatsapp_estado = 'BAJA' THEN 'BAJA'
    WHEN s.whatsapp_estado = 'INVALIDO' THEN 'INVALIDO'
    WHEN trim(coalesce(s.telefono, '')) = '' THEN 'SIN_TELEFONO'
    WHEN s.whatsapp_telefono_normalizado IS NULL THEN 'TELEFONO_INVALIDO'
END"""


@router.get("/reportes/socios-no-contactables", summary="Socios con número inválido, dados de baja o sin teléfono")
def no_contactables(
    motivo: str | None = Query(None, pattern="^(INVALIDO|BAJA|SIN_TELEFONO|TELEFONO_INVALIDO)$"),
    lugar: str | None = Query(None, max_length=200),
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
    db: Session = Depends(get_db),
    _: Socio = passport.authenticate("jwt"),
):
    """Socios a los que no se les puede enviar WhatsApp, con su motivo, fecha y último error.
    Con `lugar`, solo los de esa sucursal principal."""
    params = {"motivo": motivo, "lugar": aud.lugar(lugar), "skip": skip, "limit": limit}
    sql_base = f"""
        SELECT * FROM (
            SELECT s.id AS socio_id, s.nombre_apellido, s.dni, s.telefono, s.email,
                   s.whatsapp_estado, s.whatsapp_estado_motivo, s.whatsapp_estado_actualizado_en,
                   {_MOTIVO_SQL} AS motivo,
                   {aud.LUGAR_PRINCIPAL if lugar else 'NULL::text'} AS lugar_principal,
                   (SELECT concat(m.error_codigo, ' ', m.error_titulo) FROM whatsapp_mensajes m
                    WHERE m.socio_id = s.id AND m.estado = 'FALLIDO' ORDER BY m.fallido_en DESC NULLS LAST, m.id DESC LIMIT 1) AS ultimo_error
            FROM socios s
            WHERE s.whatsapp_estado IN ('BAJA', 'INVALIDO') OR s.whatsapp_telefono_normalizado IS NULL
        ) t
        WHERE (CAST(:motivo AS text) IS NULL OR t.motivo = :motivo) AND {aud.filtro_lugar('t.lugar_principal')}
    """
    total = db.execute(text(f"SELECT count(*) FROM ({sql_base}) x"), params).scalar()
    conteo = {r[0]: r[1] for r in db.execute(text(f"SELECT motivo, count(*) FROM ({sql_base}) x GROUP BY 1"), params)}
    filas = db.execute(text(f"{sql_base} ORDER BY t.whatsapp_estado_actualizado_en DESC NULLS LAST, t.nombre_apellido OFFSET :skip LIMIT :limit"),
                       params).mappings().all()
    items = [{**f, "whatsapp_estado_actualizado_en": _utc(f["whatsapp_estado_actualizado_en"])} for f in filas]
    return {"total": total, "por_motivo": conteo, "items": items}


# ── Estado de WhatsApp del socio ──────────────────────────────────────────────

@router.put("/socios/{socio_id}/estado", summary="Cambiar el estado de WhatsApp de un socio")
def cambiar_estado_socio(socio_id: int, body: EstadoSocioRequest, db: Session = Depends(get_db),
                         usuario: Socio = passport.authenticate("jwt")):
    """Revisión manual (p. ej. restablecer a DESCONOCIDO tras corregir el número). El motivo es obligatorio."""
    socio = db.get(Socio, socio_id)
    if socio is None:
        raise error("SOCIO_NO_ENCONTRADO", "Socio no encontrado", status.HTTP_404_NOT_FOUND)
    cambiar(socio, body.estado, f"{body.motivo.strip()} ({usuario.email})")
    db.commit()
    return {"socio_id": socio.id, "whatsapp_estado": socio.whatsapp_estado,
            "whatsapp_estado_motivo": socio.whatsapp_estado_motivo,
            "whatsapp_estado_actualizado_en": _utc(socio.whatsapp_estado_actualizado_en)}


# ── Atención humana ───────────────────────────────────────────────────────────

@router.get("/reportes/atencion", summary="Atención humana: derivaciones y tiempos de respuesta")
def atencion(
    desde: date | None = None,
    hasta: date | None = None,
    db: Session = Depends(get_db),
    _: Socio = passport.authenticate("jwt"),
):
    """Conversaciones derivadas a una persona en el rango (por fecha de derivación, hora de Argentina):
    cuántas respondió una persona, mediana y percentil 90 del tiempo hasta la primera respuesta, pendientes
    actuales, derivaciones por día y por campaña, y tokens del agente por campaña."""
    desde, hasta = _rango(desde, hasta)
    dia = _LOCAL.format(col="c.derivada_en") + "::date"
    params = {"desde": desde, "hasta": hasta}
    base = f"FROM whatsapp_conversaciones c WHERE c.derivada_en IS NOT NULL AND {dia} BETWEEN :desde AND :hasta"
    tot = db.execute(text(f"""
        SELECT count(*) AS derivadas,
               count(*) FILTER (WHERE c.primera_respuesta_humana_en IS NOT NULL) AS respondidas,
               count(*) FILTER (WHERE c.estado = 'PENDIENTE_HUMANO') AS pendientes,
               percentile_cont(0.5) WITHIN GROUP (ORDER BY EXTRACT(EPOCH FROM c.primera_respuesta_humana_en - c.derivada_en))
                   FILTER (WHERE c.primera_respuesta_humana_en IS NOT NULL) AS mediana_seg,
               percentile_cont(0.9) WITHIN GROUP (ORDER BY EXTRACT(EPOCH FROM c.primera_respuesta_humana_en - c.derivada_en))
                   FILTER (WHERE c.primera_respuesta_humana_en IS NOT NULL) AS p90_seg
        {base}
    """), params).mappings().one()
    por_dia = db.execute(text(f"""
        SELECT {dia} AS dia, count(*) AS derivadas,
               count(*) FILTER (WHERE c.primera_respuesta_humana_en IS NOT NULL) AS respondidas,
               count(*) FILTER (WHERE c.estado = 'PENDIENTE_HUMANO') AS pendientes
        {base} GROUP BY 1 ORDER BY 1
    """), params).mappings().all()
    por_campania = db.execute(text(f"""
        SELECT c.campania_id, cp.nombre, count(*) AS derivadas,
               count(*) FILTER (WHERE c.estado = 'PENDIENTE_HUMANO') AS pendientes
        FROM whatsapp_conversaciones c LEFT JOIN whatsapp_campanias cp ON cp.id = c.campania_id
        WHERE c.derivada_en IS NOT NULL AND {dia} BETWEEN :desde AND :hasta
        GROUP BY c.campania_id, cp.nombre ORDER BY derivadas DESC
    """), params).mappings().all()
    tokens = db.execute(text(f"""
        SELECT c.campania_id, cp.nombre, count(*) AS respuestas,
               COALESCE(sum((m.agente_meta->>'tokens_entrada')::int), 0) AS tokens_entrada,
               COALESCE(sum((m.agente_meta->>'tokens_salida')::int), 0) AS tokens_salida
        FROM whatsapp_conversacion_mensajes m
        JOIN whatsapp_conversaciones c ON c.id = m.conversacion_id
        LEFT JOIN whatsapp_campanias cp ON cp.id = c.campania_id
        WHERE m.autor = 'AGENTE' AND m.agente_meta ? 'tokens_entrada'
          AND {_LOCAL.format(col='m.creado_en')}::date BETWEEN :desde AND :hasta
        GROUP BY c.campania_id, cp.nombre ORDER BY respuestas DESC
    """), params).mappings().all()
    pendientes_ahora = db.execute(text(
        "SELECT count(*) FROM whatsapp_conversaciones WHERE estado = 'PENDIENTE_HUMANO'")).scalar()
    return {
        "desde": desde, "hasta": hasta,
        "derivadas": tot["derivadas"], "respondidas": tot["respondidas"], "pendientes": tot["pendientes"],
        "pendientes_ahora": pendientes_ahora,
        "mediana_primera_respuesta_seg": round(tot["mediana_seg"]) if tot["mediana_seg"] is not None else None,
        "p90_primera_respuesta_seg": round(tot["p90_seg"]) if tot["p90_seg"] is not None else None,
        "por_dia": [dict(f) for f in por_dia],
        "por_campania": [{**dict(f), "nombre": f["nombre"] or "Sin campaña (inbound)"} for f in por_campania],
        "tokens_agente": [{**dict(f), "nombre": f["nombre"] or "Sin campaña (inbound)"} for f in tokens],
    }
