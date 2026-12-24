"""CONTROL DE RECARGAS (Telcel y YOVOY). Prefijo: /recargas. Solo admin y dirección.

Cada recarga que se manda a un módulo o a una persona de mayoreo queda como deuda hasta que se
marca pagada o el módulo la paga en su corte (app/recargas_cortes.py). No toca cortes_dia. Tablas: migrations/008_recargas_control.sql
"""
import logging
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import List, Literal, Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import not_, or_
from sqlalchemy.orm import Session

from app import models
from app.config import get_current_user
from app.database import get_db
from app.recargas_cortes import (
    abonado, cortes_por_revisar, descontar_cortes, deuda_del_modulo, personas_que_deben, por_revisar,
    revisar_corte, sin_palomita,
)

router = APIRouter()
log = logging.getLogger("uvicorn.error")

MODULOS_FUERA = {"V2", "CADENAS C.", "MI2", "PRUEBA"}


class RecargaNueva(BaseModel):
    model_config = ConfigDict(extra="forbid")
    compania: Literal["telcel", "yovoy"]
    fecha: date
    monto: Decimal = Field(..., gt=0, le=100000, decimal_places=2)  # lo que va a pagar
    # interna: baja el saldo pero nadie la debe (chips, teléfono del módulo, bodega)
    interna: bool = False
    concepto: Optional[str] = Field(None, max_length=80)
    # Una de las dos: el módulo o la persona
    modulo_id: Optional[int] = None
    persona_id: Optional[int] = None
    telefono: Optional[str] = Field(None, pattern=r"^[0-9]{10}$")


class SaldoNuevo(BaseModel):
    model_config = ConfigDict(extra="forbid")
    compania: Literal["telcel", "yovoy"]
    fecha: date
    monto: Decimal = Field(..., gt=0, le=10000000, decimal_places=2)


class RevisionCorte(BaseModel):
    model_config = ConfigDict(extra="forbid")
    recargas: List[int] = Field(default_factory=list, max_length=200)  # las que paga el corte


class TelefonoCambio(BaseModel):
    model_config = ConfigDict(extra="forbid")
    compania: Literal["telcel", "yovoy"]
    modulo_id: Optional[int] = None
    persona_id: Optional[int] = None
    telefono: str = Field(..., pattern=r"^[0-9]{10}$")


class PersonaNueva(BaseModel):
    model_config = ConfigDict(extra="forbid")
    nombre: str = Field(..., min_length=2, max_length=80)
    modulo_id: int
    porcentaje: Decimal = Field(Decimal("5"), ge=0, le=20, decimal_places=2)


def solo_control(usuario: models.Usuario = Depends(get_current_user)) -> models.Usuario:
    if not usuario.is_admin and usuario.rol not in (models.RolEnum.admin, models.RolEnum.direccion):
        raise HTTPException(status_code=403, detail="Solo administración y dirección ven las recargas")
    return usuario


def _hoy() -> date:
    return datetime.now(ZoneInfo("America/Mexico_City")).date()


def _recarga(db: Session, recarga_id: int) -> models.RecargaControl:
    r = (
        db.query(models.RecargaControl)
        .filter(models.RecargaControl.id == recarga_id, models.RecargaControl.cancelada.is_(False))
        .with_for_update()
        .first()
    )
    if not r:
        raise HTTPException(status_code=404, detail="Recarga no encontrada")
    return r


def _telefono_guardado(db: Session, compania: str, modulo_id: Optional[int],
                       persona_id: Optional[int]) -> Optional[models.RecargaTelefono]:
    T = models.RecargaTelefono
    return db.query(T).filter(
        T.compania == compania,
        T.modulo_id == modulo_id if modulo_id is not None else T.persona_id == persona_id,
    ).first()


def _movimientos(db: Session, compania: str) -> list:
    """(movimiento, saldo que queda) del más viejo al más nuevo. Antes del saldo inicial no hay saldo."""
    R, S = models.RecargaControl, models.RecargaSaldo
    movs = (
        db.query(S).filter(S.compania == compania, S.cancelada.is_(False)).all()
        + db.query(R).filter(R.compania == compania, R.cancelada.is_(False)).all()
    )
    # Mismo día: primero lo del Excel en su orden y luego lo capturado en el sistema
    movs.sort(key=lambda m: (m.fecha, m.orden is None, m.orden or 0, m.creado_at))
    saldo, resultado = None, []
    for m in movs:
        if isinstance(m, S):
            saldo = m.monto if m.inicial else (saldo + m.monto if saldo is not None else None)
        elif saldo is not None:
            saldo -= m.recarga
        resultado.append((m, saldo))
    return resultado


def _saldo_actual(db: Session, compania: str) -> Optional[float]:
    movs = _movimientos(db, compania)
    return float(movs[-1][1]) if movs and movs[-1][1] is not None else None


@router.get("/historial")
def historial(compania: Literal["telcel", "yovoy"], db: Session = Depends(get_db),
              _: models.Usuario = Depends(solo_control)):
    modulos = {m.id: m.nombre for m in db.query(models.Modulo).all()}
    personas = {p.id: p.nombre for p in db.query(models.RecargaPersona).all()}
    revisar = por_revisar(db)
    filas = []
    for m, saldo in reversed(_movimientos(db, compania)):
        fila = {"id": m.id, "fecha": m.fecha.isoformat(), "saldo": float(saldo) if saldo is not None else None}
        if isinstance(m, models.RecargaSaldo):
            fila.update(tipo="inicial" if m.inicial else "saldo", monto=float(m.monto))
        else:
            fila.update(
                tipo="recarga" if m.deuda > 0 else "interna", monto=float(m.recarga),
                modulo_id=m.modulo_id, modulo=modulos.get(m.modulo_id, ""), persona_id=m.persona_id,
                persona=personas.get(m.persona_id), concepto=m.concepto, telefono=m.telefono,
                pagada_fecha=m.pagada_fecha.isoformat() if m.pagada_fecha else None,
                falta_revisar=m.id in revisar and m.pagada_por_id is None,
            )
        filas.append(fila)
    return filas


@router.post("/saldo")
def agregar_saldo(body: SaldoNuevo, db: Session = Depends(get_db),
                  usuario: models.Usuario = Depends(solo_control)):
    """El primero de cada compañía es el saldo inicial; los demás se suman."""
    if body.fecha > _hoy():
        raise HTTPException(status_code=422, detail="La fecha no puede ser futura")
    S = models.RecargaSaldo
    inicial = db.query(S).filter(S.compania == body.compania, S.inicial, S.cancelada.is_(False)).first()
    if inicial and body.fecha < inicial.fecha:
        raise HTTPException(status_code=422, detail="La fecha es anterior al saldo inicial")
    db.add(S(compania=body.compania, fecha=body.fecha, monto=body.monto, inicial=inicial is None,
             registrada_por_id=usuario.id))
    db.commit()
    return {"ok": True, "saldo": _saldo_actual(db, body.compania)}


@router.put("/saldo/{saldo_id}/cancelar")
def cancelar_saldo(saldo_id: int, db: Session = Depends(get_db),
                   usuario: models.Usuario = Depends(solo_control)):
    S = models.RecargaSaldo
    s = db.query(S).filter(S.id == saldo_id, S.cancelada.is_(False)).with_for_update().first()
    if not s:
        raise HTTPException(status_code=404, detail="Movimiento no encontrado")
    if s.inicial and db.query(S).filter(S.compania == s.compania, S.id != s.id,
                                        S.cancelada.is_(False)).first():
        raise HTTPException(status_code=409, detail="El saldo inicial no se puede quitar: ya hay más saldo sumado")
    s.cancelada = True
    s.cancelada_por_id = usuario.id
    db.commit()
    return {"ok": True}


@router.get("/por-revisar")
def por_revisar_cortes(db: Session = Depends(get_db), _: models.Usuario = Depends(solo_control)):
    """PENDIENTES: cortes ya revisados cuyo dinero de recargas falta revisar, con lo que debe el módulo."""
    try:
        descontar_cortes(db, _hoy())
    except Exception:
        db.rollback()
        log.exception("Recargas: no se pudieron descontar los cortes")
    return cortes_por_revisar(db)


@router.put("/cortes/{corte_id}/revisar")
def dar_palomita(corte_id: int, body: RevisionCorte, db: Session = Depends(get_db),
                 _: models.Usuario = Depends(solo_control)):
    try:
        revisar_corte(db, corte_id, body.recargas)
    except LookupError as e:
        db.rollback()
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(e))
    return {"ok": True}


@router.get("/en-mi-corte")
def en_mi_corte(db: Session = Depends(get_db), usuario: models.Usuario = Depends(get_current_user)):
    """Para el corte: personas de mayoreo que deben en el módulo de quien entra. Nada de otros módulos."""
    if not usuario.modulo_id:
        return []
    modulo_id = usuario.modulo_id
    try:
        descontar_cortes(db, _hoy())
    except Exception:
        db.rollback()
        log.exception("Recargas: no se pudieron descontar los cortes")
    return personas_que_deben(db, modulo_id, _hoy())


@router.get("/mi-modulo")
def mi_modulo(db: Session = Depends(get_db), usuario: models.Usuario = Depends(get_current_user)):
    """Deuda de recargas del módulo de quien entra (franja de TICKETS DE VENTA). Nada de otros módulos."""
    modulo_id = usuario.modulo_id
    if not modulo_id:
        return None
    try:
        descontar_cortes(db, _hoy())
    except Exception:
        db.rollback()
        log.exception("Recargas: no se pudieron descontar los cortes")
    return deuda_del_modulo(db, modulo_id)


@router.get("/control")
def control(db: Session = Depends(get_db), _: models.Usuario = Depends(solo_control)):
    try:
        descontar_cortes(db, _hoy())
    except Exception:
        # Si falla, la pantalla abre igual con lo último que se tenía
        db.rollback()
        log.exception("Recargas: no se pudieron descontar los cortes")
    modulos = db.query(models.Modulo).order_by(models.Modulo.nombre).all()
    nombres = {m.id: m.nombre for m in modulos}
    personas = db.query(models.RecargaPersona).order_by(models.RecargaPersona.nombre).all()
    nombres_persona = {p.id: p.nombre for p in personas}
    R = models.RecargaControl
    base = db.query(R).filter(R.cancelada.is_(False), R.deuda > 0)
    # Hasta que dirección le da palomita al dinero del corte, sigue en DEBEN
    deben = base.filter(or_(R.pagada_fecha.is_(None), sin_palomita())).order_by(R.fecha, R.id).all()
    pagadas = (
        base.filter(R.pagada_fecha.isnot(None), not_(sin_palomita()))
        .order_by(R.pagada_fecha.desc(), R.id.desc()).limit(50).all()
    )

    abonos = abonado(db, [r.id for r in deben + pagadas])
    revisar = por_revisar(db, [r.id for r in deben])
    ids_deben = {r.id for r in deben}

    def fila(r):
        falta_revisar = float(revisar.get(r.id) or 0)
        abono = float(abonos.get(r.id) or 0) - falta_revisar
        return {
            "id": r.id,
            "fecha": r.fecha.isoformat(),
            "compania": r.compania,
            "modulo_id": r.modulo_id,
            "modulo": nombres.get(r.modulo_id, ""),
            "persona_id": r.persona_id,
            "persona": nombres_persona.get(r.persona_id),
            "deuda": float(r.deuda),
            "abonado": abono,
            "por_revisar": falta_revisar,
            "en_corte": abono > 0 and r.pagada_por_id is None,
            "recarga": float(r.recarga),
            "telefono": r.telefono,
            "concepto": r.concepto,
            "pagada_fecha": r.pagada_fecha.isoformat() if r.pagada_fecha and r.id not in ids_deben else None,
        }

    return {
        "hoy": _hoy().isoformat(),
        "saldos": {c: _saldo_actual(db, c) for c in ("telcel", "yovoy")},
        "modulos": [
            {"id": m.id, "nombre": m.nombre} for m in modulos
            if m.activo is not False and m.nombre.strip().upper() not in MODULOS_FUERA
        ],
        "personas": [
            {"id": p.id, "nombre": p.nombre, "modulo": nombres.get(p.modulo_id, ""),
             "porcentaje": float(p.porcentaje)}
            for p in personas
        ],
        "telefonos": [
            {"compania": t.compania, "modulo_id": t.modulo_id, "persona_id": t.persona_id,
             "telefono": t.telefono}
            for t in db.query(models.RecargaTelefono).all()
        ],
        "deben": [fila(r) for r in deben],
        "pagadas": [fila(r) for r in pagadas],
    }


@router.post("/registrar")
def registrar(body: RecargaNueva, db: Session = Depends(get_db),
              usuario: models.Usuario = Depends(solo_control)):
    if (body.modulo_id is None) == (body.persona_id is None):
        raise HTTPException(status_code=422, detail="Elige un módulo o una persona")
    if body.fecha > _hoy():
        raise HTTPException(status_code=422, detail="La fecha no puede ser futura")
    concepto = " ".join((body.concepto or "").split()) or None
    if body.interna and (body.modulo_id is None or not concepto):
        raise HTTPException(status_code=422, detail="Pon el módulo y para qué es la recarga")
    recarga = body.monto
    modulo_id = body.modulo_id
    if body.persona_id is not None:
        persona = db.get(models.RecargaPersona, body.persona_id)
        if not persona:
            raise HTTPException(status_code=404, detail="Persona no encontrada")
        modulo_id = persona.modulo_id
        recarga = (body.monto * (1 + Decimal(persona.porcentaje) / 100)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP)
    elif not db.get(models.Modulo, modulo_id):
        raise HTTPException(status_code=404, detail="Módulo no encontrado")
    # El número es fijo: si ya hay uno guardado se usa ese, aunque llegue otro. Solo cambia en PUT /telefono
    guardado = _telefono_guardado(db, body.compania, body.modulo_id, body.persona_id)
    telefono = guardado.telefono if guardado else body.telefono
    nueva = models.RecargaControl(
        fecha=body.fecha, compania=body.compania, modulo_id=modulo_id, persona_id=body.persona_id,
        deuda=0 if body.interna else body.monto, recarga=recarga, telefono=telefono,
        concepto=concepto if body.interna else None, registrada_por_id=usuario.id,
    )
    db.add(nueva)
    if telefono and not guardado and not body.interna:
        db.add(models.RecargaTelefono(compania=body.compania, modulo_id=body.modulo_id,
                                      persona_id=body.persona_id, telefono=telefono))
    db.commit()
    return {"ok": True, "id": nueva.id}


@router.put("/telefono")
def cambiar_telefono(body: TelefonoCambio, db: Session = Depends(get_db),
                     _: models.Usuario = Depends(solo_control)):
    if (body.modulo_id is None) == (body.persona_id is None):
        raise HTTPException(status_code=422, detail="Elige un módulo o una persona")
    guardado = _telefono_guardado(db, body.compania, body.modulo_id, body.persona_id)
    if not guardado:
        raise HTTPException(status_code=404, detail="Todavía no tiene número guardado")
    guardado.telefono = body.telefono
    db.commit()
    return {"ok": True}


@router.post("/personas")
def agregar_persona(body: PersonaNueva, db: Session = Depends(get_db),
                    _: models.Usuario = Depends(solo_control)):
    nombre = " ".join(body.nombre.upper().split())
    if len(nombre) < 2:
        raise HTTPException(status_code=422, detail="Escribe el nombre")
    if not db.get(models.Modulo, body.modulo_id):
        raise HTTPException(status_code=404, detail="Módulo no encontrado")
    if db.query(models.RecargaPersona).filter(models.RecargaPersona.nombre == nombre).first():
        raise HTTPException(status_code=409, detail="Esa persona ya está en la lista")
    persona = models.RecargaPersona(nombre=nombre, modulo_id=body.modulo_id, porcentaje=body.porcentaje)
    db.add(persona)
    db.commit()
    return {"ok": True, "id": persona.id}


@router.put("/{recarga_id}/pagada")
def marcar_pagada(recarga_id: int, db: Session = Depends(get_db),
                  usuario: models.Usuario = Depends(solo_control)):
    r = _recarga(db, recarga_id)
    if r.pagada_fecha is None:
        r.pagada_fecha = _hoy()
        r.pagada_por_id = usuario.id
        db.commit()
    return {"ok": True}


@router.put("/{recarga_id}/no-pagada")
def regresar_a_deuda(recarga_id: int, db: Session = Depends(get_db),
                     _: models.Usuario = Depends(solo_control)):
    r = _recarga(db, recarga_id)
    if r.pagada_por_id is None and abonado(db, [r.id]):
        raise HTTPException(status_code=409, detail="La pagó el módulo en su corte; se corrige en el corte")
    r.pagada_fecha = None
    r.pagada_por_id = None
    db.commit()
    return {"ok": True}


@router.put("/{recarga_id}/cancelar")
def cancelar(recarga_id: int, db: Session = Depends(get_db),
             usuario: models.Usuario = Depends(solo_control)):
    r = _recarga(db, recarga_id)
    if r.pagada_fecha is not None:
        raise HTTPException(status_code=409, detail="Ya está pagada; primero regrésala a deuda")
    if abonado(db, [r.id]):
        raise HTTPException(status_code=409, detail="Ya tiene un abono en un corte; no se puede quitar")
    r.cancelada = True
    r.cancelada_por_id = usuario.id
    db.commit()
    return {"ok": True}
