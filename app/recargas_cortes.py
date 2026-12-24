"""Descuenta de la deuda de recargas lo que cada módulo puso en su corte.

Corre al abrir RECARGAS (GET /recargas/control); solo LEE cortes_dia, nunca lo cambia.
- Recargas Telcel y YOVOY del corte: pagan la recarga más vieja que deba el módulo. Si no alcanza,
  queda como abono.
- Recargas Mayoreo: el módulo palomea en su corte qué persona paga y cuánto. Si lo escribió a mano, se
  busca el nombre; si no se reconoce, o vienen varias y no alcanza para todas, se marca a mano.
- El pago cuenta hasta que dirección le pone palomita a las recargas de ese corte (cortes_dia.recarga_revisada).
  Mientras, la recarga sigue en DEBEN como "falta revisar" y este reparto es solo la SUGERENCIA: en
  PENDIENTES quien revisa elige qué recargas paga el corte (revisar_corte). Ya con palomita no se toca.
- Si el corte se corrige a menos, sus pagos se quitan y se vuelven a repartir.
"""
import re
import unicodedata
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.orm import Session, joinedload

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


def por_revisar(db: Session, ids=None) -> dict:
    """{recarga: monto} puesto en cortes a los que dirección todavía no les da palomita."""
    q = (db.query(P.recarga_id, func.sum(P.monto)).outerjoin(C, C.id == P.corte_id)
         .filter(C.recarga_revisada.isnot(True)))
    if ids is not None:
        q = q.filter(P.recarga_id.in_(list(ids) or [-1]))
    return dict(q.group_by(P.recarga_id).all())


CANALES = (("telcel", "adicional_recargas"), ("yovoy", "adicional_transporte"), ("mayoreo", "adicional_mayoreo"))


def _monto(valor) -> Decimal:
    return max(CERO, Decimal(str(valor or 0)).quantize(Decimal("0.01")))


def _candado(db: Session) -> None:
    # Una a la vez: dos personas en RECARGAS no deben descontar doble
    db.execute(text("SELECT pg_advisory_xact_lock(7264301)"))


def _opciones(db: Session, corte, canal: str) -> list:
    """[(recarga, lo que falta)] que ese corte puede estar pagando. Solo cuenta lo ya revisado de otros cortes."""
    filas = (db.query(R).filter(R.cancelada.is_(False), R.deuda > 0, R.modulo_id == corte.modulo_id,
                                R.compania == ("telcel" if canal == "mayoreo" else canal),
                                R.persona_id.isnot(None) if canal == "mayoreo" else R.persona_id.is_(None),
                                or_(R.pagada_fecha.is_(None), sin_palomita()))
             .order_by(R.fecha, func.coalesce(R.orden, 1000000), R.id).all())
    ids = [r.id for r in filas]
    total, revisar = abonado(db, ids), por_revisar(db, ids)
    faltan = [(r, r.deuda - (total.get(r.id) or CERO) + (revisar.get(r.id) or CERO)) for r in filas]
    return [(r, f) for r, f in faltan if f > 0]


def cortes_por_revisar(db: Session) -> list:
    personas = {p.id: p.nombre for p in db.query(models.RecargaPersona).all()}
    cortes = (db.query(C).options(joinedload(C.modulo))
              .filter(C.revisado_direccion.is_(True), C.recarga_revisada.isnot(True),
                      or_(C.adicional_recargas > 0, C.adicional_transporte > 0, C.adicional_otros > 0,
                          C.adicional_mayoreo > 0))
              .order_by(C.fecha.desc(), C.id).all())
    sugeridas = {(p.corte_id, p.recarga_id) for p in db.query(P).filter(P.corte_id.in_([c.id for c in cortes] or [-1]))}
    salida = []
    for c in cortes:
        canales = []
        for canal, campo in CANALES:
            monto = _monto(getattr(c, campo))
            if monto > 0:
                canales.append({
                    "canal": canal, "monto": float(monto),
                    "opciones": [{"id": r.id, "fecha": r.fecha.isoformat(), "persona": personas.get(r.persona_id),
                                  "debe": float(f), "sugerida": (c.id, r.id) in sugeridas}
                                 for r, f in _opciones(db, c, canal)],
                })
        salida.append({"id": c.id, "modulo": c.modulo.nombre if c.modulo else "", "fecha": c.fecha.isoformat(),
                       "centro_pagos": float(_monto(c.adicional_otros)),
                       "para": c.adicional_mayoreo_para or None, "canales": canales})
    return salida


def revisar_corte(db: Session, corte_id: int, elegidas: list) -> None:
    """Palomita: descuenta del dinero del corte las recargas que eligió quien revisa."""
    _candado(db)
    corte = db.query(C).filter(C.id == corte_id).with_for_update(of=C).first()
    if not corte:
        raise LookupError("Corte no encontrado")
    if not corte.revisado_direccion:
        raise ValueError("Primero marca el corte como revisado en CORTES")
    if corte.recarga_revisada:
        raise ValueError("Ese corte ya tiene palomita")
    pendientes = set(elegidas)
    reparto = []
    for canal, campo in CANALES:
        validas = [r for r, _ in _opciones(db, corte, canal) if r.id in pendientes]
        pendientes -= {r.id for r in validas}
        if validas:
            reparto.append((canal, _monto(getattr(corte, campo)), validas))
    if pendientes:
        raise ValueError("Alguna recarga ya cambió. Vuelve a abrir PENDIENTES")

    for canal, _ in CANALES:
        _quitar_pagos(db, corte.id, canal)
    for canal, libre, recargas in reparto:
        # Si otro corte sin revisar la tenía sugerida, se le quita: manda lo que eligió la persona
        for otro, su_canal in (db.query(P.corte_id, P.canal).outerjoin(C, C.id == P.corte_id)
                               .filter(P.recarga_id.in_([r.id for r in recargas]), C.recarga_revisada.isnot(True))
                               .distinct().all()):
            _quitar_pagos(db, otro, su_canal)
        previos = abonado(db, [r.id for r in recargas])
        for r in recargas:
            falta = r.deuda - (previos.get(r.id) or CERO)
            pago = min(falta, libre)
            if pago <= 0:
                raise ValueError("El dinero del corte no alcanza para todas las que elegiste")
            db.add(P(recarga_id=r.id, corte_id=corte.id, canal=canal, monto=pago))
            if pago == falta:
                r.pagada_fecha = corte.fecha
            libre -= pago
    corte.recarga_revisada = True
    db.commit()


def _quitar_pagos(db: Session, corte_id: int, canal: str) -> None:
    pagos = db.query(P).filter(P.corte_id == corte_id, P.canal == canal).all()
    ids = [p.recarga_id for p in pagos]
    for p in pagos:
        db.delete(p)
    # Las que alguien marcó pagadas a mano se quedan pagadas
    for r in db.query(R).filter(R.id.in_(ids), R.pagada_por_id.is_(None)):
        r.pagada_fecha = None
    db.flush()


def _grupos_mayoreo(corte, monto: Decimal, personas: list) -> list:
    """[(ids de personas, monto)]. Lo palomeado en el corte llega como "PONCE NUEVO $600, RAMIREZ $600"."""
    del_modulo = [p for p in personas if p.modulo_id == corte.modulo_id]
    por_nombre = {p.nombre: p.id for p in del_modulo}
    partes = [re.fullmatch(r"(.+) \$(\d+(?:\.\d{1,2})?)", x.strip())
              for x in (corte.adicional_mayoreo_para or "").split(",")]
    if all(x and x[1] in por_nombre for x in partes):
        detalle = {}
        for x in partes:
            detalle[por_nombre[x[1]]] = detalle.get(por_nombre[x[1]], CERO) + Decimal(x[2])
        if sum(detalle.values()) == monto:
            return [([pid], m) for pid, m in detalle.items()]
    # Escrito a mano: se busca el nombre en el texto
    para = _palabras(corte.adicional_mayoreo_para)
    quienes = [p.id for p in del_modulo if _palabras(p.nombre) & para]
    return [(quienes, monto)] if quienes else []


def _aplicar(db: Session, corte, canal: str, monto: Decimal, personas: list) -> None:
    pagos = db.query(P, R.persona_id).join(R, R.id == P.recarga_id).filter(
        P.corte_id == corte.id, P.canal == canal).all()
    if monto <= 0:
        grupos = []
    elif canal == "mayoreo":
        grupos = _grupos_mayoreo(corte, monto, personas)
    else:
        grupos = [(None, monto)]

    def usado(quienes):
        return sum((p.monto for p, persona in pagos if quienes is None or persona in quienes), CERO)

    # Corrigieron el corte (menos dinero u otra persona): se quita y se reparte de nuevo
    if any(usado(q) > m for q, m in grupos) or sum((usado(q) for q, _ in grupos), CERO) != usado(None):
        _quitar_pagos(db, corte.id, canal)
        pagos = []
    for quienes, m in grupos:
        if usado(quienes) < m:
            _repartir(db, corte, canal, quienes, m - usado(quienes), {p.recarga_id: p for p, _ in pagos})


def _repartir(db: Session, corte, canal: str, quienes, monto: Decimal, pagos: dict) -> None:
    base = db.query(R).filter(R.cancelada.is_(False), R.deuda > 0, R.modulo_id == corte.modulo_id,
                              R.compania == ("telcel" if canal == "mayoreo" else canal),
                              R.persona_id.is_(None) if quienes is None else R.persona_id.in_(quienes))

    # Lo que ya se marcó Pagada a mano ese mismo día es este mismo dinero: no se cobra dos veces
    a_mano = base.filter(R.pagada_fecha == corte.fecha, R.pagada_por_id.isnot(None)).all()
    previos = abonado(db, [r.id for r in a_mano])
    libre = monto - sum((r.deuda - (previos.get(r.id) or CERO) for r in a_mano), CERO)
    if libre <= 0:
        return

    deben = (base.filter(R.pagada_fecha.is_(None), R.fecha <= corte.fecha)
             .order_by(R.fecha, func.coalesce(R.orden, 1000000), R.id).with_for_update().all())
    previos = abonado(db, [r.id for r in deben])
    if len({r.persona_id for r in deben}) > 1:
        if libre < sum((r.deuda - (previos.get(r.id) or CERO) for r in deben), CERO):
            return
    for r in deben:
        if libre <= 0:
            break
        falta = r.deuda - (previos.get(r.id) or CERO)
        pago = min(falta, libre)
        if pago <= 0:
            continue
        if r.id in pagos:
            pagos[r.id].monto += pago
        else:
            db.add(P(recarga_id=r.id, corte_id=corte.id, canal=canal, monto=pago))
        if pago == falta:
            r.pagada_fecha = corte.fecha
        libre -= pago
    db.flush()


def personas_que_deben(db: Session, modulo_id: int, hoy: date) -> list:
    """Lo que debe cada persona del módulo SIN contar el corte de hoy, para palomearlo o corregirlo ahí."""
    corte = db.query(C.id).filter(C.modulo_id == modulo_id, C.fecha == hoy).first()
    de_hoy = db.query(P).filter(P.corte_id == corte.id, P.canal == "mayoreo").all() if corte else []
    hoy_pago = {p.recarga_id: p.monto for p in de_hoy}
    filas = (
        db.query(R, models.RecargaPersona.nombre)
        .join(models.RecargaPersona, models.RecargaPersona.id == R.persona_id)
        .filter(R.cancelada.is_(False), R.deuda > 0, R.compania == "telcel", R.modulo_id == modulo_id,
                R.pagada_por_id.is_(None),
                or_(R.pagada_fecha.is_(None), R.id.in_(list(hoy_pago) or [-1])))
        .all()
    )
    previos = abonado(db, [r.id for r, _ in filas])
    total = {}
    for r, nombre in filas:
        falta = r.deuda - (previos.get(r.id) or CERO) + hoy_pago.get(r.id, CERO)
        total[nombre] = total.get(nombre, CERO) + falta
    return [{"nombre": n, "debe": float(m)} for n, m in sorted(total.items()) if m > 0]


_MESES = ("ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic")


def _dia(f: date) -> str:
    return f"{f.day} {_MESES[f.month - 1]}"


def sin_palomita():
    """Condición: ya viene completa en un corte, pero dirección no la ha revisado (y nadie la marcó a mano)."""
    ids = (select(P.recarga_id).outerjoin(C, C.id == P.corte_id).where(C.recarga_revisada.isnot(True)))
    return and_(R.pagada_fecha.isnot(None), R.pagada_por_id.is_(None), R.id.in_(ids))


def deuda_del_modulo(db: Session, modulo_id: int) -> dict:
    """Lo que falta por pagar del módulo y de sus personas de mayoreo, agrupado para verlo de un vistazo."""
    modulo = db.get(models.Modulo, modulo_id)
    personas = {p.id: p.nombre for p in db.query(models.RecargaPersona).all()}
    deben = (db.query(R).filter(R.cancelada.is_(False), R.deuda > 0, R.modulo_id == modulo_id,
                                or_(R.pagada_fecha.is_(None), sin_palomita())).order_by(R.fecha, R.id).all())
    previos = abonado(db, [r.id for r in deben])
    revisar = por_revisar(db, [r.id for r in deben])
    # De qué corte viene el pago que falta revisar (si son varios, el último)
    del_corte = dict(db.query(P.recarga_id, func.max(C.fecha)).join(C, C.id == P.corte_id)
                     .filter(P.recarga_id.in_([r.id for r in deben] or [-1]), C.recarga_revisada.isnot(True))
                     .group_by(P.recarga_id).all())
    grupos = {}
    for r in deben:   # vienen por fecha: el primero de cada grupo es el más viejo
        g = grupos.setdefault((r.persona_id, r.compania), {"debe": CERO, "revisar": CERO, "n": 0, "desde": r.fecha,
                                                              "recargas": []})
        pagado = revisar.get(r.id) or CERO
        debe = r.deuda - (previos.get(r.id) or CERO) + pagado
        g["debe"] += debe
        g["revisar"] += pagado
        g["n"] += 1
        corte = del_corte.get(r.id) if pagado else None
        g["recargas"].append({"id": r.id, "fecha": _dia(r.fecha), "debe": float(debe), "por_revisar": float(pagado),
                              "corte": _dia(corte) if corte else None})
    lineas = []
    for (persona_id, compania), g in sorted(grupos.items(), key=lambda x: (
            x[0][0] is not None, personas.get(x[0][0], ""), x[0][1])):
        dia = _dia(g["desde"])
        cuantas = f"{g['n']} recargas desde el {dia}" if g["n"] > 1 else f"recarga del {dia}"
        lineas.append({
            "nombre": personas.get(persona_id, modulo.nombre) if persona_id else modulo.nombre,
            "debe": float(g["debe"]),
            "por_revisar": float(g["revisar"]),
            "compania": "YOVOY" if compania == "yovoy" else "Telcel",
            "recargas": g["recargas"],
            "detalle": f"{'YOVOY' if compania == 'yovoy' else 'Telcel'}, {cuantas}",
        })
    return {"modulo": modulo.nombre, "total": sum(x["debe"] for x in lineas), "lineas": lineas}


def descontar_cortes(db: Session, hoy: date) -> None:
    _candado(db)
    con_pagos = db.query(P.corte_id).distinct()
    sin_revisar = C.recarga_revisada.isnot(True)
    cortes = (
        db.query(C.id, C.fecha, C.modulo_id, C.adicional_recargas, C.adicional_transporte,
                 C.adicional_mayoreo, C.adicional_mayoreo_para)
        .filter(sin_revisar, C.fecha >= max(DESDE, hoy - timedelta(days=DIAS_ATRAS)))
        .filter(or_(C.adicional_recargas > 0, C.adicional_transporte > 0, C.adicional_mayoreo > 0,
                    C.id.in_(con_pagos)))
        .order_by(C.fecha, C.id).all()
    )
    personas = db.query(models.RecargaPersona).all()
    for c in cortes:
        for canal, valor in (("telcel", c.adicional_recargas), ("yovoy", c.adicional_transporte),
                             ("mayoreo", c.adicional_mayoreo)):
            _aplicar(db, c, canal, _monto(valor), personas)
    db.commit()
