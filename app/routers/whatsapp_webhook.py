"""Webhook público de la WhatsApp Cloud API (verificación, estados, mensajes entrantes, plantillas)."""
import json
import logging

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import JSONResponse, PlainTextResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.services.whatsapp import webhook as svc
from app.services.whatsapp.config import obtener_config

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/whatsapp/webhook", tags=["WhatsApp · Webhook"])


@router.get("", summary="Verificación del webhook (Meta)", response_class=PlainTextResponse)
def verificar(request: Request, db: Session = Depends(get_db)):
    """Meta llama con `hub.mode=subscribe`, `hub.verify_token` y `hub.challenge`; se responde el challenge."""
    p = request.query_params
    cfg = obtener_config(db)
    if p.get("hub.mode") == "subscribe" and cfg.webhook_verify_token and p.get("hub.verify_token") == cfg.webhook_verify_token:
        return PlainTextResponse(p.get("hub.challenge") or "")
    return PlainTextResponse("forbidden", status_code=status.HTTP_403_FORBIDDEN)


@router.post("", summary="Notificaciones de Meta (firmadas con X-Hub-Signature-256)")
async def recibir(request: Request, db: Session = Depends(get_db)):
    """Valida la firma HMAC-SHA256 con el app secret, guarda cada cambio en `whatsapp_eventos` y lo procesa.
    Responde 200 a toda notificación válida (aunque no se encuentre el mensaje) para que Meta no reintente."""
    cuerpo = await request.body()
    cfg = obtener_config(db)
    if not cfg.app_secret:
        return JSONResponse({"detail": "app secret no configurado"}, status_code=status.HTTP_503_SERVICE_UNAVAILABLE)
    if not svc.firma_valida(cuerpo, request.headers.get("x-hub-signature-256"), cfg.app_secret):
        return JSONResponse({"detail": "firma inválida"}, status_code=status.HTTP_401_UNAUTHORIZED)
    try:
        payload = json.loads(cuerpo or b"{}")
    except ValueError:
        return JSONResponse({"detail": "json inválido"}, status_code=status.HTTP_400_BAD_REQUEST)
    n = svc.procesar(db, payload, cfg)
    return {"ok": True, "eventos": n}
