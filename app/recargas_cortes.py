"""Descuenta de la deuda de recargas lo que cada módulo puso en su corte.

Corre al abrir RECARGAS (GET /recargas/control); solo LEE cortes_dia, nunca lo cambia.
- Recargas Telcel y YOVOY del corte: pagan la recarga más vieja que deba el módulo. Si no alcanza,
  queda como abono.
- Recargas Mayoreo: pagan a la persona cuyo nombre viene en "para quién". Si no se reconoce el nombre, o
  vienen varias y no alcanza para todas, no se aplica: se marca a mano.
- Si el corte se corrige a menos, sus pagos se quitan y se vuelven a repartir.
"""
import re
import unicodedata
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import func, or_, text
from sqlalchemy.orm import Session

from app import models

DESDE = date(2026, 12, 23)   # lo anterior ya venía pagado en el Excel
DIAS_ATRAS = 45
CERO = Decimal("0")

C, R, P = models.CorteDia, models.RecargaControl, models.RecargaPago


def _palabras(nombre: str) -> set:
    limpio = unicodedata.normalize("NFKD", nombre or "").encode("ascii", "ignore").decode().upper()
    return {p for p in re.findall(r"[A-Z]+", limpio) if len(p) >= 4 and p != "NUEVO"}


def abonado(db: Session, ids) -> dict:
    ids = list(ids)
    if not ids:
        return {}
    return dict(db.query(P.recarga_id, func.sum(P.monto)).filter(P.recarga_id.in_(ids))
                .group_by(P.recarga_id).all())


def _quitar_pagos(db: Session, corte_id: int, canal: str) -> None:
    pagos = db.query(P).filter(P.corte_id == corte_id, P.canal == canal).all()
    ids = [p.recarga_id for p in pagos]
    for p in pagos:
        db.delete(p)
    # Las que alguien marcó pagadas a mano se quedan pagadas
    for r in db.query(R).filter(R.id.in_(ids), R.pagada_por_id.is_(None)):
        r.pagada_fecha = None
    db.flush()


def _aplicar(db: Session, corte, canal: str, monto: Decimal, personas: list) -> None:
    pagos = db.query(P).filter(P.corte_id == corte.id, P.canal == canal).all()
    aplicado = sum((p.monto for p in pagos), CERO)
    if aplicado > monto:
        _quitar_pagos(db, corte.id, canal)
        aplicado = CERO
    if aplicado >= monto:
        return

    compania = "telcel" if canal == "mayoreo" else canal
    base = db.query(R).filter(R.cancelada.is_(False), R.deuda > 0, R.compania == compania,
                              R.modulo_id == corte.modulo_id)
    if canal == "mayoreo":
        para = _palabras(corte.adicional_mayoreo_para)
        quienes = [p.id for p in personas if p.modulo_id == corte.modulo_id and _palabras(p.nombre) & para]
        if not quienes:
            return
        base = base.filter(R.persona_id.in_(quienes))
    else:
        base = base.filter(R.persona_id.is_(None))

    # Lo que ya se marcó Pagada a mano ese mismo día es este mismo dinero: no se cobra dos veces
    a_mano = base.filter(R.pagada_fecha == corte.fecha, R.pagada_por_id.isnot(None)).all()
    previos = abonado(db, [r.id for r in a_mano])
    libre = monto - aplicado - sum((r.deuda - (previos.get(r.id) or CERO) for r in a_mano), CERO)
    if libre <= 0:
        return

    deben = (base.filter(R.pagada_fecha.is_(None), R.fecha <= corte.fecha)
             .order_by(R.fecha, func.coalesce(R.orden, 1000000), R.id).with_for_update().all())
    previos = abonado(db, [r.id for r in deben])
    if canal == "mayoreo" and len({r.persona_id for r in deben}) > 1:
        if libre < sum((r.deuda - (previos.get(r.id) or CERO) for r in deben), CERO):
            return
    for r in deben:
        if libre <= 0:
            break
        falta = r.deuda - (previos.get(r.id) or CERO)
        pago = min(falta, libre)
        if pago <= 0:
            continue
        ya = next((p for p in pagos if p.recarga_id == r.id and p in db), None) if aplicado else None
        if ya:
            ya.monto += pago
        else:
            db.add(P(recarga_id=r.id, corte_id=corte.id, canal=canal, monto=pago))
        if pago == falta:
            r.pagada_fecha = corte.fecha
        libre -= pago
    db.flush()


def descontar_cortes(db: Session, hoy: date) -> None:
    # Una a la vez: dos personas abriendo RECARGAS no deben descontar doble
    db.execute(text("SELECT pg_advisory_xact_lock(7264301)"))
    con_pagos = db.query(P.corte_id).distinct()
    cortes = (
        db.query(C.id, C.fecha, C.modulo_id, C.adicional_recargas, C.adicional_transporte,
                 C.adicional_mayoreo, C.adicional_mayoreo_para)
        .filter(C.fecha >= max(DESDE, hoy - timedelta(days=DIAS_ATRAS)))
        .filter(or_(C.adicional_recargas > 0, C.adicional_transporte > 0, C.adicional_mayoreo > 0,
                    C.id.in_(con_pagos)))
        .order_by(C.fecha, C.id).all()
    )
    personas = db.query(models.RecargaPersona).all()
    for c in cortes:
        for canal, valor in (("telcel", c.adicional_recargas), ("yovoy", c.adicional_transporte),
                             ("mayoreo", c.adicional_mayoreo)):
            _aplicar(db, c, canal, max(CERO, Decimal(str(valor or 0)).quantize(Decimal("0.01"))), personas)
    db.commit()
