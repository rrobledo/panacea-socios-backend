"""Perfiles del agente con IA que responde las conversaciones de WhatsApp."""
from datetime import datetime

from fastapi import APIRouter, Depends, status
from sqlalchemy import update
from sqlalchemy.orm import Session

from app.auth import passport
from app.database import get_db
from app.models.socio import Socio
from app.models.whatsapp import WhatsappAgente, WhatsappCampania
from app.schemas.whatsapp import AgenteIn, ProbarAgenteRequest, _utc
from app.services.puntos import error
from app.services.whatsapp import agente as svc
from app.services.whatsapp.config import obtener_config

router = APIRouter(prefix="/whatsapp/agentes", tags=["WhatsApp · Agente"])


def _get(db: Session, agente_id: int) -> WhatsappAgente:
    a = db.get(WhatsappAgente, agente_id)
    if a is None:
        raise error("AGENTE_NO_ENCONTRADO", "Perfil de agente no encontrado", status.HTTP_404_NOT_FOUND)
    return a


def _dict(db: Session, a: WhatsappAgente) -> dict:
    campanias = db.query(WhatsappCampania.id).filter(WhatsappCampania.agente_id == a.id).count()
    return {
        "id": a.id, "nombre": a.nombre, "prompt_sistema": a.prompt_sistema, "faq": a.faq or [],
        "reglas_derivacion": a.reglas_derivacion or [], "max_respuestas": a.max_respuestas, "modelo": a.modelo,
        "mensaje_derivacion": a.mensaje_derivacion, "activo": a.activo, "por_defecto": a.por_defecto,
        "campanias": campanias, "creado_por": a.creado_por, "creado_en": _utc(a.creado_en),
        "actualizado_en": _utc(a.actualizado_en),
    }


def _aplicar(db: Session, a: WhatsappAgente, body: AgenteIn) -> None:
    datos = body.model_dump()
    datos["reglas_derivacion"] = [r.strip() for r in datos["reglas_derivacion"] if r and r.strip()]
    datos["mensaje_derivacion"] = (datos["mensaje_derivacion"] or "").strip() or None
    por_defecto = datos.pop("por_defecto")
    for k, v in datos.items():
        setattr(a, k, v)
    if por_defecto and not a.por_defecto:
        db.execute(update(WhatsappAgente).where(WhatsappAgente.por_defecto.is_(True)).values(por_defecto=False))
        db.flush()
        a.por_defecto = True
    elif not por_defecto and a.por_defecto:
        raise error("AGENTE_POR_DEFECTO", "Siempre tiene que haber un perfil por defecto: marcá otro como "
                    "por defecto en lugar de desmarcar este", status.HTTP_409_CONFLICT)


@router.get("", summary="Listar perfiles de agente")
def listar(db: Session = Depends(get_db), _: Socio = passport.authenticate("jwt")):
    filas = db.query(WhatsappAgente).order_by(WhatsappAgente.por_defecto.desc(), WhatsappAgente.nombre).all()
    return [_dict(db, a) for a in filas]


@router.get("/{agente_id}", summary="Obtener perfil de agente")
def obtener(agente_id: int, db: Session = Depends(get_db), _: Socio = passport.authenticate("jwt")):
    return _dict(db, _get(db, agente_id))


@router.post("", status_code=status.HTTP_201_CREATED, summary="Crear perfil de agente")
def crear(body: AgenteIn, db: Session = Depends(get_db), usuario: Socio = passport.authenticate("jwt")):
    a = WhatsappAgente(creado_por=usuario.email, por_defecto=False)
    db.add(a)
    # El primer perfil siempre es el por defecto
    if db.query(WhatsappAgente.id).filter(WhatsappAgente.por_defecto.is_(True)).first() is None:
        body.por_defecto = True
    _aplicar(db, a, body)
    db.commit()
    db.refresh(a)
    return _dict(db, a)


@router.put("/{agente_id}", summary="Editar perfil de agente")
def editar(agente_id: int, body: AgenteIn, db: Session = Depends(get_db), _: Socio = passport.authenticate("jwt")):
    a = _get(db, agente_id)
    _aplicar(db, a, body)
    a.actualizado_en = datetime.utcnow()
    db.commit()
    db.refresh(a)
    return _dict(db, a)


@router.post("/{agente_id}/probar", summary="Chat de prueba (no envía nada a WhatsApp)")
def probar(
    agente_id: int,
    body: ProbarAgenteRequest,
    db: Session = Depends(get_db),
    _: Socio = passport.authenticate("jwt"),
    client=Depends(svc.get_agente_client),
):
    """Genera la respuesta del agente para un historial simulado, con los datos de un socio y el contexto de
    una campaña opcionales. No crea conversaciones ni envía mensajes."""
    a = _get(db, agente_id)
    campania = db.get(WhatsappCampania, body.campania_id) if body.campania_id else None
    r = svc.probar(db, a, client, obtener_config(db), [m.model_dump() for m in body.mensajes],
                   body.socio_id, campania, body.instruccion)
    return {"texto": r.texto, "derivar": r.derivar, "motivo": r.motivo,
            "mensaje_derivacion": svc.mensaje_derivacion(a, obtener_config(db)) if r.derivar else None,
            "meta": {k: v for k, v in r.meta.items() if k in ("modelo", "latencia_ms", "tokens_entrada", "tokens_salida")}}
