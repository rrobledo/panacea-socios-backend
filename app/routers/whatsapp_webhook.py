"""Webhook público de la WhatsApp Cloud API (verificación, estados, mensajes entrantes, plantillas)."""
import json
import logging

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import JSONResponse, PlainTextResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.services.whatsapp import respuestas
from app.services.whatsapp import webhook as svc
from app.services.whatsapp.agente import get_agente_client
from app.services.whatsapp.config import obtener_config
from app.services.whatsapp.meta_client import MetaClient, get_meta_client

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
async def recibir(request: Request, db: Session = Depends(get_db), client: MetaClient = Depends(get_meta_client),
                  agente_client=Depends(get_agente_client)):
    """Valida la firma HMAC-SHA256 con el app secret, guarda cada cambio en `whatsapp_eventos` y lo procesa.
    Después responde los mensajes entrantes (acción del botón o agente con IA); si algo falla la conversación
    queda pendiente de una persona. Responde 200 a toda notificación válida para que Meta no reintente."""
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
    pendientes: list[tuple[int, int]] = []
    n = svc.procesar(db, payload, cfg, pendientes)
    if pendientes:
        respuestas.despachar(db, pendientes, client, agente_client, cfg)
    return {"ok": True, "eventos": n, "respuestas": len(pendientes)}
