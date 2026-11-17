from datetime import date, datetime, timezone
from typing import Annotated, Literal

from pydantic import BaseModel, Field, PlainSerializer


def _utc(dt: datetime | None) -> datetime | None:
    """Los timestamps se guardan en UTC naive; se exponen con zona (sufijo Z)."""
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def a_utc_naive(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt


Fecha = Annotated[datetime | None, PlainSerializer(_utc)]


# ── Configuración ─────────────────────────────────────────────────────────────

class Tarifas(BaseModel):
    marketing: float | None = Field(None, ge=0)
    utility: float | None = Field(None, ge=0)
    service: float | None = Field(None, ge=0)
    moneda: str = Field("USD", max_length=5)


class ConfiguracionBase(BaseModel):
    graph_api_version: str = Field("v21.0", pattern=r"^v\d+\.\d+$")
    phone_number_id: str | None = Field(None, max_length=40)
    waba_id: str | None = Field(None, max_length=40)
    app_id: str | None = Field(None, max_length=40)
    idioma_defecto: str = Field("es_AR", max_length=10)
    prefijo_pais: str = Field("549", pattern=r"^\d{1,5}$")
    numero_prueba: str | None = Field(None, max_length=30)
    tamanio_lote: int = Field(50, ge=1, le=500)
    pausa_lotes_seg: int = Field(0, ge=0, le=3600)
    palabras_baja: list[str] = Field(default_factory=lambda: ["BAJA", "STOP"])
    codigos_invalidan: list[int] = Field(default_factory=lambda: [131026])
    tarifas: Tarifas = Field(default_factory=Tarifas)
    activo: bool = False


class ConfiguracionUpdate(ConfiguracionBase):
    """Los secretos vacíos o ausentes conservan el valor guardado."""
    access_token: str | None = None
    app_secret: str | None = None
    webhook_verify_token: str | None = None


class ConfiguracionResponse(ConfiguracionBase):
    configurado: bool
    access_token_cargado: bool
    access_token_final: str | None
    app_secret_cargado: bool
    app_secret_final: str | None
    webhook_verify_token_cargado: bool
    webhook_verify_token_final: str | None
    webhook_url: str
    actualizado_por: str | None = None
    actualizado_en: Fecha = None


class MensajePruebaRequest(BaseModel):
    telefono: str | None = Field(None, max_length=30, description="Por defecto, el número de prueba configurado")
    plantilla_id: int | None = Field(None, description="Plantilla local; si no se indica se usa hello_world (en_US)")


# ── Plantillas ────────────────────────────────────────────────────────────────

class Boton(BaseModel):
    tipo: Literal["QUICK_REPLY", "URL"]
    texto: str = Field(..., max_length=25)
    url: str | None = Field(None, max_length=2000)


class Variable(BaseModel):
    n: int = Field(..., ge=1, le=50)
    en: Literal["cuerpo", "encabezado"] = "cuerpo"
    origen: Literal["campo", "texto_fijo"]
    campo: str | None = None
    texto: str | None = Field(None, max_length=1000)
    ejemplo: str = Field("", max_length=1000)
    defecto: str | None = Field(None, max_length=1000)


class PlantillaIn(BaseModel):
    nombre_meta: str = Field(..., max_length=512)
    nombre: str = Field(..., min_length=1, max_length=200)
    categoria: Literal["MARKETING", "UTILITY"] = "MARKETING"
    idioma: str = Field("es_AR", max_length=10)
    encabezado: str | None = Field(None, max_length=200)
    cuerpo: str = Field(..., max_length=2000)
    pie: str | None = Field(None, max_length=200)
    botones: list[Boton] = Field(default_factory=list)
    variables: list[Variable] = Field(default_factory=list)


class PlantillaResponse(BaseModel):
    id: int
    nombre_meta: str
    nombre: str
    categoria: str
    idioma: str
    encabezado: str | None
    cuerpo: str
    pie: str | None
    botones: list[dict]
    variables: list[dict]
    estado: str
    motivo_rechazo: str | None
    meta_template_id: str | None
    origen: str
    archivada: bool
    creado_por: str | None
    creado_en: Fecha
    actualizado_en: Fecha = None
    campanias: int = 0

    model_config = {"from_attributes": True}


class VistaPreviaRequest(BaseModel):
    socio_id: int | None = None
    valores_fijos: dict[str, str] = Field(default_factory=dict)


class VistaPreviaResponse(BaseModel):
    texto: str
    parametros: dict


# ── Campañas ──────────────────────────────────────────────────────────────────

class Audiencia(BaseModel):
    tipo: Literal["PREFERENCIA", "TODOS", "CUMPLEANIOS", "MANUAL"]
    q: str | None = Field(None, max_length=100)
    incluir_resumen: bool = False
    lugar: str | None = Field(None, max_length=200)
    desde: date | None = None
    hasta: date | None = None
    socio_ids: list[int] = Field(default_factory=list, max_length=20000)
    excluidos: list[int] = Field(default_factory=list, max_length=20000)


class CampaniaIn(BaseModel):
    nombre: str = Field(..., min_length=1, max_length=200)
    descripcion: str | None = Field(None, max_length=2000)
    plantilla_id: int
    audiencia: Audiencia
    valores_fijos: dict[str, str] = Field(default_factory=dict)


class EnviarRequest(BaseModel):
    programada_para: datetime | None = None


class EnvioMasivoIn(BaseModel):
    plantilla_id: int
    audiencia: Audiencia
    valores_fijos: dict[str, str] = Field(default_factory=dict)
    descripcion: str | None = Field(None, max_length=2000)


class EstadoSocioRequest(BaseModel):
    estado: Literal["DESCONOCIDO", "VALIDO", "INVALIDO", "BAJA"]
    motivo: str = Field(..., min_length=3, max_length=300)
