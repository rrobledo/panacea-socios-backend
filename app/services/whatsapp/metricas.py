"""Contadores y tasas de mensajes de WhatsApp."""
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.models.whatsapp import EstadoMensaje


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
