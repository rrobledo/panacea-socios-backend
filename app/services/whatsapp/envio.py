"""Inicio de campañas (congelado de la audiencia) y envío por lotes.

Las funciones de Vercel tienen tiempo máximo: la audiencia se congela en `whatsapp_mensajes` (PENDIENTE)
y cada ejecución de `procesar_lote` envía hasta un lote, tomando de a un mensaje con
`FOR UPDATE SKIP LOCKED` y haciendo commit por mensaje (dos ejecuciones nunca envían el mismo).
"""
import logging
import time
from datetime import datetime, timedelta

from fastapi import status
from sqlalchemy import insert, text, update
from sqlalchemy.orm import Session, aliased

from app.models.whatsapp import (
    EstadoCampania, EstadoMensaje, EstadoPlantilla, WhatsappCampania, WhatsappMensaje, WhatsappPlantilla,
)
from app.services.puntos import error
from app.services.whatsapp import audiencia as audiencia_svc
from app.services.whatsapp import conversaciones, estados
from app.services.whatsapp.config import ConfigWhatsapp
from app.services.whatsapp.meta_client import MetaClient, MetaError
from app.services.whatsapp.variables import (
    campos_usados, components_botones, components_envio, datos_socios, renderizar, resolver_parametros,
)

logger = logging.getLogger(__name__)

MAX_INTENTOS = 3
PRESUPUESTO_SEG = 40
CODIGO_TOKEN_INVALIDO = 190
# Plantilla pausada / desactivada / inexistente: no tiene sentido seguir enviando la campaña
CODIGOS_PLANTILLA = {132000, 132001, 132005, 132007, 132012, 132015, 132016}


def ahora() -> datetime:
    return datetime.utcnow()


# ── Inicio ────────────────────────────────────────────────────────────────────

def congelar(db: Session, campania: WhatsappCampania, cfg: ConfigWhatsapp) -> dict:
    """Crea los mensajes PENDIENTE de la campaña con las variables resueltas. Devuelve el resumen."""
    plantilla = db.get(WhatsappPlantilla, campania.plantilla_id)
    if plantilla is None or plantilla.estado != EstadoPlantilla.APROBADA:
        raise error("PLANTILLA_NO_APROBADA", "La plantilla de la campaña no está aprobada", status.HTTP_422_UNPROCESSABLE_ENTITY)
    res = audiencia_svc.resolver(db, campania.audiencia, plantilla.categoria, cfg.prefijo_pais)
    enviables = res["enviables"]
    if not enviables:
        raise error("AUDIENCIA_VACIA", "La campaña no tiene destinatarios a los que se pueda enviar", status.HTTP_422_UNPROCESSABLE_ENTITY)
    datos = datos_socios(db, [d["socio_id"] for d in enviables], campos_usados(plantilla))
    filas = []
    for d in enviables:
        params = resolver_parametros(plantilla, datos.get(d["socio_id"]), campania.valores_fijos)
        filas.append({
            "campania_id": campania.id, "socio_id": d["socio_id"], "telefono": d["telefono_normalizado"],
            "plantilla_id": plantilla.id, "parametros": params, "texto": renderizar(plantilla, params),
            "estado": EstadoMensaje.PENDIENTE, "intentos": 0,
        })
    for i in range(0, len(filas), 1000):
        db.execute(insert(WhatsappMensaje), filas[i:i + 1000])
    campania.total_destinatarios = len(filas)
    campania.excluidos = res["conteo_excluidos"]
    campania.iniciada_en = ahora()
    campania.actualizado_en = ahora()
    return {"destinatarios": len(filas), "excluidos": res["conteo_excluidos"]}


def iniciar(db: Session, campania_id: int, cfg: ConfigWhatsapp, programada_para: datetime | None = None) -> WhatsappCampania:
    """BORRADOR → EN_CURSO (congela la audiencia) o → PROGRAMADA. 409 si ya no está en BORRADOR."""
    nuevo = EstadoCampania.PROGRAMADA if programada_para and programada_para > ahora() else EstadoCampania.EN_CURSO
    fila = db.execute(
        update(WhatsappCampania)
        .where(WhatsappCampania.id == campania_id, WhatsappCampania.estado == EstadoCampania.BORRADOR)
        .values(estado=nuevo, programada_para=programada_para if nuevo == EstadoCampania.PROGRAMADA else None,
                motivo_estado=None)
        .returning(WhatsappCampania.id)
    ).first()
    if fila is None:
        db.rollback()
        if db.get(WhatsappCampania, campania_id) is None:
            raise error("CAMPANIA_NO_ENCONTRADA", "Campaña no encontrada", status.HTTP_404_NOT_FOUND)
        raise error("CAMPANIA_YA_INICIADA", "La campaña ya fue iniciada", status.HTTP_409_CONFLICT)
    campania = db.get(WhatsappCampania, campania_id)
    db.refresh(campania)
    if nuevo == EstadoCampania.EN_CURSO:
        try:
            congelar(db, campania, cfg)
        except Exception:
            db.rollback()
            raise
    db.commit()
    return campania


def iniciar_programadas(db: Session, cfg: ConfigWhatsapp) -> int:
    """Inicia las campañas PROGRAMADA cuya hora ya llegó."""
    ids = [r[0] for r in db.execute(text(
        "SELECT id FROM whatsapp_campanias WHERE estado = 'PROGRAMADA' AND programada_para <= :ahora ORDER BY id"
    ), {"ahora": ahora()})]
    iniciadas = 0
    for cid in ids:
        fila = db.execute(
            update(WhatsappCampania)
            .where(WhatsappCampania.id == cid, WhatsappCampania.estado == EstadoCampania.PROGRAMADA)
            .values(estado=EstadoCampania.EN_CURSO).returning(WhatsappCampania.id)
        ).first()
        if fila is None:
            db.rollback()
            continue
        campania = db.get(WhatsappCampania, cid)
        db.refresh(campania)
        try:
            congelar(db, campania, cfg)
            db.commit()
            iniciadas += 1
        except Exception as e:  # noqa: BLE001 — se registra en la campaña y se sigue con la próxima
            db.rollback()
            campania = db.get(WhatsappCampania, cid)
            campania.estado = EstadoCampania.CANCELADA
            campania.motivo_estado = f"No se pudo iniciar: {getattr(e, 'detail', e)}"[:300]
            campania.finalizada_en = ahora()
            db.commit()
    return iniciadas


# ── Envío por lotes ───────────────────────────────────────────────────────────

def _tomar_siguiente(db: Session, campania_id: int | None, ya_intentados: set[int], respetar_pausa: int) -> WhatsappMensaje | None:
    q = (db.query(WhatsappMensaje)
         .join(WhatsappCampania, WhatsappCampania.id == WhatsappMensaje.campania_id)
         .filter(WhatsappMensaje.estado == EstadoMensaje.PENDIENTE,
                 WhatsappCampania.estado == EstadoCampania.EN_CURSO))
    if campania_id is not None:
        q = q.filter(WhatsappMensaje.campania_id == campania_id)
    if ya_intentados:
        q = q.filter(WhatsappMensaje.id.notin_(ya_intentados))
    if respetar_pausa > 0:
        limite = ahora() - timedelta(seconds=respetar_pausa)
        m2 = aliased(WhatsappMensaje)
        recientes = (db.query(m2.id)
                     .filter(m2.campania_id == WhatsappCampania.id, m2.enviado_en > limite)
                     .correlate(WhatsappCampania))
        q = q.filter(~recientes.exists())
    return q.order_by(WhatsappMensaje.id).limit(1).with_for_update(skip_locked=True, of=WhatsappMensaje).first()


def _pausar(db: Session, motivo: str, campania_id: int | None = None) -> None:
    q = update(WhatsappCampania).where(WhatsappCampania.estado == EstadoCampania.EN_CURSO)
    if campania_id is not None:
        q = q.where(WhatsappCampania.id == campania_id)
    db.execute(q.values(estado=EstadoCampania.PAUSADA, motivo_estado=motivo[:300], actualizado_en=ahora()))


def finalizar_completas(db: Session, campania_id: int | None = None) -> int:
    sql = """
        UPDATE whatsapp_campanias c SET estado = 'FINALIZADA', finalizada_en = :ahora, actualizado_en = :ahora
        WHERE c.estado = 'EN_CURSO' {filtro}
          AND NOT EXISTS (SELECT 1 FROM whatsapp_mensajes m WHERE m.campania_id = c.id AND m.estado = 'PENDIENTE')
    """.format(filtro="AND c.id = :cid" if campania_id is not None else "")
    n = db.execute(text(sql), {"ahora": ahora(), "cid": campania_id}).rowcount
    db.commit()
    return n


def enviar_mensaje(client: MetaClient, plantilla: WhatsappPlantilla, telefono: str, parametros: dict) -> str:
    return client.enviar_plantilla(telefono, plantilla.nombre_meta, plantilla.idioma,
                                   components_envio(parametros) + components_botones(plantilla))


def procesar_lote(db: Session, client: MetaClient, cfg: ConfigWhatsapp, campania_id: int | None = None,
                  limite: int | None = None, respetar_pausa: bool = False,
                  presupuesto_seg: float = PRESUPUESTO_SEG) -> dict:
    limite = limite or cfg.tamanio_lote
    inicio = time.monotonic()
    resultado = {"enviados": 0, "fallidos": 0, "reintentar": 0, "campanias_pausadas": 0, "finalizadas": 0}
    intentados: set[int] = set()
    plantillas: dict[int, WhatsappPlantilla] = {}

    while len(intentados) < limite and time.monotonic() - inicio < presupuesto_seg:
        m = _tomar_siguiente(db, campania_id, intentados, cfg.pausa_lotes_seg if respetar_pausa else 0)
        if m is None:
            break
        intentados.add(m.id)
        if m.plantilla_id not in plantillas:
            plantillas[m.plantilla_id] = db.get(WhatsappPlantilla, m.plantilla_id)
        plantilla = plantillas[m.plantilla_id]
        try:
            m.wamid = enviar_mensaje(client, plantilla, m.telefono, m.parametros)
            m.estado = EstadoMensaje.ENVIADO
            m.enviado_en = ahora()
            m.intentos += 1
            conversaciones.abrir_outbound(db, m)
            resultado["enviados"] += 1
        except MetaError as e:
            if e.codigo == CODIGO_TOKEN_INVALIDO:
                db.rollback()
                _pausar(db, "Token de acceso inválido o vencido (error 190)")
                db.commit()
                resultado["campanias_pausadas"] += 1
                logger.error("WhatsApp: token inválido, se pausan las campañas en curso")
                break
            if e.codigo in CODIGOS_PLANTILLA:
                db.rollback()
                _pausar(db, f"Plantilla no disponible en Meta ({e.codigo} {e.titulo})", m.campania_id)
                db.commit()
                resultado["campanias_pausadas"] += 1
                continue
            m.intentos += 1
            if e.transitorio and m.intentos < MAX_INTENTOS:
                resultado["reintentar"] += 1
            else:
                m.estado = EstadoMensaje.FALLIDO
                m.fallido_en = ahora()
                m.error_codigo = e.codigo
                m.error_titulo = (e.titulo or "")[:200]
                m.error_detalle = (e.detalle or "")[:500] or None
                estados.aplicar_error(db, m.socio_id, e.codigo, e.titulo, cfg.codigos_invalidan)
                resultado["fallidos"] += 1
        db.commit()

    resultado["finalizadas"] = finalizar_completas(db, campania_id)
    return resultado


# ── Cambios de estado manuales ────────────────────────────────────────────────

TRANSICIONES = {
    "pausar": ({EstadoCampania.EN_CURSO, EstadoCampania.PROGRAMADA}, EstadoCampania.PAUSADA),
    "reanudar": ({EstadoCampania.PAUSADA}, EstadoCampania.EN_CURSO),
    "cancelar": ({EstadoCampania.BORRADOR, EstadoCampania.PROGRAMADA, EstadoCampania.EN_CURSO, EstadoCampania.PAUSADA},
                 EstadoCampania.CANCELADA),
}


def cambiar_estado(db: Session, campania: WhatsappCampania, accion: str) -> WhatsappCampania:
    desde, hacia = TRANSICIONES[accion]
    if campania.estado not in desde:
        raise error("TRANSICION_INVALIDA", f"No se puede {accion} una campaña en estado {campania.estado}", status.HTTP_409_CONFLICT)
    # Reanudar una campaña que estaba programada y nunca se congeló: vuelve a programada
    if accion == "reanudar" and campania.iniciada_en is None:
        hacia = EstadoCampania.PROGRAMADA if campania.programada_para else EstadoCampania.BORRADOR
    campania.estado = hacia
    campania.motivo_estado = None
    campania.actualizado_en = ahora()
    if accion == "cancelar":
        db.execute(update(WhatsappMensaje)
                   .where(WhatsappMensaje.campania_id == campania.id, WhatsappMensaje.estado == EstadoMensaje.PENDIENTE)
                   .values(estado=EstadoMensaje.CANCELADO))
        campania.finalizada_en = ahora()
    db.commit()
    db.refresh(campania)
    return campania


def ejecutar_ciclo(db: Session, client: MetaClient, cfg: ConfigWhatsapp, campania_id: int | None = None,
                   limite: int | None = None, respetar_pausa: bool = True) -> dict:
    """Un ciclo de envío: inicia las campañas programadas cuya hora llegó y envía hasta un lote.
    Lo invoca remotamente otro sistema por POST /whatsapp/lotes/procesar (service token)."""
    if not cfg.configurado or not cfg.activo:
        return {"activo": False, "motivo": "WhatsApp no configurado o desactivado"}
    client.cfg = cfg
    iniciadas = iniciar_programadas(db, cfg)
    lote = procesar_lote(db, client, cfg, campania_id=campania_id, limite=limite, respetar_pausa=respetar_pausa)
    pendientes = db.execute(text(
        "SELECT count(*) FROM whatsapp_mensajes m JOIN whatsapp_campanias c ON c.id = m.campania_id "
        "WHERE m.estado = 'PENDIENTE' AND c.estado = 'EN_CURSO'" + (" AND c.id = :cid" if campania_id else "")
    ), {"cid": campania_id}).scalar()
    return {"activo": True, "programadas_iniciadas": iniciadas, **lote, "pendientes": pendientes}
