"""Cliente mínimo de la WhatsApp Cloud API (Graph API de Meta).

Referencia: developers.facebook.com/docs/whatsapp/cloud-api. Se inyecta con `get_meta_client`
para poder reemplazarlo en los tests.
"""
import httpx
from fastapi import Depends
from sqlalchemy.orm import Session

from app.database import get_db
from app.services.whatsapp.config import ConfigWhatsapp, obtener_config

GRAPH_URL = "https://graph.facebook.com"
TIMEOUT = 15.0


class MetaError(Exception):
    def __init__(self, codigo: int | None, titulo: str, detalle: str | None = None,
                 subcodigo: int | None = None, http_status: int | None = None):
        super().__init__(f"{codigo} {titulo}")
        self.codigo = codigo
        self.titulo = titulo
        self.detalle = detalle
        self.subcodigo = subcodigo
        self.http_status = http_status

    @property
    def transitorio(self) -> bool:
        """Errores que conviene reintentar: límites de tasa y fallas del servidor de Meta."""
        return self.codigo in (4, 80007, 130429, 131056, 131000, 2) or (self.http_status or 0) >= 500

    def as_dict(self) -> dict:
        return {"codigo": self.codigo, "subcodigo": self.subcodigo, "mensaje": self.titulo, "detalle": self.detalle}


class MetaClient:
    def __init__(self, cfg: ConfigWhatsapp, http: httpx.Client | None = None):
        self.cfg = cfg
        self._http = http

    # ── HTTP ──────────────────────────────────────────────────────────────────
    def _request(self, metodo: str, ruta: str, **kwargs) -> dict:
        if not self.cfg.access_token:
            raise MetaError(None, "Falta el access token en la configuración")
        url = f"{GRAPH_URL}/{self.cfg.graph_api_version}/{ruta.lstrip('/')}"
        headers = {"Authorization": f"Bearer {self.cfg.access_token}"}
        try:
            if self._http is not None:
                resp = self._http.request(metodo, url, headers=headers, timeout=TIMEOUT, **kwargs)
            else:
                with httpx.Client(timeout=TIMEOUT) as http:
                    resp = http.request(metodo, url, headers=headers, **kwargs)
        except httpx.HTTPError as e:
            raise MetaError(None, "No se pudo conectar con Meta", str(e)[:300], http_status=599) from e
        try:
            data = resp.json()
        except ValueError:
            data = {}
        if resp.status_code >= 400 or "error" in data:
            err = data.get("error") or {}
            detalle = (err.get("error_data") or {}).get("details") or err.get("error_user_msg")
            raise MetaError(err.get("code"), err.get("message") or f"HTTP {resp.status_code}",
                            detalle, err.get("error_subcode"), resp.status_code)
        return data

    # ── Número / cuenta ───────────────────────────────────────────────────────
    def info_numero(self) -> dict:
        return self._request(
            "GET", self.cfg.phone_number_id or "",
            params={"fields": "display_phone_number,verified_name,quality_rating,messaging_limit_tier"},
        )

    # ── Mensajes ──────────────────────────────────────────────────────────────
    def enviar_plantilla(self, telefono: str, nombre: str, idioma: str, components: list[dict]) -> str:
        """Envía un mensaje de plantilla y devuelve el wamid."""
        template: dict = {"name": nombre, "language": {"code": idioma}}
        if components:
            template["components"] = components
        data = self._request("POST", f"{self.cfg.phone_number_id}/messages", json={
            "messaging_product": "whatsapp", "recipient_type": "individual",
            "to": telefono, "type": "template", "template": template,
        })
        return data["messages"][0]["id"]

    def enviar_texto(self, telefono: str, texto: str) -> str:
        """Solo válido dentro de la ventana de 24 h (o a números de prueba)."""
        data = self._request("POST", f"{self.cfg.phone_number_id}/messages", json={
            "messaging_product": "whatsapp", "to": telefono, "type": "text", "text": {"body": texto},
        })
        return data["messages"][0]["id"]

    # ── Plantillas ────────────────────────────────────────────────────────────
    def crear_plantilla(self, payload: dict) -> dict:
        return self._request("POST", f"{self.cfg.waba_id}/message_templates", json=payload)

    def listar_plantillas(self) -> list[dict]:
        salida: list[dict] = []
        params: dict | None = {"limit": 100, "fields": "id,name,language,status,category,components,rejected_reason"}
        ruta = f"{self.cfg.waba_id}/message_templates"
        for _ in range(50):  # tope de páginas
            data = self._request("GET", ruta, params=params)
            salida += data.get("data", [])
            despues = (data.get("paging") or {}).get("cursors", {}).get("after")
            if not (data.get("paging") or {}).get("next") or not despues:
                break
            params = {**(params or {}), "after": despues}
        return salida


def get_meta_client(db: Session = Depends(get_db)) -> MetaClient:
    return MetaClient(obtener_config(db))
