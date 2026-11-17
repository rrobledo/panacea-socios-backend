from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth import passport
from app.auth.utils import hash_password
from app.config import settings
from app.database import get_db
from app.models.perfil import PerfilSocio
from app.models.socio import Socio
from app.schemas.perfil import PerfilSocioResponse
from app.services.puntos import error as error_negocio
from app.schemas.socio import SocioCreate, SocioResponse, SocioUpdate
from app.services.whatsapp.config import obtener_config as whatsapp_config
from app.services.whatsapp.estados import al_cambiar_telefono

router = APIRouter(prefix="/socios", tags=["Socios"])


def _get_or_404(socio_id: int, db: Session) -> Socio:
    socio = db.get(Socio, socio_id)
    if not socio:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Socio no encontrado")
    return socio


@router.get("/", response_model=list[SocioResponse], summary="Listar socios")
def list_socios(
    skip: int = 0,
    limit: int = 100,
    dni: str | None = None,
    name: str | None = None,
    db: Session = Depends(get_db),
    _: Socio = passport.authenticate("jwt"),
):
    """Retorna la lista paginada de socios. Requiere autenticación."""
    q = db.query(Socio)
    if dni is not None:
        q = q.filter(Socio.dni == dni)
    if name is not None:
        pattern = func.concat('%', func.unaccent(name), '%')
        q = q.filter(func.unaccent(Socio.nombre_apellido).ilike(pattern))
    return q.offset(skip).limit(limit).all()


@router.post("/", response_model=SocioResponse, status_code=status.HTTP_201_CREATED, summary="Crear socio")
def create_socio(
    body: SocioCreate,
    db: Session = Depends(get_db),
    _: Socio = passport.authenticate("jwt"),
):
    """Crea un nuevo socio. Requiere autenticación. DNI y email deben ser únicos."""
    socio = Socio(**body.model_dump())
    al_cambiar_telefono(socio, whatsapp_config(db).prefijo_pais)
    db.add(socio)
    try:
        db.commit()
        db.refresh(socio)
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="DNI o email ya registrado")
    return socio


@router.get("/me", response_model=SocioResponse, summary="Obtener perfil propio")
def get_me(current_socio: Socio = passport.authenticate("jwt")):
    """Retorna el perfil del socio autenticado. `es_admin` indica si su email está en ADMIN_EMAILS."""
    resp = SocioResponse.model_validate(current_socio)
    resp.es_admin = (current_socio.email or "").lower() in settings.admin_emails_set
    return resp


@router.get("/{socio_id}", response_model=SocioResponse, summary="Obtener socio")
def get_socio(
    socio_id: int,
    db: Session = Depends(get_db),
    _: Socio = passport.authenticate("jwt"),
):
    """Retorna los datos de un socio por su ID. Requiere autenticación."""
    return _get_or_404(socio_id, db)


@router.put("/{socio_id}", response_model=SocioResponse, summary="Actualizar socio")
def update_socio(
    socio_id: int,
    body: SocioUpdate,
    db: Session = Depends(get_db),
    _: Socio = passport.authenticate("jwt"),
):
    """Actualiza parcialmente los datos de un socio. Requiere autenticación."""
    socio = _get_or_404(socio_id, db)
    data = body.model_dump(exclude_unset=True)
    if "password" in data:
        socio.password_hash = hash_password(data.pop("password"))
    telefono_anterior = socio.telefono
    for field, value in data.items():
        setattr(socio, field, value)
    if "telefono" in data and data["telefono"] != telefono_anterior:
        al_cambiar_telefono(socio, whatsapp_config(db).prefijo_pais)
    try:
        db.commit()
        db.refresh(socio)
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="DNI o email ya registrado")
    return socio


@router.delete("/{socio_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Eliminar socio")
def delete_socio(
    socio_id: int,
    db: Session = Depends(get_db),
    _: Socio = passport.authenticate("jwt"),
):
    """Elimina un socio y sus preguntas asociadas. Requiere autenticación."""
    socio = _get_or_404(socio_id, db)
    db.delete(socio)
    db.commit()


@router.get("/{socio_id}/preferencias", response_model=PerfilSocioResponse, summary="Gustos y preferencias del socio")
def get_preferencias(
    socio_id: int,
    db: Session = Depends(get_db),
    _: Socio = passport.authenticate("jwt"),
):
    """Perfil de gustos generado con IA a partir de sus compras (se actualiza a diario).

    404 `SOCIO_NO_ENCONTRADO` o `PERFIL_NO_DISPONIBLE` (todavía no se generó).
    """
    if db.get(Socio, socio_id) is None:
        raise error_negocio("SOCIO_NO_ENCONTRADO", "Socio no encontrado", status.HTTP_404_NOT_FOUND)
    perfil = db.get(PerfilSocio, socio_id)
    if perfil is None:
        raise error_negocio("PERFIL_NO_DISPONIBLE", "Todavía no hay perfil de preferencias para este socio", status.HTTP_404_NOT_FOUND)
    return perfil
