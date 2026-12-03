"""Monitor de conversaciones de WhatsApp: listado outbound/inbound, chat, respuesta manual y pendientes."""
from datetime import date, datetime, time

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import func, or_
from sqlalchemy.orm import Session, aliased

from app.auth import passport
from app.auth.service_token import require_service_token
from app.database import get_db
from app.models.socio import Socio
from app.models.whatsapp import (
    AutorMensaje, EstadoConversacion, EstadoPlantilla, WhatsappCampania, WhatsappConversacion,
    WhatsappConversacionMensaje, WhatsappMensaje, WhatsappPlantilla,
)
from app.schemas.whatsapp import RespuestaManual, VincularSocio, _utc
from app.services.puntos import error
from app.services.whatsapp import conversaciones as svc
from app.services.whatsapp.config import obtener_config, requerir_config_activa
from app.services.whatsapp.envio import enviar_mensaje
from app.services.whatsapp.meta_client import MetaClient, MetaError, get_meta_client
from app.services.whatsapp.variables import (
    campos_usados, datos_socios, renderizar, resolver_parametros,
)

router = APIRouter(prefix="/whatsapp", tags=["WhatsApp · Conversaciones"])

ABIERTAS = (EstadoConversacion.ABIERTA, EstadoConversacion.ACTIVA, EstadoConversacion.PENDIENTE_HUMANO)


def _get(db: Session, conv_id: int, bloquear: bool = False) -> WhatsappConversacion:
    q = db.query(WhatsappConversacion).filter(WhatsappConversacion.id == conv_id)
    if bloquear:
        q = q.with_for_update()
    c = q.one_or_none()
    if c is None:
        raise error("CONVERSACION_NO_ENCONTRADA", "Conversación no encontrada", status.HTTP_404_NOT_FOUND)
    return c


def _resumen(c: WhatsappConversacion, socio: Socio | None, campania: WhatsappCampania | None,
             asignado: Socio | None, ultimo: WhatsappConversacionMensaje | None) -> dict:
    ahora = datetime.utcnow()
    return {
        "id": c.id, "telefono": c.telefono, "direccion": c.direccion, "estado": c.estado,
        "responsable": c.responsable, "etiquetas": c.etiquetas or [], "no_leidos": c.no_leidos,
        "socio": {"id": socio.id, "nombre_apellido": socio.nombre_apellido} if socio else None,
        "campania": {"id": campania.id, "nombre": campania.nombre} if campania else None,
        "asignado_a": {"id": asignado.id, "nombre_apellido": asignado.nombre_apellido, "email": asignado.email}
        if asignado else None,
        "motivo_derivacion": c.motivo_derivacion, "derivada_en": _utc(c.derivada_en),
        "espera_seg": int((ahora - c.derivada_en).total_seconds())
        if c.estado == EstadoConversacion.PENDIENTE_HUMANO and c.derivada_en else None,
        "ultimo_mensaje": {"texto": ultimo.texto, "autor": ultimo.autor, "tipo": ultimo.tipo,
                           "creado_en": _utc(ultimo.creado_en)} if ultimo else None,
        "ultimo_mensaje_en": _utc(c.ultimo_mensaje_en), "ultimo_entrante_en": _utc(c.ultimo_entrante_en),
        "abierta_en": _utc(c.abierta_en), "cerrada_en": _utc(c.cerrada_en), "motivo_cierre": c.motivo_cierre,
        "respuestas_agente": c.respuestas_agente, "en_ventana": svc.en_ventana(c),
    }


def _enriquecer(db: Session, convs: list[WhatsappConversacion]) -> list[dict]:
    if not convs:
        return []
    ids_socios = {c.socio_id for c in convs if c.socio_id} | {c.asignado_a for c in convs if c.asignado_a}
    socios = {s.id: s for s in db.query(Socio).filter(Socio.id.in_(ids_socios))} if ids_socios else {}
    ids_camp = {c.campania_id for c in convs if c.campania_id}
    camps = {x.id: x for x in db.query(WhatsappCampania).filter(WhatsappCampania.id.in_(ids_camp))} if ids_camp else {}
    sub = (db.query(func.max(WhatsappConversacionMensaje.id))
           .filter(WhatsappConversacionMensaje.conversacion_id.in_([c.id for c in convs]))
           .group_by(WhatsappConversacionMensaje.conversacion_id))
    ultimos = {m.conversacion_id: m for m in db.query(WhatsappConversacionMensaje)
               .filter(WhatsappConversacionMensaje.id.in_(sub))}
    return [_resumen(c, socios.get(c.socio_id), camps.get(c.campania_id), socios.get(c.asignado_a), ultimos.get(c.id))
            for c in convs]


def _contadores(db: Session) -> dict:
    filas = (db.query(WhatsappConversacion.direccion, WhatsappConversacion.estado, func.count())
             .filter(WhatsappConversacion.estado.in_(ABIERTAS))
             .group_by(WhatsappConversacion.direccion, WhatsappConversacion.estado).all())
    salida = {"OUTBOUND": 0, "INBOUND": 0, "PENDIENTE_HUMANO": 0, "OUTBOUND_CON_RESPUESTA": 0}
    for direccion, estado, n in filas:
        salida[direccion] += n
        if estado == EstadoConversacion.PENDIENTE_HUMANO:
            salida["PENDIENTE_HUMANO"] += n
    salida["OUTBOUND_CON_RESPUESTA"] = (db.query(func.count(WhatsappConversacion.id))
                                         .filter(WhatsappConversacion.direccion == "OUTBOUND",
                                                 WhatsappConversacion.estado.in_(ABIERTAS),
                                                 WhatsappConversacion.ultimo_entrante_en.isnot(None)).scalar())
    return salida


# ── Listado ───────────────────────────────────────────────────────────────────

@router.get("/conversaciones", summary="Listar conversaciones (monitor)")
def listar(
    direccion: str | None = Query(None, pattern="^(OUTBOUND|INBOUND)$"),
    estado: str | None = Query(None, description="ABIERTA, ACTIVA, PENDIENTE_HUMANO, CERRADA o TODAS. "
                                                 "Por defecto, las no cerradas"),
    campania_id: int | None = None,
    responsable: str | None = Query(None, pattern="^(AGENTE|HUMANO)$"),
    con_respuesta: bool | None = Query(None, description="Solo las que tienen algún mensaje del socio"),
    q: str | None = Query(None, max_length=100, description="Nombre del socio o teléfono"),
    desde: date | None = None,
    hasta: date | None = None,
    orden: str = Query("reciente", pattern="^(reciente|espera)$"),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
    _: Socio = passport.authenticate("jwt"),
):
    """Conversaciones con su último mensaje y contadores por pestaña. `orden=espera` ordena las pendientes por
    tiempo de espera (la más antigua primero)."""
    qry = db.query(WhatsappConversacion)
    if direccion:
        qry = qry.filter(WhatsappConversacion.direccion == direccion)
    if estado and estado != "TODAS":
        qry = qry.filter(WhatsappConversacion.estado == estado)
    elif not estado:
        qry = qry.filter(WhatsappConversacion.estado.in_(ABIERTAS))
    if campania_id:
        qry = qry.filter(WhatsappConversacion.campania_id == campania_id)
    if responsable:
        qry = qry.filter(WhatsappConversacion.responsable == responsable)
    if con_respuesta:
        qry = qry.filter(WhatsappConversacion.ultimo_entrante_en.isnot(None))
    if desde:
        qry = qry.filter(WhatsappConversacion.ultimo_mensaje_en >= datetime.combine(desde, time.min))
    if hasta:
        qry = qry.filter(WhatsappConversacion.ultimo_mensaje_en <= datetime.combine(hasta, time.max))
    if q and q.strip():
        s = aliased(Socio)
        patron = f"%{q.strip()}%"
        qry = (qry.outerjoin(s, s.id == WhatsappConversacion.socio_id)
               .filter(or_(s.nombre_apellido.ilike(patron), WhatsappConversacion.telefono.like(f"%{q.strip()}%"))))
    total = qry.count()
    if orden == "espera":
        qry = qry.order_by(WhatsappConversacion.derivada_en.asc().nullslast(), WhatsappConversacion.id)
    else:
        qry = qry.order_by(WhatsappConversacion.ultimo_mensaje_en.desc().nullslast(), WhatsappConversacion.id.desc())
    filas = qry.offset(skip).limit(limit).all()
    return {"items": _enriquecer(db, filas), "total": total, "contadores": _contadores(db)}


@router.get("/conversaciones/pendientes/resumen", summary="Cantidad de conversaciones pendientes de una persona")
def resumen_pendientes(db: Session = Depends(get_db), _: Socio = passport.authenticate("jwt")):
    """Liviano, para el contador del menú y la vista de pendientes (se consulta cada 15 s)."""
    n, mas_antigua = (db.query(func.count(WhatsappConversacion.id), func.min(WhatsappConversacion.derivada_en))
                      .filter(WhatsappConversacion.estado == EstadoConversacion.PENDIENTE_HUMANO).one())
    return {
        "pendientes": n,
        "mas_antigua_en": _utc(mas_antigua),
        "espera_max_seg": int((datetime.utcnow() - mas_antigua).total_seconds()) if mas_antigua else None,
    }


@router.post("/conversaciones/cerrar-inactivas", summary="Cerrar conversaciones inactivas (service token)",
             dependencies=[Depends(require_service_token)])
def cerrar_inactivas(db: Session = Depends(get_db)):
    """Cierra las conversaciones sin mensajes hace más de `cierre_inactividad_horas` (48 por defecto).
    Las pendientes de una persona no se cierran. Lo invoca el mismo sistema externo que procesa los lotes."""
    cfg = obtener_config(db)
    return {"cerradas": svc.cerrar_inactivas(db, cfg.cierre_inactividad_horas)}


@router.get("/socios/{socio_id}/conversaciones", summary="Conversaciones de un socio")
def de_socio(socio_id: int, db: Session = Depends(get_db), _: Socio = passport.authenticate("jwt")):
    filas = (db.query(WhatsappConversacion).filter(WhatsappConversacion.socio_id == socio_id)
             .order_by(WhatsappConversacion.ultimo_mensaje_en.desc().nullslast(), WhatsappConversacion.id.desc())
             .limit(50).all())
    return _enriquecer(db, filas)


# ── Detalle ───────────────────────────────────────────────────────────────────

def _detalle(db: Session, c: WhatsappConversacion) -> dict:
    d = _enriquecer(db, [c])[0]
    mensajes = (db.query(WhatsappConversacionMensaje)
                .filter(WhatsappConversacionMensaje.conversacion_id == c.id)
                .order_by(WhatsappConversacionMensaje.id).all())
    envios = {m.id: m for m in db.query(WhatsappMensaje).filter(
        WhatsappMensaje.id.in_([m.whatsapp_mensaje_id for m in mensajes if m.whatsapp_mensaje_id]))}
    usuarios = {s.id: s for s in db.query(Socio).filter(
        Socio.id.in_({m.usuario_id for m in mensajes if m.usuario_id}))} if any(m.usuario_id for m in mensajes) else {}
    d["mensajes"] = []
    for m in mensajes:
        envio = envios.get(m.whatsapp_mensaje_id)
        usuario = usuarios.get(m.usuario_id)
        d["mensajes"].append({
            "id": m.id, "direccion": m.direccion, "autor": m.autor, "tipo": m.tipo, "texto": m.texto,
            "payload_boton": m.payload_boton, "media": m.media,
            "estado": envio.estado if envio else m.estado,
            "error_codigo": envio.error_codigo if envio else m.error_codigo,
            "usuario": {"id": usuario.id, "nombre_apellido": usuario.nombre_apellido} if usuario else None,
            "agente": {k: v for k, v in (m.agente_meta or {}).items()
                       if k in ("modelo", "latencia_ms", "tokens_entrada", "tokens_salida", "accion", "boton",
                                "derivacion", "motivo")} or None,
            "creado_en": _utc(m.creado_en),
        })
    socio = db.get(Socio, c.socio_id) if c.socio_id else None
    if socio is not None:
        d["socio"].update({"dni": socio.dni, "telefono": socio.telefono, "email": socio.email,
                           "saldo_puntos": socio.saldo_puntos, "whatsapp_estado": socio.whatsapp_estado})
    return d


@router.get("/conversaciones/{conv_id}", summary="Conversación con todos sus mensajes")
def detalle(conv_id: int, db: Session = Depends(get_db), _: Socio = passport.authenticate("jwt")):
    return _detalle(db, _get(db, conv_id))


# ── Acciones ──────────────────────────────────────────────────────────────────

@router.post("/conversaciones/{conv_id}/mensajes", summary="Responder a mano")
def responder(
    conv_id: int,
    body: RespuestaManual,
    db: Session = Depends(get_db),
    usuario: Socio = passport.authenticate("jwt"),
    client: MetaClient = Depends(get_meta_client),
):
    """Texto libre dentro de la ventana de 24 h desde el último mensaje del socio; fuera de ella, solo una
    plantilla aprobada. La conversación queda activa, a cargo de quien respondió, y el agente deja de responder."""
    cfg = requerir_config_activa(db)
    client.cfg = cfg
    c = _get(db, conv_id, bloquear=True)
    if c.estado == EstadoConversacion.CERRADA:
        raise error("CONVERSACION_CERRADA", "La conversación está cerrada", status.HTTP_409_CONFLICT)
    if body.texto:
        if not svc.en_ventana(c):
            raise error("FUERA_DE_VENTANA", "Pasaron más de 24 h desde el último mensaje del socio: solo se puede "
                        "enviar una plantilla aprobada", status.HTTP_409_CONFLICT)
        texto = body.texto.strip()
        try:
            wamid = client.enviar_texto(c.telefono, texto)
        except MetaError as e:
            raise error("META_ERROR", f"{e.titulo}. {e.detalle or ''}".strip(), status.HTTP_502_BAD_GATEWAY)
        svc.registrar_saliente(db, c, AutorMensaje.OPERADOR, texto, wamid, usuario_id=usuario.id)
    else:
        p = db.get(WhatsappPlantilla, body.plantilla_id)
        if p is None or p.archivada or p.estado != EstadoPlantilla.APROBADA:
            raise error("PLANTILLA_NO_APROBADA", "Elegí una plantilla aprobada", status.HTTP_422_UNPROCESSABLE_ENTITY)
        fila = datos_socios(db, [c.socio_id], campos_usados(p)).get(c.socio_id) if c.socio_id else None
        params = resolver_parametros(p, fila, body.valores_fijos)
        try:
            wamid = enviar_mensaje(client, p, c.telefono, params)
        except MetaError as e:
            raise error("META_ERROR", f"{e.titulo}. {e.detalle or ''}".strip(), status.HTTP_502_BAD_GATEWAY)
        svc.registrar_saliente(db, c, AutorMensaje.OPERADOR, renderizar(p, params), wamid, usuario_id=usuario.id,
                               tipo="plantilla")
    svc.marcar_respuesta_humana(c, usuario.id)
    db.commit()
    return _detalle(db, c)


@router.post("/conversaciones/{conv_id}/{accion}", summary="Tomar, devolver al agente, cerrar o marcar leída")
def accion(conv_id: int, accion: str, db: Session = Depends(get_db), usuario: Socio = passport.authenticate("jwt")):
    c = _get(db, conv_id, bloquear=True)
    if accion == "tomar":
        svc.tomar(c, usuario.id)
    elif accion == "devolver-agente":
        svc.devolver_agente(c)
    elif accion == "cerrar":
        svc.cerrar(c, "MANUAL")
    elif accion == "marcar-leida":
        c.no_leidos = 0
    else:
        raise error("ACCION_INVALIDA", "Acción desconocida", status.HTTP_404_NOT_FOUND)
    db.commit()
    return _detalle(db, c)


@router.put("/conversaciones/{conv_id}/socio", summary="Vincular la conversación a un socio")
def vincular(conv_id: int, body: VincularSocio, db: Session = Depends(get_db), _: Socio = passport.authenticate("jwt")):
    c = _get(db, conv_id, bloquear=True)
    if db.get(Socio, body.socio_id) is None:
        raise error("SOCIO_NO_ENCONTRADO", "Socio no encontrado", status.HTTP_404_NOT_FOUND)
    c.socio_id = body.socio_id
    db.commit()
    return _detalle(db, c)
