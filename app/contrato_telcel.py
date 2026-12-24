"""Lee el PDF original del contrato de Telcel (persona física) y saca los datos del cliente y del equipo.

El PDF trae texto, no imagen. Las etiquetas vienen con las letras espaciadas, por eso se buscan
sin espacios y el valor se toma por posición: lo que está a la derecha de su etiqueta.
"""
import io
import re
import unicodedata
from typing import List, Optional

import pdfplumber

VERSION = 1          # subirlo obliga a volver a leer los contratos ya guardados
COLUMNA = 306        # la carátula y el anexo van a dos columnas
HOJAS_CON_EQUIPO = 20


def sin_acentos(t: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", t) if unicodedata.category(c) != "Mn")


def _renglones(chars: List[dict]) -> List[dict]:
    """Agrupa letras por altura. Cada renglón: letras (sin espacios) de izquierda a derecha."""
    renglones: List[dict] = []
    for c in sorted((c for c in chars if c["text"].strip()), key=lambda c: c["bottom"]):
        if renglones and c["bottom"] - renglones[-1]["y"] <= 3:
            renglones[-1]["letras"].append(c)
        else:
            renglones.append({"y": c["bottom"], "letras": [c]})
    for r in renglones:
        r["letras"].sort(key=lambda c: c["x0"])
        r["texto"] = "".join(c["text"][0] for c in r["letras"])
    return renglones


def _unir(letras: List[dict]) -> str:
    """Letras a texto, con espacio donde hay hueco."""
    salida, previa = "", None
    for c in letras:
        if previa is not None and c["x0"] - previa["x1"] > c["size"] * 0.12:
            salida += " "
        salida += c["text"]
        previa = c
    return salida.strip()


def _valor(renglones: List[dict], etiqueta: str, hasta: str = "", sigue: bool = False) -> str:
    """Valor a la derecha de la etiqueta (sin espacios). hasta = etiqueta que lo corta en el mismo renglón.
    sigue = el dato puede continuar en el renglón de abajo, si ese no trae otra etiqueta."""
    for i, r in enumerate(renglones):
        a = r["texto"].find(etiqueta)
        if a < 0:
            continue
        a += len(etiqueta)
        b = r["texto"].find(hasta, a) if hasta else -1
        valor = _unir(r["letras"][a:b if b >= 0 else None])
        if sigue and i + 1 < len(renglones):
            abajo = renglones[i + 1]
            if ":" not in abajo["texto"] and abajo["y"] - r["y"] < 14:
                valor = f"{valor} {_unir(abajo['letras'])}".strip()
        valor = valor.strip("_ ")
        return "" if valor.upper() == "NO PROVISTO" else valor
    return ""


def _busca(patron: str, texto: str) -> str:
    m = re.search(patron, texto)
    return m.group(1) if m else ""


def _es_escaneo(pagina) -> bool:
    """Casi sin texto y con una imagen que cubre al menos media hoja."""
    if len(pagina.chars) >= 50:
        return False
    hoja = float(pagina.width) * float(pagina.height)
    return any((i["x1"] - i["x0"]) * (i["bottom"] - i["top"]) >= hoja / 2 for i in pagina.images)


def motivo_no_original(contenido: bytes) -> Optional[str]:
    """Por qué no se acepta un PDF al subirlo; None = se acepta. Rechaza fotos y escaneos."""
    try:
        with pdfplumber.open(io.BytesIO(contenido)) as pdf:
            if not pdf.pages:
                return "no tiene hojas"
            if _es_escaneo(pdf.pages[0]):
                return "viene escaneado o en foto"
    except Exception:
        return "está dañado o no se puede abrir"
    return None


def menciona_telcel(contenido: bytes) -> bool:
    """Contrato de Telcel con un acomodo que todavía no sabemos leer: se acepta, y administración ve el aviso."""
    try:
        with pdfplumber.open(io.BytesIO(contenido)) as pdf:
            texto = "".join(c["text"] for c in pdf.pages[0].chars if c["text"].strip()).upper()
    except Exception:
        return False
    return "CONTRATO" in texto and ("TELCEL" in texto or "DIPSA" in texto)


def leer_contrato(contenido: bytes) -> dict:
    """Regresa los datos, o {"error": ...} si el PDF no es el contrato original."""
    base = {"v": VERSION}
    try:
        with pdfplumber.open(io.BytesIO(contenido)) as pdf:
            hojas = len(pdf.pages)
            letras = pdf.pages[0].chars
            if len(letras) < 200:
                return {**base, "error": "El contrato viene escaneado o en foto; se necesita el PDF original de Telcel"}
            todo = _renglones(letras)
            corrido = "\n".join(r["texto"] for r in todo)
            if "No.deCuenta:" not in corrido or "Titular:" not in corrido:
                return {**base, "error": "El PDF no parece ser el contrato de Telcel"}
            izq = _renglones([c for c in letras if c["x0"] < COLUMNA])
            # Desde el titular: más arriba está el RFC de Telcel, no el del cliente
            inicio = next((i for i, r in enumerate(izq) if "Titular:" in r["texto"]), 0)
            izq = izq[inicio:]

            # Las hojas del equipo son la 12 y la 18; si no, se buscan en las demás
            acuerdo = anexo = None
            orden = [i for i in (11, 17) if i < hojas] + [i for i in range(10, hojas) if i not in (11, 17)]
            for i in orden:
                if acuerdo is not None and anexo is not None:
                    break
                pagina = pdf.pages[i]
                rs = _renglones(pagina.chars)
                junto = "\n".join(r["texto"] for r in rs[:12])
                if acuerdo is None and "CARÁTULADELACUERDODEEQUIPO" in junto:
                    acuerdo = rs
                elif anexo is None and "Anexo1-Información" in junto:
                    anexo = _renglones([c for c in pagina.chars if c["x0"] >= COLUMNA])
                pagina.close()
    except Exception as e:  # PDF dañado o con contraseña
        return {**base, "error": "No se pudo abrir el PDF del contrato", "detalle": type(e).__name__}

    interior = _valor(izq, "No.Int:", "CódigoPostal:")
    precio = ""
    for r in acuerdo or []:
        precio = _busca(r"\$([\d,]+\.\d{2})", r["texto"])
        if precio:
            break
    return {
        **base,
        "hojas": hojas,
        "linea": _busca(r"No\.deLínea\D*(\d{10})", corrido),
        "cuenta": _busca(r"No\.deCuenta:\D*(\d{6,})", corrido),
        "orden": _busca(r"No\.deOrden:(\S+)", corrido),
        "nombre": _valor(izq, "Titular:", sigue=True),
        "rfc": _valor(izq, "RFC:", "*CURP").replace(" ", ""),
        "calle": _valor(izq, "Domicilio:", sigue=True),
        "exterior": _valor(izq, "No.Ext:", "No.Int:"),
        "interior": "" if interior.upper().startswith("SIN") else interior,
        "cp": _valor(izq, "CódigoPostal:"),
        "colonia": _valor(izq, "Colonia:"),
        "plan": _valor(todo, "PlanTarifario:", "|Renta"),
        "marca": _valor(anexo or [], "Marca:", sigue=True),
        "modelo": _valor(anexo or [], "Modelo:", sigue=True),
        "imei": re.sub(r"\D", "", _valor(anexo or [], "IMEI:")),
        "precio": float(precio.replace(",", "")) if precio else None,
    }


def _tramite_sistema(categoria: Optional[str]) -> str:
    c = sin_acentos(categoria or "").upper()
    for clave, nombre in (("LINEA NUEVA", "LINEA NUEVA"), ("MIGRA", "MIGRACION"),
                          ("PORTA", "PORTABILIDAD"), ("RENOVA", "RENOVACION")):
        if clave in c:
            return nombre
    return ""


def _tramite_contrato(orden: str) -> str:
    """R6ACTI-... = línea nueva, MIG = migración, PORT = portabilidad."""
    letras = _busca(r"^R\d+([A-Z]+)", (orden or "").upper())
    for clave, nombre in (("ACT", "LINEA NUEVA"), ("MIG", "MIGRACION"), ("PORT", "PORTABILIDAD"), ("REN", "RENOVACION")):
        if letras.startswith(clave):
            return nombre
    return ""


def observacion(datos: dict, categoria: Optional[str]) -> str:
    """Ej. LINEA NUEVA CON EQUIPO, MIGRACION E-SIM SIN EQUIPO."""
    sistema = _tramite_sistema(categoria)
    tramite = sistema if sistema == "RENOVACION" else (_tramite_contrato(datos.get("orden", "")) or sistema)
    esim = "E-SIM" if "SIM" in (categoria or "").upper() else ""
    equipo = "CON EQUIPO" if datos.get("imei") else "SIN EQUIPO"
    return " ".join(p for p in (tramite, esim, equipo) if p)


def avisos(datos: dict, plan) -> List[str]:
    """Lo que administración debe revisar antes de imprimir. plan = renglón de planes_tarifarios."""
    def numeros(t):
        return re.sub(r"\D", "", str(t or ""))

    lista = []
    for campo, nombre in (("linea", "La línea"), ("cuenta", "La cuenta")):
        if datos.get(campo) and numeros(plan[campo]) != datos[campo]:
            lista.append(f"{nombre} del contrato ({datos[campo]}) no coincide con la del sistema ({plan[campo] or 'vacía'})")
    imei = datos.get("imei")
    if imei and numeros(plan["imei"]) != imei:
        lista.append(f"El IMEI del contrato ({imei}) no coincide con el del sistema ({plan['imei'] or 'vacío'})")
    if not imei and numeros(plan["imei"]):
        lista.append("El plan se registró con equipo, pero el contrato no trae IMEI")
    if not imei and datos.get("hojas", 0) >= HOJAS_CON_EQUIPO:
        lista.append(f"El contrato tiene {datos['hojas']} hojas, como los que llevan equipo, pero no trae IMEI")
    contrato, sistema = _tramite_contrato(datos.get("orden", "")), _tramite_sistema(plan["categoria"])
    if not contrato and not sistema:
        lista.append("No se reconoció el trámite: revisa Observaciones")
    elif contrato and sistema and contrato != sistema:
        lista.append(f"El contrato es {contrato} y en el sistema se registró {sistema}")
    pedidos = [("nombre", "nombre"), ("linea", "línea"), ("cuenta", "cuenta")]
    if imei:
        pedidos += [("rfc", "RFC"), ("calle", "domicilio"), ("plan", "plan"), ("marca", "marca"),
                    ("modelo", "modelo"), ("precio", "precio")]
    faltan = [n for c, n in pedidos if not datos.get(c)]
    if faltan:
        lista.append("No se pudo leer del contrato: " + ", ".join(faltan))
    return lista
