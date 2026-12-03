"""Configuración de la integración con la WhatsApp Cloud API de Meta (solo admins)."""
from datetime import datetime

from fastapi import APIRouter, Depends, status
from sqlalchemy.orm import Session

from app.auth.dependencies import require_admin
from app.database import get_db
from app.models.socio import Socio
from app.models.whatsapp import EstadoMensaje, WhatsappConfiguracion, WhatsappMensaje, WhatsappPlantilla
from app.schemas.whatsapp import ConfiguracionResponse, ConfiguracionUpdate, MensajePruebaRequest
from app.services.puntos import error
from app.services.whatsapp import config as cfg_svc
from app.services.whatsapp.cifrado import cifrar
from app.services.whatsapp.meta_client import MetaClient, MetaError, get_meta_client
from app.services.whatsapp.telefonos import normalizar
from app.services.whatsapp.variables import components_envio, renderizar, resolver_parametros

router = APIRouter(prefix="/whatsapp/configuracion", tags=["WhatsApp · Configuración"])


def _final(valor: str | None) -> str | None:
    """Últimos 4 caracteres para reconocer el secreto; si es corto no se muestra nada de él."""
    if not valor:
        return None
    return f"…{valor[-4:]}" if len(valor) >= 12 else "…"


def _respuesta(db: Session) -> ConfiguracionResponse:
    cfg = cfg_svc.obtener_config(db)
    f = cfg_svc.fila(db)
    return ConfiguracionResponse(
        graph_api_version=cfg.graph_api_version, phone_number_id=cfg.phone_number_id, waba_id=cfg.waba_id,
        app_id=cfg.app_id, idioma_defecto=cfg.idioma_defecto, prefijo_pais=cfg.prefijo_pais,
        numero_prueba=cfg.numero_prueba, tamanio_lote=cfg.tamanio_lote, pausa_lotes_seg=cfg.pausa_lotes_seg,
        palabras_baja=cfg.palabras_baja, codigos_invalidan=cfg.codigos_invalidan, tarifas=cfg.tarifas or {},
        activo=cfg.activo, configurado=cfg.configurado,
        ventana_atribucion_horas=cfg.ventana_atribucion_horas, cierre_inactividad_horas=cfg.cierre_inactividad_horas,
        agente_global_activo=cfg.agente_global_activo, horario_atencion=cfg.horario_atencion,
        access_token_cargado=bool(cfg.access_token), access_token_final=_final(cfg.access_token),
        app_secret_cargado=bool(cfg.app_secret), app_secret_final=_final(cfg.app_secret),
        webhook_verify_token_cargado=bool(cfg.webhook_verify_token),
        webhook_verify_token_final=_final(cfg.webhook_verify_token),
        webhook_url=cfg_svc.webhook_url(),
        actualizado_por=f.actualizado_por if f else None, actualizado_en=f.actualizado_en if f else None,
    )


@router.get("", response_model=ConfiguracionResponse, summary="Configuración de WhatsApp (secretos enmascarados)")
def get_configuracion(db: Session = Depends(get_db), _: Socio = Depends(require_admin)):
    """Devuelve la configuración con los secretos enmascarados (solo si están cargados y sus últimos 4
    caracteres) y la URL del webhook que hay que cargar en Meta."""
    return _respuesta(db)


@router.put("", response_model=ConfiguracionResponse, summary="Guardar la configuración de WhatsApp")
def put_configuracion(body: ConfiguracionUpdate, db: Session = Depends(get_db), admin: Socio = Depends(require_admin)):
    """Guarda la configuración (fila única). Los secretos se cifran; si llegan vacíos se conservan."""
    f = cfg_svc.fila(db, bloquear=True)
    if f is None:
        f = WhatsappConfiguracion(id=cfg_svc.CONFIG_ID)
        db.add(f)
    datos = body.model_dump(exclude={"access_token", "app_secret", "webhook_verify_token"})
    datos["palabras_baja"] = [p.strip() for p in datos["palabras_baja"] if p and p.strip()]
    for k, v in datos.items():
        if isinstance(v, str):
            v = v.strip() or None if k in ("phone_number_id", "waba_id", "app_id", "numero_prueba") else v.strip()
        setattr(f, k, v)
    for secreto in ("access_token", "app_secret", "webhook_verify_token"):
        valor = (getattr(body, secreto) or "").strip()
        if valor:
            setattr(f, f"{secreto}_cifrado", cifrar(valor))
    f.actualizado_por = admin.email
    f.actualizado_en = datetime.utcnow()
    db.commit()
    return _respuesta(db)


@router.post("/probar", summary="Probar la conexión con Meta")
def probar(_: Socio = Depends(require_admin), client: MetaClient = Depends(get_meta_client)):
    """Consulta los datos del número en la Graph API: número visible, nombre verificado y quality rating."""
    if not client.cfg.access_token or not client.cfg.phone_number_id:
        return {"ok": False, "codigo": None, "mensaje": "Falta cargar el access token o el Phone number ID"}
    try:
        info = client.info_numero()
    except MetaError as e:
        return {"ok": False, **e.as_dict()}
    return {
        "ok": True,
        "display_phone_number": info.get("display_phone_number"),
        "verified_name": info.get("verified_name"),
        "quality_rating": info.get("quality_rating"),
        "messaging_limit_tier": info.get("messaging_limit_tier"),
    }


@router.post("/mensaje-prueba", summary="Enviar un mensaje de prueba")
def mensaje_prueba(
    body: MensajePruebaRequest,
    db: Session = Depends(get_db),
    _: Socio = Depends(require_admin),
    client: MetaClient = Depends(get_meta_client),
):
    """Envía `hello_world` (en_US) o una plantilla local (con sus ejemplos) al número de prueba o al indicado.
    El mensaje queda en el historial sin campaña."""
    cfg = client.cfg
    if not cfg.access_token or not cfg.phone_number_id:
        raise error("WHATSAPP_NO_CONFIGURADO", "Falta cargar el access token o el Phone number ID")
    telefono = normalizar(body.telefono or cfg.numero_prueba, cfg.prefijo_pais)
    if not telefono:
        raise error("TELEFONO_INVALIDO", "Indicá un número válido o cargá el número de prueba", status.HTTP_422_UNPROCESSABLE_ENTITY)
    plantilla = None
    if body.plantilla_id:
        plantilla = db.get(WhatsappPlantilla, body.plantilla_id)
        if plantilla is None:
            raise error("PLANTILLA_NO_ENCONTRADA", "Plantilla no encontrada", status.HTTP_404_NOT_FOUND)
        params = resolver_parametros(plantilla, None, usar_ejemplo=True)
        nombre, idioma, texto = plantilla.nombre_meta, plantilla.idioma, renderizar(plantilla, params)
    else:
        params, nombre, idioma, texto = {}, "hello_world", "en_US", "hello_world"
    try:
        wamid = client.enviar_plantilla(telefono, nombre, idioma, components_envio(params))
    except MetaError as e:
        return {"ok": False, **e.as_dict()}
    db.add(WhatsappMensaje(
        campania_id=None, socio_id=None, telefono=telefono, plantilla_id=plantilla.id if plantilla else None,
        parametros=params, texto=f"[Prueba] {texto}", estado=EstadoMensaje.ENVIADO, intentos=1,
        wamid=wamid, enviado_en=datetime.utcnow(),
    ))
    db.commit()
    return {"ok": True, "wamid": wamid, "telefono": telefono}
