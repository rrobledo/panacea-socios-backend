"""Campañas y envíos masivos de WhatsApp."""
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Body, Depends, Query, status
from sqlalchemy.orm import Session

from app.auth import passport
from app.auth.service_token import require_service_token
from app.database import get_db
from app.models.socio import Socio
from app.models.whatsapp import (
    EstadoCampania, EstadoPlantilla, TipoCampania, WhatsappAgente, WhatsappCampania, WhatsappPlantilla,
)
from app.schemas.whatsapp import Audiencia, CampaniaIn, EnviarRequest, EnvioMasivoIn, _utc, a_utc_naive
from app.services.puntos import error
from app.services.whatsapp import audiencia as audiencia_svc
from app.services.whatsapp import envio, metricas
from app.services.whatsapp.plantillas import normalizar_botones, validar_accion
from app.services.whatsapp.config import obtener_config, requerir_config_activa
from app.services.whatsapp.meta_client import MetaClient, get_meta_client
from app.services.whatsapp.variables import campos_usados, datos_socios, renderizar, resolver_parametros

router = APIRouter(prefix="/whatsapp", tags=["WhatsApp · Campañas"])

MUESTRAS = 5


def _get(db: Session, campania_id: int) -> WhatsappCampania:
    c = db.get(WhatsappCampania, campania_id)
    if c is None:
        raise error("CAMPANIA_NO_ENCONTRADA", "Campaña no encontrada", status.HTTP_404_NOT_FOUND)
    return c


def _plantilla_aprobada(db: Session, plantilla_id: int) -> WhatsappPlantilla:
    p = db.get(WhatsappPlantilla, plantilla_id)
    if p is None or p.archivada:
        raise error("PLANTILLA_NO_ENCONTRADA", "Plantilla no encontrada", status.HTTP_404_NOT_FOUND)
    if p.estado != EstadoPlantilla.APROBADA:
        raise error("PLANTILLA_NO_APROBADA", "La plantilla todavía no está aprobada por Meta", status.HTTP_422_UNPROCESSABLE_ENTITY)
    return p


def _audiencia_json(a: Audiencia) -> dict:
    return audiencia_svc.validar_audiencia(a.model_dump(mode="json"))


def _dict(c: WhatsappCampania, cont: dict | None) -> dict:
    p = c.plantilla
    return {
        "id": c.id, "nombre": c.nombre, "descripcion": c.descripcion, "tipo": c.tipo, "estado": c.estado,
        "motivo_estado": c.motivo_estado, "audiencia": c.audiencia, "valores_fijos": c.valores_fijos,
        "plantilla": {"id": p.id, "nombre": p.nombre, "nombre_meta": p.nombre_meta, "categoria": p.categoria,
                      "idioma": p.idioma, "estado": p.estado} if p else None,
        "programada_para": _utc(c.programada_para), "iniciada_en": _utc(c.iniciada_en),
        "finalizada_en": _utc(c.finalizada_en), "creado_en": _utc(c.creado_en), "creado_por": c.creado_por,
        "total_destinatarios": c.total_destinatarios, "excluidos": c.excluidos,
        "metricas": metricas.resumen(cont or {}),
        "agente_id": c.agente_id, "contexto_agente": c.contexto_agente, "agente_activo": c.agente_activo,
        "acciones_botones": c.acciones_botones or {},
    }


def _agente_y_acciones(db: Session, body: CampaniaIn, plantilla: WhatsappPlantilla) -> dict:
    """Valida el perfil de agente y las acciones de botones (solo payloads de QUICK_REPLY de la plantilla)."""
    if body.agente_id is not None and db.get(WhatsappAgente, body.agente_id) is None:
        raise error("AGENTE_NO_ENCONTRADO", "Perfil de agente no encontrado", status.HTTP_404_NOT_FOUND)
    validos = {b.get("payload"): b.get("texto") for b in normalizar_botones(plantilla.botones)
               if b.get("tipo") == "QUICK_REPLY"}
    acciones = {}
    errores = []
    for payload, accion in body.acciones_botones.items():
        if payload not in validos:
            errores.append(f"La plantilla no tiene un botón {payload}")
            continue
        datos = accion.model_dump(exclude_none=True)
        errores += validar_accion(datos, validos[payload])
        acciones[payload] = datos
    if errores:
        raise error("ACCIONES_INVALIDAS", "; ".join(errores), status.HTTP_422_UNPROCESSABLE_ENTITY)
    return {"agente_id": body.agente_id, "contexto_agente": (body.contexto_agente or "").strip() or None,
            "agente_activo": body.agente_activo, "acciones_botones": acciones}


def _costo(cfg, categoria: str, cantidad: int) -> dict | None:
    tarifa = (cfg.tarifas or {}).get(categoria.lower())
    if tarifa is None:
        return None
    return {"monto": round(float(tarifa) * cantidad, 2), "moneda": (cfg.tarifas or {}).get("moneda") or "USD",
            "tarifa": tarifa}


def _previa(db: Session, plantilla: WhatsappPlantilla, audiencia: dict, valores_fijos: dict,
            skip: int = 0, limit: int = 50, grupo: str = "enviables") -> dict:
    cfg = obtener_config(db)
    res = audiencia_svc.resolver(db, audiencia, plantilla.categoria, cfg.prefijo_pais)
    muestra = res["enviables"][:MUESTRAS]
    datos = datos_socios(db, [d["socio_id"] for d in muestra], campos_usados(plantilla))
    muestras = [{"socio_id": d["socio_id"], "nombre_apellido": d["nombre_apellido"],
                 "telefono": d["telefono_normalizado"],
                 "texto": renderizar(plantilla, resolver_parametros(plantilla, datos.get(d["socio_id"]), valores_fijos))}
                for d in muestra]
    lista = res["enviables"] if grupo == "enviables" else res["excluidos"]
    return {
        "enviables": len(res["enviables"]),
        "excluidos": len(res["excluidos"]),
        "excluidos_por_motivo": res["conteo_excluidos"],
        "costo_estimado": _costo(cfg, plantilla.categoria, len(res["enviables"])),
        "muestras": muestras,
        "destinatarios": lista[skip:skip + limit],
        "total_grupo": len(lista),
    }


# ── Listado y ABM ─────────────────────────────────────────────────────────────

@router.get("/campanias", summary="Listar campañas")
def listar(
    estado: str | None = None,
    tipo: str | None = None,
    desde: date | None = None,
    hasta: date | None = None,
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
    db: Session = Depends(get_db),
    _: Socio = passport.authenticate("jwt"),
):
    """Campañas (más recientes primero) con sus contadores y tasas."""
    q = db.query(WhatsappCampania)
    if estado:
        q = q.filter(WhatsappCampania.estado == estado)
    if tipo:
        q = q.filter(WhatsappCampania.tipo == tipo)
    if desde:
        q = q.filter(WhatsappCampania.creado_en >= datetime.combine(desde, time.min))
    if hasta:
        q = q.filter(WhatsappCampania.creado_en <= datetime.combine(hasta, time.max))
    filas = q.order_by(WhatsappCampania.creado_en.desc(), WhatsappCampania.id.desc()).offset(skip).limit(limit).all()
    cont = metricas.contadores_campanias(db, [c.id for c in filas])
    return [_dict(c, cont.get(c.id)) for c in filas]


@router.post("/campanias", status_code=status.HTTP_201_CREATED, summary="Crear campaña (BORRADOR)")
def crear(body: CampaniaIn, db: Session = Depends(get_db), usuario: Socio = passport.authenticate("jwt")):
    """Crea una campaña en BORRADOR con una plantilla APROBADA y una audiencia
    (PREFERENCIA, TODOS, CUMPLEANIOS o MANUAL)."""
    p = _plantilla_aprobada(db, body.plantilla_id)
    c = WhatsappCampania(
        nombre=body.nombre.strip(), descripcion=body.descripcion, tipo=TipoCampania.CAMPANIA,
        plantilla_id=body.plantilla_id, audiencia=_audiencia_json(body.audiencia),
        valores_fijos=body.valores_fijos, estado=EstadoCampania.BORRADOR, creado_por=usuario.email,
        **_agente_y_acciones(db, body, p),
    )
    db.add(c)
    db.commit()
    db.refresh(c)
    return _dict(c, {})


@router.post("/campanias/audiencia-previa", summary="Calcular audiencia y vista previa sin crear la campaña")
def audiencia_previa(
    plantilla_id: int = Body(...),
    audiencia: Audiencia = Body(...),
    valores_fijos: dict[str, str] = Body(default_factory=dict),
    grupo: str = Body("enviables"),
    skip: int = Body(0, ge=0),
    limit: int = Body(50, ge=1, le=500),
    db: Session = Depends(get_db),
    _: Socio = passport.authenticate("jwt"),
):
    """Enviables, excluidos por motivo, 5 mensajes de muestra y costo estimado, para el armado de campañas."""
    p = _plantilla_aprobada(db, plantilla_id)
    return _previa(db, p, _audiencia_json(audiencia), valores_fijos, skip, limit, grupo)


@router.get("/campanias/{campania_id}", summary="Detalle de campaña")
def detalle(campania_id: int, db: Session = Depends(get_db), _: Socio = passport.authenticate("jwt")):
    c = _get(db, campania_id)
    d = _dict(c, metricas.contadores_campanias(db, [c.id]).get(c.id))
    p = c.plantilla
    d["plantilla"].update({"encabezado": p.encabezado, "cuerpo": p.cuerpo, "pie": p.pie, "variables": p.variables,
                           "botones": normalizar_botones(p.botones)})
    d["conversaciones"] = metricas.conversaciones_campania(db, c.id)
    d["botones"] = metricas.clics_por_boton(db, c, d["metricas"])
    return d


@router.put("/campanias/{campania_id}", summary="Editar campaña en BORRADOR")
def editar(campania_id: int, body: CampaniaIn, db: Session = Depends(get_db), _: Socio = passport.authenticate("jwt")):
    c = _get(db, campania_id)
    if c.estado != EstadoCampania.BORRADOR:
        raise error("CAMPANIA_NO_EDITABLE", "Solo se editan campañas en borrador", status.HTTP_409_CONFLICT)
    p = _plantilla_aprobada(db, body.plantilla_id)
    c.nombre, c.descripcion, c.plantilla_id = body.nombre.strip(), body.descripcion, body.plantilla_id
    c.audiencia, c.valores_fijos = _audiencia_json(body.audiencia), body.valores_fijos
    for k, v in _agente_y_acciones(db, body, p).items():
        setattr(c, k, v)
    c.actualizado_en = datetime.utcnow()
    db.commit()
    db.refresh(c)
    return _dict(c, {})


@router.get("/campanias/{campania_id}/audiencia", summary="Audiencia de la campaña con exclusiones")
def audiencia(
    campania_id: int,
    grupo: str = Query("enviables", pattern="^(enviables|excluidos)$"),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500),
    db: Session = Depends(get_db),
    _: Socio = passport.authenticate("jwt"),
):
    """Enviables y excluidos (SIN_TELEFONO, TELEFONO_INVALIDO, NUMERO_INVALIDO, BAJA, DUPLICADO, EXCLUIDO_MANUAL)."""
    c = _get(db, campania_id)
    return _previa(db, c.plantilla, c.audiencia, c.valores_fijos, skip, limit, grupo)


@router.get("/campanias/{campania_id}/vista-previa", summary="Vista previa de la campaña")
def vista_previa(campania_id: int, db: Session = Depends(get_db), _: Socio = passport.authenticate("jwt")):
    """Hasta 5 mensajes personalizados de muestra, total de enviables y costo estimado."""
    c = _get(db, campania_id)
    return _previa(db, c.plantilla, c.audiencia, c.valores_fijos, 0, 0)


# ── Envío ─────────────────────────────────────────────────────────────────────

def _iniciar_y_procesar(db: Session, client: MetaClient, campania_id: int, programada_para: datetime | None) -> dict:
    cfg = requerir_config_activa(db)
    client.cfg = cfg
    c = envio.iniciar(db, campania_id, cfg, a_utc_naive(programada_para))
    lote = None
    if c.estado == EstadoCampania.EN_CURSO:
        lote = envio.procesar_lote(db, client, cfg, campania_id=c.id)
    db.refresh(c)
    return {**_dict(c, metricas.contadores_campanias(db, [c.id]).get(c.id)), "lote": lote}


@router.post("/campanias/{campania_id}/enviar", summary="Iniciar el envío de la campaña")
def enviar(campania_id: int, body: EnviarRequest = Body(default_factory=EnviarRequest),
           db: Session = Depends(get_db), _: Socio = passport.authenticate("jwt"),
           client: MetaClient = Depends(get_meta_client)):
    """Congela la audiencia (un mensaje PENDIENTE por destinatario), pasa la campaña a EN_CURSO y envía el
    primer lote. Con `programada_para` futura queda PROGRAMADA. 409 si ya no está en BORRADOR,
    422 `AUDIENCIA_VACIA` si no hay enviables, 409 `WHATSAPP_NO_CONFIGURADO` si la integración está inactiva."""
    _get(db, campania_id)
    return _iniciar_y_procesar(db, client, campania_id, body.programada_para)


@router.post("/campanias/{campania_id}/procesar", summary="Procesar el siguiente lote")
def procesar(campania_id: int, db: Session = Depends(get_db), _: Socio = passport.authenticate("jwt"),
             client: MetaClient = Depends(get_meta_client)):
    """Envía hasta un lote de mensajes pendientes de esta campaña (sin esperar la próxima invocación remota)."""
    c = _get(db, campania_id)
    cfg = requerir_config_activa(db)
    client.cfg = cfg
    lote = envio.procesar_lote(db, client, cfg, campania_id=c.id) if c.estado == EstadoCampania.EN_CURSO else None
    db.refresh(c)
    return {**_dict(c, metricas.contadores_campanias(db, [c.id]).get(c.id)), "lote": lote}


def _accion(accion: str):
    def handler(campania_id: int, db: Session = Depends(get_db), _: Socio = passport.authenticate("jwt")):
        c = envio.cambiar_estado(db, _get(db, campania_id), accion)
        return _dict(c, metricas.contadores_campanias(db, [c.id]).get(c.id))
    handler.__name__ = f"{accion}_campania"
    return handler


router.post("/campanias/{campania_id}/pausar", summary="Pausar campaña")(_accion("pausar"))
router.post("/campanias/{campania_id}/reanudar", summary="Reanudar campaña")(_accion("reanudar"))
router.post("/campanias/{campania_id}/cancelar", summary="Cancelar campaña (los pendientes quedan CANCELADO)")(_accion("cancelar"))


@router.post("/envios-masivos", summary="Mensaje masivo rápido")
def envio_masivo(body: EnvioMasivoIn, db: Session = Depends(get_db), usuario: Socio = passport.authenticate("jwt"),
                 client: MetaClient = Depends(get_meta_client)):
    """Crea e inicia en un paso una campaña de tipo MASIVO con nombre automático."""
    requerir_config_activa(db)
    _plantilla_aprobada(db, body.plantilla_id)
    c = WhatsappCampania(
        nombre=f"Envío masivo {datetime.now(ZoneInfo('America/Argentina/Cordoba')).strftime('%d/%m/%Y %H:%M')}", descripcion=body.descripcion,
        tipo=TipoCampania.MASIVO, plantilla_id=body.plantilla_id, audiencia=_audiencia_json(body.audiencia),
        valores_fijos=body.valores_fijos, estado=EstadoCampania.BORRADOR, creado_por=usuario.email,
    )
    db.add(c)
    db.commit()
    try:
        return _iniciar_y_procesar(db, client, c.id, None)
    except Exception:
        # Si no se pudo iniciar (p. ej. audiencia vacía) no queda un borrador huérfano
        huerfana = db.get(WhatsappCampania, c.id)
        if huerfana is not None and huerfana.estado == EstadoCampania.BORRADOR:
            db.delete(huerfana)
            db.commit()
        raise


# ── Mensajes de una campaña ───────────────────────────────────────────────────

@router.get("/campanias/{campania_id}/mensajes", summary="Destinatarios de la campaña con su estado")
def mensajes_campania(
    campania_id: int,
    estado: str | None = None,
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
    db: Session = Depends(get_db),
    _: Socio = passport.authenticate("jwt"),
):
    from app.routers.whatsapp_reportes import consultar_mensajes
    _get(db, campania_id)
    return consultar_mensajes(db, campania_id=campania_id, estado=estado, skip=skip, limit=limit)



# ── Procesamiento remoto (servicio a servicio) ────────────────────────────────

@router.post("/lotes/procesar", summary="Procesar lotes pendientes (service token)",
             dependencies=[Depends(require_service_token)])
def procesar_lotes_servicio(
    campania_id: int | None = Query(None, description="Solo esta campaña (por defecto, todas las EN_CURSO)"),
    limite: int | None = Query(None, ge=1, le=500, description="Mensajes como máximo (por defecto, el tamaño de lote)"),
    respetar_pausa: bool = Query(True, description="Respetar la pausa entre lotes configurada"),
    db: Session = Depends(get_db),
    client: MetaClient = Depends(get_meta_client),
):
    """Para invocar desde otro sistema (un cron externo, un worker, n8n…): inicia las campañas programadas
    cuya hora llegó y envía hasta un lote de mensajes pendientes. Llamarlo repetidamente mientras
    `pendientes > 0`.

    Autenticación: `Authorization: Bearer <token>` o `X-Service-Token: <token>`, con uno de los tokens de
    la variable SERVICE_TOKENS. 401 si falta o no coincide; 503 si no hay tokens configurados.
    Si la integración está desactivada responde 200 con `activo: false` y no envía nada.
    """
    if campania_id is not None:
        _get(db, campania_id)
    return envio.ejecutar_ciclo(db, client, obtener_config(db), campania_id=campania_id, limite=limite,
                                respetar_pausa=respetar_pausa)
