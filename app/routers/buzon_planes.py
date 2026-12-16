"""BUZÓN DE PLANES: administración asigna un plan tarifario (un chat del bot de WhatsApp,
con su ficha y sus fotos de INE) a una persona del equipo, y los dos platican sobre ese
plan con texto e imágenes.

Prefijo: /buzon-planes
Tablas: buzon_planes, buzon_planes_fotos, buzon_planes_mensajes (migrations/005_buzon_planes.sql).

Quién entra:
- Admin: asigna, reasigna, cierra, ve todos los planes y contesta en cualquiera.
  La bandeja de administración es compartida (lo que lee un admin queda leído para todos).
- La persona asignada (cualquier usuario activo, ej. A55BO-EVELYN): ve SOLO sus planes
  abiertos y cerrados, con la ficha y las fotos, y contesta.

Las fotos del cliente se copian de WhatsApp (donde caducan a los 30 días y solo admin
las puede ver) al bucket PRIVADO mensajes-archivos, carpeta buzon/<plan>/. Se entregan
con URL firmada de 1 hora.
"""
import json
import logging
import os
import uuid
from datetime import timezone
from typing import List, Optional

import requests
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from app import models
from app.config import get_current_user
from app.database import get_db
from app.routers.bot_chats import _preparar_foto
from app.routers.bot_whatsapp import GRAPH_URL, _env
from app.routers.mensajes import BUCKET_ARCHIVOS, _supabase_admin, _tipo_real

router = APIRouter()
log = logging.getLogger(__name__)

TEXTO_MAXIMO = 2000
NOTA_MAXIMA = 1000
ARCHIVO_MAXIMO = 5 * 1024 * 1024          # límite del bucket
ARCHIVO_ENTRADA_MAX = 20 * 1024 * 1024    # lo que aceptamos de la pantalla (las fotos se achican)
URL_FIRMADA_SEGUNDOS = 3600
FOTOS_CLIENTE_MAX = 12                    # fotos del cliente que se copian por plan
TIPOS_FOTO = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}
TIPOS_ARCHIVO = {**TIPOS_FOTO, "application/pdf": "pdf"}
CARPETA = "buzon"


# ------------------------------- permisos -------------------------------

def es_admin(usuario: models.Usuario) -> bool:
    return usuario.rol == models.RolEnum.admin


def solo_admin(usuario: models.Usuario = Depends(get_current_user)) -> models.Usuario:
    if not es_admin(usuario):
        raise HTTPException(status_code=403, detail="Solo administración puede asignar planes")
    return usuario


def _iso(dt) -> Optional[str]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def _nombre(fila, prefijo: str) -> Optional[str]:
    return (fila.get(f"{prefijo}_nombre") or "").strip() or fila.get(f"{prefijo}_username")


def _plan(db: Session, plan_id: int, usuario: models.Usuario):
    p = db.execute(text("""
        SELECT p.*, a.username AS asignado_username, a.nombre_completo AS asignado_nombre,
               b.username AS por_username, b.nombre_completo AS por_nombre
        FROM buzon_planes p
        JOIN usuarios a ON a.id = p.asignado_a_id
        LEFT JOIN usuarios b ON b.id = p.asignado_por_id
        WHERE p.id = :id
    """), {"id": plan_id}).mappings().first()
    # Para quien no es admin, un plan ajeno es igual a uno que no existe
    if not p or (not es_admin(usuario) and p["asignado_a_id"] != usuario.id):
        raise HTTPException(status_code=404, detail="Plan no encontrado")
    return p


# ------------------------------- storage -------------------------------

def _bucket():
    return _supabase_admin().storage.from_(BUCKET_ARCHIVOS)


def _firmar(rutas: List[str]) -> dict:
    """ruta -> URL firmada de 1 hora. Si Storage falla, el archivo sale sin URL."""
    rutas = sorted({r for r in rutas if r})
    if not rutas:
        return {}
    try:
        bucket = _bucket()
    except Exception:
        log.exception("[buzon] Sin cliente de Storage para firmar")
        return {}
    salida = {}
    try:
        for f in bucket.create_signed_urls(rutas, URL_FIRMADA_SEGUNDOS) or []:
            url = f.get("signedURL") or f.get("signedUrl")
            if f.get("path") and url and not f.get("error"):
                salida[f["path"]] = url
    except Exception:
        log.exception("[buzon] Falló la firma en lote; se firman una por una")
        for r in rutas:
            try:
                f = bucket.create_signed_url(r, URL_FIRMADA_SEGUNDOS) or {}
                url = f.get("signedURL") or f.get("signedUrl")
                if url:
                    salida[r] = url
            except Exception:
                log.exception("[buzon] No se pudo firmar %s", r)
    return salida


def _subir(ruta: str, contenido: bytes, tipo: str) -> None:
    _bucket().upload(path=ruta, file=contenido, file_options={"content-type": tipo, "upsert": "false"})


def _borrar(rutas: List[str]) -> None:
    try:
        _bucket().remove(rutas)
    except Exception:
        log.exception("[buzon] No se pudieron borrar %s", rutas)


def _bajar_de_whatsapp(media_id: str) -> Optional[tuple]:
    """Archivo del cliente: primero la copia guardada en Storage (whatsapp-archivos);
    si no está, se baja de WhatsApp. (bytes, content-type) o None si ya no está."""
    try:
        from app.whatsapp_archivos import archivo_de_media
        guardado = archivo_de_media(media_id)
        if guardado:
            return guardado[0], (guardado[1] or "").split(";")[0].strip().lower()
    except Exception:
        log.info("[buzon] %s no está en Storage; se intenta en WhatsApp", media_id)
    token = _env("BOT_WA_TOKEN")
    if not token:
        return None
    h = {"Authorization": f"Bearer {token}"}
    try:
        info = requests.get(f"{GRAPH_URL}/{media_id}", headers=h, timeout=20)
        if info.status_code >= 300:
            return None
        url = info.json().get("url")
        if not url:
            return None
        archivo = requests.get(url, headers=h, timeout=30)
        if archivo.status_code >= 300:
            return None
        return archivo.content, (archivo.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    except requests.RequestException:
        log.exception("[buzon] No se pudo bajar %s de WhatsApp", media_id)
        return None


def _preparar_archivo(contenido: bytes) -> Optional[tuple]:
    """Deja el archivo listo para el bucket: foto JPG/PNG <= 5 MB sin datos ocultos, o PDF <= 5 MB.
    Regresa (bytes, tipo, extension) o None si no se puede guardar."""
    real = _tipo_real(contenido)
    if real == "application/pdf":
        return (contenido, real, "pdf") if len(contenido) <= ARCHIVO_MAXIMO else None
    if real in TIPOS_FOTO:
        try:
            return _preparar_foto(contenido)
        except HTTPException:
            return None
    return None


def _copiar_fotos_cliente(db: Session, plan_id: int, conv_id: Optional[int]) -> dict:
    """Copia al bucket las fotos/documentos que mandó el cliente y que el plan aún no tiene."""
    if not conv_id:
        return {"copiadas": 0, "no_disponibles": 0}
    pendientes = db.execute(text("""
        SELECT m.media_id, m.created_at
        FROM bot_mensajes m
        WHERE m.conversacion_id = :c AND m.direccion = 'entrante'
          AND m.tipo IN ('image', 'document') AND m.media_id IS NOT NULL
          AND NOT EXISTS (SELECT 1 FROM buzon_planes_fotos f
                          WHERE f.plan_id = :p AND f.origen_media_id = m.media_id)
        ORDER BY m.id DESC
        LIMIT :lim
    """), {"c": conv_id, "p": plan_id, "lim": FOTOS_CLIENTE_MAX}).mappings().all()
    copiadas = 0
    no_disponibles = 0
    for f in reversed(pendientes):
        bajado = _bajar_de_whatsapp(f["media_id"])
        listo = _preparar_archivo(bajado[0]) if bajado else None
        if not listo:
            no_disponibles += 1
            continue
        datos, tipo, ext = listo
        ruta = f"{CARPETA}/{plan_id}/cliente-{uuid.uuid4().hex}.{ext}"
        try:
            _subir(ruta, datos, tipo)
        except Exception:
            log.exception("[buzon] Falló la subida de %s", ruta)
            no_disponibles += 1
            continue
        db.execute(text("""
            INSERT INTO buzon_planes_fotos (plan_id, origen_media_id, ruta, tipo, recibida_at)
            VALUES (:p, :m, :r, :t, :at)
            ON CONFLICT (plan_id, origen_media_id) DO NOTHING
        """), {"p": plan_id, "m": f["media_id"], "r": ruta, "t": tipo, "at": f["created_at"]})
        copiadas += 1
    return {"copiadas": copiadas, "no_disponibles": no_disponibles}


def _mensaje_sistema(db: Session, plan_id: int, autor_id: int, texto_msg: str) -> None:
    db.execute(text("""
        INSERT INTO buzon_planes_mensajes (plan_id, autor_id, de_admin, sistema, texto)
        VALUES (:p, :a, TRUE, TRUE, :t)
    """), {"p": plan_id, "a": autor_id, "t": texto_msg})


def _nombre_usuario(u) -> str:
    return (u["nombre_completo"] or "").strip() or u["username"]


# ------------------------------- resumen y personas -------------------------------

@router.get("/resumen")
def resumen(db: Session = Depends(get_db), usuario: models.Usuario = Depends(get_current_user)):
    """Para el globito del menú. tiene_buzon=false: la persona nunca ha tenido un plan (no se muestra)."""
    if es_admin(usuario):
        f = db.execute(text("""
            SELECT COUNT(*) FILTER (WHERE estado = 'abierto') AS abiertos,
                   COUNT(*) FILTER (WHERE estado = 'abierto' AND no_leidos_admin > 0) AS por_leer
            FROM buzon_planes
        """)).mappings().first()
        return {"es_admin": True, "tiene_buzon": True,
                "abiertos": int(f["abiertos"] or 0), "por_leer": int(f["por_leer"] or 0)}
    f = db.execute(text("""
        SELECT COUNT(*) AS total,
               COUNT(*) FILTER (WHERE estado = 'abierto') AS abiertos,
               COUNT(*) FILTER (WHERE estado = 'abierto' AND no_leidos_asignado > 0) AS por_leer
        FROM buzon_planes WHERE asignado_a_id = :u
    """), {"u": usuario.id}).mappings().first()
    return {"es_admin": False, "tiene_buzon": int(f["total"] or 0) > 0,
            "abiertos": int(f["abiertos"] or 0), "por_leer": int(f["por_leer"] or 0)}


@router.get("/personas")
def personas(db: Session = Depends(get_db), _u=Depends(solo_admin)):
    """A quién se le puede asignar: usuarios activos (no 'check'). Primero los que ya han recibido planes."""
    filas = db.execute(text("""
        SELECT u.id, u.username, u.nombre_completo, u.rol::text AS rol, m.nombre AS modulo,
               (SELECT MAX(p.creado_at) FROM buzon_planes p WHERE p.asignado_a_id = u.id) AS ultimo
        FROM usuarios u
        LEFT JOIN modulos m ON m.id = u.modulo_id
        WHERE u.activo IS TRUE AND u.rol::text <> 'check'
        ORDER BY ultimo DESC NULLS LAST, u.nombre_completo, u.username
    """)).mappings().all()
    return [
        {"id": f["id"], "username": f["username"], "nombre": _nombre_usuario(f),
         "rol": f["rol"], "modulo": f["modulo"], "ya_asignado": f["ultimo"] is not None}
        for f in filas
    ]


# ------------------------------- asignar -------------------------------

class Asignar(BaseModel):
    model_config = ConfigDict(extra="forbid")
    conversacion_id: int
    usuario_id: int
    nota: Optional[str] = Field(None, max_length=NOTA_MAXIMA)


@router.post("/asignar")
def asignar(body: Asignar, db: Session = Depends(get_db), usuario: models.Usuario = Depends(solo_admin)):
    """Asigna el plan de un chat. Si el chat ya tiene un plan abierto, se reasigna el mismo hilo."""
    conv = db.execute(text("SELECT id, wa_id, nombre_perfil, datos FROM bot_conversaciones WHERE id = :id"),
                      {"id": body.conversacion_id}).mappings().first()
    if not conv:
        raise HTTPException(status_code=404, detail="Conversación no encontrada")
    destino = db.execute(text("""
        SELECT id, username, nombre_completo FROM usuarios
        WHERE id = :id AND activo IS TRUE AND rol::text <> 'check'
    """), {"id": body.usuario_id}).mappings().first()
    if not destino:
        raise HTTPException(status_code=400, detail="Esa persona no existe o no está activa")
    nota = (body.nota or "").strip()
    nombre_destino = _nombre_usuario(destino)

    abierto = db.execute(text("""
        SELECT p.id, p.asignado_a_id, a.username, a.nombre_completo
        FROM buzon_planes p JOIN usuarios a ON a.id = p.asignado_a_id
        WHERE p.conversacion_id = :c AND p.estado = 'abierto'
        FOR UPDATE OF p
    """), {"c": conv["id"]}).mappings().first()

    if abierto and abierto["asignado_a_id"] == destino["id"]:
        plan_id = abierto["id"]
        reasignado = False
        nuevo = False
    elif abierto:
        plan_id = abierto["id"]
        db.execute(text("""
            UPDATE buzon_planes SET asignado_a_id = :u, asignado_por_id = :por, datos = CAST(:d AS jsonb),
                no_leidos_asignado = 1, actualizado_at = NOW(), ultimo_mensaje_at = NOW()
            WHERE id = :id
        """), {"u": destino["id"], "por": usuario.id, "id": plan_id, "d": _json(conv["datos"])})
        _mensaje_sistema(db, plan_id, usuario.id,
                         f"Se pasó de {_nombre_usuario(abierto)} a {nombre_destino}")
        reasignado = True
        nuevo = False
    else:
        plan_id = db.execute(text("""
            INSERT INTO buzon_planes (conversacion_id, wa_id, cliente_nombre, datos, asignado_a_id,
                                      asignado_por_id, no_leidos_asignado)
            VALUES (:c, :w, :n, CAST(:d AS jsonb), :u, :por, 1)
            RETURNING id
        """), {"c": conv["id"], "w": conv["wa_id"], "n": conv["nombre_perfil"],
               "d": _json(conv["datos"]), "u": destino["id"], "por": usuario.id}).scalar()
        _mensaje_sistema(db, plan_id, usuario.id, f"Plan asignado a {nombre_destino}")
        reasignado = False
        nuevo = True

    if nota:
        db.execute(text("""
            INSERT INTO buzon_planes_mensajes (plan_id, autor_id, de_admin, texto)
            VALUES (:p, :a, TRUE, :t)
        """), {"p": plan_id, "a": usuario.id, "t": nota})
        db.execute(text("""
            UPDATE buzon_planes SET no_leidos_asignado = no_leidos_asignado + 1,
                ultimo_mensaje_at = NOW(), actualizado_at = NOW()
            WHERE id = :id
        """), {"id": plan_id})
    # El registro queda guardado aunque falle la copia de fotos
    db.commit()

    fotos = _copiar_fotos_cliente(db, plan_id, conv["id"])
    db.commit()
    return {"ok": True, "plan_id": plan_id, "nuevo": nuevo, "reasignado": reasignado,
            "asignado_a": nombre_destino, **fotos}


def _json(valor) -> str:
    return json.dumps(valor or {}, ensure_ascii=False)


@router.post("/planes/{plan_id}/actualizar-fotos")
def actualizar_fotos(plan_id: int, db: Session = Depends(get_db), usuario: models.Usuario = Depends(solo_admin)):
    """Si el cliente mandó más fotos después de asignar, se copian al plan."""
    p = _plan(db, plan_id, usuario)
    fotos = _copiar_fotos_cliente(db, plan_id, p["conversacion_id"])
    if fotos["copiadas"]:
        _mensaje_sistema(db, plan_id, usuario.id,
                         f"Se agregaron {fotos['copiadas']} foto(s) nuevas del cliente")
        db.execute(text("""
            UPDATE buzon_planes SET no_leidos_asignado = no_leidos_asignado + 1,
                ultimo_mensaje_at = NOW(), actualizado_at = NOW()
            WHERE id = :id
        """), {"id": plan_id})
    db.commit()
    return {"ok": True, **fotos}


# ------------------------------- listas -------------------------------

@router.get("/por-chat")
def planes_por_chat(db: Session = Depends(get_db), _u=Depends(solo_admin)):
    """Planes abiertos por chat, para mostrar en CHATS WHATSAPP a quién está asignado cada uno."""
    filas = db.execute(text("""
        SELECT p.id, p.conversacion_id, p.no_leidos_admin, a.username, a.nombre_completo
        FROM buzon_planes p JOIN usuarios a ON a.id = p.asignado_a_id
        WHERE p.estado = 'abierto' AND p.conversacion_id IS NOT NULL
    """)).mappings().all()
    return [
        {"plan_id": f["id"], "conversacion_id": f["conversacion_id"],
         "asignado_a": _nombre_usuario(f), "no_leidos": f["no_leidos_admin"]}
        for f in filas
    ]


@router.get("/planes")
def listar_planes(
    estado: str = Query("abierto"),
    usuario_id: Optional[int] = Query(None),
    q: Optional[str] = Query(None),
    db: Session = Depends(get_db),
    usuario: models.Usuario = Depends(get_current_user),
):
    admin = es_admin(usuario)
    condiciones = []
    params: dict = {}
    if estado in ("abierto", "cerrado"):
        condiciones.append("p.estado = :estado")
        params["estado"] = estado
    if not admin:
        condiciones.append("p.asignado_a_id = :yo")
        params["yo"] = usuario.id
    elif usuario_id:
        condiciones.append("p.asignado_a_id = :uid")
        params["uid"] = usuario_id
    if q and q.strip():
        condiciones.append("(p.wa_id LIKE :q OR p.cliente_nombre ILIKE :q OR a.nombre_completo ILIKE :q"
                           " OR a.username ILIKE :q OR p.datos->>'plan' ILIKE :q)")
        params["q"] = f"%{q.strip()}%"
    where = ("WHERE " + " AND ".join(condiciones)) if condiciones else ""
    filas = db.execute(text(f"""
        SELECT p.id, p.conversacion_id, p.wa_id, p.cliente_nombre, p.datos, p.estado,
               p.no_leidos_admin, p.no_leidos_asignado, p.ultimo_mensaje_at, p.creado_at,
               a.username AS asignado_username, a.nombre_completo AS asignado_nombre,
               (SELECT COUNT(*) FROM buzon_planes_fotos f WHERE f.plan_id = p.id) AS fotos,
               u.texto AS ultimo_texto, u.de_admin AS ultimo_de_admin, u.archivo_tipo AS ultimo_archivo
        FROM buzon_planes p
        JOIN usuarios a ON a.id = p.asignado_a_id
        LEFT JOIN LATERAL (
            SELECT texto, de_admin, archivo_tipo FROM buzon_planes_mensajes m
            WHERE m.plan_id = p.id ORDER BY m.id DESC LIMIT 1
        ) u ON TRUE
        {where}
        ORDER BY (CASE WHEN :admin THEN p.no_leidos_admin ELSE p.no_leidos_asignado END > 0) DESC,
                 p.ultimo_mensaje_at DESC
        LIMIT 300
    """), {**params, "admin": admin}).mappings().all()
    return [
        {
            "id": f["id"],
            "conversacion_id": f["conversacion_id"],
            "wa_id": f["wa_id"],
            "cliente": f["cliente_nombre"],
            "plan": (f["datos"] or {}).get("plan"),
            "equipo": (f["datos"] or {}).get("equipo"),
            "estado": f["estado"],
            "asignado_a": _nombre(f, "asignado"),
            "no_leidos": f["no_leidos_admin"] if admin else f["no_leidos_asignado"],
            "fotos": int(f["fotos"] or 0),
            "ultimo_texto": (f["ultimo_texto"] or ("📷 Foto" if f["ultimo_archivo"] else ""))[:160],
            "ultimo_de_admin": f["ultimo_de_admin"],
            "ultimo_at": _iso(f["ultimo_mensaje_at"]),
            "creado_at": _iso(f["creado_at"]),
        }
        for f in filas
    ]


# ------------------------------- detalle -------------------------------

@router.get("/planes/{plan_id}")
def ver_plan(plan_id: int, db: Session = Depends(get_db), usuario: models.Usuario = Depends(get_current_user)):
    p = _plan(db, plan_id, usuario)
    admin = es_admin(usuario)
    # La ficha se toma del chat (por si el cliente completó datos después); si ya no existe, la copia
    datos = p["datos"] or {}
    if p["conversacion_id"]:
        vivo = db.execute(text("SELECT datos FROM bot_conversaciones WHERE id = :id"),
                          {"id": p["conversacion_id"]}).scalar()
        if vivo:
            datos = {**datos, **vivo}
    fotos = db.execute(text("""
        SELECT id, ruta, tipo, recibida_at FROM buzon_planes_fotos WHERE plan_id = :p ORDER BY recibida_at, id
    """), {"p": plan_id}).mappings().all()
    mensajes = db.execute(text("""
        SELECT m.id, m.de_admin, m.sistema, m.texto, m.archivo_ruta, m.archivo_tipo, m.archivo_nombre,
               m.creado_at, u.username AS autor_username, u.nombre_completo AS autor_nombre
        FROM buzon_planes_mensajes m LEFT JOIN usuarios u ON u.id = m.autor_id
        WHERE m.plan_id = :p ORDER BY m.id
    """), {"p": plan_id}).mappings().all()
    urls = _firmar([f["ruta"] for f in fotos] + [m["archivo_ruta"] for m in mensajes if m["archivo_ruta"]])

    campo = "no_leidos_admin" if admin else "no_leidos_asignado"
    db.execute(text(f"UPDATE buzon_planes SET {campo} = 0 WHERE id = :id"), {"id": plan_id})
    db.commit()
    return {
        "id": p["id"],
        "conversacion_id": p["conversacion_id"],
        "wa_id": p["wa_id"],
        "cliente": p["cliente_nombre"],
        "estado": p["estado"],
        "datos": {k: v for k, v in datos.items() if k != "motivo_asesor"},
        "asignado_a_id": p["asignado_a_id"],
        "asignado_a": _nombre(p, "asignado"),
        "asignado_por": _nombre(p, "por"),
        "creado_at": _iso(p["creado_at"]),
        "cerrado_at": _iso(p["cerrado_at"]),
        "soy_admin": admin,
        "fotos": [
            {"id": f["id"], "tipo": f["tipo"], "url": urls.get(f["ruta"]), "recibida_at": _iso(f["recibida_at"])}
            for f in fotos
        ],
        "mensajes": [
            {
                "id": m["id"],
                "de_admin": m["de_admin"],
                "sistema": m["sistema"],
                "texto": m["texto"],
                "autor": (m["autor_nombre"] or "").strip() or m["autor_username"],
                "archivo_url": urls.get(m["archivo_ruta"]) if m["archivo_ruta"] else None,
                "archivo_tipo": m["archivo_tipo"],
                "archivo_nombre": m["archivo_nombre"],
                "fecha": _iso(m["creado_at"]),
            }
            for m in mensajes
        ],
    }


# ------------------------------- contestar -------------------------------

@router.post("/planes/{plan_id}/mensajes", status_code=201)
async def contestar(
    plan_id: int,
    texto: str = Form(""),
    archivo: Optional[UploadFile] = File(None),
    db: Session = Depends(get_db),
    usuario: models.Usuario = Depends(get_current_user),
):
    """Mensaje en el hilo del plan, con foto o PDF opcional. Admin o la persona asignada."""
    p = _plan(db, plan_id, usuario)
    if p["estado"] != "abierto":
        raise HTTPException(status_code=409, detail="Este plan está cerrado. Pide que lo reabran para seguir.")
    texto_msg = (texto or "").strip()
    if len(texto_msg) > TEXTO_MAXIMO:
        raise HTTPException(status_code=400, detail=f"El mensaje es muy largo (máximo {TEXTO_MAXIMO} caracteres)")

    ruta = tipo = nombre = None
    if archivo is not None and archivo.filename:
        contenido = await archivo.read(ARCHIVO_ENTRADA_MAX + 1)
        if not contenido:
            raise HTTPException(status_code=400, detail="El archivo está vacío")
        if len(contenido) > ARCHIVO_ENTRADA_MAX:
            raise HTTPException(status_code=400, detail="El archivo pesa más de 20 MB")
        real = _tipo_real(contenido)
        if real not in TIPOS_ARCHIVO:
            raise HTTPException(status_code=400, detail="Solo se pueden mandar fotos (JPG, PNG o WEBP) o PDF")
        if real == "application/pdf":
            if len(contenido) > ARCHIVO_MAXIMO:
                raise HTTPException(status_code=400, detail="El PDF pesa más de 5 MB")
            datos, tipo, ext = contenido, real, "pdf"
        else:
            datos, tipo, ext = _preparar_foto(contenido)
        nombre = os.path.basename((archivo.filename or "").replace("\\", "/")).strip()[:255] or f"archivo.{ext}"
        ruta = f"{CARPETA}/{plan_id}/{uuid.uuid4().hex}.{ext}"
        try:
            _subir(ruta, datos, tipo)
        except Exception:
            log.exception("[buzon] Falló la subida de %s", ruta)
            raise HTTPException(status_code=502, detail="No se pudo subir el archivo, intenta de nuevo")
    if not texto_msg and not ruta:
        raise HTTPException(status_code=400, detail="Escribe un mensaje o agrega una foto")

    admin = es_admin(usuario)
    otro = "no_leidos_asignado" if admin else "no_leidos_admin"
    try:
        mid = db.execute(text("""
            INSERT INTO buzon_planes_mensajes (plan_id, autor_id, de_admin, texto, archivo_ruta, archivo_tipo, archivo_nombre)
            VALUES (:p, :a, :adm, :t, :r, :tp, :n) RETURNING id
        """), {"p": plan_id, "a": usuario.id, "adm": admin, "t": texto_msg,
               "r": ruta, "tp": tipo, "n": nombre}).scalar()
        db.execute(text(f"""
            UPDATE buzon_planes SET {otro} = {otro} + 1, ultimo_mensaje_at = NOW(), actualizado_at = NOW()
            WHERE id = :id
        """), {"id": plan_id})
        db.commit()
    except Exception:
        db.rollback()
        if ruta:
            _borrar([ruta])  # sin mensaje no debe quedar el archivo huérfano
        raise
    return {"ok": True, "id": mid}


# ------------------------------- cerrar / reabrir -------------------------------

@router.post("/planes/{plan_id}/cerrar")
def cerrar(plan_id: int, db: Session = Depends(get_db), usuario: models.Usuario = Depends(solo_admin)):
    p = _plan(db, plan_id, usuario)
    if p["estado"] == "cerrado":
        return {"ok": True, "estado": "cerrado"}
    db.execute(text("""
        UPDATE buzon_planes SET estado = 'cerrado', cerrado_at = NOW(), cerrado_por_id = :u,
            no_leidos_admin = 0, actualizado_at = NOW()
        WHERE id = :id
    """), {"u": usuario.id, "id": plan_id})
    _mensaje_sistema(db, plan_id, usuario.id, "Plan cerrado")
    db.commit()
    return {"ok": True, "estado": "cerrado"}


@router.post("/planes/{plan_id}/reabrir")
def reabrir(plan_id: int, db: Session = Depends(get_db), usuario: models.Usuario = Depends(solo_admin)):
    p = _plan(db, plan_id, usuario)
    if p["estado"] == "abierto":
        return {"ok": True, "estado": "abierto"}
    if p["conversacion_id"]:
        otro = db.execute(text("""
            SELECT 1 FROM buzon_planes WHERE conversacion_id = :c AND estado = 'abierto' AND id <> :id
        """), {"c": p["conversacion_id"], "id": plan_id}).first()
        if otro:
            raise HTTPException(status_code=409, detail="Este chat ya tiene otro plan abierto")
    db.execute(text("""
        UPDATE buzon_planes SET estado = 'abierto', cerrado_at = NULL, cerrado_por_id = NULL,
            no_leidos_asignado = no_leidos_asignado + 1, actualizado_at = NOW(), ultimo_mensaje_at = NOW()
        WHERE id = :id
    """), {"id": plan_id})
    _mensaje_sistema(db, plan_id, usuario.id, "Plan reabierto")
    db.commit()
    return {"ok": True, "estado": "abierto"}
