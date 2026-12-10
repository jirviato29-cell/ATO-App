from collections import Counter
from datetime import date, datetime
from typing import List, Optional, Tuple
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app import models, schemas
from app.database import get_db
from app.routers.usuarios import get_current_user

router = APIRouter()

ZONA = ZoneInfo("America/Mexico_City")
MODULO_CADENAS = 7
LIMITE_PIEZA_CARA = 1000  # piezas de mas de $1,000 tienen tope y nunca llevan descuento
# MICA_GRATIS: 1 mica de hidrogel en $0 por cada telefono participante
# (clave en promociones.claves) vendido de Contado, con pago en efectivo.
MICA_GRATIS = "MICA_GRATIS"
CLAVE_MICA_GRATIS = "MICHIDRO199"
# REGALO_PAYJOY: 1 regalo en $0 por cada telefono vendido con PayJoy, con pago en
# efectivo o tarjeta (el enganche puede ser $0). El cliente elige uno de promociones.claves
# (hoy MIC149 mica de $149 y MUL99 multicargador de $99).
REGALO_PAYJOY = "REGALO_PAYJOY"
TIPOS_VENTA_PAYJOY = {"pajoy", "payjoy"}
# REGALO_CONTADO: 1 regalo en $0 por cada telefono de Contado de $1,899 o mas,
# con pago en efectivo. El cliente elige uno de promociones.claves
# (hoy PRO299 protector de $299 y MICHIDRO199 mica de hidrogel).
REGALO_CONTADO = "REGALO_CONTADO"
PRECIO_MIN_REGALO_CONTADO = 1899
# Promos de regalo elegido: el precio va en $0 y la clave debe estar en promociones.claves.
# REGALO_HIDROGEL: 1 regalo en $0 (claves en promociones.claves, p. ej. MIC149) por
# cada mica de hidrogel (clave MICHIDRO...) comprada sin otra promocion, efectivo o tarjeta.
REGALO_HIDROGEL = "REGALO_HIDROGEL"
PREFIJO_CLAVE_HIDROGEL = "MICHIDRO"
REGALOS_ELEGIDOS = {REGALO_PAYJOY: "PayJoy", REGALO_CONTADO: "de Contado", REGALO_HIDROGEL: "por mica de hidrogel"}
# Promos que se calculan aparte y conviven con 3X2/2DA30 en el mismo ticket.
PROMOS_APARTE = {"FUNDAS30", MICA_GRATIS, REGALO_PAYJOY, REGALO_CONTADO, REGALO_HIDROGEL}


def hoy_mx() -> date:
    return datetime.now(ZONA).date()


def _query_vigentes(db: Session, hoy: date):
    P = models.Promocion
    return db.query(P).filter(
        P.activa == True,  # noqa: E712
        or_(P.fecha_inicio.is_(None), P.fecha_inicio <= hoy),
        or_(P.fecha_fin.is_(None), P.fecha_fin >= hoy),
    )


def promo_vigente(db: Session, codigo: str, hoy: Optional[date] = None) -> Optional[models.Promocion]:
    hoy = hoy or hoy_mx()
    return (
        _query_vigentes(db, hoy)
        .filter(func.upper(func.trim(models.Promocion.codigo)) == codigo.strip().upper())
        .first()
    )


def precio_lista(db: Session, clave: Optional[str], producto: Optional[str] = None) -> Optional[float]:
    """Precio de inventario_general por clave; sin clave, por nombre exacto."""
    q = db.query(models.InventarioGeneral.precio)
    clave = (clave or "").strip().upper()
    if clave:
        fila = q.filter(func.upper(func.trim(models.InventarioGeneral.clave)) == clave).first()
    elif (producto or "").strip():
        fila = q.filter(func.upper(func.trim(models.InventarioGeneral.producto)) == producto.strip().upper()).first()
    else:
        fila = None
    return float(fila.precio) if fila is not None and fila.precio is not None else None


def _modulo_id(usuario: models.Usuario) -> Optional[int]:
    return usuario.modulo.id if usuario.modulo else usuario.modulo_id


def aplica_en_modulo(promo: models.Promocion, modulo_id: Optional[int]) -> bool:
    """solo_modulos null = todos los módulos; si trae lista, solo esos."""
    if promo.solo_modulos is None:
        return True
    return modulo_id is not None and modulo_id in promo.solo_modulos


@router.get("/activas")
def promociones_activas(
    db: Session = Depends(get_db),
    current_user: models.Usuario = Depends(get_current_user),
):
    modulo_id = _modulo_id(current_user)
    if modulo_id == MODULO_CADENAS:
        return []
    promos = _query_vigentes(db, hoy_mx()).order_by(models.Promocion.id).all()
    return [
        {"codigo": p.codigo, "nombre": p.nombre, "claves": p.claves or []}
        for p in promos
        if aplica_en_modulo(p, modulo_id)
    ]


# ── Calculo de precios ────────────────────────────────────────────────────────

def calcular_precios_promo(codigo: str, renglones: List[dict], claves_promo: Optional[List[str]] = None) -> List[Tuple[int, int, float]]:
    """Funcion pura. renglones: [{idx, cantidad, precio_original, clave}].
    Regresa [(idx, cantidad, precio_unitario)]: un renglon por cada combinacion
    producto/precio, asi una pieza con descuento queda separada de las demas.
    Lanza ValueError con el mensaje para el usuario si la venta no cumple."""
    codigo = codigo.strip().upper()

    if codigo == "FUNDAS30":
        permitidas = {c.strip().upper() for c in (claves_promo or []) if c}
        salida = []
        for r in renglones:
            if r["clave"] not in permitidas:
                raise ValueError(f"La clave {r['clave']} no participa en la promoción FUNDAS30.")
            salida.append((r["idx"], r["cantidad"], round(r["precio_original"] * 0.70, 2)))
        return salida

    if codigo == MICA_GRATIS:
        # Las reglas (telefono participante, contado, efectivo, tope) se validan
        # en preparar_renglones_promocion; aqui solo el precio.
        for r in renglones:
            if r["clave"] != CLAVE_MICA_GRATIS:
                raise ValueError(f"La clave {r['clave']} no participa en la promoción MICA_GRATIS.")
        return [(r["idx"], r["cantidad"], 0.0) for r in renglones]

    if codigo in REGALOS_ELEGIDOS:
        # Reglas (tipo de telefono, efectivo, tope) en preparar_renglones_promocion.
        permitidas = {c.strip().upper() for c in (claves_promo or []) if c}
        for r in renglones:
            if r["clave"] not in permitidas:
                raise ValueError(f"La clave {r['clave']} no es un regalo de la promoción {REGALOS_ELEGIDOS[codigo]}.")
        return [(r["idx"], r["cantidad"], 0.0) for r in renglones]

    if codigo == "3X2":
        grupo, factor = 3, 0.0
    elif codigo == "2DA30":
        grupo, factor = 2, 0.70
    else:
        raise ValueError(f"La promoción {codigo} no está soportada.")

    piezas = [(float(r["precio_original"]), r["idx"]) for r in renglones for _ in range(r["cantidad"])]
    n = len(piezas)
    if n == 0 or n % grupo != 0:
        raise ValueError(f"La promoción {codigo} requiere un número de piezas múltiplo de {grupo} (llevas {n}).")

    bloques = n // grupo
    caras = sum(1 for p, _ in piezas if p > LIMITE_PIEZA_CARA)
    # 3X2: 1 sola pieza de mas de $1,000 en toda la venta. 2DA30: 1 por cada par.
    if codigo == "3X2" and caras > 1:
        raise ValueError(
            f"En {codigo} solo se permite 1 pieza de más de $1,000 por venta (llevas {caras})."
        )
    if caras > bloques:
        raise ValueError(
            f"En {codigo} solo se permite 1 pieza de más de $1,000 por cada {grupo} piezas "
            f"(llevas {caras} en {n} piezas)."
        )

    piezas.sort(key=lambda x: (x[0], x[1]))
    con_descuento = piezas[:bloques]
    if any(p > LIMITE_PIEZA_CARA for p, _ in con_descuento):
        raise ValueError(f"En {codigo} una pieza de más de $1,000 no puede llevar el descuento.")

    conteo: Counter = Counter()
    for i, (p, idx) in enumerate(piezas):
        precio = round(p * factor, 2) if i < bloques else round(p, 2)
        conteo[(idx, precio)] += 1
    return sorted(
        ((idx, c, precio) for (idx, precio), c in conteo.items()),
        key=lambda x: (x[0], -x[2]),
    )


def preparar_renglones_promocion(
    db: Session, venta: schemas.VentaMultipleCreate, current_user: models.Usuario
) -> List[Tuple[schemas.ProductoEnVenta, float, str]]:
    """Valida la venta con promocion y regresa [(producto, precio_original, codigo)]
    ya con precio_unitario y cantidad recalculados por el backend."""
    def rechazar(msg: str):
        raise HTTPException(status_code=400, detail=msg)

    if (
        (venta.metodo_pago or "").strip().lower() == "dividido"
        or venta.folio
        or any(p.skip_comision for p in venta.productos)
    ):
        rechazar("Las promociones no aplican con pago dividido")

    if _modulo_id(current_user) == MODULO_CADENAS:
        rechazar("Las promociones no aplican en Cadenas.")

    # Carrito mixto permitido: los productos sin promocion pasan a precio normal.
    con_promo = [(idx, p) for idx, p in enumerate(venta.productos) if (p.promocion or "").strip()]
    codigos = {p.promocion.strip().upper() for _, p in con_promo}
    # FUNDAS30 se calcula aparte (30% sobre sus propias piezas) y puede convivir
    # con 3X2 o 2DA30 en el mismo ticket. Lo que sigue prohibido es mezclar 3X2
    # con 2DA30 en la misma venta.
    codigos_grupo = {c for c in codigos if c not in PROMOS_APARTE}
    if len(codigos_grupo) > 1:
        rechazar("No se pueden combinar dos promociones distintas en la misma venta.")

    promos_por_codigo: dict = {}
    for cod in codigos:
        promo = promo_vigente(db, cod)
        if not promo:
            rechazar(f"La promoción {cod} no existe o no está activa hoy.")
        if not aplica_en_modulo(promo, _modulo_id(current_user)):
            rechazar("La promoción no aplica en este módulo.")
        promos_por_codigo[cod] = promo

    if MICA_GRATIS in codigos:
        if (venta.metodo_pago or "").strip().lower() != "efectivo":
            rechazar("La mica de hidrogel gratis solo aplica con pago en efectivo.")
        claves_tel = {(c or "").strip().upper() for c in (promos_por_codigo[MICA_GRATIS].claves or [])}
        participantes = sum(
            p.cantidad or 0
            for p in venta.productos
            if (p.tipo_producto or "").strip().lower() == "telefono"
            and (p.clave or "").strip().upper() in claves_tel
            and (p.tipo_venta or "").strip().lower() == "contado"
        )
        micas = sum(
            p.cantidad or 0
            for p in venta.productos
            if (p.promocion or "").strip().upper() == MICA_GRATIS
        )
        if participantes == 0:
            rechazar("La mica de hidrogel gratis requiere un teléfono participante vendido de Contado en la misma venta.")
        if micas > participantes:
            rechazar(f"Solo se permite 1 mica de hidrogel gratis por teléfono participante (llevas {micas} para {participantes}).")

    # PayJoy: el cliente solo paga el enganche (a veces $0), asi que aplica en
    # efectivo o tarjeta (dividido ya se rechazo arriba).
    if REGALO_PAYJOY in codigos:
        telefonos_payjoy = sum(
            p.cantidad or 0
            for p in venta.productos
            if (p.tipo_producto or "").strip().lower() == "telefono"
            and (p.tipo_venta or "").strip().lower() in TIPOS_VENTA_PAYJOY
        )
        regalos = sum(
            p.cantidad or 0
            for p in venta.productos
            if (p.promocion or "").strip().upper() == REGALO_PAYJOY
        )
        if telefonos_payjoy == 0:
            rechazar("El regalo PayJoy requiere un teléfono vendido con PayJoy en la misma venta.")
        if regalos > telefonos_payjoy:
            rechazar(f"Solo se permite 1 regalo por teléfono PayJoy (llevas {regalos} para {telefonos_payjoy}).")

    if REGALO_CONTADO in codigos:
        if (venta.metodo_pago or "").strip().lower() != "efectivo":
            rechazar("El regalo de Contado solo aplica con pago en efectivo.")
        contado = [
            p for p in venta.productos
            if (p.tipo_producto or "").strip().lower() == "telefono"
            and (p.tipo_venta or "").strip().lower() == "contado"
        ]
        # Califica el telefono cuyo precio de lista (inventario_general) es de $1,899
        # o mas y que se cobra a ese precio o mas: con descuento no entra ninguna
        # promocion. Si el telefono no esta en el catalogo, se usa el precio cobrado.
        def califica_regalo_contado(p) -> bool:
            cobrado = float(p.precio_unitario or 0)
            lista = precio_lista(db, p.clave, p.producto)
            if lista is None:
                return cobrado >= PRECIO_MIN_REGALO_CONTADO
            return lista >= PRECIO_MIN_REGALO_CONTADO and cobrado + 0.01 >= lista
        elegibles = sum(p.cantidad or 0 for p in contado if califica_regalo_contado(p))
        regalos = sum(
            p.cantidad or 0
            for p in venta.productos
            if (p.promocion or "").strip().upper() == REGALO_CONTADO
        )
        if elegibles == 0:
            rechazar(f"El regalo de Contado requiere un teléfono de Contado de ${PRECIO_MIN_REGALO_CONTADO:,} o más, cobrado a su precio de lista (sin descuento), en la misma venta.")
        if regalos > elegibles:
            rechazar(f"Solo se permite 1 regalo por teléfono de Contado de ${PRECIO_MIN_REGALO_CONTADO:,} o más (llevas {regalos} para {elegibles}).")
        # Un solo regalo por teléfono: no se junta con la mica de hidrogel gratis.
        if MICA_GRATIS in codigos:
            claves_mica = {(c or "").strip().upper() for c in (promos_por_codigo[MICA_GRATIS].claves or [])}
            con_alguna = sum(
                p.cantidad or 0 for p in contado
                if califica_regalo_contado(p)
                or (p.clave or "").strip().upper() in claves_mica
            )
            micas = sum(
                p.cantidad or 0 for p in venta.productos
                if (p.promocion or "").strip().upper() == MICA_GRATIS
            )
            if micas + regalos > con_alguna:
                rechazar("Cada teléfono lleva un solo regalo: la mica gratis y el regalo de Contado no se juntan en el mismo teléfono.")

    # Es de accesorios: aplica en efectivo o tarjeta (dividido ya se rechazo arriba).
    # La mica de hidrogel comprada cuenta solo si se cobra a su precio de lista:
    # rebajada o en $0 no gana el regalo.
    if REGALO_HIDROGEL in codigos:
        def hidrogel_a_precio(p) -> bool:
            lista = precio_lista(db, p.clave)
            return lista is not None and float(p.precio_unitario or 0) + 0.01 >= lista
        compradas = sum(
            p.cantidad or 0
            for p in venta.productos
            if (p.tipo_producto or "").strip().lower() != "telefono"
            and (p.clave or "").strip().upper().startswith(PREFIJO_CLAVE_HIDROGEL)
            and not (p.promocion or "").strip()
            and hidrogel_a_precio(p)
        )
        regalos = sum(
            p.cantidad or 0
            for p in venta.productos
            if (p.promocion or "").strip().upper() == REGALO_HIDROGEL
        )
        if compradas == 0:
            rechazar("El regalo por mica de hidrogel requiere comprar una mica de hidrogel a su precio de lista (sin descuento ni otra promoción) en la misma venta.")
        if regalos > compradas:
            rechazar(f"Solo se permite 1 regalo por mica de hidrogel comprada (llevas {regalos} para {compradas}).")

    renglones_por_codigo: dict = {}
    originales: dict = {}
    for idx, item in con_promo:
        cod = item.promocion.strip().upper()
        if (item.tipo_producto or "").strip().lower() == "telefono" or "TELEFONO" in item.producto.strip().upper():
            rechazar(f"La promoción solo aplica a accesorios ({item.producto} no lo es).")
        if item.cantidad is None or item.cantidad <= 0:
            rechazar(f"Cantidad inválida para {item.producto}.")
        clave = (item.clave or "").strip().upper()
        if not clave:
            rechazar(f"El producto {item.producto} no trae clave; no se puede aplicar la promoción.")
        inv = (
            db.query(models.InventarioGeneral)
            .filter(func.upper(func.trim(models.InventarioGeneral.clave)) == clave)
            .first()
        )
        if not inv or inv.precio is None:
            rechazar(f"No se encontró el precio de la clave {clave} en el inventario general.")
        precio_original = float(inv.precio)
        renglones_por_codigo.setdefault(cod, []).append(
            {"idx": idx, "cantidad": item.cantidad, "precio_original": precio_original, "clave": clave}
        )
        originales[idx] = precio_original

    por_idx: dict = {}
    for cod, renglones in renglones_por_codigo.items():
        promo = promos_por_codigo[cod]
        try:
            calculados = calcular_precios_promo(cod, renglones, promo.claves)
        except ValueError as e:
            rechazar(str(e))
        for idx, cantidad, precio in calculados:
            por_idx.setdefault(idx, []).append((
                venta.productos[idx].model_copy(update={"cantidad": cantidad, "precio_unitario": precio}),
                originales[idx],
                promo.codigo,
            ))

    # Respeta el orden del carrito; los productos sin promocion van tal cual.
    salida = []
    for idx, item in enumerate(venta.productos):
        salida.extend(por_idx.get(idx, [(item, None, None)]))
    return salida
