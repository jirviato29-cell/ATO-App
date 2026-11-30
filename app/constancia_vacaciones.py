"""PDF de la constancia firmable de un periodo de vacaciones o dia extra (una hoja carta).

Solo dibuja: los datos ya vienen calculados por app/routers/vacaciones.py (datos_constancia).
Misma libreria que el reporte diario (reportlab, canvas).
"""
from datetime import date
from io import BytesIO
from pathlib import Path
from typing import List, Optional

from reportlab.lib.colors import HexColor
from reportlab.lib.enums import TA_JUSTIFY
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas
from reportlab.platypus import Paragraph

EMPRESA = "Comercializadora Axcel S.A. de C.V."
LOGO = Path(__file__).resolve().parent / "static" / "logo-ato.png"

NARANJA = HexColor("#f97316")
NAVY = HexColor("#0d1e3a")
GRIS = HexColor("#64748b")
GRIS_CLARO = HexColor("#e2e8f0")
FONDO = HexColor("#f8fafc")


def fecha_corta(d: Optional[date]) -> str:
    return d.strftime("%d/%m/%Y") if d else "—"


def numero(n: float) -> str:
    return f"{n:g}"


def dias_texto(n: float) -> str:
    return f"{numero(n)} día" + ("" if abs(n - 1) < 1e-9 else "s")


def generar_pdf(d: dict) -> bytes:
    """d = salida de datos_constancia (ver vacaciones.py)."""
    buf = BytesIO()
    W, H = letter
    c = canvas.Canvas(buf, pagesize=letter)
    es_extra = d["tipo"] == "dia_extra"
    titulo = "CONSTANCIA DE DÍA DE DESCANSO EXTRA" if es_extra else "CONSTANCIA DE DISFRUTE DE VACACIONES"
    c.setTitle(f"{titulo.title()} - {d['clave']} - Folio {d['folio']}")
    c.setAuthor(EMPRESA)

    M = 54  # margen 3/4"
    ancho = W - 2 * M
    y = H - M

    # ---------- Encabezado: logo + empresa ----------
    if LOGO.exists():
        img = ImageReader(str(LOGO))
        iw, ih = img.getSize()
        alto_logo = 34
        c.drawImage(img, M, y - alto_logo, width=alto_logo * iw / ih, height=alto_logo, mask="auto")
    c.setFont("Helvetica-Bold", 13)
    c.setFillColor(NAVY)
    c.drawRightString(W - M, y - 14, EMPRESA)
    c.setFont("Helvetica", 9)
    c.setFillColor(GRIS)
    c.drawRightString(W - M, y - 28, f"Folio: {d['folio']}")
    y -= 46
    c.setStrokeColor(NARANJA)
    c.setLineWidth(2.5)
    c.line(M, y, W - M, y)

    # ---------- Título ----------
    y -= 30
    c.setFillColor(NAVY)
    c.setFont("Helvetica-Bold", 15)
    c.drawCentredString(W / 2, y, titulo)

    # ---------- Bloques de datos ----------
    def seccion(nombre: str, y: float) -> float:
        c.setFillColor(NARANJA)
        c.setFont("Helvetica-Bold", 10)
        c.drawString(M, y, nombre.upper())
        c.setStrokeColor(GRIS_CLARO)
        c.setLineWidth(0.8)
        c.line(M, y - 4, W - M, y - 4)
        return y - 20

    def renglones(filas: List[tuple], y: float, col_valor: float = 150) -> float:
        for etiqueta, valor in filas:
            c.setFillColor(GRIS)
            c.setFont("Helvetica", 10)
            c.drawString(M + 4, y, etiqueta)
            c.setFillColor(NAVY)
            c.setFont("Helvetica-Bold", 10.5)
            c.drawString(M + col_valor, y, valor)
            y -= 17
        return y

    y -= 30
    y = seccion("Datos del empleado", y)
    antig = d["antiguedad"]
    y = renglones(
        [
            ("Nombre completo:", d["nombre"] or "—"),
            ("Clave:", d["clave"]),
            ("Módulo:", ", ".join(d["modulos"]) or "—"),
            ("Fecha de ingreso:", fecha_corta(d["fecha_ingreso"])),
            (
                "Antigüedad:",
                "—" if antig is None else f"{antig} año{'' if antig == 1 else 's'} (al inicio del periodo)",
            ),
        ],
        y,
    )

    y -= 10
    y = seccion("Día disfrutado" if es_extra and d["dias"] <= 1 else "Periodo disfrutado", y)
    filas = [
        ("Periodo:", f"del {fecha_corta(d['fecha_inicio'])} al {fecha_corta(d['fecha_fin'])}"),
        ("Número de días:", dias_texto(d["dias"])),
        ("Fecha de regreso:", fecha_corta(d["regreso"])),
    ]
    if d["cubre"]:
        filas.append(("Cubrió:", d["cubre"][0]))
        filas.extend(("", extra) for extra in d["cubre"][1:])
    y = renglones(filas, y)

    estilo = ParagraphStyle("t", fontName="Helvetica", fontSize=10, leading=14, textColor=NAVY)

    def parrafo(texto: str, y: float, x: float = M + 4, w: float = ancho - 8, est=estilo) -> float:
        p = Paragraph(texto, est)
        _, h = p.wrap(w, 500)
        p.drawOn(c, x, y - h + 10)
        return y - h - 4

    if not es_extra:
        y -= 10
        y = seccion("Origen de los días (regla de 18 meses)", y)
        if d["sin_ingreso"]:
            y = parrafo("Sin fecha de ingreso registrada: no se puede calcular de qué año salen los días.", y)
        else:
            for o in d["origen"]:
                extra = " (adelanto: aún no se cumplía ese año)" if o["adelanto"] else ""
                caduca = f", vigentes hasta el {fecha_corta(o['caduca'])}" if o["caduca"] else ""
                y = parrafo(f"• <b>{dias_texto(o['dias'])}</b> de su año {o['anio']}{caduca}{extra}.", y)
            # Saldo que queda después de este periodo
            quedan = d["quedan"]
            total = sum(q["dias"] for q in quedan)
            if total > 1e-9:
                partes = "; ".join(
                    f"{dias_texto(q['dias'])} de su año {q['anio']}, caducan el {fecha_corta(q['caduca'])}"
                    for q in quedan if q["dias"] > 1e-9
                )
                y = parrafo(f"Después de este periodo le quedan <b>{dias_texto(total)}</b>: {partes}.", y)
            else:
                y = parrafo("Después de este periodo le quedan <b>0 días</b> de vacaciones vigentes.", y)

    # ---------- Declaración ----------
    y -= 14
    declaracion = (
        "Hago constar que disfruté el día de descanso extra arriba señalado, otorgado por la empresa "
        "adicionalmente a mis vacaciones."
        if es_extra
        else "Hago constar que disfruté el periodo de vacaciones arriba señalado, conforme a los artículos "
        "76, 78, 80 y 81 de la Ley Federal del Trabajo."
    )
    caja = ParagraphStyle(
        "caja", parent=estilo, fontSize=10.5, leading=15, alignment=TA_JUSTIFY,
    )
    p = Paragraph(declaracion, caja)
    _, h = p.wrap(ancho - 24, 500)
    c.setFillColor(FONDO)
    c.setStrokeColor(GRIS_CLARO)
    c.roundRect(M, y - h - 14, ancho, h + 20, 6, stroke=1, fill=1)
    p.drawOn(c, M + 12, y - h - 4)
    y -= h + 40

    c.setFillColor(NAVY)
    c.setFont("Helvetica", 10.5)
    c.drawString(M, y, "Aguascalientes, Ags., a ______ de ____________________ de ________.")

    # ---------- Firmas (pegadas abajo, pero nunca encima del texto) ----------
    y_firma = min(y - 70, 150)
    col = ancho / 3
    for i, (rol, nombre) in enumerate(
        (("EMPLEADO", d["nombre"] or d["clave"]), ("ENCARGADO", ""), ("RECURSOS HUMANOS", ""))
    ):
        x0 = M + i * col + 12
        x1 = M + (i + 1) * col - 12
        c.setStrokeColor(NAVY)
        c.setLineWidth(0.8)
        c.line(x0, y_firma, x1, y_firma)
        c.setFillColor(NAVY)
        c.setFont("Helvetica-Bold", 9.5)
        c.drawCentredString((x0 + x1) / 2, y_firma - 13, rol)
        if nombre:
            c.setFont("Helvetica", 7.5)
            c.setFillColor(GRIS)
            c.drawCentredString((x0 + x1) / 2, y_firma - 24, nombre[:48])

    # ---------- Pie ----------
    c.setStrokeColor(GRIS_CLARO)
    c.line(M, 52, W - M, 52)
    c.setFont("Helvetica", 8)
    c.setFillColor(GRIS)
    c.drawString(M, 40, f"Folio: {d['folio']} (ID de la solicitud)")
    c.drawRightString(W - M, 40, f"Impreso el {d['impreso'].strftime('%d/%m/%Y %H:%M')}")

    c.showPage()
    c.save()
    return buf.getvalue()
