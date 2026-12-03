"""Validación de plantillas según las reglas de Meta, armado del payload y mapeo de estados."""
import re

from app.models.whatsapp import EstadoPlantilla
from app.services.whatsapp.variables import CAMPOS_SOCIO

NOMBRE_META_RE = re.compile(r"^[a-z0-9_]{1,512}$")
IDIOMA_RE = re.compile(r"^[a-z]{2,3}(_[A-Z]{2})?$")
VAR_RE = re.compile(r"\{\{(\d+)\}\}")
CATEGORIAS = ("MARKETING", "UTILITY")
TIPOS_BOTON = ("QUICK_REPLY", "URL")

ESTADOS_META = {
    "APPROVED": EstadoPlantilla.APROBADA,
    "PENDING": EstadoPlantilla.PENDIENTE,
    "IN_APPEAL": EstadoPlantilla.PENDIENTE,
    "REJECTED": EstadoPlantilla.RECHAZADA,
    "PAUSED": EstadoPlantilla.PAUSADA,
    "DISABLED": EstadoPlantilla.DESACTIVADA,
    "FLAGGED": EstadoPlantilla.APROBADA,  # sigue activa, con calidad baja
}

EDITABLES = (EstadoPlantilla.BORRADOR, EstadoPlantilla.RECHAZADA)


def _numeros(texto: str | None) -> list[int]:
    return [int(n) for n in VAR_RE.findall(texto or "")]


def validar(datos: dict) -> list[str]:
    """Devuelve la lista de errores (vacía si la plantilla cumple las reglas de Meta)."""
    errores: list[str] = []
    nombre = datos.get("nombre_meta") or ""
    if not NOMBRE_META_RE.match(nombre):
        errores.append("El nombre en Meta solo admite minúsculas, números y guion bajo (ej. promo_navidad)")
    if datos.get("categoria") not in CATEGORIAS:
        errores.append(f"La categoría debe ser una de {', '.join(CATEGORIAS)}")
    if not IDIOMA_RE.match(datos.get("idioma") or ""):
        errores.append("Idioma inválido (ej. es_AR)")

    cuerpo = datos.get("cuerpo") or ""
    encabezado = datos.get("encabezado") or None
    pie = datos.get("pie") or None
    if not cuerpo.strip():
        errores.append("El cuerpo es obligatorio")
    if len(cuerpo) > 1024:
        errores.append("El cuerpo no puede superar 1024 caracteres")
    if encabezado and len(encabezado) > 60:
        errores.append("El encabezado no puede superar 60 caracteres")
    if pie and len(pie) > 60:
        errores.append("El pie no puede superar 60 caracteres")
    if pie and VAR_RE.search(pie):
        errores.append("El pie no puede tener variables")

    definidas = {(v.get("en", "cuerpo"), v.get("n")): v for v in datos.get("variables") or []}

    for seccion, texto in (("cuerpo", cuerpo), ("encabezado", encabezado)):
        if not texto:
            continue
        nums = _numeros(texto)
        if seccion == "encabezado" and len(nums) > 1:
            errores.append("El encabezado admite una sola variable")
        unicos = sorted(set(nums))
        if unicos and unicos != list(range(1, len(unicos) + 1)):
            errores.append(f"Las variables del {seccion} deben ser consecutivas desde {{{{1}}}}")
        if seccion == "cuerpo" and nums:
            limpio = texto.strip()
            if VAR_RE.match(limpio):
                errores.append("El cuerpo no puede empezar con una variable (regla de Meta)")
            if re.search(r"\{\{\d+\}\}$", limpio):
                errores.append("El cuerpo no puede terminar con una variable (regla de Meta)")
            if re.search(r"\}\}\s*\{\{", texto):
                errores.append("Las variables no pueden estar pegadas entre sí (regla de Meta)")
        for n in unicos:
            var = definidas.get((seccion, n))
            if var is None:
                errores.append(f"Falta definir la variable {{{{{n}}}}} del {seccion}")
                continue
            if not (var.get("ejemplo") or "").strip():
                errores.append(f"La variable {{{{{n}}}}} del {seccion} necesita un valor de ejemplo")
            if var.get("origen") == "campo":
                if var.get("campo") not in CAMPOS_SOCIO:
                    errores.append(f"La variable {{{{{n}}}}} usa un campo desconocido: {var.get('campo')}")
                if not (var.get("defecto") or "").strip():
                    errores.append(f"La variable {{{{{n}}}}} necesita un valor por defecto para cuando el dato está vacío")
            elif var.get("origen") != "texto_fijo":
                errores.append(f"La variable {{{{{n}}}}} debe tomar un campo del socio o un texto fijo")
    for (seccion, n) in definidas:
        texto = cuerpo if seccion == "cuerpo" else (encabezado or "")
        if n not in _numeros(texto):
            errores.append(f"La variable {{{{{n}}}}} está definida pero no se usa en el {seccion}")

    botones = datos.get("botones") or []
    if len(botones) > 3:
        errores.append("Se admiten hasta 3 botones")
    for b in botones:
        if b.get("tipo") not in TIPOS_BOTON:
            errores.append("Tipo de botón inválido (QUICK_REPLY o URL)")
        if not (b.get("texto") or "").strip() or len(b.get("texto") or "") > 25:
            errores.append("El texto de cada botón es obligatorio y de hasta 25 caracteres")
        if b.get("tipo") == "URL" and not re.match(r"^https?://", b.get("url") or ""):
            errores.append("Los botones de URL necesitan una URL que empiece con http:// o https://")
        errores += validar_accion(b.get("accion"), b.get("texto"))
    return errores


TIPOS_ACCION = ("TEXTO", "AGENTE", "DERIVAR", "BAJA", "NINGUNA")


def validar_accion(accion: dict | None, boton: str | None) -> list[str]:
    if not accion:
        return []
    if accion.get("tipo") not in TIPOS_ACCION:
        return [f"Acción inválida para el botón \"{boton}\""]
    if accion.get("tipo") in ("TEXTO", "DERIVAR") and not (accion.get("texto") or "").strip():
        return [f"El botón \"{boton}\" necesita el texto de la respuesta"]
    return []


def normalizar_botones(botones: list[dict] | None) -> list[dict]:
    """Asigna el payload estable (btn_<posición>) a los QUICK_REPLY y quita la acción de los botones de URL."""
    salida = []
    for i, b in enumerate(botones or []):
        b = {k: v for k, v in dict(b).items() if v is not None}
        if b.get("tipo") == "QUICK_REPLY":
            b["payload"] = b.get("payload") or f"btn_{i + 1}"
        else:
            b.pop("payload", None)
            b.pop("accion", None)
        salida.append(b)
    return salida


def estructura_botones(botones: list[dict] | None) -> list[tuple]:
    """Lo que Meta aprueba de los botones (las acciones y payloads son locales)."""
    return [(b.get("tipo"), b.get("texto"), b.get("url")) for b in botones or []]


def payload_meta(p) -> dict:
    """Cuerpo para POST /{waba_id}/message_templates."""
    def ejemplos(seccion):
        vars_ = sorted((v for v in p.variables or [] if v.get("en", "cuerpo") == seccion), key=lambda v: v["n"])
        return [v.get("ejemplo") or "-" for v in vars_]

    comps: list[dict] = []
    if p.encabezado:
        h: dict = {"type": "HEADER", "format": "TEXT", "text": p.encabezado}
        if ejemplos("encabezado"):
            h["example"] = {"header_text": ejemplos("encabezado")}
        comps.append(h)
    body: dict = {"type": "BODY", "text": p.cuerpo}
    if ejemplos("cuerpo"):
        body["example"] = {"body_text": [ejemplos("cuerpo")]}
    comps.append(body)
    if p.pie:
        comps.append({"type": "FOOTER", "text": p.pie})
    if p.botones:
        comps.append({"type": "BUTTONS", "buttons": [
            {"type": "URL", "text": b["texto"], "url": b["url"]} if b["tipo"] == "URL"
            else {"type": "QUICK_REPLY", "text": b["texto"]}
            for b in p.botones
        ]})
    return {"name": p.nombre_meta, "language": p.idioma, "category": p.categoria, "components": comps}


def desde_meta(t: dict) -> dict | None:
    """Convierte una plantilla de Meta en los datos locales. None si no es compatible (media, nombrados)."""
    datos: dict = {
        "nombre_meta": t["name"], "nombre": t["name"].replace("_", " ").capitalize(),
        "categoria": t.get("category") if t.get("category") in CATEGORIAS else "MARKETING",
        "idioma": t.get("language") or "es_AR", "encabezado": None, "cuerpo": "", "pie": None,
        "botones": [], "variables": [],
    }
    for c in t.get("components") or []:
        tipo = c.get("type")
        if tipo == "HEADER":
            if c.get("format") != "TEXT":
                return None
            datos["encabezado"] = c.get("text")
            ej = (c.get("example") or {}).get("header_text") or []
            for n in sorted(set(_numeros(c.get("text")))):
                datos["variables"].append({"n": n, "en": "encabezado", "origen": "texto_fijo", "texto": "",
                                           "ejemplo": ej[n - 1] if n - 1 < len(ej) else "-", "defecto": ""})
        elif tipo == "BODY":
            datos["cuerpo"] = c.get("text") or ""
            ej = ((c.get("example") or {}).get("body_text") or [[]])[0]
            if "{{" in datos["cuerpo"] and not _numeros(datos["cuerpo"]):
                return None  # parámetros con nombre: no soportado
            for n in sorted(set(_numeros(datos["cuerpo"]))):
                datos["variables"].append({"n": n, "en": "cuerpo", "origen": "texto_fijo", "texto": "",
                                           "ejemplo": ej[n - 1] if n - 1 < len(ej) else "-", "defecto": ""})
        elif tipo == "FOOTER":
            datos["pie"] = c.get("text")
        elif tipo == "BUTTONS":
            for b in c.get("buttons") or []:
                if b.get("type") == "URL":
                    datos["botones"].append({"tipo": "URL", "texto": b.get("text"), "url": b.get("url")})
                elif b.get("type") == "QUICK_REPLY":
                    datos["botones"].append({"tipo": "QUICK_REPLY", "texto": b.get("text")})
    datos["botones"] = normalizar_botones(datos["botones"])
    if not datos["cuerpo"]:
        return None
    return datos
