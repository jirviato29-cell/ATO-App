"""Llena los formatos que se entregan al CAD con los datos del contrato.

Las plantillas (app/static/formatos_cad) son los formatos de Telcel en blanco, pasados a PDF;
aquí solo se escribe encima. Si cambian el formato hay que cambiar la plantilla y las posiciones.
"""
import io
import os

from pypdf import PdfReader, PdfWriter, Transformation
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen import canvas

CARPETA = os.path.join(os.path.dirname(__file__), "static", "formatos_cad")
FUENTE = "Helvetica"
MARGEN = 20   # 7 mm: lo que casi cualquier impresora alcanza a pintar
# Marco del recibo en la plantilla (izquierda, derecha, arriba). El Excel deja 3 cm vacíos a la izquierda.
MARCO_RECIBO = (94.7, 588.3, 37.4)


def _escribir(plantilla: str, textos: list, marco: tuple = ()) -> bytes:
    """textos: (texto, x, y desde arriba, tamaño, ancho máximo, alineación). Si no cabe, achica la letra.
    marco: si viene, se agranda parejo hasta llenar el ancho de la hoja."""
    salida = PdfWriter(clone_from=os.path.join(CARPETA, plantilla))
    pagina = salida.pages[0]
    ancho, alto = float(pagina.mediabox.width), float(pagina.mediabox.height)
    capa = io.BytesIO()
    c = canvas.Canvas(capa, pagesize=(ancho, alto))
    for texto, x, y, tam, maximo, lado in textos:
        texto = str(texto or "")
        largo = stringWidth(texto, FUENTE, tam)
        if largo > maximo:
            tam = tam * maximo / largo
        c.setFont(FUENTE, tam)
        {"izq": c.drawString, "centro": c.drawCentredString, "der": c.drawRightString}[lado](x, alto - y, texto)
    c.save()
    capa.seek(0)
    pagina.merge_page(PdfReader(capa).pages[0])
    if marco:
        izquierda, derecha, arriba = marco
        escala = (ancho - 2 * MARGEN) / (derecha - izquierda)
        pagina.add_transformation(
            Transformation().translate(-izquierda, -(alto - arriba)).scale(escala).translate(MARGEN, alto - MARGEN))
    # Tamaño real: que el visor no lo encoja con "ajustar a la página" al imprimir
    preferencias = salida.create_viewer_preferences()
    preferencias.print_scaling = "/None"
    preferencias.pick_tray_by_pdfsize = True
    final = io.BytesIO()
    salida.write(final)
    return final.getvalue()


def recepcion_expedientes(d: dict, observacion: str) -> bytes:
    textos = [
        (d["nombre"], 176.4, 162.8, 8.2, 280, "centro"),
        (d["linea"], 378.4, 162.8, 8.2, 56, "der"),
        (d["cuenta"], 417.5, 162.8, 8.2, 70, "centro"),
    ]
    if stringWidth(observacion, FUENTE, 5.3) <= 71:
        textos.append((observacion, 456.5, 162.8, 5.3, 71, "izq"))
    else:  # dos renglones: LINEA NUEVA E-SIM / SIN EQUIPO
        corte = observacion.rfind(" ", 0, observacion.rfind(" "))
        textos.append((observacion[:corte], 456.5, 158.2, 5.3, 71, "izq"))
        textos.append((observacion[corte + 1:], 456.5, 163.9, 5.3, 71, "izq"))
    return _escribir("recepcion_expedientes.pdf", textos)


def recibo_equipo(d: dict, observacion: str) -> bytes:
    domicilio = " ".join(p for p in (
        d["calle"],
        f"#{d['exterior']}" if d["exterior"] else "",
        f"INT {d['interior']}" if d["interior"] else "",
        f"CP {d['cp']}" if d["cp"] else "",
        f"COL {d['colonia']}" if d["colonia"] else "",
    ) if p)
    precio = f"${d['precio']:,.2f}" if d["precio"] is not None else ""
    return _escribir("recibo_equipo.pdf", [
        (d["plan"], 114, 158.8, 6.1, 198, "izq"),
        (d["rfc"], 315.7, 158.8, 6.1, 152, "izq"),
        (f"{d['linea']} / {d['cuenta']}", 472, 158.8, 6.1, 95, "izq"),
        (d["nombre"], 114, 179.6, 6.1, 453, "izq"),
        (domicilio, 114, 200.4, 6.1, 453, "izq"),
        (d["marca"], 193.4, 270.5, 7.6, 74, "centro"),
        (d["modelo"], 271.3, 270.5, 6.1, 82, "centro"),
        (d["imei"], 315.7, 270.5, 7.6, 97, "izq"),
        (precio, 460, 270.5, 7.6, 44, "der"),
        (precio, 567.7, 270.5, 7.6, 52, "der"),
        (precio, 567.7, 426.7, 7.6, 52, "der"),
        (observacion, 114, 427.2, 5.3, 350, "izq"),
    ], MARCO_RECIBO)
