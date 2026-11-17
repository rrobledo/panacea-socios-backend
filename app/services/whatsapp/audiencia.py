"""Resolución de la audiencia de una campaña: enviables y excluidos por motivo."""
import unicodedata
from datetime import date

from fastapi import status
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.models.whatsapp import EstadoSocioWhatsapp
from app.services import audiencias as aud
from app.services.puntos import error
from app.services.whatsapp.telefonos import normalizar

TIPOS = ("PREFERENCIA", "TODOS", "CUMPLEANIOS", "MANUAL")
MOTIVOS = ("SIN_TELEFONO", "TELEFONO_INVALIDO", "NUMERO_INVALIDO", "BAJA", "DUPLICADO", "EXCLUIDO_MANUAL")


def _normalizar_texto(t: str) -> str:
    s = unicodedata.normalize("NFKD", t or "")
    return "".join(c for c in s if not unicodedata.combining(c)).lower().strip()


def _fecha(v) -> date | None:
    if v in (None, ""):
        return None
    return v if isinstance(v, date) else date.fromisoformat(str(v)[:10])


def validar_audiencia(a: dict) -> dict:
    tipo = a.get("tipo")
    if tipo not in TIPOS:
        raise error("AUDIENCIA_INVALIDA", f"Tipo de audiencia inválido (use {', '.join(TIPOS)})", status.HTTP_422_UNPROCESSABLE_ENTITY)
    if tipo == "PREFERENCIA" and len(_normalizar_texto(a.get("q") or "")) < 2:
        raise error("AUDIENCIA_INVALIDA", "La búsqueda por preferencia necesita al menos 2 caracteres", status.HTTP_422_UNPROCESSABLE_ENTITY)
    if tipo == "CUMPLEANIOS":
        desde, hasta = _fecha(a.get("desde")), _fecha(a.get("hasta"))
        if not desde or not hasta or hasta < desde or (hasta - desde).days > 366:
            raise error("AUDIENCIA_INVALIDA", "Rango de cumpleaños inválido", status.HTTP_422_UNPROCESSABLE_ENTITY)
    if tipo == "MANUAL" and not a.get("socio_ids"):
        raise error("AUDIENCIA_INVALIDA", "Elegí al menos un socio", status.HTTP_422_UNPROCESSABLE_ENTITY)
    return {
        "tipo": tipo,
        "q": (a.get("q") or "").strip() or None,
        "incluir_resumen": bool(a.get("incluir_resumen")),
        "lugar": aud.lugar(a.get("lugar")),
        "desde": str(_fecha(a.get("desde"))) if a.get("desde") else None,
        "hasta": str(_fecha(a.get("hasta"))) if a.get("hasta") else None,
        "socio_ids": sorted({int(i) for i in a.get("socio_ids") or []}),
        "excluidos": sorted({int(i) for i in a.get("excluidos") or []}),
    }


def _candidatos(db: Session, a: dict) -> list[int]:
    tipo = a["tipo"]
    if tipo == "PREFERENCIA":
        filas = aud.socios_por_preferencia(db, _normalizar_texto(a["q"]), a["incluir_resumen"], a["lugar"])
        return [f["socio_id"] for f in filas]
    if tipo == "CUMPLEANIOS":
        filas = aud.cumpleanios(db, _fecha(a["desde"]), _fecha(a["hasta"]), a["lugar"])
        return list(dict.fromkeys(f["socio_id"] for f in filas))
    if tipo == "MANUAL":
        return list(a["socio_ids"])
    if a["lugar"]:
        sql = text(f"SELECT id FROM (SELECT s.id, {aud.LUGAR_PRINCIPAL} AS lp FROM socios s) t "
                   f"WHERE {aud.filtro_lugar('t.lp')} ORDER BY id")
        return [r[0] for r in db.execute(sql, {"lugar": a["lugar"]})]
    return [r[0] for r in db.execute(text("SELECT id FROM socios ORDER BY id"))]


def resolver(db: Session, audiencia: dict, categoria: str, prefijo: str = "549") -> dict:
    """{"enviables": [...], "excluidos": [...], "conteo_excluidos": {motivo: n}}.

    Cada destinatario: {socio_id, nombre_apellido, telefono (original), telefono_normalizado, whatsapp_estado, motivo?}.
    """
    a = validar_audiencia(audiencia)
    ids = _candidatos(db, a)
    excluidos_manual = set(a["excluidos"])
    filas = db.execute(text(
        "SELECT id, nombre_apellido, telefono, whatsapp_estado FROM socios WHERE id = ANY(:ids)"
    ), {"ids": ids}).mappings().all() if ids else []
    por_id = {f["id"]: f for f in filas}

    enviables, excluidos, vistos = [], [], set()
    for socio_id in sorted(por_id):
        f = por_id[socio_id]
        numero = normalizar(f["telefono"], prefijo)
        d = {"socio_id": socio_id, "nombre_apellido": f["nombre_apellido"], "telefono": f["telefono"],
             "telefono_normalizado": numero, "whatsapp_estado": f["whatsapp_estado"]}
        if socio_id in excluidos_manual:
            motivo = "EXCLUIDO_MANUAL"
        elif not (f["telefono"] or "").strip():
            motivo = "SIN_TELEFONO"
        elif numero is None:
            motivo = "TELEFONO_INVALIDO"
        elif f["whatsapp_estado"] == EstadoSocioWhatsapp.INVALIDO:
            motivo = "NUMERO_INVALIDO"
        elif f["whatsapp_estado"] == EstadoSocioWhatsapp.BAJA and categoria == "MARKETING":
            motivo = "BAJA"
        elif numero in vistos:
            motivo = "DUPLICADO"
        else:
            motivo = None
        if motivo:
            excluidos.append({**d, "motivo": motivo})
        else:
            vistos.add(numero)
            enviables.append(d)
    conteo = {m: 0 for m in MOTIVOS}
    for e in excluidos:
        conteo[e["motivo"]] += 1
    return {"audiencia": a, "enviables": enviables, "excluidos": excluidos,
            "conteo_excluidos": {k: v for k, v in conteo.items() if v}}
