"""Pantalla "CHATS WHATSAPP" (solo admin): ver las platicas del bot, contestar como
asesor, regresar el chat al bot o cerrarlo, y editar la configuracion del bot.

Prefijo: /bot-whatsapp/admin
Tablas: bot_conversaciones, bot_mensajes, bot_config (creadas a mano en Supabase).
"""

import io
from datetime import datetime, timedelta, timezone
from typing import Optional

import requests
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Response, UploadFile
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.orm import Session

from app import models
from app.database import get_db
from app.routers.bot_whatsapp import (
    GRAPH_URL, ULTIMO_ERROR_ENVIO, _env, enviar_documento_media, enviar_imagen_media, enviar_texto,
    guardar_saliente, subir_media,
)
from app.utilidades import verificar_rol_requerido
from app import whatsapp_archivos

router = APIRouter()
solo_admin = verificar_rol_requerido(models.RolEnum.admin)

VENTANA_HORAS = 24          # Meta solo deja escribir libre dentro de 24 h del ultimo mensaje del cliente
TEXTO_MAXIMO = 4000
PIE_MAXIMO = 1024           # WhatsApp corta el texto de una foto en 1024 letras
FOTO_ENTRADA_MAX = 20 * 1024 * 1024   # lo que aceptamos de la pantalla
FOTO_WA_MAX = 5 * 1024 * 1024         # lo maximo que WhatsApp acepta por foto
FOTO_LADO_MAX = 2560
TEXTO_SOLO_FOTO = "📷 Foto"
PDF_MAX = 50 * 1024 * 1024            # lo que cabe en nuestro Storage (WhatsApp acepta hasta 100 MB)
NOMBRE_PDF_MAXIMO = 120
ESTADOS = ("bot", "asesor", "cerrado")
# Seguimiento del tramite (lo pone el equipo a mano). Clave -> texto en pantalla.
SEGUIMIENTOS = {
    "revisando": "Revisando",
    "pendiente": "Pendiente",
    "cotizando": "Haciendo cotización",
    "rechazado_buro": "Rechazado por buró",
    "cancelado": "Cancelado",
}
# El bot escribio despues del primer mensaje de una persona (asesor) en ese chat.
BOT_TRAS_PERSONA = """EXISTS (
    SELECT 1 FROM bot_mensajes b
    WHERE b.conversacion_id = c.id AND b.autor = 'bot'
      AND b.id > (SELECT MIN(a.id) FROM bot_mensajes a
                  WHERE a.conversacion_id = c.id AND a.autor = 'asesor')
)"""
NOMBRE_MAXIMO = 40
NOTA_MAXIMA = 500
CLAVES_EDITABLES = (
    "bot_activo", "ofertas", "preguntas_frecuentes", "reglas_extra",
    "img_libre_400", "img_libre_lineanueva", "img_libre_portabilidad",
)


def _iso(dt) -> Optional[str]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def _ventana_abierta(ultimo_entrante) -> bool:
    if ultimo_entrante is None:
        return False
    if ultimo_entrante.tzinfo is None:
        ultimo_entrante = ultimo_entrante.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - ultimo_entrante < timedelta(hours=VENTANA_HORAS)


# --------------------------------------------------------------------------
# Lista y resumen
# --------------------------------------------------------------------------

@router.get("/resumen")
def resumen(db: Session = Depends(get_db), _u=Depends(solo_admin)):
    fila = db.execute(text("""
        SELECT
          COUNT(*) FILTER (WHERE estado = 'asesor')                   AS con_asesor,
          COUNT(*) FILTER (WHERE estado = 'asesor' AND no_leidos > 0) AS pendientes,
          COALESCE(SUM(no_leidos) FILTER (WHERE estado = 'asesor'), 0) AS no_leidos,
          (SELECT valor FROM bot_config WHERE clave = 'bot_activo')   AS bot_activo
        FROM bot_conversaciones
    """)).mappings().first()
    return {
        "con_asesor": int(fila["con_asesor"] or 0),
        "pendientes": int(fila["pendientes"] or 0),
        "no_leidos": int(fila["no_leidos"] or 0),
        "bot_activo": (fila["bot_activo"] or "").strip().lower() == "true",
    }


@router.get("/conversaciones")
def listar_conversaciones(
    filtro: str = Query("todos"),
    q: Optional[str] = Query(None),
    seguimiento: Optional[str] = Query(None),
    db: Session = Depends(get_db),
    _u=Depends(solo_admin),
):
    condiciones = []
    params: dict = {}
    if filtro in ESTADOS:
        condiciones.append("c.estado = :estado")
        params["estado"] = filtro
    elif filtro == "completos":
        condiciones.append("c.datos_completos")
    elif filtro == "bot_tras_persona":
        # Para revisar: el bot contesto despues de que una persona ya habia escrito en el chat
        condiciones.append(BOT_TRAS_PERSONA)
    if seguimiento == "sin":
        condiciones.append("c.seguimiento IS NULL")
    elif seguimiento in SEGUIMIENTOS:
        condiciones.append("c.seguimiento = :seg")
        params["seg"] = seguimiento
    if q and q.strip():
        condiciones.append("(c.wa_id LIKE :q OR c.nombre_perfil ILIKE :q OR c.asignado_a ILIKE :q)")
        params["q"] = f"%{q.strip()}%"
    where = ("WHERE " + " AND ".join(condiciones)) if condiciones else ""
    filas = db.execute(text(f"""
        SELECT c.id, c.wa_id, c.nombre_perfil, c.estado, c.paso, c.datos_completos,
               c.no_leidos, c.datos->>'motivo_asesor' AS motivo, c.atendido_por,
               c.asignado_a, c.seguimiento, c.seguimiento_nota,
               c.ultimo_mensaje_at, c.archivado, c.archivado_at,
               {BOT_TRAS_PERSONA} AS bot_tras_persona,
               u.texto AS ultimo_texto, u.autor AS ultimo_autor,
               (SELECT MAX(created_at) FROM bot_mensajes e
                 WHERE e.conversacion_id = c.id AND e.direccion = 'entrante') AS ultimo_entrante
        FROM bot_conversaciones c
        LEFT JOIN LATERAL (
            SELECT texto, autor FROM bot_mensajes m
            WHERE m.conversacion_id = c.id ORDER BY m.id DESC LIMIT 1
        ) u ON TRUE
        {where}
        ORDER BY (c.estado = 'asesor' AND c.no_leidos > 0) DESC, c.ultimo_mensaje_at DESC
        LIMIT 300
    """), params).mappings().all()
    return [
        {
            "id": f["id"],
            "wa_id": f["wa_id"],
            "nombre": f["nombre_perfil"],
            "estado": f["estado"],
            "paso": f["paso"],
            "datos_completos": f["datos_completos"],
            "no_leidos": f["no_leidos"],
            "motivo": f["motivo"],
            "atendido_por": f["atendido_por"],
            "asignado_a": f["asignado_a"],
            "seguimiento": f["seguimiento"],
            "seguimiento_nota": f["seguimiento_nota"],
            "ultimo_at": _iso(f["ultimo_mensaje_at"]),
            "ultimo_texto": (f["ultimo_texto"] or "")[:160],
            "ultimo_autor": f["ultimo_autor"],
            "ventana_abierta": _ventana_abierta(f["ultimo_entrante"]),
            "archivado": f["archivado"],
            "archivado_at": _iso(f["archivado_at"]),
            "bot_tras_persona": bool(f["bot_tras_persona"]),
        }
        for f in filas
    ]


# --------------------------------------------------------------------------
# Detalle de una conversacion
# --------------------------------------------------------------------------

def _conversacion(db: Session, conv_id: int):
    c = db.execute(text("""
        SELECT c.*,
               (SELECT MAX(created_at) FROM bot_mensajes e
                 WHERE e.conversacion_id = c.id AND e.direccion = 'entrante') AS ultimo_entrante
        FROM bot_conversaciones c WHERE c.id = :id
    """), {"id": conv_id}).mappings().first()
    if not c:
        raise HTTPException(status_code=404, detail="Conversación no encontrada")
    return c


@router.get("/conversaciones/{conv_id}")
def ver_conversacion(conv_id: int, db: Session = Depends(get_db), _u=Depends(solo_admin)):
    c = _conversacion(db, conv_id)
    mensajes = db.execute(text("""
        SELECT id, direccion, autor, tipo, texto, media_id, estado_envio, created_at,
               archivo_ruta, archivo_tipo, archivo_nombre, archivo_error
        FROM bot_mensajes WHERE conversacion_id = :id ORDER BY id ASC
    """), {"id": conv_id}).mappings().all()
    db.execute(text("UPDATE bot_conversaciones SET no_leidos = 0 WHERE id = :id"), {"id": conv_id})
    db.commit()
    return {
        "id": c["id"],
        "wa_id": c["wa_id"],
        "nombre": c["nombre_perfil"],
        "estado": c["estado"],
        "paso": c["paso"],
        "datos": c["datos"] or {},
        "datos_completos": c["datos_completos"],
        "atendido_por": c["atendido_por"],
        "asignado_a": c["asignado_a"],
        "seguimiento": c["seguimiento"],
        "seguimiento_nota": c["seguimiento_nota"],
        "seguimiento_por": c["seguimiento_por"],
        "seguimiento_at": _iso(c["seguimiento_at"]),
        "ventana_abierta": _ventana_abierta(c["ultimo_entrante"]),
        "mensajes": [
            {
                "id": m["id"],
                "direccion": m["direccion"],
                "autor": m["autor"],
                "tipo": m["tipo"],
                "texto": m["texto"],
                "media_id": m["media_id"],
                # guardado = ya esta en nuestro Storage (no depende de WhatsApp)
                "archivo_guardado": bool(m["archivo_ruta"]),
                "archivo_perdido": (not m["archivo_ruta"]) and m["archivo_error"] == "caducado",
                "archivo_tipo": m["archivo_tipo"],
                "archivo_nombre": m["archivo_nombre"],
                "estado_envio": m["estado_envio"],
                "fecha": _iso(m["created_at"]),
            }
            for m in mensajes
        ],
    }


class Respuesta(BaseModel):
    texto: str


@router.post("/conversaciones/{conv_id}/responder")
def responder(
    conv_id: int,
    body: Respuesta,
    db: Session = Depends(get_db),
    usuario: models.Usuario = Depends(solo_admin),
):
    texto_msg = (body.texto or "").strip()
    if not texto_msg:
        raise HTTPException(status_code=400, detail="Escribe un mensaje")
    if len(texto_msg) > TEXTO_MAXIMO:
        raise HTTPException(status_code=400, detail=f"El mensaje es muy largo (máximo {TEXTO_MAXIMO} caracteres)")
    c = _conversacion(db, conv_id)
    if not _ventana_abierta(c["ultimo_entrante"]):
        raise HTTPException(
            status_code=409,
            detail="Ya pasaron más de 24 horas desde el último mensaje del cliente. "
                   "WhatsApp no deja escribirle hasta que él vuelva a escribir.",
        )
    wid = enviar_texto(c["wa_id"], texto_msg)
    guardar_saliente(db, conv_id, wid, "asesor", "text", texto_msg)
    # Si el asesor contesta, el bot deja de contestar en ese chat
    db.execute(text("""
        UPDATE bot_conversaciones SET
            estado = CASE WHEN estado = 'bot' THEN 'asesor' ELSE estado END,
            atendido_por = :u, no_leidos = 0,
            ultimo_mensaje_at = NOW(), updated_at = NOW()
        WHERE id = :id
    """), {"u": usuario.username, "id": conv_id})
    db.commit()
    if not wid:
        raise HTTPException(status_code=502, detail="WhatsApp no aceptó el mensaje. Revisa el detalle en el chat.")
    return {"ok": True, "wa_message_id": wid}


def _preparar_foto(contenido: bytes) -> tuple:
    """Deja la foto lista para WhatsApp: JPG o PNG de 5 MB o menos, girada bien y sin
    datos ocultos (ubicacion, modelo del celular). Regresa (bytes, tipo, extension)."""
    from PIL import Image, ImageOps, UnidentifiedImageError
    try:
        img = Image.open(io.BytesIO(contenido))
        img.load()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        raise HTTPException(status_code=400, detail="El archivo no es una foto válida (usa JPG, PNG o WEBP)")
    formato = (img.format or "").upper()
    if formato not in ("JPEG", "PNG", "WEBP"):
        raise HTTPException(status_code=400, detail="Solo se pueden mandar fotos JPG, PNG o WEBP")
    img = ImageOps.exif_transpose(img)
    if max(img.size) > FOTO_LADO_MAX:
        img.thumbnail((FOTO_LADO_MAX, FOTO_LADO_MAX))

    # Las capturas de pantalla (PNG) se quedan en PNG para que el texto se lea nitido
    if formato == "PNG":
        salida = io.BytesIO()
        img.save(salida, format="PNG", optimize=True)
        if salida.tell() <= FOTO_WA_MAX:
            return salida.getvalue(), "image/png", "png"

    # Todo lo demas (o un PNG muy pesado) se manda como JPG
    if img.mode in ("RGBA", "LA", "P"):
        fondo = Image.new("RGB", img.size, (255, 255, 255))
        rgba = img.convert("RGBA")
        fondo.paste(rgba, mask=rgba.split()[-1])
        img = fondo
    elif img.mode != "RGB":
        img = img.convert("RGB")
    calidad = 88
    while True:
        salida = io.BytesIO()
        img.save(salida, format="JPEG", quality=calidad, optimize=True)
        if salida.tell() <= FOTO_WA_MAX:
            return salida.getvalue(), "image/jpeg", "jpg"
        if calidad > 60:
            calidad -= 10
        else:
            img.thumbnail((int(max(img.size) * 0.75),) * 2)


@router.post("/conversaciones/{conv_id}/imagen")
async def responder_imagen(
    conv_id: int,
    foto: UploadFile = File(...),
    texto: str = Form(""),
    db: Session = Depends(get_db),
    usuario: models.Usuario = Depends(solo_admin),
):
    """Manda una foto al cliente, con un texto opcional abajo."""
    pie = (texto or "").strip()
    if len(pie) > PIE_MAXIMO:
        raise HTTPException(status_code=400, detail=f"El texto de la foto es muy largo (máximo {PIE_MAXIMO} caracteres)")
    contenido = await foto.read(FOTO_ENTRADA_MAX + 1)
    if not contenido:
        raise HTTPException(status_code=400, detail="La foto está vacía")
    if len(contenido) > FOTO_ENTRADA_MAX:
        raise HTTPException(status_code=400, detail="La foto pesa más de 20 MB")
    c = _conversacion(db, conv_id)
    if not _ventana_abierta(c["ultimo_entrante"]):
        raise HTTPException(
            status_code=409,
            detail="Ya pasaron más de 24 horas desde el último mensaje del cliente. "
                   "WhatsApp no deja escribirle hasta que él vuelva a escribir.",
        )
    datos, tipo, ext = _preparar_foto(contenido)
    media_id = subir_media(datos, tipo, f"foto.{ext}")
    wid = enviar_imagen_media(c["wa_id"], media_id, pie) if media_id else None
    if not media_id and not ULTIMO_ERROR_ENVIO["texto"]:
        ULTIMO_ERROR_ENVIO["texto"] = "error: no se pudo subir la foto"
    fila_id = guardar_saliente(db, conv_id, wid, "asesor", "image", pie or TEXTO_SOLO_FOTO, media_id=media_id)
    db.execute(text("""
        UPDATE bot_conversaciones SET
            estado = CASE WHEN estado = 'bot' THEN 'asesor' ELSE estado END,
            atendido_por = :u, no_leidos = 0,
            ultimo_mensaje_at = NOW(), updated_at = NOW()
        WHERE id = :id
    """), {"u": usuario.username, "id": conv_id})
    db.commit()
    if wid and fila_id:
        whatsapp_archivos.guardar_bytes(fila_id, datos, tipo)   # copia propia: no caduca
    if not wid:
        raise HTTPException(status_code=502, detail="WhatsApp no aceptó la foto. Revisa el detalle en el chat.")
    return {"ok": True, "wa_message_id": wid, "media_id": media_id}


def _nombre_pdf(nombre: Optional[str]) -> str:
    """Nombre con el que le llega el PDF al cliente: sin carpetas ni caracteres raros y con .pdf."""
    base = (nombre or "").replace("\\", "/").rsplit("/", 1)[-1]
    base = "".join(ch for ch in base if ch.isprintable() and ch not in '<>:"|?*').strip()
    if base.lower().endswith(".pdf"):
        base = base[:-4]
    base = base.strip(" .")
    base = (base or "documento")[: NOMBRE_PDF_MAXIMO - 4]
    return f"{base}.pdf"


@router.post("/conversaciones/{conv_id}/documento")
async def responder_documento(
    conv_id: int,
    archivo: UploadFile = File(...),
    texto: str = Form(""),
    db: Session = Depends(get_db),
    usuario: models.Usuario = Depends(solo_admin),
):
    """Manda un PDF al cliente (contrato, cotización...), con un texto opcional."""
    pie = (texto or "").strip()
    if len(pie) > PIE_MAXIMO:
        raise HTTPException(status_code=400, detail=f"El texto del documento es muy largo (máximo {PIE_MAXIMO} caracteres)")
    contenido = await archivo.read(PDF_MAX + 1)
    if not contenido:
        raise HTTPException(status_code=400, detail="El archivo está vacío")
    if len(contenido) > PDF_MAX:
        raise HTTPException(status_code=400, detail="El PDF pesa más de 50 MB")
    if not contenido[:1024].lstrip().startswith(b"%PDF-"):
        raise HTTPException(status_code=400, detail="El archivo no es un PDF válido")
    nombre = _nombre_pdf(archivo.filename)
    c = _conversacion(db, conv_id)
    if not _ventana_abierta(c["ultimo_entrante"]):
        raise HTTPException(
            status_code=409,
            detail="Ya pasaron más de 24 horas desde el último mensaje del cliente. "
                   "WhatsApp no deja escribirle hasta que él vuelva a escribir.",
        )
    tipo = "application/pdf"
    media_id = subir_media(contenido, tipo, nombre)
    wid = enviar_documento_media(c["wa_id"], media_id, nombre, pie) if media_id else None
    if not media_id and not ULTIMO_ERROR_ENVIO["texto"]:
        ULTIMO_ERROR_ENVIO["texto"] = "error: no se pudo subir el PDF"
    fila_id = guardar_saliente(db, conv_id, wid, "asesor", "document", pie or f"📄 {nombre}", media_id=media_id)
    db.execute(text("""
        UPDATE bot_conversaciones SET
            estado = CASE WHEN estado = 'bot' THEN 'asesor' ELSE estado END,
            atendido_por = :u, no_leidos = 0,
            ultimo_mensaje_at = NOW(), updated_at = NOW()
        WHERE id = :id
    """), {"u": usuario.username, "id": conv_id})
    db.commit()
    if wid and fila_id:
        whatsapp_archivos.guardar_bytes(fila_id, contenido, tipo, nombre)   # copia propia: no caduca
    if not wid:
        raise HTTPException(status_code=502, detail="WhatsApp no aceptó el PDF. Revisa el detalle en el chat.")
    return {"ok": True, "wa_message_id": wid, "media_id": media_id, "nombre": nombre}


class CambioEstado(BaseModel):
    estado: str


@router.post("/conversaciones/{conv_id}/estado")
def cambiar_estado(
    conv_id: int,
    body: CambioEstado,
    db: Session = Depends(get_db),
    usuario: models.Usuario = Depends(solo_admin),
):
    if body.estado not in ESTADOS:
        raise HTTPException(status_code=400, detail="Estado no válido")
    _conversacion(db, conv_id)
    db.execute(text("""
        UPDATE bot_conversaciones SET estado = :e, no_leidos = 0,
            atendido_por = CASE WHEN :e = 'asesor' THEN :u ELSE atendido_por END,
            updated_at = NOW()
        WHERE id = :id
    """), {"e": body.estado, "u": usuario.username, "id": conv_id})
    db.commit()
    return {"ok": True, "estado": body.estado}


@router.post("/conversaciones/{conv_id}/archivar")
def archivar(conv_id: int, db: Session = Depends(get_db), _u=Depends(solo_admin)):
    _conversacion(db, conv_id)
    db.execute(text("""
        UPDATE bot_conversaciones SET archivado = TRUE, archivado_at = NOW(), updated_at = NOW()
        WHERE id = :id
    """), {"id": conv_id})
    db.commit()
    return {"ok": True, "archivado": True}


@router.post("/conversaciones/{conv_id}/desarchivar")
def desarchivar(conv_id: int, db: Session = Depends(get_db), _u=Depends(solo_admin)):
    _conversacion(db, conv_id)
    db.execute(text("""
        UPDATE bot_conversaciones SET archivado = FALSE, archivado_at = NULL, updated_at = NOW()
        WHERE id = :id
    """), {"id": conv_id})
    db.commit()
    return {"ok": True, "archivado": False}


# --------------------------------------------------------------------------
# Seguimiento: quien lo atiende, en que va y por que
# --------------------------------------------------------------------------

@router.get("/seguimientos")
def opciones_seguimiento(db: Session = Depends(get_db), _u=Depends(solo_admin)):
    """Lista fija de estados y los nombres que ya se han usado (para sugerirlos)."""
    nombres = db.execute(text("""
        SELECT asignado_a FROM bot_conversaciones
        WHERE asignado_a IS NOT NULL AND asignado_a <> ''
        GROUP BY asignado_a ORDER BY MAX(seguimiento_at) DESC NULLS LAST LIMIT 30
    """)).scalars().all()
    return {
        "estados": [{"valor": k, "etiqueta": v} for k, v in SEGUIMIENTOS.items()],
        "nombres": list(nombres),
    }


class CambioSeguimiento(BaseModel):
    asignado_a: Optional[str] = None
    seguimiento: Optional[str] = None
    nota: Optional[str] = None


def _limpio(valor: Optional[str], maximo: int, campo: str) -> Optional[str]:
    v = (valor or "").strip()
    if len(v) > maximo:
        raise HTTPException(status_code=400, detail=f"{campo}: máximo {maximo} caracteres")
    return v or None


@router.put("/conversaciones/{conv_id}/seguimiento")
def guardar_seguimiento(
    conv_id: int,
    body: CambioSeguimiento,
    db: Session = Depends(get_db),
    usuario: models.Usuario = Depends(solo_admin),
):
    seg = (body.seguimiento or "").strip() or None
    if seg is not None and seg not in SEGUIMIENTOS:
        raise HTTPException(status_code=400, detail="Estado de seguimiento no válido")
    asignado = _limpio(body.asignado_a, NOMBRE_MAXIMO, "Quién atiende")
    nota = _limpio(body.nota, NOTA_MAXIMA, "Nota")
    _conversacion(db, conv_id)
    estado = db.execute(text("""
        UPDATE bot_conversaciones SET
            asignado_a = :a, seguimiento = :s, seguimiento_nota = :n,
            seguimiento_por = :u, seguimiento_at = NOW(), updated_at = NOW(),
            -- Si ya hay alguien que lo atiende, el bot deja de contestar ese chat
            estado = CASE WHEN :a IS NOT NULL AND estado = 'bot' THEN 'asesor' ELSE estado END
        WHERE id = :id
        RETURNING estado
    """), {"a": asignado, "s": seg, "n": nota, "u": usuario.username, "id": conv_id}).scalar()
    db.commit()
    return {"ok": True, "asignado_a": asignado, "seguimiento": seg, "seguimiento_nota": nota, "estado": estado}


# --------------------------------------------------------------------------
# Fotos y documentos que manda el cliente (INE, etc.)
# --------------------------------------------------------------------------

@router.get("/media/{media_id}")
def ver_media(media_id: str, _u=Depends(solo_admin)):
    """Sirve el archivo desde nuestro Storage. Si todavia no se guardo, lo rescata de
    WhatsApp en ese momento y lo guarda. Solo archivos que de verdad llegaron al bot."""
    try:
        archivo = whatsapp_archivos.archivo_de_media(media_id)
    except whatsapp_archivos.Caducado:
        raise HTTPException(status_code=410, detail="WhatsApp borró este archivo antes de que se guardara")
    except Exception:
        raise HTTPException(status_code=502, detail="No se pudo leer el archivo; intenta de nuevo")
    if not archivo:
        raise HTTPException(status_code=404, detail="Archivo no encontrado")
    contenido, tipo, nombre = archivo
    cabeceras = {"Cache-Control": "private, max-age=3600"}
    if nombre:
        seguro = "".join(ch for ch in nombre if ch.isalnum() or ch in "._- ")[:100] or "archivo"
        cabeceras["Content-Disposition"] = f'inline; filename="{seguro}"'
    return Response(content=contenido, media_type=tipo, headers=cabeceras)


@router.get("/archivos/resumen")
def resumen_archivos(_u=Depends(solo_admin)):
    """Cuantos archivos del bot ya estan guardados, cuantos faltan y cuantos se perdieron."""
    return whatsapp_archivos.resumen()


@router.post("/archivos/rescatar")
def rescatar_archivos(_u=Depends(solo_admin)):
    """Intenta guardar ya todos los archivos que faltan (el servidor tambien lo hace solo)."""
    return whatsapp_archivos.rescatar_pendientes()


# --------------------------------------------------------------------------
# Configuracion editable del bot
# --------------------------------------------------------------------------

@router.get("/config")
def leer_config(db: Session = Depends(get_db), _u=Depends(solo_admin)):
    filas = db.execute(text("SELECT clave, valor, updated_at FROM bot_config")).mappings().all()
    datos = {f["clave"]: {"valor": f["valor"], "actualizado": _iso(f["updated_at"])} for f in filas}
    return {clave: datos.get(clave, {"valor": "", "actualizado": None}) for clave in CLAVES_EDITABLES}


class CambioConfig(BaseModel):
    clave: str
    valor: str


@router.put("/config")
def guardar_config(body: CambioConfig, db: Session = Depends(get_db), _u=Depends(solo_admin)):
    if body.clave not in CLAVES_EDITABLES:
        raise HTTPException(status_code=400, detail="Esa configuración no se puede editar aquí")
    valor = body.valor if body.valor is not None else ""
    if body.clave == "bot_activo":
        valor = "true" if valor.strip().lower() == "true" else "false"
    if len(valor) > 20000:
        raise HTTPException(status_code=400, detail="El texto es muy largo")
    db.execute(text("""
        INSERT INTO bot_config (clave, valor, updated_at) VALUES (:c, :v, NOW())
        ON CONFLICT (clave) DO UPDATE SET valor = EXCLUDED.valor, updated_at = NOW()
    """), {"c": body.clave, "v": valor})
    db.commit()
    return {"ok": True}
