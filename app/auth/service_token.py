"""Autenticación de servicio a servicio con un token compartido (service token).

El cliente lo envía en `Authorization: Bearer <token>` o en `X-Service-Token: <token>`.
Los tokens válidos se configuran en la variable SERVICE_TOKENS (separados por coma).
"""
import hmac
import logging

from fastapi import Header, HTTPException, status

from app.config import settings

logger = logging.getLogger(__name__)

MIN_LARGO = 32


def _token_del_header(authorization: str | None, x_service_token: str | None) -> str | None:
    if x_service_token and x_service_token.strip():
        return x_service_token.strip()
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip() or None
    return None


def require_service_token(
    authorization: str | None = Header(None),
    x_service_token: str | None = Header(None, alias="X-Service-Token"),
) -> None:
    validos = [t for t in settings.service_tokens_list if len(t) >= MIN_LARGO]
    if not validos:
        # Sin tokens configurados el endpoint queda cerrado (nunca abierto por defecto)
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="SERVICE_TOKENS no configurado")
    token = _token_del_header(authorization, x_service_token)
    # Comparación en tiempo constante contra todos los tokens (no corta en el primero)
    ok = False
    for valido in validos:
        if token is not None and hmac.compare_digest(token.encode(), valido.encode()):
            ok = True
    if not ok:
        logger.warning("Service token inválido o ausente")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="service token inválido o ausente",
            headers={"WWW-Authenticate": "Bearer"},
        )
