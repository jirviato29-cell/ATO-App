import re
from datetime import timezone
from io import BytesIO
from typing import Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy import func
from sqlalchemy.orm import Session

from app import models
from app.config import get_current_user
from app.congelamiento import aplicar_congelamiento, dias_congelados_batch
from app.database import get_db

router = APIRouter()


def _get_nomina_publicada(db: Session) -> models.Nomina:
    nomina = db.query(models.Nomina).filter(models.Nomina.publicada == True).first()
    if not nomina:
        raise HTTPException(404, "No hay nómina publicada actualmente")
    return nomina


def _get_mi_fila(nomina: models.Nomina, current_user: models.Usuario) -> dict:
    fila = next(
        (item for item in nomina.datos if current_user.id in item.get("usuario_ids", [])),
        None,
    )
    if not fila:
        raise HTTPException(404, "No apareces en la nómina publicada")
    return fila


def _build_periodos(nomina: models.Nomina) -> dict:
    periodos: dict = {}
    if nomina.ciclo_horas_extras:
        periodos["horas_extras"] = {
            "inicio": str(nomina.ciclo_horas_extras.fecha_inicio),
            "fin": str(nomina.ciclo_horas_extras.fecha_fin),
        }
    if nomina.fecha_inicio_asesores:
        periodos["asesores"] = {
            "inicio": str(nomina.fecha_inicio_asesores),
            "fin": str(nomina.fecha_fin_asesores),
        }
    if nomina.fecha_inicio_encargados:
        periodos["encargados"] = {
            "inicio": str(nomina.fecha_inicio_encargados),
            "fin": str(nomina.fecha_fin_encargados),
        }
    if nomina.fecha_inicio_cadenas:
        periodos["cadenas"] = {
            "inicio": str(nomina.fecha_inicio_cadenas),
            "fin": str(nomina.fecha_fin_cadenas),
        }
    return periodos


@router.get("/mi-recibo")
def mi_recibo(
    db: Session = Depends(get_db),
    current_user: models.Usuario = Depends(get_current_user),
):
    nomina = _get_nomina_publicada(db)
    fila = _get_mi_fila(nomina, current_user)
    # El desglose de sueldo por modulo (sueldo_detalle, sueldo_suma_modulos,
    # sueldo_minimo_aplicado) ya viene dentro de la fila, escrito por
    # CrearNominaDialog al guardar la nomina. No consultar ciclos_guardados:
    # nomina.ciclo_sueldos_encargados_id nunca se llena.
    return {
        "etiqueta": nomina.etiqueta,
        "creado_en": nomina.creado_en.isoformat() if nomina.creado_en else None,
        "periodos": _build_periodos(nomina),
        "fila": fila,
    }


@router.get("/mi-recibo/pdf")
def mi_recibo_pdf(
    db: Session = Depends(get_db),
    current_user: models.Usuario = Depends(get_current_user),
):
    nomina = _get_nomina_publicada(db)
    fila = _get_mi_fila(nomina, current_user)
    periodos = _build_periodos(nomina)

    from reportlab.lib import colors
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.platypus import (
        HRFlowable, SimpleDocTemplate, Spacer, Table, TableStyle, Paragraph,
    )

    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=letter,
        leftMargin=50, rightMargin=50, topMargin=50, bottomMargin=50,
    )
    styles = getSampleStyleSheet()
    ato_orange = colors.HexColor("#FF6600")

    h1 = ParagraphStyle("h1", parent=styles["Heading1"], textColor=ato_orange, spaceAfter=4)
    h2 = ParagraphStyle("h2", parent=styles["Heading2"], textColor=ato_orange, fontSize=11, spaceAfter=4)

    def fmt(v): return f"${float(v or 0):.2f}"

    he = fila.get("horas_extra")
    he_str = "—" if he is None else (f"+{float(he):.1f} hrs" if float(he) > 0 else f"{float(he):.1f} hrs")

    elements = []
    elements.append(Paragraph("ATO Sistema — Recibo de Nómina", h1))
    creado_str = nomina.creado_en.strftime("%d/%m/%Y %H:%M") if nomina.creado_en else ""
    elements.append(Paragraph(f"Nómina: <b>{nomina.etiqueta}</b>  |  Emitida: {creado_str}", styles["Normal"]))
    elements.append(Spacer(1, 10))

    # Employee info
    elements.append(Paragraph("EMPLEADO", h2))
    seccion_map = {"asesor": "Asesor", "encargado": "Encargado", "cadena": "Cadena Comercial"}
    seccion_label = seccion_map.get(fila.get("seccion", ""), fila.get("seccion", ""))
    emp_table = Table(
        [["Nombre:", fila.get("empleado", "")], ["Sección:", seccion_label]],
        colWidths=[110, 340],
    )
    emp_table.setStyle(TableStyle([
        ("FONTNAME", (0, 0), (0, -1), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 10),
        ("TOPPADDING", (0, 0), (-1, -1), 2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
    ]))
    elements.append(emp_table)
    elements.append(Spacer(1, 10))

    # Periodos
    if periodos:
        elements.append(Paragraph("PERIODOS DE PAGO", h2))
        periodo_labels = {
            "horas_extras": "Horas Extra:",
            "asesores": "Comisiones:",
            "encargados": "Com. Encargados:",
            "cadenas": "Com. Cadenas:",
        }
        period_rows = [
            [label, f"{p['inicio']}  →  {p['fin']}"]
            for key, label in periodo_labels.items()
            if (p := periodos.get(key))
        ]
        if period_rows:
            p_table = Table(period_rows, colWidths=[160, 290])
            p_table.setStyle(TableStyle([
                ("FONTNAME", (0, 0), (0, -1), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, -1), 9),
                ("TOPPADDING", (0, 0), (-1, -1), 2),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
            ]))
            elements.append(p_table)
        elements.append(Spacer(1, 10))

    # Desglose
    elements.append(Paragraph("DESGLOSE", h2))
    desglose_rows = [
        ["Sueldo base:", fmt(fila.get("sueldo", 0))],
        ["Horas extra:", he_str],
        ["Pago H. Extra:", fmt(fila.get("pago_he", 0))],
        ["Accesorios:", fmt(fila.get("accesorios", 0))],
        ["Teléfonos:", fmt(fila.get("telefonos", 0))],
        ["Chips:", fmt(fila.get("chips", 0))],
        ["Incubadora:", fmt(fila.get("incubadora", 0))],
    ]
    # Líneas de incubadora pagadas, debajo de su renglón (solo cadena).
    inc_ini = len(desglose_rows)
    for ch in _incubadora_lineas(db, nomina, fila):
        desglose_rows.append([
            f"      {_fecha_dd_mes(ch['fecha'])}   {ch['numero_telefono']}",
            fmt(ch["comision"]),
        ])
    inc_fin = len(desglose_rows) - 1
    desglose_rows += [
        ["Planes tarifarios:", fmt(fila.get("planes", 0))],
        ["Com. pendientes:", fmt(fila.get("pendientes", 0))],
        ["Bonos:", fmt(fila.get("bonos", 0))],
        ["Subtotal:", fmt(fila.get("subtotal", 0))],
        ["Sanciones:", f"-{fmt(fila.get('sanciones', 0))}"],
    ]
    i_sub = len(desglose_rows) - 2
    i_san = len(desglose_rows) - 1
    estilo = [
        ("FONTSIZE", (0, 0), (-1, -1), 10),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("ALIGN", (1, 0), (1, -1), "RIGHT"),
        ("FONTNAME", (0, i_sub), (-1, i_san), "Helvetica-Bold"),
        ("TEXTCOLOR", (1, i_san), (1, i_san), colors.HexColor("#dc2626")),
        ("LINEABOVE", (0, i_sub), (-1, i_sub), 0.5, colors.HexColor("#e2e8f0")),
    ]
    if inc_fin >= inc_ini:
        estilo += [
            ("FONTSIZE", (0, inc_ini), (-1, inc_fin), 8.5),
            ("TEXTCOLOR", (0, inc_ini), (-1, inc_fin), colors.HexColor("#475569")),
            ("TOPPADDING", (0, inc_ini), (-1, inc_fin), 1),
            ("BOTTOMPADDING", (0, inc_ini), (-1, inc_fin), 1),
        ]
    d_table = Table(desglose_rows, colWidths=[200, 250])
    d_table.setStyle(TableStyle(estilo))
    elements.append(d_table)

    elements.append(Spacer(1, 6))
    elements.append(HRFlowable(width="100%", thickness=1.5, color=ato_orange))
    elements.append(Spacer(1, 6))

    total_table = Table(
        [["DEPÓSITO TOTAL:", fmt(fila.get("deposito", 0))]],
        colWidths=[200, 250],
    )
    total_table.setStyle(TableStyle([
        ("FONTNAME", (0, 0), (-1, -1), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 14),
        ("ALIGN", (1, 0), (1, -1), "RIGHT"),
        ("TEXTCOLOR", (1, 0), (1, 0), colors.HexColor("#16a34a")),
    ]))
    elements.append(total_table)

    doc.build(elements)
    buf.seek(0)

    emp_name = re.sub(r"[^\w\-]", "_", fila.get("empleado", "recibo"))[:40]
    fname = f"recibo_{emp_name}.pdf"
    return StreamingResponse(
        buf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


# ── Detalle del recibo (solo lectura, no afecta el cálculo de nómina) ─────────

def _comision_unitaria(v) -> float:
    """Misma fórmula que services.calcular_totales_comisiones."""
    from app.services import comision_unitaria_telefono, _abajo_del_precio
    base = float(getattr(getattr(v, "comision_obj", None), "cantidad", 0) or 0)
    if v.tipo_producto == "telefono":
        return comision_unitaria_telefono(base, v.tipo_venta, _abajo_del_precio(v))
    return base


_MESES = ("ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic")


def _fecha_dd_mes(iso: str) -> str:
    """'2026-09-16' -> '16-sep'."""
    try:
        _, m, d = iso.split("-")
        return f"{d}-{_MESES[int(m) - 1]}"
    except (ValueError, IndexError, AttributeError):
        return str(iso)


def _incubadora_lineas(db: Session, nomina, fila, solo_cadena: bool = True) -> list:
    """Chips de incubadora que se pagaron en esta nómina. El recibo los pide solo
    para la sección cadena; "Chips pagados" usa solo_cadena=False.

    Nóminas nuevas: los guarda crear/recalcular en fila["incubadora_chips"].
    Nóminas viejas: se reconstruyen por fecha_validacion desde la nómina
    anterior, primero hasta el creado_en de esta y, si no cuadra, hasta el de
    la siguiente (una nómina recalculada paga chips validados después de
    crearse). Si ninguna ventana suma exactamente fila["incubadora"] no se
    mandan líneas (el recibo sigue mostrando solo el total)."""
    if solo_cadena and (fila.get("seccion") or "").strip() != "cadena":
        return []

    guardados = fila.get("incubadora_chips")
    if guardados:
        return guardados

    total = round(float(fila.get("incubadora", 0) or 0), 2)
    ids = fila.get("usuario_ids", [])
    if total <= 0 or not ids or not nomina.creado_en:
        return []

    anterior = (
        db.query(models.Nomina.creado_en)
        .filter(models.Nomina.creado_en < nomina.creado_en)
        .order_by(models.Nomina.creado_en.desc())
        .first()
    )
    siguiente = (
        db.query(models.Nomina.creado_en)
        .filter(models.Nomina.creado_en > nomina.creado_en)
        .order_by(models.Nomina.creado_en.asc())
        .first()
    )

    def _chips_hasta(limite):
        q = db.query(models.VentaChip).filter(
            models.VentaChip.empleado_id.in_(ids),
            models.VentaChip.es_incubadora == True,
            models.VentaChip.validado == True,
            models.VentaChip.comision_pagada == True,
            models.VentaChip.cancelada == False,
            models.VentaChip.fecha_validacion <= limite,
        )
        if anterior:
            q = q.filter(models.VentaChip.fecha_validacion > anterior[0])
        return q.all()

    # total viene como float de JSON (ej. 88.78999999999999): comparar a centavos.
    def _cuadra(chips):
        return abs(sum(float(c.comision or 0) for c in chips) - total) < 0.005

    chips = _chips_hasta(nomina.creado_en)
    if not _cuadra(chips):
        chips = _chips_hasta(siguiente[0] if siguiente else func.now())
        if not _cuadra(chips):
            return []

    return [
        {
            "id": c.id,
            "fecha": str(c.fecha),
            "numero_telefono": c.numero_telefono,
            "tipo_chip": c.tipo_chip,
            "comision": round(float(c.comision or 0), 2),
        }
        for c in sorted(chips, key=lambda c: (c.fecha, c.numero_telefono or ""))
    ]


def _periodo_de_fila(nomina, fila):
    seccion = (fila.get("seccion") or "").strip()
    if seccion == "encargado":
        return nomina.fecha_inicio_encargados, nomina.fecha_fin_encargados
    if seccion == "cadena":
        return nomina.fecha_inicio_cadenas, nomina.fecha_fin_cadenas
    return nomina.fecha_inicio_asesores, nomina.fecha_fin_asesores


@router.get("/mi-recibo/detalle")
def mi_recibo_detalle(
    db: Session = Depends(get_db),
    current_user: models.Usuario = Depends(get_current_user),
):
    from sqlalchemy.orm import joinedload

    nomina = _get_nomina_publicada(db)
    fila = _get_mi_fila(nomina, current_user)

    ids = fila.get("usuario_ids", [])
    inicio, fin = _periodo_de_fila(nomina, fila)

    if not ids or not inicio or not fin:
        return {
            "disponible": False,
            "motivo": "Esta nómina no tiene periodo de comisiones registrado",
            "periodo": None,
            "accesorios": [],
            "telefonos": [],
            "chips": [],
            "incubadora": _incubadora_lineas(db, nomina, fila),
            "cuadre": None,
        }

    ventas = (
        db.query(models.Venta)
        .options(joinedload(models.Venta.comision_obj))
        .filter(
            models.Venta.empleado_id.in_(ids),
            models.Venta.cancelada == False,
            models.Venta.fecha >= inicio,
            models.Venta.fecha <= fin,
        )
        .all()
    )

    chips = (
        db.query(models.VentaChip)
        .filter(
            models.VentaChip.empleado_id.in_(ids),
            models.VentaChip.cancelada == False,
            models.VentaChip.es_incubadora == False,
            models.VentaChip.validado == True,
            models.VentaChip.numero_telefono.isnot(None),
            models.VentaChip.fecha >= inicio,
            models.VentaChip.fecha <= fin,
        )
        .all()
    )

    # Una sola llamada por request, con TODAS las cuentas del empleado.
    congelados = dias_congelados_batch(db, list(ids), inicio, fin)
    fechas_congeladas: set = set()

    grupos_acc: dict = {}
    grupos_tel: dict = {}

    for v in ventas:
        unit = _comision_unitaria(v)
        if unit <= 0:
            continue
        cant = int(v.cantidad or 0)
        if cant <= 0:
            continue

        if v.tipo_producto == "telefono":
            key = ((v.producto or "").strip(), unit, (v.tipo_venta or "").strip())
            destino = grupos_tel
        elif v.tipo_producto == "accesorios":
            key = ((v.producto or "").strip(), unit, None)
            destino = grupos_acc
        else:
            continue

        if key not in destino:
            destino[key] = {
                "producto": key[0],
                "comision_unitaria": round(unit, 2),
                "piezas": 0,
                "subtotal": 0.0,
                "piezas_congeladas": 0,
                "congelado": False,
            }
            if key[2] is not None:
                destino[key]["tipo_venta"] = key[2]

        subtotal, congelado = aplicar_congelamiento(
            unit * cant, v.fecha in congelados.get(v.empleado_id, set())
        )
        destino[key]["piezas"] += cant
        destino[key]["subtotal"] += subtotal
        if congelado:
            fechas_congeladas.add(v.fecha)
            destino[key]["piezas_congeladas"] += cant
            destino[key]["congelado"] = True

    # Agrupado por (tipo, recarga, comision) como siempre, pero cada grupo lleva
    # sus numeros con fecha: asi no se repite "Activacion $100" nueve veces y el
    # empleado sigue pudiendo identificar un chip faltante.
    grupos_chip: dict = {}
    for c in chips:
        com = float(c.comision or 0)
        if com <= 0:
            continue
        key = ((c.tipo_chip or "").strip(), float(c.monto_recarga or 0), com)
        if key not in grupos_chip:
            grupos_chip[key] = {
                "tipo_chip": key[0],
                "monto_recarga": key[1],
                "comision_unitaria": round(com, 2),
                "piezas": 0,
                "subtotal": 0.0,
                "numeros": [],
                "piezas_congeladas": 0,
                "congelado": False,
            }
        subtotal, congelado = aplicar_congelamiento(
            com, c.fecha in congelados.get(c.empleado_id, set())
        )
        grupos_chip[key]["piezas"] += 1
        grupos_chip[key]["subtotal"] += subtotal
        if congelado:
            fechas_congeladas.add(c.fecha)
            grupos_chip[key]["piezas_congeladas"] += 1
            grupos_chip[key]["congelado"] = True
        grupos_chip[key]["numeros"].append({
            "fecha": str(c.fecha),
            "numero": c.numero_telefono,
            "congelado": congelado,
        })

    def _ordenar(d):
        filas = sorted(d.values(), key=lambda x: (-x["subtotal"], x.get("producto", "")))
        for f in filas:
            f["subtotal"] = round(f["subtotal"], 2)
        return filas

    lista_acc = _ordenar(grupos_acc)
    lista_tel = _ordenar(grupos_tel)
    lista_chip = sorted(
        grupos_chip.values(), key=lambda x: (-x["subtotal"], x["tipo_chip"])
    )
    for f in lista_chip:
        f["subtotal"] = round(f["subtotal"], 2)
        f["numeros"].sort(key=lambda n: (n["fecha"], n["numero"] or ""))

    calc = {
        "accesorios": round(sum(f["subtotal"] for f in lista_acc), 2),
        "telefonos": round(sum(f["subtotal"] for f in lista_tel), 2),
        "chips": round(sum(f["subtotal"] for f in lista_chip), 2),
    }
    pagado = {
        "accesorios": round(float(fila.get("accesorios", 0) or 0), 2),
        "telefonos": round(float(fila.get("telefonos", 0) or 0), 2),
        "chips": round(float(fila.get("chips", 0) or 0), 2),
    }
    cuadra = all(abs(calc[k] - pagado[k]) < 0.01 for k in calc)

    return {
        "disponible": True,
        "motivo": None,
        "periodo": {"inicio": str(inicio), "fin": str(fin)},
        "accesorios": lista_acc,
        "telefonos": lista_tel,
        "chips": lista_chip,
        "incubadora": _incubadora_lineas(db, nomina, fila),
        "cuadre": {
            "cuadra": cuadra,
            "calculado": calc,
            "pagado": pagado,
        },
        "dias_congelados": len(fechas_congeladas),
        "congelado": bool(fechas_congeladas),
    }


# ── Chips pagados por nómina (pestaña de Mis Chips Vendidos, solo lectura) ────

def _fecha_mx(dt):
    """Día en México de un timestamp de la BD (sin zona = UTC)."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return str(dt.astimezone(ZoneInfo("America/Mexico_City")).date())


def _linea_chip(c) -> dict:
    return {
        "id": c.id,
        "fecha": str(c.fecha),
        "numero_telefono": c.numero_telefono,
        "tipo_chip": c.tipo_chip,
        "comision": round(float(c.comision or 0), 2),
        "incubadora": False,
    }


@router.get("/mis-chips-pagados")
def mis_chips_pagados(
    empleado_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: models.Usuario = Depends(get_current_user),
):
    """Chips pagados del empleado, agrupados por nómina (la más nueva primero).

    venta_chips no guarda en qué nómina se pagó cada chip, así que se usa la misma
    regla con la que se calcula la columna Chips de la nómina
    (services.obtener_desglose_comisiones_por_empleado): validado, no cancelado, no
    incubadora y FECHA DE VENTA dentro del periodo de su sección, sin los días
    congelados. Los de Incubadora salen de lo que la nómina guardó al pagarlos.

    Si dos nóminas cubren la misma fecha (pruebas o repetidas), el chip va en la
    más nueva. Una fila con Chips en $0 no pagó chips, aunque los haya en el periodo.
    """
    uid = current_user.id
    if empleado_id is not None and empleado_id != current_user.id:
        if not current_user.is_admin:
            raise HTTPException(403, "Solo administradores pueden ver los chips de otro empleado")
        uid = empleado_id

    nominas = db.query(models.Nomina).order_by(models.Nomina.creado_en.desc()).all()
    filas = [
        (nomina, fila)
        for nomina in nominas
        for fila in (nomina.datos or [])
        if isinstance(fila, dict) and uid in (fila.get("usuario_ids") or [])
    ]

    # Una sola consulta de chips y una de congelamiento para todas las nóminas.
    ids = sorted({i for _, fila in filas for i in fila["usuario_ids"]})
    periodos = [p for p in (_periodo_de_fila(n, f) for n, f in filas) if p[0] and p[1]]
    chips: list = []
    congelados: dict = {}
    if periodos:
        desde, hasta = min(p[0] for p in periodos), max(p[1] for p in periodos)
        chips = (
            db.query(models.VentaChip)
            .filter(
                models.VentaChip.empleado_id.in_(ids),
                models.VentaChip.cancelada == False,
                models.VentaChip.es_incubadora == False,
                models.VentaChip.validado == True,
                models.VentaChip.numero_telefono.isnot(None),
                models.VentaChip.comision > 0,
                models.VentaChip.fecha.between(desde, hasta),
            )
            .all()
        )
        congelados = dias_congelados_batch(db, ids, desde, hasta)

    asignados: set = set()
    grupos: dict = {}

    for nomina, fila in filas:
        pagado_chips = round(float(fila.get("chips", 0) or 0), 2)
        pagado_inc = round(float(fila.get("incubadora", 0) or 0), 2)
        inicio, fin = _periodo_de_fila(nomina, fila)
        lineas: list = []
        num_congelados = 0

        if pagado_chips > 0 and inicio and fin:
            en_periodo = [
                c for c in chips
                if c.empleado_id in fila["usuario_ids"]
                and inicio <= c.fecha <= fin
                # Validado después de crear la nómina: esa nómina no lo pagó.
                and not (c.fecha_validacion and c.fecha_validacion > nomina.creado_en)
            ]
            libres = [c for c in en_periodo if c.id not in asignados]
            if en_periodo and not libres:
                pagado_chips = 0.0  # nómina repetida: ya salieron en una más nueva
            for c in libres:
                asignados.add(c.id)
                if aplicar_congelamiento(1, c.fecha in congelados.get(c.empleado_id, set()))[0]:
                    lineas.append(_linea_chip(c))
                else:
                    num_congelados += 1

        if pagado_inc > 0:
            for ch in _incubadora_lineas(db, nomina, fila, solo_cadena=False):
                if ch["id"] not in asignados:
                    asignados.add(ch["id"])
                    lineas.append({**ch, "incubadora": True})

        total = round(pagado_chips + pagado_inc, 2)
        if total <= 0:
            continue

        g = grupos.setdefault(nomina.id, {
            "nomina_id": nomina.id,
            "etiqueta": nomina.etiqueta,
            "fecha": _fecha_mx(nomina.creado_en),
            "periodo": {"inicio": str(inicio), "fin": str(fin)} if inicio and fin else None,
            "total_pagado": 0.0,
            "chips_congelados": 0,
            "chips": [],
            "_orden": nomina.creado_en,
        })
        g["total_pagado"] = round(g["total_pagado"] + total, 2)
        g["chips_congelados"] += num_congelados
        g["chips"].extend(lineas)

    # Nóminas exclusivas de Incubadora: su detalle trae los chips pagados.
    for nomina in db.query(models.NominaIncubadora).all():
        for item in (nomina.datos or []):
            if uid not in (item.get("usuario_ids") or []):
                continue
            lineas = [
                {
                    "id": d.get("chip_id"),
                    "fecha": d.get("fecha_venta"),
                    "numero_telefono": d.get("numero_telefono"),
                    "tipo_chip": d.get("tipo_chip"),
                    "comision": round(float(d.get("comision") or 0), 2),
                    "incubadora": True,
                }
                for d in item.get("detalle", [])
            ]
            grupos[f"inc-{nomina.id}"] = {
                "nomina_id": f"inc-{nomina.id}",
                "etiqueta": nomina.etiqueta,
                "fecha": _fecha_mx(nomina.creado_en),
                "periodo": None,
                "total_pagado": round(float(item.get("pago_total", 0) or 0), 2),
                "chips_congelados": 0,
                "chips": lineas,
                "_orden": nomina.creado_en,
            }

    resultado = sorted(grupos.values(), key=lambda g: g["_orden"], reverse=True)
    for g in resultado:
        del g["_orden"]
        g["chips"].sort(key=lambda c: (c["fecha"] or "", c["numero_telefono"] or ""), reverse=True)
        g["total_chips"] = len(g["chips"])
        g["suma_chips"] = round(sum(c["comision"] for c in g["chips"]), 2)
        # False: la nómina se editó a mano, el chip cambió después o no guardó periodo.
        g["cuadra"] = abs(g["suma_chips"] - g["total_pagado"]) < 0.01
    return resultado
