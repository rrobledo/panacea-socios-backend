"""Contadores y tasas de mensajes de WhatsApp."""
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.models.whatsapp import EstadoMensaje
from app.services.whatsapp.plantillas import normalizar_botones


def contadores_campanias(db: Session, ids: list[int]) -> dict[int, dict]:
    if not ids:
        return {}
    filas = db.execute(text("""
        SELECT campania_id, estado, count(*) AS n FROM whatsapp_mensajes
        WHERE campania_id = ANY(:ids) GROUP BY campania_id, estado
    """), {"ids": ids}).all()
    salida = {i: {e: 0 for e in EstadoMensaje.TODOS} for i in ids}
    for cid, estado, n in filas:
        salida[cid][estado] = n
    return salida


def _pct(a: int, b: int) -> float | None:
    return round(100 * a / b, 1) if b else None


def resumen(por_estado: dict[str, int]) -> dict:
    """Métricas acumuladas: un mensaje leído también cuenta como entregado y enviado."""
    leidos = por_estado.get(EstadoMensaje.LEIDO, 0)
    entregados = por_estado.get(EstadoMensaje.ENTREGADO, 0) + leidos
    enviados = por_estado.get(EstadoMensaje.ENVIADO, 0) + entregados
    fallidos = por_estado.get(EstadoMensaje.FALLIDO, 0)
    intentados = enviados + fallidos
    return {
        "destinatarios": sum(por_estado.values()),
        "pendientes": por_estado.get(EstadoMensaje.PENDIENTE, 0),
        "cancelados": por_estado.get(EstadoMensaje.CANCELADO, 0),
        "enviados": enviados,
        "entregados": entregados,
        "leidos": leidos,
        "fallidos": fallidos,
        "intentados": intentados,
        "tasa_entrega": _pct(entregados, enviados),
        "tasa_lectura": _pct(leidos, entregados),
        "tasa_falla": _pct(fallidos, intentados),
        "por_estado": por_estado,
    }


def conversaciones_campania(db: Session, campania_id: int) -> dict:
    """Conversaciones de la campaña: abiertas, con respuesta del socio, respondidas por el agente,
    derivadas a una persona y cerradas."""
    fila = db.execute(text("""
        SELECT count(*) AS total,
               count(*) FILTER (WHERE c.estado <> 'CERRADA') AS abiertas,
               count(*) FILTER (WHERE c.ultimo_entrante_en IS NOT NULL) AS con_respuesta,
               count(*) FILTER (WHERE EXISTS (
                   SELECT 1 FROM whatsapp_conversacion_mensajes m
                   WHERE m.conversacion_id = c.id AND m.autor = 'AGENTE'
                     AND NOT (COALESCE(m.agente_meta, '{}'::jsonb) ? 'derivacion'))) AS respondidas_agente,
               count(*) FILTER (WHERE c.derivada_en IS NOT NULL) AS derivadas,
               count(*) FILTER (WHERE c.estado = 'PENDIENTE_HUMANO') AS pendientes,
               count(*) FILTER (WHERE c.estado = 'CERRADA') AS cerradas
        FROM whatsapp_conversaciones c WHERE c.campania_id = :cid
    """), {"cid": campania_id}).mappings().one()
    return dict(fila)


def clics_por_boton(db: Session, campania, resumen_mensajes: dict) -> list[dict]:
    """Clics en cada botón QUICK_REPLY de la plantilla y su porcentaje sobre los mensajes entregados."""
    botones = [b for b in normalizar_botones(campania.plantilla.botones if campania.plantilla else [])
               if b.get("tipo") == "QUICK_REPLY"]
    if not botones:
        return []
    filas = db.execute(text("""
        SELECT m.payload_boton, lower(trim(m.texto)) AS texto, count(DISTINCT c.id) AS n
        FROM whatsapp_conversacion_mensajes m JOIN whatsapp_conversaciones c ON c.id = m.conversacion_id
        WHERE c.campania_id = :cid AND m.tipo = 'boton' AND m.direccion = 'ENTRANTE'
        GROUP BY m.payload_boton, lower(trim(m.texto))
    """), {"cid": campania.id}).all()
    entregados = resumen_mensajes.get("entregados") or 0
    salida = []
    for b in botones:
        n = sum(f.n for f in filas if f.payload_boton == b["payload"] or
                (not f.payload_boton and f.texto == (b.get("texto") or "").strip().lower()))
        accion = (campania.acciones_botones or {}).get(b["payload"]) or b.get("accion")
        salida.append({"payload": b["payload"], "texto": b.get("texto"), "clics": n, "pct": _pct(n, entregados),
                       "accion": (accion or {}).get("tipo")})
    return salida
