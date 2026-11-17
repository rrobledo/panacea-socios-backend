"""Normalización de teléfonos al formato internacional que usa WhatsApp (Argentina: 549 + área + número)."""
import re

PREFIJO_AR = "549"


def normalizar(telefono: str | None, prefijo: str = PREFIJO_AR) -> str | None:
    """Devuelve el número en formato WhatsApp (solo dígitos) o None si no se puede normalizar.

    Criterio conservador: ante la duda, excluye en vez de adivinar.
      "011 15-4444-5555"     -> 5491144445555
      "+54 9 351 555-1234"   -> 5493515551234
      "0351 155551234"       -> 5493515551234
      "351 5551234"          -> 5493515551234
    """
    if not telefono:
        return None
    digitos = re.sub(r"\D", "", telefono)
    if not digitos:
        return None
    pais = prefijo[:2] if prefijo.startswith("54") else ""
    if pais and digitos.startswith("00" + pais):
        digitos = digitos[2:]
    if pais and digitos.startswith(pais):
        digitos = digitos[len(pais):]
        if digitos.startswith("9"):
            digitos = digitos[1:]
    digitos = digitos.lstrip("0")
    # Quitar el "15" del celular que sigue al código de área (2 a 4 dígitos)
    if len(digitos) == 12:
        for largo_area in (2, 3, 4):
            if digitos[largo_area:largo_area + 2] == "15":
                digitos = digitos[:largo_area] + digitos[largo_area + 2:]
                break
    numero = prefijo + digitos
    if not 12 <= len(numero) <= 13:
        return None
    return numero


def variantes_ar(numero: str | None) -> list[str]:
    """Meta a veces informa los números argentinos sin el 9 (54 + área + número): ambas variantes."""
    if not numero:
        return []
    digitos = re.sub(r"\D", "", numero)
    salida = [digitos]
    if digitos.startswith("549"):
        salida.append("54" + digitos[3:])
    elif digitos.startswith("54"):
        salida.append("549" + digitos[2:])
    return salida
