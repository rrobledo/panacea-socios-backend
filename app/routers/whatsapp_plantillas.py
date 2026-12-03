"""Plantillas de campañas de WhatsApp: ABM, variables, vista previa, aprobación y sincronización con Meta."""
from datetime import datetime

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth import passport
from app.database import get_db
from app.models.socio import Socio
from app.models.whatsapp import EstadoPlantilla, WhatsappCampania, WhatsappPlantilla
from app.schemas.whatsapp import PlantillaIn, PlantillaResponse, VistaPreviaRequest, VistaPreviaResponse
from app.services.puntos import error
from app.services.whatsapp import plantillas as svc
from app.services.whatsapp.meta_client import MetaClient, MetaError, get_meta_client
from app.services.whatsapp.variables import campos_usados, catalogo, datos_socios, renderizar, resolver_parametros

router = APIRouter(prefix="/whatsapp/plantillas", tags=["WhatsApp · Plantillas"])


def _get(db: Session, plantilla_id: int) -> WhatsappPlantilla:
    p = db.get(WhatsappPlantilla, plantilla_id)
    if p is None:
        raise error("PLANTILLA_NO_ENCONTRADA", "Plantilla no encontrada", status.HTTP_404_NOT_FOUND)
    return p


def _usos(db: Session, ids: list[int]) -> dict[int, int]:
    if not ids:
        return {}
    filas = (db.query(WhatsappCampania.plantilla_id, func.count())
             .filter(WhatsappCampania.plantilla_id.in_(ids)).group_by(WhatsappCampania.plantilla_id).all())
    return dict(filas)


def _resp(db: Session, p: WhatsappPlantilla, usos: dict | None = None) -> PlantillaResponse:
    r = PlantillaResponse.model_validate(p)
    r.campanias = (usos if usos is not None else _usos(db, [p.id])).get(p.id, 0)
    return r


def _validar(datos: dict) -> None:
    errores = svc.validar(datos)
    if errores:
        raise error("PLANTILLA_INVALIDA", "; ".join(errores), status.HTTP_422_UNPROCESSABLE_ENTITY)


def _datos(body: PlantillaIn) -> dict:
    d = body.model_dump()
    d["encabezado"] = (d["encabezado"] or "").strip() or None
    d["pie"] = (d["pie"] or "").strip() or None
    d["nombre_meta"] = d["nombre_meta"].strip()
    d["botones"] = svc.normalizar_botones(d["botones"])
    return d


def _guardar(db: Session) -> None:
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise error("PLANTILLA_DUPLICADA", "Ya existe una plantilla con ese nombre e idioma", status.HTTP_409_CONFLICT)


@router.get("/campos", summary="Campos del socio disponibles para las variables")
def campos(_: Socio = passport.authenticate("jwt")):
    return catalogo()


@router.get("", response_model=list[PlantillaResponse], summary="Listar plantillas")
def listar(
    estado: str | None = None,
    categoria: str | None = None,
    incluir_archivadas: bool = False,
    db: Session = Depends(get_db),
    _: Socio = passport.authenticate("jwt"),
):
    """Plantillas con filtros por estado y categoría, y la cantidad de campañas que usó cada una."""
    q = db.query(WhatsappPlantilla)
    if estado:
        q = q.filter(WhatsappPlantilla.estado == estado)
    if categoria:
        q = q.filter(WhatsappPlantilla.categoria == categoria)
    if not incluir_archivadas:
        q = q.filter(WhatsappPlantilla.archivada.is_(False))
    filas = q.order_by(WhatsappPlantilla.creado_en.desc(), WhatsappPlantilla.id.desc()).all()
    usos = _usos(db, [p.id for p in filas])
    return [_resp(db, p, usos) for p in filas]


@router.get("/{plantilla_id}", response_model=PlantillaResponse, summary="Obtener plantilla")
def obtener(plantilla_id: int, db: Session = Depends(get_db), _: Socio = passport.authenticate("jwt")):
    return _resp(db, _get(db, plantilla_id))


@router.post("", response_model=PlantillaResponse, status_code=status.HTTP_201_CREATED, summary="Crear plantilla")
def crear(body: PlantillaIn, db: Session = Depends(get_db), usuario: Socio = passport.authenticate("jwt")):
    """Crea una plantilla en BORRADOR. Valida las reglas de Meta (nombre, longitudes, variables)."""
    datos = _datos(body)
    _validar(datos)
    p = WhatsappPlantilla(**datos, estado=EstadoPlantilla.BORRADOR, origen="LOCAL", creado_por=usuario.email)
    db.add(p)
    _guardar(db)
    db.refresh(p)
    return _resp(db, p)


@router.put("/{plantilla_id}", response_model=PlantillaResponse, summary="Editar plantilla")
def editar(plantilla_id: int, body: PlantillaIn, db: Session = Depends(get_db), _: Socio = passport.authenticate("jwt")):
    """Solo las plantillas en BORRADOR o RECHAZADA se editan. Las importadas aprobadas solo pueden
    cambiar el mapeo de variables (origen, campo, texto, defecto) y el nombre visible."""
    p = _get(db, plantilla_id)
    datos = _datos(body)
    if p.estado not in svc.EDITABLES:
        estructura = ("nombre_meta", "categoria", "idioma", "encabezado", "cuerpo", "pie")
        if any(datos[k] != getattr(p, k) for k in estructura) or \
                svc.estructura_botones(datos["botones"]) != svc.estructura_botones(p.botones) or \
                sorted((v["en"], v["n"]) for v in datos["variables"]) != sorted((v.get("en", "cuerpo"), v["n"]) for v in p.variables):
            raise error("PLANTILLA_NO_EDITABLE", "Una plantilla aprobada o pendiente no se puede editar; creá una copia",
                        status.HTTP_409_CONFLICT)
        _validar({**datos, "botones": datos["botones"]})
        p.nombre = datos["nombre"]
        p.variables = datos["variables"]
        # Las acciones de los botones son locales: se pueden cambiar aunque la plantilla esté aprobada
        p.botones = [{**viejo, "accion": nuevo.get("accion")} if nuevo.get("accion") else
                     {k: v for k, v in viejo.items() if k != "accion"}
                     for viejo, nuevo in zip(svc.normalizar_botones(p.botones), datos["botones"])]
    else:
        _validar(datos)
        for k, v in datos.items():
            setattr(p, k, v)
        if p.estado == EstadoPlantilla.RECHAZADA:
            p.estado = EstadoPlantilla.BORRADOR
            p.motivo_rechazo = None
            p.meta_template_id = None
    p.actualizado_en = datetime.utcnow()
    _guardar(db)
    db.refresh(p)
    return _resp(db, p)


@router.post("/{plantilla_id}/copiar", response_model=PlantillaResponse, status_code=status.HTTP_201_CREATED,
             summary="Copiar plantilla")
def copiar(plantilla_id: int, db: Session = Depends(get_db), usuario: Socio = passport.authenticate("jwt")):
    """Crea una copia en BORRADOR con nombre `<nombre>_v2` (o el siguiente libre)."""
    p = _get(db, plantilla_id)
    base = p.nombre_meta.rsplit("_v", 1)[0] if p.nombre_meta.rsplit("_v", 1)[-1].isdigit() else p.nombre_meta
    n = 2
    while db.query(WhatsappPlantilla).filter_by(nombre_meta=f"{base}_v{n}", idioma=p.idioma).first():
        n += 1
    copia = WhatsappPlantilla(
        nombre_meta=f"{base}_v{n}", nombre=f"{p.nombre} (copia)", categoria=p.categoria, idioma=p.idioma,
        encabezado=p.encabezado, cuerpo=p.cuerpo, pie=p.pie, botones=svc.normalizar_botones(p.botones),
        variables=list(p.variables or []), estado=EstadoPlantilla.BORRADOR, origen="LOCAL", creado_por=usuario.email,
    )
    db.add(copia)
    _guardar(db)
    db.refresh(copia)
    return _resp(db, copia)


@router.delete("/{plantilla_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Eliminar o archivar plantilla")
def eliminar(plantilla_id: int, db: Session = Depends(get_db), _: Socio = passport.authenticate("jwt")):
    """Si la plantilla tiene campañas o ya se envió a Meta se archiva (baja lógica); si no, se elimina."""
    p = _get(db, plantilla_id)
    if _usos(db, [p.id]).get(p.id) or p.estado != EstadoPlantilla.BORRADOR:
        p.archivada = True
        p.actualizado_en = datetime.utcnow()
    else:
        db.delete(p)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{plantilla_id}/vista-previa", response_model=VistaPreviaResponse, summary="Vista previa de la plantilla")
def vista_previa(plantilla_id: int, body: VistaPreviaRequest, db: Session = Depends(get_db),
                 _: Socio = passport.authenticate("jwt")):
    """Texto final con las variables resueltas para un socio, o con los valores de ejemplo si no se indica."""
    p = _get(db, plantilla_id)
    if body.socio_id is None:
        params = resolver_parametros(p, None, body.valores_fijos, usar_ejemplo=not body.valores_fijos)
    else:
        fila = datos_socios(db, [body.socio_id], campos_usados(p)).get(body.socio_id)
        if fila is None:
            raise error("SOCIO_NO_ENCONTRADO", "Socio no encontrado", status.HTTP_404_NOT_FOUND)
        params = resolver_parametros(p, fila, body.valores_fijos)
    return VistaPreviaResponse(texto=renderizar(p, params), parametros=params)


@router.post("/{plantilla_id}/enviar-aprobacion", response_model=PlantillaResponse, summary="Enviar a aprobación de Meta")
def enviar_aprobacion(plantilla_id: int, db: Session = Depends(get_db), _: Socio = passport.authenticate("jwt"),
                      client: MetaClient = Depends(get_meta_client)):
    """Crea la plantilla en la WABA (con los ejemplos) y la deja PENDIENTE. Si Meta la rechaza en el
    momento queda RECHAZADA con el motivo; si el nombre ya existe en Meta responde 409."""
    p = _get(db, plantilla_id)
    if p.estado not in svc.EDITABLES:
        raise error("PLANTILLA_YA_ENVIADA", f"La plantilla ya está {p.estado}", status.HTTP_409_CONFLICT)
    if not client.cfg.waba_id or not client.cfg.access_token:
        raise error("WHATSAPP_NO_CONFIGURADO", "Falta configurar el WABA ID y el access token")
    _validar({c: getattr(p, c) for c in ("nombre_meta", "categoria", "idioma", "encabezado", "cuerpo", "pie", "botones", "variables")})
    try:
        resp = client.crear_plantilla(svc.payload_meta(p))
    except MetaError as e:
        texto = f"{e.titulo}. {e.detalle or ''}".strip()
        if e.subcodigo in (2388023, 2388024) or "already exists" in (e.detalle or e.titulo or "").lower():
            raise error("PLANTILLA_DUPLICADA_META", texto, status.HTTP_409_CONFLICT)
        if e.codigo == 190 or (e.http_status or 0) >= 500 or e.codigo is None:
            raise error("META_ERROR", texto, status.HTTP_502_BAD_GATEWAY)
        p.estado = EstadoPlantilla.RECHAZADA
        p.motivo_rechazo = texto[:500]
    else:
        p.meta_template_id = str(resp.get("id")) if resp.get("id") else None
        p.estado = svc.ESTADOS_META.get(resp.get("status"), EstadoPlantilla.PENDIENTE)
        p.motivo_rechazo = None
    p.actualizado_en = datetime.utcnow()
    db.commit()
    db.refresh(p)
    return _resp(db, p)


@router.post("/sincronizar", summary="Sincronizar estados e importar plantillas desde Meta")
def sincronizar(db: Session = Depends(get_db), usuario: Socio = passport.authenticate("jwt"),
                client: MetaClient = Depends(get_meta_client)):
    """Actualiza el estado de las plantillas locales con el de Meta e importa las que solo existen en Meta
    (con sus variables como texto fijo hasta que alguien las mapee). Las de media o con parámetros con
    nombre se omiten."""
    if not client.cfg.waba_id or not client.cfg.access_token:
        raise error("WHATSAPP_NO_CONFIGURADO", "Falta configurar el WABA ID y el access token")
    try:
        remotas = client.listar_plantillas()
    except MetaError as e:
        raise error("META_ERROR", f"{e.titulo}. {e.detalle or ''}".strip(), status.HTTP_502_BAD_GATEWAY)
    locales = {(p.nombre_meta, p.idioma): p for p in db.query(WhatsappPlantilla).all()}
    actualizadas = importadas = omitidas = 0
    for t in remotas:
        estado = svc.ESTADOS_META.get(t.get("status"))
        p = locales.get((t.get("name"), t.get("language")))
        if p is not None:
            if estado and (p.estado != estado or p.meta_template_id != str(t.get("id"))):
                p.estado = estado
                p.meta_template_id = str(t.get("id"))
                razon = t.get("rejected_reason")
                p.motivo_rechazo = razon if estado == EstadoPlantilla.RECHAZADA and razon not in (None, "NONE") else None
                p.actualizado_en = datetime.utcnow()
                actualizadas += 1
            continue
        datos = svc.desde_meta(t)
        if datos is None or not estado:
            omitidas += 1
            continue
        db.add(WhatsappPlantilla(**datos, estado=estado, meta_template_id=str(t.get("id")), origen="IMPORTADA",
                                 creado_por=usuario.email))
        importadas += 1
    db.commit()
    return {"remotas": len(remotas), "actualizadas": actualizadas, "importadas": importadas, "omitidas": omitidas}
