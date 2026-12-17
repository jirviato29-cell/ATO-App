"""Archivos que llegan (o se mandan) por el bot de WhatsApp: se guardan para siempre.

Meta solo guarda las fotos, audios y documentos de los clientes unas dos semanas.
Por eso, en cuanto llega un mensaje con archivo, el servidor lo baja de Meta y lo
guarda en el bucket PRIVADO "whatsapp-archivos" de Supabase Storage
(migrations/006_bot_archivos.sql). En bot_mensajes queda la ruta, el tipo y el tamaño.

- guardar_mensaje(id)      baja de Meta y guarda el archivo de un mensaje (si falta).
- guardar_bytes(id, ...)   guarda un archivo que ya tenemos (fotos que manda el asesor).
- archivo_de_media(mid)    regresa (bytes, tipo) desde Storage, o lo rescata de Meta.
- iniciar_rescate()        hilo de fondo: al arrancar intenta guardar todo lo pendiente
                           y luego cada 15 min reintenta lo que haya fallado.

Solo el servidor (service_role) entra al bucket. La pantalla lo pide a
GET /bot-whatsapp/admin/media/{media_id}, que sigue siendo solo para admin.
"""

import logging
import mimetypes
import os
import threading
import time
from typing import Optional, Tuple

import requests
from sqlalchemy import text

from app.database import SessionLocal

log = logging.getLogger("uvicorn.error")

BUCKET = "whatsapp-archivos"
CARPETA = "chats"
GRAPH_URL = "https://graph.facebook.com/v22.0"
TAMANO_MAXIMO = 50 * 1024 * 1024   # límite del bucket
INTENTOS_MAXIMOS = 5
ESPERA_INICIAL_SEG = 40            # deja arrancar el servidor antes del rescate
CADA_SEG = 15 * 60

EXTENSIONES = {
    "image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif",
    "image/heic": "heic", "image/heif": "heif",
    "audio/ogg": "ogg", "audio/mpeg": "mp3", "audio/mp4": "m4a", "audio/aac": "aac", "audio/amr": "amr",
    "video/mp4": "mp4", "video/3gpp": "3gp",
    "application/pdf": "pdf",
    "application/msword": "doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/vnd.ms-excel": "xls",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
    "text/plain": "txt",
}

_candado_rescate = threading.Lock()
_hilo_iniciado = {"si": False}


class Caducado(Exception):
    """Meta ya borró el archivo."""


def _env(nombre: str) -> str:
    return (os.getenv(nombre) or "").strip()


def _bucket():
    from supabase import create_client

    url, key = _env("SUPABASE_URL"), _env("SUPABASE_SERVICE_ROLE_KEY")
    if not url or not key:
        raise RuntimeError("SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY no configurados")
    return create_client(url, key).storage.from_(BUCKET)


def _tipo_limpio(tipo: Optional[str]) -> str:
    return (tipo or "").split(";")[0].strip().lower() or "application/octet-stream"


def _extension(tipo: str, nombre: Optional[str]) -> str:
    if tipo in EXTENSIONES:
        return EXTENSIONES[tipo]
    if nombre and "." in nombre:
        ext = nombre.rsplit(".", 1)[1].lower()
        if ext.isalnum() and len(ext) <= 5:
            return ext
    adivina = mimetypes.guess_extension(tipo) or ""
    return adivina.lstrip(".") or "bin"


def bajar_de_meta(media_id: str) -> Tuple[bytes, str]:
    """(bytes, content-type). Lanza Caducado si Meta ya no lo tiene, RuntimeError si otra cosa falla."""
    token = _env("BOT_WA_TOKEN")
    if not token:
        raise RuntimeError("Falta BOT_WA_TOKEN")
    h = {"Authorization": f"Bearer {token}"}
    try:
        info = requests.get(f"{GRAPH_URL}/{media_id}", headers=h, timeout=20)
    except requests.RequestException as e:
        raise RuntimeError(f"sin conexión con Meta: {e}"[:200])
    if info.status_code in (400, 404, 410):
        raise Caducado()
    if info.status_code >= 300:
        raise RuntimeError(f"Meta respondió {info.status_code}")
    url = (info.json() or {}).get("url")
    if not url:
        raise Caducado()
    try:
        archivo = requests.get(url, headers=h, timeout=60)
    except requests.RequestException as e:
        raise RuntimeError(f"no se pudo descargar: {e}"[:200])
    if archivo.status_code in (400, 404, 410):
        raise Caducado()
    if archivo.status_code >= 300:
        raise RuntimeError(f"descarga respondió {archivo.status_code}")
    return archivo.content, _tipo_limpio(archivo.headers.get("Content-Type") or info.json().get("mime_type"))


def _ruta(conv_id: int, msg_id: int, media_id: Optional[str], tipo: str, nombre: Optional[str]) -> str:
    sufijo = f"-{media_id}" if media_id else ""
    return f"{CARPETA}/{conv_id}/{msg_id}{sufijo}.{_extension(tipo, nombre)}"


def _subir(ruta: str, contenido: bytes, tipo: str) -> None:
    # upsert: si dos procesos guardan el mismo archivo, la ruta es la misma y no se duplica
    _bucket().upload(path=ruta, file=contenido, file_options={"content-type": tipo, "upsert": "true"})


def _marcar_guardado(db, msg_id: int, ruta: str, tipo: str, tamano: int) -> None:
    db.execute(text("""
        UPDATE bot_mensajes SET archivo_ruta = :r, archivo_tipo = :t, archivo_bytes = :b,
               archivo_guardado_at = NOW(), archivo_error = NULL
        WHERE id = :id
    """), {"r": ruta, "t": tipo, "b": tamano, "id": msg_id})


def _marcar_error(db, msg_id: int, error: str) -> None:
    db.execute(text("""
        UPDATE bot_mensajes SET archivo_error = :e, archivo_intentos = archivo_intentos + 1
        WHERE id = :id
    """), {"e": error[:300], "id": msg_id})


def _nombre_documento(contenido) -> Optional[str]:
    if isinstance(contenido, dict):
        return ((contenido.get("document") or {}).get("filename") or None)
    return None


def guardar_mensaje(msg_id: int) -> str:
    """Guarda el archivo de un mensaje. Regresa 'guardado', 'ya_estaba', 'caducado', 'error' o 'sin_archivo'."""
    db = SessionLocal()
    try:
        fila = db.execute(text("""
            SELECT id, conversacion_id, media_id, tipo, archivo_ruta, contenido
            FROM bot_mensajes WHERE id = :id
        """), {"id": msg_id}).mappings().first()
        if not fila or not fila["media_id"]:
            return "sin_archivo"
        if fila["archivo_ruta"]:
            return "ya_estaba"
        try:
            contenido, tipo = bajar_de_meta(fila["media_id"])
        except Caducado:
            _marcar_error(db, msg_id, "caducado")
            db.commit()
            return "caducado"
        except Exception as e:
            _marcar_error(db, msg_id, str(e) or "error")
            db.commit()
            log.warning("[wa-archivos] No se pudo bajar el archivo del mensaje %s: %s", msg_id, e)
            return "error"
        if len(contenido) > TAMANO_MAXIMO:
            _marcar_error(db, msg_id, "pesa más de 50 MB")
            db.commit()
            return "error"
        nombre = _nombre_documento(fila["contenido"])
        ruta = _ruta(fila["conversacion_id"], msg_id, fila["media_id"], tipo, nombre)
        try:
            _subir(ruta, contenido, tipo)
        except Exception as e:
            _marcar_error(db, msg_id, f"Storage: {e}")
            db.commit()
            log.exception("[wa-archivos] Falló la subida de %s", ruta)
            return "error"
        _marcar_guardado(db, msg_id, ruta, tipo, len(contenido))
        if nombre:
            db.execute(text("UPDATE bot_mensajes SET archivo_nombre = :n WHERE id = :id"),
                       {"n": nombre[:200], "id": msg_id})
        db.commit()
        return "guardado"
    except Exception:
        db.rollback()
        log.exception("[wa-archivos] Error al guardar el archivo del mensaje %s", msg_id)
        return "error"
    finally:
        db.close()


def guardar_bytes(msg_id: Optional[int], contenido: bytes, tipo: str, nombre: Optional[str] = None) -> str:
    """Guarda un archivo que ya tenemos en mano (p. ej. la foto o el PDF que mandó el asesor)."""
    if not msg_id or not contenido:
        return "sin_archivo"
    tipo = _tipo_limpio(tipo)
    db = SessionLocal()
    try:
        fila = db.execute(text("SELECT conversacion_id, media_id FROM bot_mensajes WHERE id = :id"),
                          {"id": msg_id}).mappings().first()
        if not fila:
            return "sin_archivo"
        ruta = _ruta(fila["conversacion_id"], msg_id, fila["media_id"], tipo, nombre)
        try:
            _subir(ruta, contenido, tipo)
        except Exception as e:
            _marcar_error(db, msg_id, f"Storage: {e}")
            db.commit()
            log.exception("[wa-archivos] Falló la subida de %s", ruta)
            return "error"
        _marcar_guardado(db, msg_id, ruta, tipo, len(contenido))
        if nombre:
            db.execute(text("UPDATE bot_mensajes SET archivo_nombre = :n WHERE id = :id"),
                       {"n": nombre[:200], "id": msg_id})
        db.commit()
        return "guardado"
    except Exception:
        db.rollback()
        log.exception("[wa-archivos] Error al guardar bytes del mensaje %s", msg_id)
        return "error"
    finally:
        db.close()


def leer_guardado(ruta: str) -> bytes:
    return _bucket().download(ruta)


def archivo_de_media(media_id: str) -> Optional[Tuple[bytes, str, Optional[str]]]:
    """(bytes, tipo, nombre) de un archivo del chat. Primero de Storage; si aún no se
    guardó, lo intenta rescatar de Meta en ese momento. None si no existe ese media_id.
    Lanza Caducado si Meta ya lo borró y nunca se guardó."""
    db = SessionLocal()
    try:
        fila = db.execute(text("""
            SELECT id, archivo_ruta, archivo_tipo, archivo_nombre FROM bot_mensajes
            WHERE media_id = :m ORDER BY (archivo_ruta IS NOT NULL) DESC, id ASC LIMIT 1
        """), {"m": media_id}).mappings().first()
    finally:
        db.close()
    if not fila:
        return None
    if not fila["archivo_ruta"]:
        resultado = guardar_mensaje(fila["id"])
        if resultado == "caducado":
            raise Caducado()
        if resultado not in ("guardado", "ya_estaba"):
            raise RuntimeError("no se pudo guardar")
        return archivo_de_media(media_id)
    contenido = leer_guardado(fila["archivo_ruta"])
    return contenido, fila["archivo_tipo"] or "application/octet-stream", fila["archivo_nombre"]


def rescatar_pendientes(solo_reintentos: bool = False, limite: int = 2000) -> dict:
    """Intenta guardar los archivos que todavía no están en Storage."""
    if not _candado_rescate.acquire(blocking=False):
        return {"ocupado": True}
    try:
        db = SessionLocal()
        try:
            filtro = ("AND archivo_intentos < :max AND COALESCE(archivo_error, '') <> 'caducado'"
                      if solo_reintentos else "AND COALESCE(archivo_error, '') <> 'caducado'")
            ids = [r[0] for r in db.execute(text(f"""
                SELECT id FROM bot_mensajes
                WHERE media_id IS NOT NULL AND archivo_ruta IS NULL {filtro}
                ORDER BY id DESC LIMIT :lim
            """), {"max": INTENTOS_MAXIMOS, "lim": limite}).fetchall()]
        finally:
            db.close()
        cuenta = {"guardado": 0, "ya_estaba": 0, "caducado": 0, "error": 0, "sin_archivo": 0}
        for mid in ids:
            cuenta[guardar_mensaje(mid)] += 1
        if ids:
            log.info("[wa-archivos] Rescate de archivos: %s", cuenta)
        return cuenta
    finally:
        _candado_rescate.release()


def resumen() -> dict:
    db = SessionLocal()
    try:
        f = db.execute(text("""
            SELECT COUNT(*) FILTER (WHERE archivo_ruta IS NOT NULL) AS guardados,
                   COUNT(*) FILTER (WHERE archivo_ruta IS NULL AND archivo_error = 'caducado') AS perdidos,
                   COUNT(*) FILTER (WHERE archivo_ruta IS NULL AND COALESCE(archivo_error, '') <> 'caducado') AS pendientes
            FROM bot_mensajes WHERE media_id IS NOT NULL
        """)).mappings().first()
        return dict(f)
    finally:
        db.close()


def _trabajo_de_fondo() -> None:
    time.sleep(ESPERA_INICIAL_SEG)
    try:
        rescatar_pendientes()
    except Exception:
        log.exception("[wa-archivos] Falló el rescate inicial")
    while True:
        time.sleep(CADA_SEG)
        try:
            rescatar_pendientes(solo_reintentos=True)
        except Exception:
            log.exception("[wa-archivos] Falló el reintento de archivos")


def iniciar_rescate() -> None:
    if _hilo_iniciado["si"] or _env("WA_ARCHIVOS_RESCATE") == "0":
        return
    _hilo_iniciado["si"] = True
    threading.Thread(target=_trabajo_de_fondo, name="wa-archivos", daemon=True).start()
