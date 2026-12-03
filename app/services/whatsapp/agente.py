"""Agente con IA que responde las conversaciones de WhatsApp (Claude, API de Mensajes).

Una llamada por mensaje entrante, con el historial de la conversación y una sola herramienta,
`derivar_a_humano`. Cualquier falla (error, timeout, rechazo, respuesta vacía) deriva a una persona.
"""
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

import anthropic
from sqlalchemy.orm import Session

from app.config import settings
from app.models.whatsapp import (
    AutorMensaje, DireccionMensaje, WhatsappAgente, WhatsappCampania, WhatsappConversacion,
    WhatsappConversacionMensaje,
)
from app.services.whatsapp.config import ConfigWhatsapp
from app.services.whatsapp.variables import CAMPOS_SOCIO, datos_socios

logger = logging.getLogger(__name__)

ZONA = ZoneInfo("America/Argentina/Buenos_Aires")
HISTORIAL = 30
TIMEOUT_SEG = 20.0
MAX_TOKENS = 4000
ESFUERZO = "low"  # respuestas breves de chat
BETA_FALLBACK = "server-side-fallback-2026-07-01"
# Datos del socio que se le pasan al modelo: el catálogo de variables sin datos sensibles
CAMPOS_AGENTE = ("primer_nombre", "nombre_completo", "saldo_puntos", "sucursal_principal",
                 "fecha_nacimiento", "preferencia_principal")
DIAS = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")
TIPOS_NO_LEGIBLES = {"audio", "imagen", "video", "documento", "sticker", "otro"}

PROMPT_BASE = """Sos el asistente de Panacea que atiende a los socios del club por WhatsApp.

Cómo responder:
- En español rioplatense, con amabilidad y en pocas líneas: es un chat de WhatsApp, no un correo.
- Usá solo la información de estas instrucciones, del contexto de la campaña, de las preguntas frecuentes y de los datos del socio. Si no tenés el dato, no lo inventes: decilo y ofrecé que lo contacte una persona.
- No prometas descuentos, plazos, reintegros ni excepciones que no estén escritos acá.
- No uses formato Markdown (ni títulos ni tablas); a lo sumo, *negrita* de WhatsApp.

Cuándo derivar: llamá a la herramienta derivar_a_humano (sin responder vos) cuando el socio tenga un reclamo, un problema con un cobro o con sus puntos, pida hablar con una persona, la consulta toque alguno de los temas de derivación indicados más abajo, o no puedas resolverla con la información que tenés."""

HERRAMIENTA_DERIVAR = {
    "name": "derivar_a_humano",
    "description": ("Pasa la conversación a una persona del equipo de Panacea. Usala cuando no puedas o no "
                    "debas resolver la consulta (reclamos, cobros, pedidos de hablar con alguien, temas fuera "
                    "de la información disponible). Después de usarla no respondas nada más."),
    "input_schema": {
        "type": "object",
        "properties": {"motivo": {"type": "string", "description": "Motivo breve, para el equipo"}},
        "required": ["motivo"],
        "additionalProperties": False,
    },
    "strict": True,
}

MENSAJE_DERIVACION = "Gracias por tu mensaje. Una persona del equipo de Panacea va a continuar la conversación."


@dataclass
class Resultado:
    texto: str | None = None
    derivar: bool = False
    motivo: str | None = None
    meta: dict = field(default_factory=dict)


def get_agente_client():
    """Cliente de Claude para el agente (se reemplaza en los tests). None si no hay API key."""
    if not settings.anthropic_api_key:
        return None
    return anthropic.Anthropic(api_key=settings.anthropic_api_key, max_retries=0)


# ── Horario de atención ──────────────────────────────────────────────────────

def en_horario(momento_utc: datetime, horario: dict) -> bool:
    local = momento_utc.replace(tzinfo=ZoneInfo("UTC")).astimezone(ZONA)
    if local.isoweekday() not in (horario.get("dias") or []):
        return False
    hhmm = local.strftime("%H:%M")
    return (horario.get("desde") or "00:00") <= hhmm < (horario.get("hasta") or "23:59")


def _hora(h: str) -> str:
    hh, mm = h.split(":")
    return f"{int(hh)}" if mm == "00" else f"{int(hh)}:{mm}"


def describir_horario(horario: dict) -> str:
    """"de lunes a viernes de 9 a 18 h" (o la lista de días si no son consecutivos)."""
    dias = sorted(set(horario.get("dias") or []))
    if not dias:
        return "en nuestro horario de atención"
    if len(dias) > 1 and dias == list(range(dias[0], dias[-1] + 1)):
        txt_dias = f"de {DIAS[dias[0] - 1]} a {DIAS[dias[-1] - 1]}"
    elif len(dias) == 1:
        txt_dias = f"los {DIAS[dias[0] - 1]}" if dias[0] < 6 else f"los {DIAS[dias[0] - 1]}s"
    else:
        nombres = [DIAS[d - 1] for d in dias]
        txt_dias = "los " + ", ".join(nombres[:-1]) + " y " + nombres[-1]
    return f"{txt_dias} de {_hora(horario.get('desde', '09:00'))} a {_hora(horario.get('hasta', '18:00'))} h"


def mensaje_derivacion(perfil: WhatsappAgente | None, cfg: ConfigWhatsapp, momento: datetime | None = None) -> str:
    base = (perfil.mensaje_derivacion if perfil and perfil.mensaje_derivacion else MENSAJE_DERIVACION).strip()
    if not en_horario(momento or datetime.utcnow(), cfg.horario_atencion):
        base += f" Nuestro horario de atención es {describir_horario(cfg.horario_atencion)}: te vamos a responder en ese horario."
    return base


# ── Perfil y estado ───────────────────────────────────────────────────────────

def perfil_por_defecto(db: Session) -> WhatsappAgente | None:
    return db.query(WhatsappAgente).filter(WhatsappAgente.por_defecto.is_(True)).first()


def perfil_para(db: Session, campania: WhatsappCampania | None) -> WhatsappAgente | None:
    if campania is not None and campania.agente_id:
        p = db.get(WhatsappAgente, campania.agente_id)
        if p is not None:
            return p
    return perfil_por_defecto(db)


def motivo_inactivo(cfg: ConfigWhatsapp, perfil: WhatsappAgente | None, campania: WhatsappCampania | None,
                    client) -> str | None:
    """Por qué el agente no puede responder ahora (None si puede)."""
    if not cfg.agente_global_activo:
        return "Agente desactivado en la configuración"
    if perfil is None:
        return "No hay un perfil de agente configurado"
    if not perfil.activo:
        return f"El perfil de agente \"{perfil.nombre}\" está pausado"
    if campania is not None and not campania.agente_activo:
        return "El agente está pausado para esta campaña"
    if client is None:
        return "Falta la API key de Anthropic"
    return None


# ── Prompt ────────────────────────────────────────────────────────────────────

def datos_para_agente(db: Session, socio_id: int | None) -> dict:
    if not socio_id:
        return {}
    fila = datos_socios(db, [socio_id], set(CAMPOS_AGENTE)).get(socio_id)
    if fila is None:
        return {}
    salida = {}
    for campo in CAMPOS_AGENTE:
        etiqueta, _, funcion, _ = CAMPOS_SOCIO[campo]
        valor = funcion(fila)
        if valor:
            salida[etiqueta] = str(valor)
    return salida


def armar_sistema(perfil: WhatsappAgente, campania: WhatsappCampania | None, datos: dict, cfg: ConfigWhatsapp,
                  instruccion: str | None = None, previos: list[str] | None = None) -> str:
    partes = [PROMPT_BASE]
    if (perfil.prompt_sistema or "").strip():
        partes.append("Instrucciones de Panacea:\n" + perfil.prompt_sistema.strip())
    if perfil.reglas_derivacion:
        partes.append("Temas que siempre se derivan a una persona:\n" +
                      "\n".join(f"- {r}" for r in perfil.reglas_derivacion if r and r.strip()))
    if perfil.faq:
        partes.append("Preguntas frecuentes:\n" + "\n\n".join(
            f"P: {f.get('pregunta', '').strip()}\nR: {f.get('respuesta', '').strip()}"
            for f in perfil.faq if f.get("pregunta") and f.get("respuesta")))
    if campania is not None:
        texto = f"Campaña \"{campania.nombre}\"."
        if (campania.contexto_agente or "").strip():
            texto += "\n" + campania.contexto_agente.strip()
        partes.append("Contexto de la campaña por la que escribe el socio:\n" + texto)
    if datos:
        partes.append("Datos del socio:\n" + "\n".join(f"- {k}: {v}" for k, v in datos.items()))
    partes.append(f"Horario de atención de las personas del equipo: {describir_horario(cfg.horario_atencion)}.")
    if previos:
        partes.append("Mensajes que Panacea le envió antes de que respondiera:\n" + "\n".join(f"- {p}" for p in previos))
    if instruccion and instruccion.strip():
        partes.append("Indicación para esta respuesta:\n" + instruccion.strip())
    return "\n\n".join(partes)


def _etiqueta(m: WhatsappConversacionMensaje) -> str:
    texto = (m.texto or "").strip()
    if m.tipo == "boton":
        return f"[Tocó el botón \"{texto}\"]"
    if m.tipo in TIPOS_NO_LEGIBLES:
        return f"[Envió un {m.tipo}]"
    return texto


def historial(db: Session, conv: WhatsappConversacion) -> tuple[list[dict], list[str]]:
    """(mensajes para la API, textos salientes previos al primer mensaje del socio)."""
    filas = (db.query(WhatsappConversacionMensaje)
             .filter(WhatsappConversacionMensaje.conversacion_id == conv.id)
             .order_by(WhatsappConversacionMensaje.id.desc()).limit(HISTORIAL).all())[::-1]
    return mensajes_api([(m.direccion == DireccionMensaje.ENTRANTE, _etiqueta(m), m.autor) for m in filas])


def mensajes_api(items: list[tuple[bool, str, str]]) -> tuple[list[dict], list[str]]:
    """items: (es_del_socio, texto, autor). La API exige que el primer mensaje sea del usuario: lo que
    mandamos antes de la primera respuesta del socio va al prompt de sistema."""
    previos: list[str] = []
    mensajes: list[dict] = []
    for del_socio, texto, autor in items:
        if not texto:
            continue
        if not mensajes and not del_socio:
            previos.append(texto)
            continue
        rol = "user" if del_socio else "assistant"
        if autor == AutorMensaje.OPERADOR:
            texto = f"(Respondió una persona del equipo) {texto}"
        if mensajes and mensajes[-1]["role"] == rol:
            mensajes[-1]["content"] += "\n" + texto
        else:
            mensajes.append({"role": rol, "content": texto})
    return mensajes, previos


# ── Llamada al modelo ─────────────────────────────────────────────────────────

def generar(client, perfil: WhatsappAgente, sistema: str, mensajes: list[dict]) -> Resultado:
    if not mensajes or mensajes[-1]["role"] != "user":
        return Resultado(derivar=True, motivo="No hay un mensaje del socio para responder")
    inicio = time.monotonic()
    try:
        resp = client.beta.messages.create(
            model=perfil.modelo or "claude-opus-5-5",
            max_tokens=MAX_TOKENS,
            system=sistema,
            messages=mensajes,
            tools=[HERRAMIENTA_DERIVAR],
            output_config={"effort": ESFUERZO},
            betas=[BETA_FALLBACK],
            fallbacks="default",
            timeout=TIMEOUT_SEG,
        )
    except anthropic.APITimeoutError:
        return Resultado(derivar=True, motivo="El agente tardó demasiado en responder",
                         meta={"error": "timeout", "latencia_ms": int((time.monotonic() - inicio) * 1000)})
    except anthropic.APIError as e:
        logger.warning("Agente de WhatsApp: error de la API de Claude: %s", e)
        return Resultado(derivar=True, motivo="Error del agente",
                         meta={"error": type(e).__name__, "latencia_ms": int((time.monotonic() - inicio) * 1000)})
    uso = getattr(resp, "usage", None)
    meta = {
        "modelo": getattr(resp, "model", perfil.modelo),
        "tokens_entrada": getattr(uso, "input_tokens", None),
        "tokens_salida": getattr(uso, "output_tokens", None),
        "latencia_ms": int((time.monotonic() - inicio) * 1000),
        "stop_reason": getattr(resp, "stop_reason", None),
    }
    if meta["stop_reason"] == "refusal":
        return Resultado(derivar=True, motivo="El agente no puede responder esta consulta", meta=meta)
    textos: list[str] = []
    for bloque in resp.content or []:
        if bloque.type == "tool_use" and bloque.name == "derivar_a_humano":
            motivo = str((bloque.input or {}).get("motivo") or "Derivado por el agente")[:300]
            return Resultado(derivar=True, motivo=motivo, meta={**meta, "motivo": motivo})
        if bloque.type == "text" and bloque.text.strip():
            textos.append(bloque.text.strip())
    texto = "\n\n".join(textos).strip()
    if not texto:
        return Resultado(derivar=True, motivo="El agente no generó una respuesta", meta=meta)
    return Resultado(texto=texto[:4000], meta=meta)


def responder(db: Session, conv: WhatsappConversacion, client, cfg: ConfigWhatsapp,
              instruccion: str | None = None) -> Resultado:
    """Respuesta del agente para la conversación (no envía nada: lo hace el despachador)."""
    campania = db.get(WhatsappCampania, conv.campania_id) if conv.campania_id else None
    perfil = perfil_para(db, campania)
    inactivo = motivo_inactivo(cfg, perfil, campania, client)
    if inactivo:
        return Resultado(derivar=True, motivo=inactivo, meta={"sin_llamada": True})
    if conv.respuestas_agente >= perfil.max_respuestas:
        return Resultado(derivar=True, motivo=f"El agente llegó al máximo de {perfil.max_respuestas} respuestas",
                         meta={"sin_llamada": True})
    mensajes, previos = historial(db, conv)
    sistema = armar_sistema(perfil, campania, datos_para_agente(db, conv.socio_id), cfg, instruccion, previos)
    return generar(client, perfil, sistema, mensajes)


def probar(db: Session, perfil: WhatsappAgente, client, cfg: ConfigWhatsapp, mensajes: list[dict],
           socio_id: int | None = None, campania: WhatsappCampania | None = None,
           instruccion: str | None = None) -> Resultado:
    """Chat de prueba: mismo armado que en producción, sin conversaciones ni envíos."""
    if client is None:
        return Resultado(derivar=True, motivo="Falta la API key de Anthropic")
    items = [(m.get("rol") == "socio", (m.get("texto") or "").strip(), AutorMensaje.AGENTE) for m in mensajes]
    api, previos = mensajes_api(items)
    sistema = armar_sistema(perfil, campania, datos_para_agente(db, socio_id), cfg, instruccion, previos)
    return generar(client, perfil, sistema, api)

