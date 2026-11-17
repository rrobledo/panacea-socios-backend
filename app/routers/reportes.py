from datetime import date, datetime
from zoneinfo import ZoneInfo

import unicodedata

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.auth import passport
from app.database import get_db
from app.models.socio import Socio
from app.schemas.perfil import Coincidencia, EtiquetaConteoResponse, SocioPorPreferenciaResponse
from app.schemas.reporte import CumpleanioResponse, RankingComprasResponse
from app.services import audiencias as aud

router = APIRouter(prefix="/reportes", tags=["Reportes"])

_TZ = ZoneInfo("America/Argentina/Cordoba")

_LUGAR_QUERY = Query(None, max_length=200, description="Sucursal (sin distinguir mayúsculas ni acentos). Vacío = todas")

_LUGAR_PRINCIPAL = aud.LUGAR_PRINCIPAL
_filtro_lugar = aud.filtro_lugar
_lugar = aud.lugar


@router.get("/ranking_compras", response_model=list[RankingComprasResponse], summary="Socios ordenados por mayor compra")
def ranking_compras(
    desde: date | None = None,
    hasta: date | None = None,
    lugar: str | None = _LUGAR_QUERY,
    limit: int = 500,
    db: Session = Depends(get_db),
    _: Socio = passport.authenticate("jwt"),
):
    """Total comprado por socio (suma de importes de registro_ventas), de mayor a menor.
    Filtrable por rango de fechas y por sucursal (solo cuenta las compras registradas en ese `lugar`)."""
    filters = ["r.socio_id IS NOT NULL", _filtro_lugar("r.lugar")]
    params: dict = {"limit": limit, "lugar": _lugar(lugar)}

    if desde is not None:
        filters.append("(r.fecha - INTERVAL '3 hours')::date >= :desde")
        params["desde"] = desde
    if hasta is not None:
        filters.append("(r.fecha - INTERVAL '3 hours')::date <= :hasta")
        params["hasta"] = hasta

    sql = text(f"""
        SELECT
            s.id AS socio_id,
            s.nombre_apellido,
            s.dni,
            s.telefono,
            s.email,
            COUNT(r.id) AS cantidad_compras,
            SUM(r.importe) AS total_compras,
            MAX(r.fecha - INTERVAL '3 hours') AS ultima_compra
        FROM registro_ventas r
            JOIN socios s ON s.id = r.socio_id
        WHERE {" AND ".join(filters)}
        GROUP BY s.id, s.nombre_apellido, s.dni, s.telefono, s.email
        ORDER BY total_compras DESC
        LIMIT :limit
    """)
    rows = db.execute(sql, params).mappings().all()
    return [RankingComprasResponse(**row) for row in rows]


@router.get("/cumpleanios", response_model=list[CumpleanioResponse], summary="Socios que cumplen años en un rango de días")
def cumpleanios(
    desde: date | None = None,
    hasta: date | None = None,
    lugar: str | None = _LUGAR_QUERY,
    db: Session = Depends(get_db),
    _: Socio = passport.authenticate("jwt"),
):
    """Socios que cumplen años entre `desde` y `hasta` (ambos inclusive; por defecto, hoy en Argentina),
    ordenados por día de cumpleaños. Los nacidos el 29/02 se incluyen el 28/02 en años no bisiestos.
    Con `lugar`, solo los socios cuya sucursal principal (donde más compran) es esa."""
    hoy = datetime.now(_TZ).date()
    desde = desde or hoy
    hasta = hasta or desde
    if hasta < desde:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="'hasta' debe ser igual o posterior a 'desde'")
    if (hasta - desde).days > 366:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="El rango no puede superar un año")

    rows = aud.cumpleanios(db, desde, hasta, lugar)
    return [
        CumpleanioResponse(**row, edad=row["fecha_cumple"].year - row["fecha_nacimiento"].year)
        for row in rows
    ]


# ── Socios por preferencia (perfiles generados con IA) ─────────────────────────

def _normalizar(texto: str) -> str:
    """Minúsculas y sin acentos (mismo criterio que unaccent(lower(...)) en la base)."""
    sin_acentos = unicodedata.normalize("NFKD", texto or "")
    return "".join(c for c in sin_acentos if not unicodedata.combining(c)).lower()


def _fragmento(texto: str, q: str, ancho: int = 60) -> str:
    i = _normalizar(texto).find(q)
    if i < 0:
        return texto[:ancho * 2]
    inicio, fin = max(0, i - ancho), min(len(texto), i + len(q) + ancho)
    return ("…" if inicio else "") + texto[inicio:fin].strip() + ("…" if fin < len(texto) else "")


def _coincidencias(fila, q: str, incluir_resumen: bool) -> list[Coincidencia]:
    salida = []
    for campo, valores in (("etiqueta", fila["etiquetas"]), ("producto", fila["productos_favoritos"]),
                           ("categoria", fila["categorias_favoritas"])):
        salida += [Coincidencia(campo=campo, valor=v) for v in valores or [] if q in _normalizar(v)]
    if incluir_resumen and q in _normalizar(fila["resumen"]):
        salida.append(Coincidencia(campo="resumen", valor=_fragmento(fila["resumen"], q)))
    return salida


@router.get("/preferencias", response_model=list[SocioPorPreferenciaResponse], summary="Socios por producto o preferencia")
def socios_por_preferencia(
    q: str = Query(..., min_length=2, max_length=100, description="Producto, categoría o preferencia (sin distinguir acentos)"),
    incluir_resumen: bool = False,
    lugar: str | None = _LUGAR_QUERY,
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
    db: Session = Depends(get_db),
    _: Socio = passport.authenticate("jwt"),
):
    """Socios cuyo perfil de preferencias (generado con IA) coincide con `q` en etiquetas,
    productos favoritos o categorías favoritas, y en el resumen si `incluir_resumen=true`.

    Coincidencia parcial sin distinguir mayúsculas ni acentos. Orden por relevancia
    (etiqueta > producto > categoría > resumen) y después por nombre.
    Con `lugar`, solo los socios cuya sucursal principal (donde más compran) es esa.
    """
    qn = _normalizar(q.strip())
    if len(qn) < 2:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="q debe tener al menos 2 caracteres")
    filas = aud.socios_por_preferencia(db, qn, incluir_resumen, lugar, skip=skip, limit=limit)
    return [
        SocioPorPreferenciaResponse(
            socio_id=f["socio_id"], nombre_apellido=f["nombre_apellido"], dni=f["dni"], telefono=f["telefono"],
            email=f["email"], relevancia=f["relevancia"], perfil_generado_en=f["perfil_generado_en"],
            lugar_principal=f["lugar_principal"],
            coincidencias=_coincidencias(f, qn, incluir_resumen),
        )
        for f in filas
    ]


@router.get("/preferencias/etiquetas", response_model=list[EtiquetaConteoResponse], summary="Etiquetas de preferencia y cantidad de socios")
def etiquetas_preferencias(
    lugar: str | None = _LUGAR_QUERY,
    db: Session = Depends(get_db),
    _: Socio = passport.authenticate("jwt"),
):
    """Todas las etiquetas presentes en los perfiles, con cuántos socios tiene cada una.
    Con `lugar`, cuenta solo los socios cuya sucursal principal es esa."""
    filas = db.execute(text(f"""
        SELECT e AS etiqueta, count(DISTINCT p.socio_id) AS socios
        FROM perfiles_socio p
            JOIN socios s ON s.id = p.socio_id,
            jsonb_array_elements_text(p.etiquetas) e
        WHERE {_filtro_lugar(_LUGAR_PRINCIPAL)}
        GROUP BY e ORDER BY socios DESC, e
    """), {"lugar": _lugar(lugar)}).mappings().all()
    return [EtiquetaConteoResponse(**f) for f in filas]
