"""DOCUMENTACIÓN de planes tarifarios.

Prefijo: /planes-documentacion
Tablas: planes_documentos y planes_palomitas (migrations/007_planes_documentos.sql). Bucket PRIVADO planes-documentos.

- Quien vendió el plan (asesor o encargado) sube INE frente, INE reverso, contrato y hoja de buró.
  Una persona puede tener varias cuentas (una por módulo): se agrupan por nombre_englobado.
- Administración puede regresar un documento con su motivo, y pone 3 palomitas:
  documentos revisados, entregado en físico, y CAD sellado y recibido.
- Con las 3: planes_tarifarios.contrato_listo = true. Hasta entonces el plan NO sale en PLANES.
- Solo aplica a planes registrados desde models.DOCUMENTACION_DESDE; los anteriores siguen con su
  botón Pendiente/Listo en PLANES.
- Al subir el contrato se leen sus datos (planes_documentos.datos) y con ellos administración saca
  los formatos del CAD: recepción de expedientes (siempre) y recibo de equipo (solo con equipo).
"""
import json
import logging
import os
import uuid
from typing import List, Literal, Optional

from fastapi import APIRouter, Depends, File, HTTPException, Response, UploadFile
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from app import contrato_telcel, formatos_cad, models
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
DIAS_EN_META = 7       # días que un plan marcado PAGADO se ve en la meta antes de bajar a PLANES PAGADOS
LISTOS_VISIBLES = 20   # planes ya listos que se le siguen mostrando a quien vendió

DOCUMENTOS = {
    "ine_frente": "INE frente",
    "ine_reverso": "INE reverso",
    "contrato": "Contrato",
    "buro": "Hoja de buró",
}
LEER_POR_CARGA = 3        # contratos sin leer que se procesan al abrir la lista

SON_PDF = {"contrato", "buro"}

# Clave de la persona (misma regla que avisos.clave_de)
_CLAVE_SQL = "COALESCE(NULLIF(UPPER(TRIM(u.nombre_englobado)), ''), UPPER(TRIM(u.username)))"


class RechazoBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    motivo: str = Field(..., max_length=300)


class PalomitaBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cual: Literal["documentos", "fisico", "cad"]
    puesta: bool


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


def _bloquear_plan(db: Session, plan_id: int):
    """Bloquea el plan para que no se crucen palomitas, subidas y aprobaciones."""
    fila = db.execute(text(
        "SELECT id, COALESCE(contrato_listo, false) AS listo FROM planes_tarifarios "
        "WHERE id = :p AND fecha >= :desde FOR UPDATE"),
        {"p": plan_id, "desde": models.DOCUMENTACION_DESDE}).first()
    if not fila:
        raise HTTPException(status_code=404, detail="Ese plan no existe o es anterior a DOCUMENTACIÓN")
    return fila


def poner_palomita(db: Session, plan_id: int, cual: str, puesta: bool, admin_id: int) -> bool:
    """Pone o quita una palomita. Con las 3 puestas el plan queda LISTO. Regresa si quedó LISTO."""
    plan = _bloquear_plan(db, plan_id)
    if plan.listo:
        raise HTTPException(status_code=400, detail="Este plan ya está LISTO; regrésalo desde PLANES para cambiarlo")
    if cual == "documentos" and puesta:
        faltan = faltantes(db, plan_id)
        if faltan:
            raise HTTPException(status_code=400, detail="No se puede palomear, falta: " + ", ".join(faltan))
    # cual viene validado por PalomitaBody (solo 3 valores): no es texto libre
    db.execute(text(f"""
        INSERT INTO planes_palomitas (plan_id, {cual}_at, {cual}_por)
        VALUES (:p, CASE WHEN :v THEN NOW() END, CASE WHEN :v THEN CAST(:u AS integer) END)
        ON CONFLICT (plan_id) DO UPDATE SET {cual}_at = EXCLUDED.{cual}_at, {cual}_por = EXCLUDED.{cual}_por
    """), {"p": plan_id, "v": puesta, "u": admin_id})
    listo = bool(db.execute(text("""
        UPDATE planes_tarifarios p SET contrato_listo = true FROM planes_palomitas k
        WHERE p.id = :p AND k.plan_id = p.id
          AND k.documentos_at IS NOT NULL AND k.fisico_at IS NOT NULL AND k.cad_at IS NOT NULL
    """), {"p": plan_id}).rowcount)
    db.commit()
    return listo


def regresar_plan(db: Session, plan_id: int) -> None:
    """Saca el plan de PLANES. Quita la palomita de documentos; las de físico y CAD se conservan."""
    _bloquear_plan(db, plan_id)
    db.execute(text("UPDATE planes_tarifarios SET contrato_listo = false WHERE id = :p"), {"p": plan_id})
    db.execute(text("UPDATE planes_palomitas SET documentos_at = NULL, documentos_por = NULL WHERE plan_id = :p"),
               {"p": plan_id})
    db.commit()


def _bucket():
    return _supabase_admin().storage.from_(BUCKET)


def _borrar(ruta: str) -> None:
    try:
        _bucket().remove([ruta])
    except Exception:
        log.exception("[planes-doc] No se pudo borrar %s", ruta)


def _datos_contrato(db: Session, doc, descargar: bool) -> Optional[dict]:
    """Datos leídos del contrato. Si no están (o los leyó una versión anterior) baja el PDF y los guarda.
    None = no se pudo bajar; se intentará en la siguiente carga."""
    datos = doc["datos"]
    if datos and datos.get("v") == contrato_telcel.VERSION:
        return datos
    if not descargar:
        return None
    try:
        contenido = _bucket().download(doc["ruta"])
    except Exception:
        log.exception("[planes-doc] No se pudo bajar %s", doc["ruta"])
        return None
    datos = contrato_telcel.leer_contrato(contenido)
    db.execute(text("UPDATE planes_documentos SET datos = CAST(:d AS jsonb) WHERE id = :i AND ruta = :r"),
               {"d": json.dumps(datos), "i": doc["id"], "r": doc["ruta"]})
    db.commit()
    return datos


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
        SELECT COALESCE(p.contrato_listo, false) AS listo, k.documentos_at IS NOT NULL AS revisado,
               (SELECT COUNT(*) FROM planes_documentos d
                WHERE d.plan_id = p.id AND d.motivo_rechazo IS NULL) AS buenos
        FROM planes_tarifarios p LEFT JOIN usuarios u ON u.id = p.empleado_id
        LEFT JOIN planes_palomitas k ON k.plan_id = p.id
        WHERE (:admin OR {_CLAVE_SQL} = :clave) AND p.fecha >= :desde
    """), {"admin": admin, "clave": clave_de(usuario), "desde": models.DOCUMENTACION_DESDE}).all()
    pendientes = [f for f in filas if not f.listo and not f.revisado]
    completos = sum(1 for f in pendientes if f.buenos >= len(DOCUMENTOS))
    return {
        "es_admin": admin,
        "total": len(filas),
        "por_subir": len(pendientes) - completos,
        "por_revisar": completos,
    }


def _etapa(p, buenos: int, regresados: int) -> tuple:
    """Dónde va el plan: 1 recepción, 2 revisión, 3 CAD y Telcel, 4 listo para pagar. Regresa (etapa, qué sigue).
    A la 4 solo se llega cuando administración lo marca PAGADO (entra en la nómina); LISTO sin pagar se queda en la 3.
    El proceso arranca cuando están los 4 documentos en el sistema Y entregados en físico."""
    if p["pagado"]:
        return 4, "Tu plan se paga en esta nómina"
    if not p["fecha"] or p["fecha"] < models.DOCUMENTACION_DESDE:
        # Anterior a DOCUMENTACIÓN: sin archivos ni palomitas. Ahí PENDIENTE es en revisión y LISTO es entregado al CAD.
        if p["contrato_listo"]:
            return 3, "Entregado al CAD, en revisión de Telcel"
        return 2, "Administración está revisando tus documentos"
    if p["contrato_listo"]:
        return 3, "Entregado al CAD, en revisión de Telcel"
    if regresados:
        return 1, "Te regresaron un documento: vuelve a subirlo en Documentos"
    if buenos < len(DOCUMENTOS):
        return 1, f"Te faltan {len(DOCUMENTOS) - buenos} de {len(DOCUMENTOS)} documentos por subir"
    if not p["fisico_at"]:
        return 1, "Falta que entregues los papeles en físico"
    if not p["documentos_at"]:
        return 2, "Administración está revisando tus documentos"
    return 3, "En el CAD: falta que Telcel lo selle y lo reciba"


@router.get("/estatus")
def estatus(db: Session = Depends(get_db), usuario: models.Usuario = Depends(solo_quien_usa)):
    """Estatus del plan: los planes de quien pregunta en proceso, con su etapa, y los ya pagados.
    Los marcados PAGADO se quedan en la meta DIAS_EN_META días y luego bajan a pagados."""
    planes = db.execute(text(f"""
        SELECT p.id, p.fecha, p.linea, p.cuenta, p.clasificacion, p.categoria, p.tipo_plan, p.fecha_pago,
               COALESCE(p.pagado, false) AS pagado, COALESCE(p.contrato_listo, false) AS contrato_listo,
               -- fecha_pago se guarda en UTC sin zona
               COALESCE((p.fecha_pago AT TIME ZONE 'UTC' AT TIME ZONE 'America/Mexico_City')::date
                        > (NOW() AT TIME ZONE 'America/Mexico_City')::date - :dias, false) AS en_nomina,
               k.documentos_at, k.fisico_at,
               COUNT(d.id) FILTER (WHERE d.motivo_rechazo IS NULL) AS buenos,
               COUNT(d.id) FILTER (WHERE d.motivo_rechazo IS NOT NULL) AS regresados
        FROM planes_tarifarios p
        LEFT JOIN usuarios u ON u.id = p.empleado_id
        LEFT JOIN planes_palomitas k ON k.plan_id = p.id
        LEFT JOIN planes_documentos d ON d.plan_id = p.id
        WHERE {_CLAVE_SQL} = :clave
        GROUP BY p.id, k.plan_id
        ORDER BY p.id DESC
    """), {"clave": clave_de(usuario), "dias": DIAS_EN_META}).mappings().all()
    comunes = ("id", "fecha", "linea", "cuenta", "clasificacion", "categoria", "tipo_plan")
    en_proceso, pagados = [], []
    for p in planes:
        fila = {c: p[c] for c in comunes}
        if p["pagado"] and not p["en_nomina"]:
            pagados.append({**fila, "fecha_pago": p["fecha_pago"]})
        else:
            etapa, detalle = _etapa(p, p["buenos"], p["regresados"])
            en_proceso.append({**fila, "etapa": etapa, "detalle": detalle})
    pagados.sort(key=lambda f: (f["fecha_pago"] is not None, f["fecha_pago"], f["id"]), reverse=True)
    return {"en_proceso": en_proceso, "pagados": pagados}


@router.get("")
def listar(db: Session = Depends(get_db), usuario: models.Usuario = Depends(solo_quien_usa)):
    """Planes sin revisar (admin: todos; vendedor: los suyos). Al vendedor también
    le salen sus últimos planes ya aprobados que pasaron por aquí."""
    admin = es_admin(usuario)
    base = f"""
        SELECT p.*, {_CLAVE_SQL} AS vendedor, m.nombre AS modulo,
               k.documentos_at, k.fisico_at, k.cad_at
        FROM planes_tarifarios p
        LEFT JOIN usuarios u ON u.id = p.empleado_id
        LEFT JOIN modulos m ON m.id = p.modulo_id
        LEFT JOIN planes_palomitas k ON k.plan_id = p.id
        WHERE (:admin OR {_CLAVE_SQL} = :clave) AND p.fecha >= :desde
    """
    params = {"admin": admin, "clave": clave_de(usuario), "lim": LISTOS_VISIBLES,
              "desde": models.DOCUMENTACION_DESDE}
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

    # Formatos del CAD: solo administración
    formatos: dict = {}
    if admin:
        plan_de = {p["id"]: p for p in planes}
        por_leer = LEER_POR_CARGA
        for d in docs:
            if d["tipo"] != "contrato" or d["motivo_rechazo"]:
                continue
            guardados = bool(d["datos"]) and d["datos"].get("v") == contrato_telcel.VERSION
            datos = _datos_contrato(db, d, descargar=por_leer > 0)
            if not guardados:
                por_leer -= 1
            if not datos:
                continue
            p = plan_de[d["plan_id"]]
            formatos[p["id"]] = {"error": datos["error"]} if datos.get("error") else {
                "error": None,
                "nombre": datos["nombre"],
                "observacion": contrato_telcel.observacion(datos, p["categoria"]),
                "con_equipo": contrato_telcel.con_equipo(datos),
                "avisos": contrato_telcel.avisos(datos, p),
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
            "formatos": formatos.get(p["id"]),
            "palomitas": {c: p[f"{c}_at"].isoformat() if p[f"{c}_at"] else None
                          for c in ("documentos", "fisico", "cad")},
        } for p in planes],
    }


@router.get("/{plan_id}/formato/{cual}")
def formato(
    plan_id: int, cual: Literal["recepcion", "recibo"],
    db: Session = Depends(get_db), usuario: models.Usuario = Depends(solo_admin),
):
    """PDF listo para imprimir, llenado con los datos del contrato."""
    doc = db.execute(text("""
        SELECT d.id, d.ruta, d.datos, p.categoria, p.imei FROM planes_documentos d
        JOIN planes_tarifarios p ON p.id = d.plan_id
        WHERE d.plan_id = :p AND d.tipo = 'contrato'
    """), {"p": plan_id}).mappings().first()
    if not doc:
        raise HTTPException(status_code=404, detail="Todavía no suben el contrato de este plan")
    datos = _datos_contrato(db, doc, descargar=True)
    if not datos:
        raise HTTPException(status_code=502, detail="No se pudo abrir el contrato, intenta de nuevo")
    if datos.get("error"):
        raise HTTPException(status_code=400, detail=datos["error"])
    if cual == "recibo" and not contrato_telcel.con_equipo(datos):
        raise HTTPException(status_code=400, detail="Este plan es sin equipo: no lleva recibo")
    hacer = formatos_cad.recibo_equipo if cual == "recibo" else formatos_cad.recepcion_expedientes
    pdf = hacer({**datos, "imei": datos["imei"] or doc["imei"] or ""},
                contrato_telcel.observacion(datos, doc["categoria"]))
    return Response(content=pdf, media_type="application/pdf", headers={"Cache-Control": "no-store"})


@router.post("/{plan_id}/palomita")
def palomita(
    plan_id: int, body: PalomitaBody,
    db: Session = Depends(get_db), usuario: models.Usuario = Depends(solo_admin),
):
    return {"ok": True, "listo": poner_palomita(db, plan_id, body.cual, body.puesta, usuario.id)}


@router.post("/{plan_id}/{tipo}/regresar")
def regresar(
    plan_id: int, tipo: str, body: RechazoBody,
    db: Session = Depends(get_db), usuario: models.Usuario = Depends(solo_admin),
):
    motivo = body.motivo.strip()
    if not motivo:
        raise HTTPException(status_code=400, detail="Escribe qué está mal en el documento")
    _bloquear_plan(db, plan_id)
    r = db.execute(text("""
        UPDATE planes_documentos d SET motivo_rechazo = :m
        FROM planes_tarifarios p
        WHERE d.plan_id = :p AND d.tipo = :t AND p.id = d.plan_id AND COALESCE(p.contrato_listo, false) = false
          AND NOT EXISTS (SELECT 1 FROM planes_palomitas k WHERE k.plan_id = d.plan_id AND k.documentos_at IS NOT NULL)
    """), {"m": motivo, "p": plan_id, "t": tipo})
    db.commit()
    if not r.rowcount:
        raise HTTPException(status_code=404, detail="Ese documento no está o ya tiene la palomita de revisado")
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
        motivo = contrato_telcel.motivo_no_original(contenido)
        if motivo:
            raise HTTPException(status_code=400, detail=(
                f"{DOCUMENTOS[tipo]}: el archivo {motivo}. Sube el PDF original, tal como se descarga de Telcel"))
        mime, ext = real, "pdf"
    else:
        if real is None or real == "application/pdf":
            raise HTTPException(status_code=400, detail=f"{DOCUMENTOS[tipo]} debe ser una foto (JPG, PNG o WEBP)")
        contenido, mime, ext = _preparar_foto(contenido)

    nombre = os.path.basename((archivo.filename or "").replace("\\", "/")).strip()[:255] or f"{tipo}.{ext}"
    ruta = f"{plan_id}/{tipo}-{uuid.uuid4().hex}.{ext}"
    db.rollback()  # suelta la conexión mientras se sube
    datos = contrato_telcel.leer_contrato(contenido) if tipo == "contrato" else None
    if datos and datos.get("error") and not contrato_telcel.menciona_telcel(contenido):
        raise HTTPException(status_code=400, detail="Ese PDF no es el contrato de Telcel. Revisa que sea el archivo correcto")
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
            INSERT INTO planes_documentos (plan_id, tipo, ruta, archivo_tipo, archivo_nombre, subido_por_id, datos)
            VALUES (:p, :t, :r, :m, :n, :u, CAST(:d AS jsonb))
            ON CONFLICT (plan_id, tipo) DO UPDATE SET
                ruta = EXCLUDED.ruta, archivo_tipo = EXCLUDED.archivo_tipo,
                archivo_nombre = EXCLUDED.archivo_nombre, subido_por_id = EXCLUDED.subido_por_id,
                subido_at = NOW(), motivo_rechazo = NULL, datos = EXCLUDED.datos
        """), {"p": plan_id, "t": tipo, "r": ruta, "m": mime, "n": nombre, "u": uid,
               "d": json.dumps(datos) if datos else None})
        db.commit()
    except Exception:
        db.rollback()
        _borrar(ruta)
        raise
    if anterior:
        _borrar(anterior)
    return {"ok": True}


def _validar_dueno(db: Session, plan_id: int, usuario: models.Usuario, bloquear: bool = False) -> int:
    """Solo quien vendió el plan sube, y solo mientras no estén revisados los documentos. Regresa el id del usuario."""
    p = db.execute(text(f"""
        SELECT COALESCE(p.contrato_listo, false) OR k.documentos_at IS NOT NULL AS listo, {_CLAVE_SQL} AS vendedor
        FROM planes_tarifarios p LEFT JOIN usuarios u ON u.id = p.empleado_id
        LEFT JOIN planes_palomitas k ON k.plan_id = p.id
        WHERE p.id = :p AND p.fecha >= :desde {"FOR UPDATE OF p" if bloquear else ""}
    """), {"p": plan_id, "desde": models.DOCUMENTACION_DESDE}).first()
    if not p or p.vendedor is None or p.vendedor != clave_de(usuario):
        raise HTTPException(status_code=404, detail="Ese plan no aparece entre tus ventas")
    if p.listo:
        raise HTTPException(status_code=400, detail="Estos documentos ya fueron revisados; ya no se pueden cambiar")
    return usuario.id
