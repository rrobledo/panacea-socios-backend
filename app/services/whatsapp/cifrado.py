"""Cifrado simétrico (Fernet) de los secretos de la integración con Meta."""
import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken

from app.config import settings


def _fernet() -> Fernet:
    clave = settings.whatsapp_encryption_key.strip()
    if not clave:
        clave = base64.urlsafe_b64encode(hashlib.sha256(settings.secret_key.encode()).digest()).decode()
    return Fernet(clave.encode())


def cifrar(texto: str | None) -> str | None:
    if not texto:
        return None
    return _fernet().encrypt(texto.encode()).decode()


def descifrar(token: str | None) -> str | None:
    """Devuelve None si no hay valor o si no se puede descifrar (clave rotada)."""
    if not token:
        return None
    try:
        return _fernet().decrypt(token.encode()).decode()
    except InvalidToken:
        return None
