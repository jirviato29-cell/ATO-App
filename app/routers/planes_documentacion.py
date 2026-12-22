"""DOCUMENTACIÓN de planes tarifarios.

Prefijo: /planes-documentacion
Tabla: planes_documentos (migrations/007_planes_documentos.sql). Bucket PRIVADO planes-documentos.

- Quien vendió el plan (asesor o encargado) sube INE frente, INE reverso, contrato y hoja de buró.
  Una persona puede tener varias cuentas (una por módulo): se agrupan por nombre_englobado.
- Administración revisa: aprueba el plan completo o regresa un documento con su motivo.
- Aprobar = planes_tarifarios.contrato_listo = true. Hasta entonces el plan NO sale en PLANES.
"""
import logging
import os
import uuid
from typing import List, Optional

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from app import models
from app.avisos import clave_de, es_admin
from app.config import get_current_user
from app.database import get_db
from app.routers.bot_chats import _preparar_foto
from app.routers.mensajes import _supabase_admin, _tipo_real

router = APIRouter()
log = logging.getLogger("uvicorn.error")

BUCKET = "planes-documentos"
ARCHIVO_MAXIMO = 10 * 1024 * 1024
URL_FIRMADA_SEGUNDOS = 3600
APROBADOS_VISIBLES = 20   # planes ya revisados que se le siguen mostrando a quien vendió

DOCUMENTOS = {
    "ine_frente": "INE frente",
    "ine_reverso": "INE reverso",
    "contrato": "Contrato",
    "buro": "Hoja de buró",
}
SON_PDF = {"contrato", "buro"}

# Clave de la persona (misma regla que avisos.clave_de)
_CLAVE_SQL = "COALESCE(NULLIF(UPPER(TRIM(u.nombre_englobado)), ''), UPPER(TRIM(u.username)))"


class RechazoBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    motivo: str = Field(..., max_length=300)


def solo_admin(usuario: models.Usuario = Depends(get_current_user)) -> models.Usuario:
    if not es_admin(usuario):
        raise HTTPException(status_code=403, detail="Solo administración puede revisar la documentación")
    return usuario


def solo_quien_usa(usuario: models.Usuario = Depends(get_current_user)) -> models.Usuario:
    if usuario.rol not in (models.RolEnum.admin, models.RolEnum.asesor, models.RolEnum.encargado):
        raise HTTPException(status_code=403, detail="Tu usuario no maneja documentación de planes")
    return usuario


def faltantes(db: Session, plan_id: int) -> List[str]:
    """Documentos que impiden aprobar el plan: sin subir o regresados."""
    buenos = {
        r[0] for r in db.execute(text(
            "SELECT tipo FROM planes_documentos WHERE plan_id = :p AND motivo_rechazo IS NULL"
        ), {"p": plan_id})
    }
    return [nombre for tipo, nombre in DOCUMENTOS.items() if tipo not in buenos]


def cambiar_revision(db: Session, plan_id: int, listo: bool) -> None:
    """Único camino para mover contrato_listo. Bloquea la fila para que no se cruce con una subida."""
    fila = db.execute(text(
        "SELECT id FROM planes_tarifarios WHERE id = :p FOR UPDATE"), {"p": plan_id}).first()
    if not fila:
        raise HTTPException(status_code=404, detail="Plan no encontrado")
    if listo:
        faltan = faltantes(db, plan_id)
        if faltan:
            raise HTTPException(status_code=400, detail="No se puede aprobar, falta: " + ", ".join(faltan))
    db.execute(text("UPDATE planes_tarifarios SET contrato_listo = :l WHERE id = :p"),
               {"l": listo, "p": plan_id})
    db.commit()


def _bucket():
    return _supabase_admin().storage.from_(BUCKET)


def _borrar(ruta: str) -> None:
    try:
        _bucket().remove([ruta])
    except Exception:
        log.exception("[planes-doc] No se pudo borrar %s", ruta)


def _firmar(rutas: List[str]) -> dict:
    """ruta -> URL firmada de 1 hora. Si Storage falla, el documento sale sin URL."""
    rutas = sorted(set(rutas))
    if not rutas:
        return {}
    try:
        return {
            f["path"]: (f.get("signedURL") or f.get("signedUrl"))
            for f in _bucket().create_signed_urls(rutas, URL_FIRMADA_SEGUNDOS) or []
            if f.get("path") and not f.get("error")
        }
    except Exception:
        log.exception("[planes-doc] Falló la firma de documentos")
        return {}


@router.get("/resumen")
def resumen(db: Session = Depends(get_db), usuario: models.Usuario = Depends(solo_quien_usa)):
    """Globito del menú. Vendedor: planes con algo por subir. Admin: planes completos por revisar."""
    admin = es_admin(usuario)
    filas = db.execute(text(f"""
        SELECT COALESCE(p.contrato_listo, false) AS listo,
               (SELECT COUNT(*) FROM planes_documentos d
                WHERE d.plan_id = p.id AND d.motivo_rechazo IS NULL) AS buenos
        FROM planes_tarifarios p LEFT JOIN usuarios u ON u.id = p.empleado_id
        WHERE :admin OR {_CLAVE_SQL} = :clave
    """), {"admin": admin, "clave": clave_de(usuario)}).all()
    pendientes = [f for f in filas if not f.listo]
    completos = sum(1 for f in pendientes if f.buenos >= len(DOCUMENTOS))
    return {
        "es_admin": admin,
        "total": len(filas),
        "por_subir": len(pendientes) - completos,
        "por_revisar": completos,
    }


@router.get("")
def listar(db: Session = Depends(get_db), usuario: models.Usuario = Depends(solo_quien_usa)):
    """Planes sin revisar (admin: todos; vendedor: los suyos). Al vendedor también
    le salen sus últimos planes ya aprobados que pasaron por aquí."""
    admin = es_admin(usuario)
    base = f"""
        SELECT p.*, {_CLAVE_SQL} AS vendedor, m.nombre AS modulo
        FROM planes_tarifarios p
        LEFT JOIN usuarios u ON u.id = p.empleado_id
        LEFT JOIN modulos m ON m.id = p.modulo_id
        WHERE (:admin OR {_CLAVE_SQL} = :clave)
    """
    params = {"admin": admin, "clave": clave_de(usuario), "lim": APROBADOS_VISIBLES}
    planes = list(db.execute(text(
        base + " AND COALESCE(p.contrato_listo, false) = false ORDER BY p.id DESC"), params).mappings())
    if not admin:
        planes += list(db.execute(text(
            base + """ AND p.contrato_listo
                       AND EXISTS (SELECT 1 FROM planes_documentos d WHERE d.plan_id = p.id)
                       ORDER BY p.id DESC LIMIT :lim"""), params).mappings())

    ids = [p["id"] for p in planes]
    docs = list(db.execute(text(
        "SELECT * FROM planes_documentos WHERE plan_id = ANY(:ids)"), {"ids": ids}).mappings()) if ids else []
    urls = _firmar([d["ruta"] for d in docs])
    por_plan: dict = {}
    for d in docs:
        por_plan.setdefault(d["plan_id"], {})[d["tipo"]] = {
            "nombre": d["archivo_nombre"],
            "url": urls.get(d["ruta"]),
            "motivo_rechazo": d["motivo_rechazo"],
            "subido_at": d["subido_at"].isoformat(),
        }

    campos = ("id", "fecha", "empleado_id", "modulo_id", "tipo_plan", "estatus", "categoria", "clasificacion",
              "equipo", "imei", "plazo", "linea", "cuenta", "pago_inicial", "pagado", "fecha_pago",
              "contrato_listo", "venta_pi_id", "vendedor", "modulo")
    return {
        "es_admin": admin,
        "planes": [{
            **{c: p[c] for c in campos},
            "precio_equipo": float(p["precio_equipo"]) if p["precio_equipo"] is not None else None,
            "monto_pago_inicial": float(p["monto_pago_inicial"] or 0),
            "documentos": por_plan.get(p["id"], {}),
        } for p in planes],
    }


@router.post("/{plan_id}/aprobar")
def aprobar(plan_id: int, db: Session = Depends(get_db), usuario: models.Usuario = Depends(solo_admin)):
    cambiar_revision(db, plan_id, True)
    return {"ok": True, "id": plan_id}


@router.post("/{plan_id}/{tipo}/regresar")
def regresar(
    plan_id: int, tipo: str, body: RechazoBody,
    db: Session = Depends(get_db), usuario: models.Usuario = Depends(solo_admin),
):
    motivo = body.motivo.strip()
    if not motivo:
        raise HTTPException(status_code=400, detail="Escribe qué está mal en el documento")
    r = db.execute(text("""
        UPDATE planes_documentos d SET motivo_rechazo = :m
        FROM planes_tarifarios p
        WHERE d.plan_id = :p AND d.tipo = :t AND p.id = d.plan_id AND COALESCE(p.contrato_listo, false) = false
    """), {"m": motivo, "p": plan_id, "t": tipo})
    db.commit()
    if not r.rowcount:
        raise HTTPException(status_code=404, detail="Ese documento no está o el plan ya fue aprobado")
    return {"ok": True}


# def normal (no async): la foto se procesa y se sube en un hilo aparte, sin frenar al servidor
@router.post("/{plan_id}/{tipo}", status_code=201)
def subir(
    plan_id: int, tipo: str, archivo: UploadFile = File(...),
    db: Session = Depends(get_db), usuario: models.Usuario = Depends(get_current_user),
):
    if tipo not in DOCUMENTOS:
        raise HTTPException(status_code=400, detail="Ese documento no existe")
    _validar_dueno(db, plan_id, usuario)

    contenido = archivo.file.read(ARCHIVO_MAXIMO + 1)
    if len(contenido) > ARCHIVO_MAXIMO:
        raise HTTPException(status_code=400, detail="El archivo pesa más de 10 MB. Sube uno más ligero")
    real = _tipo_real(contenido)
    if tipo in SON_PDF:
        if real != "application/pdf":
            raise HTTPException(status_code=400, detail=f"{DOCUMENTOS[tipo]} debe ser un archivo PDF")
        mime, ext = real, "pdf"
    else:
        if real is None or real == "application/pdf":
            raise HTTPException(status_code=400, detail=f"{DOCUMENTOS[tipo]} debe ser una foto (JPG, PNG o WEBP)")
        contenido, mime, ext = _preparar_foto(contenido)

    nombre = os.path.basename((archivo.filename or "").replace("\\", "/")).strip()[:255] or f"{tipo}.{ext}"
    ruta = f"{plan_id}/{tipo}-{uuid.uuid4().hex}.{ext}"
    db.rollback()  # suelta la conexión mientras se sube
    try:
        _bucket().upload(path=ruta, file=contenido, file_options={"content-type": mime, "upsert": "false"})
    except Exception:
        log.exception("[planes-doc] Falló la subida de %s", ruta)
        raise HTTPException(status_code=502, detail="No se pudo subir el archivo, intenta de nuevo")

    try:
        # Otra vez con la fila bloqueada: pudo aprobarse o borrarse mientras subía
        uid = _validar_dueno(db, plan_id, usuario, bloquear=True)
        anterior = db.execute(text(
            "SELECT ruta FROM planes_documentos WHERE plan_id = :p AND tipo = :t"),
            {"p": plan_id, "t": tipo}).scalar()
        db.execute(text("""
            INSERT INTO planes_documentos (plan_id, tipo, ruta, archivo_tipo, archivo_nombre, subido_por_id)
            VALUES (:p, :t, :r, :m, :n, :u)
            ON CONFLICT (plan_id, tipo) DO UPDATE SET
                ruta = EXCLUDED.ruta, archivo_tipo = EXCLUDED.archivo_tipo,
                archivo_nombre = EXCLUDED.archivo_nombre, subido_por_id = EXCLUDED.subido_por_id,
                subido_at = NOW(), motivo_rechazo = NULL
        """), {"p": plan_id, "t": tipo, "r": ruta, "m": mime, "n": nombre, "u": uid})
        db.commit()
    except Exception:
        db.rollback()
        _borrar(ruta)
        raise
    if anterior:
        _borrar(anterior)
    return {"ok": True}


def _validar_dueno(db: Session, plan_id: int, usuario: models.Usuario, bloquear: bool = False) -> int:
    """Solo quien vendió el plan sube, y solo mientras no esté aprobado. Regresa el id del usuario."""
    p = db.execute(text(f"""
        SELECT COALESCE(p.contrato_listo, false) AS listo, {_CLAVE_SQL} AS vendedor
        FROM planes_tarifarios p LEFT JOIN usuarios u ON u.id = p.empleado_id
        WHERE p.id = :p {"FOR UPDATE OF p" if bloquear else ""}
    """), {"p": plan_id}).first()
    if not p or p.vendedor is None or p.vendedor != clave_de(usuario):
        raise HTTPException(status_code=404, detail="Ese plan no aparece entre tus ventas")
    if p.listo:
        raise HTTPException(status_code=400, detail="Este plan ya fue revisado; ya no se puede cambiar")
    return usuario.id
