"""Catálogo de variables de plantilla tomadas de los datos del socio, y resolución de parámetros."""
import re

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.services.audiencias import LUGAR_PRINCIPAL


def _primer_nombre(f) -> str | None:
    nombre = (f["nombre_apellido"] or "").strip()
    return nombre.split()[0].title() if nombre else None


def _nombre_completo(f) -> str | None:
    nombre = (f["nombre_apellido"] or "").strip()
    return nombre.title() if nombre else None


def _fecha(f) -> str | None:
    return f["fecha_nacimiento"].strftime("%d/%m") if f["fecha_nacimiento"] else None


# campo -> (etiqueta, descripción, función sobre la fila, requiere columna calculada)
CAMPOS_SOCIO: dict[str, tuple[str, str, callable, str | None]] = {
    "primer_nombre": ("Primer nombre", "Primera palabra del nombre y apellido (ej. \"Ana\")", _primer_nombre, None),
    "nombre_completo": ("Nombre y apellido", "Nombre y apellido completo", _nombre_completo, None),
    "saldo_puntos": ("Saldo de puntos", "Puntos disponibles del socio", lambda f: str(f["saldo_puntos"] or 0), None),
    "sucursal_principal": ("Sucursal principal", "Sucursal donde más compra", lambda f: f["sucursal_principal"], "sucursal_principal"),
    "fecha_nacimiento": ("Cumpleaños", "Día y mes de nacimiento (dd/mm)", _fecha, None),
    "preferencia_principal": ("Preferencia principal", "Primera etiqueta de su perfil de gustos", lambda f: f["preferencia_principal"], "preferencia_principal"),
    "dni": ("DNI", "Documento del socio", lambda f: f["dni"], None),
}

_EXTRAS = {
    "sucursal_principal": f"{LUGAR_PRINCIPAL} AS sucursal_principal",
    "preferencia_principal": "(SELECT p.etiquetas->>0 FROM perfiles_socio p WHERE p.socio_id = s.id) AS preferencia_principal",
}


def catalogo() -> list[dict]:
    return [{"campo": k, "etiqueta": v[0], "descripcion": v[1]} for k, v in CAMPOS_SOCIO.items()]


def _limpiar(valor: str | None) -> str:
    """Meta no admite saltos de línea, tabs ni más de 4 espacios seguidos en los parámetros."""
    if valor is None:
        return ""
    return re.sub(r"\s+", " ", str(valor)).strip()[:1000]


def datos_socios(db: Session, socio_ids: list[int], campos: set[str]) -> dict[int, dict]:
    if not socio_ids:
        return {}
    extras = [_EXTRAS[c] for c in campos if c in _EXTRAS]
    cols = ", ".join(["s.id", "s.nombre_apellido", "s.dni", "s.saldo_puntos", "s.fecha_nacimiento"] + extras)
    filas = db.execute(text(f"SELECT {cols} FROM socios s WHERE s.id = ANY(:ids)"), {"ids": list(socio_ids)}).mappings().all()
    return {f["id"]: dict(f) for f in filas}


def campos_usados(plantilla) -> set[str]:
    return {v["campo"] for v in plantilla.variables or [] if v.get("origen") == "campo" and v.get("campo")}


def valor_variable(var: dict, fila: dict | None, valores_fijos: dict | None = None, usar_ejemplo: bool = False) -> str:
    if usar_ejemplo:
        return _limpiar(var.get("ejemplo")) or "-"
    if var.get("origen") == "campo":
        funcion = CAMPOS_SOCIO.get(var.get("campo"), (None, None, lambda f: None, None))[2]
        valor = _limpiar(funcion(fila)) if fila is not None else ""
        return valor or _limpiar(var.get("defecto")) or _limpiar(var.get("ejemplo")) or "-"
    clave = f"{var.get('en', 'cuerpo')}:{var['n']}"
    valor = _limpiar((valores_fijos or {}).get(clave)) or _limpiar((valores_fijos or {}).get(str(var["n"])))
    return valor or _limpiar(var.get("texto")) or _limpiar(var.get("ejemplo")) or "-"


def resolver_parametros(plantilla, fila: dict | None, valores_fijos: dict | None = None,
                        usar_ejemplo: bool = False) -> dict:
    """{"encabezado": [...], "cuerpo": [...]} con los valores en orden de {{n}}."""
    salida: dict[str, list[str]] = {"encabezado": [], "cuerpo": []}
    for seccion in ("encabezado", "cuerpo"):
        vars_ = sorted((v for v in plantilla.variables or [] if v.get("en", "cuerpo") == seccion), key=lambda v: v["n"])
        salida[seccion] = [valor_variable(v, fila, valores_fijos, usar_ejemplo) for v in vars_]
    return salida


def _reemplazar(texto_: str | None, valores: list[str]) -> str | None:
    if texto_ is None:
        return None
    return re.sub(r"\{\{(\d+)\}\}", lambda m: valores[int(m.group(1)) - 1] if int(m.group(1)) <= len(valores) else m.group(0), texto_)


def renderizar(plantilla, parametros: dict) -> str:
    partes = [
        _reemplazar(plantilla.encabezado, parametros.get("encabezado", [])),
        _reemplazar(plantilla.cuerpo, parametros.get("cuerpo", [])),
        plantilla.pie,
    ]
    return "\n\n".join(p for p in partes if p)


def components_envio(parametros: dict) -> list[dict]:
    comps = []
    if parametros.get("encabezado"):
        comps.append({"type": "header", "parameters": [{"type": "text", "text": v} for v in parametros["encabezado"]]})
    if parametros.get("cuerpo"):
        comps.append({"type": "body", "parameters": [{"type": "text", "text": v} for v in parametros["cuerpo"]]})
    return comps


def components_botones(plantilla) -> list[dict]:
    """Payload de cada botón QUICK_REPLY: Meta lo devuelve en el webhook cuando el socio lo toca."""
    return [
        {"type": "button", "sub_type": "quick_reply", "index": str(i),
         "parameters": [{"type": "payload", "payload": b.get("payload") or f"btn_{i + 1}"}]}
        for i, b in enumerate(plantilla.botones or []) if b.get("tipo") == "QUICK_REPLY"
    ]
