"""Bot de ventas por WhatsApp (numero 449 102 7916, Meta Cloud API).

- GET  /bot-whatsapp/webhook  -> verificacion del webhook (Meta).
- POST /bot-whatsapp/webhook  -> mensajes entrantes y estados de envio.

Solo atiende el numero cuyo phone_number_id esta en BOT_WA_PHONE_NUMBER_ID.
Cualquier otro numero (por ejemplo el de reportes) se ignora.

Tablas (creadas a mano en Supabase, NO son modelos SQLAlchemy para no
pasar por create_all): bot_conversaciones, bot_mensajes, bot_config.

Variables de entorno (Render):
  BOT_WA_TOKEN            token permanente del usuario del sistema ATOBotVentas
  BOT_WA_PHONE_NUMBER_ID  identificador del 449 102 7916 (1493497883841826)
  BOT_WA_VERIFY_TOKEN     texto que se escribe tambien en Meta al configurar el webhook
  BOT_WA_APP_SECRET       clave secreta de la app (para validar la firma de Meta)
  BOT_ANTHROPIC_API_KEY   clave "ATO Bot Ventas" (si falta, usa ANTHROPIC_API_KEY)

Aviso al asesor (bot_config):
  aviso_numero      celular personal que recibe el aviso cuando un chat le toca al asesor
                    (10 digitos). Vacio = sin avisos. Ese numero NO se atiende como cliente.
  aviso_ultimo_msg  (lo llena el sistema) ultima vez que ese numero escribio al bot; si fue
                    hace menos de 24 h el aviso va como texto (gratis), si no, con la
                    plantilla aprobada "aviso_chat_pendiente".
"""

import hashlib
import hmac
import json
import logging
import os
import time
from typing import Optional

import anthropic
import requests
from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from sqlalchemy import text

from app.bot_prompt import PROMPT_BASE, TOOL_RESPONDER
from app.database import SessionLocal
from app.whatsapp_archivos import guardar_mensaje as guardar_archivo_mensaje

log = logging.getLogger("uvicorn.error")  # asi los errores salen en el log de Render

ULTIMO_ERROR_ENVIO = {"texto": None}

router = APIRouter()

GRAPH_URL = "https://graph.facebook.com/v22.0"
ESPERA_AGRUPAR_SEG = 8      # espera para juntar varios mensajes seguidos del cliente
MAX_HISTORIAL = 40          # mensajes que se le pasan a Claude
MODELO_DEFAULT = "claude-haiku-4-5"
MAX_LETRAS = 250            # largo que se le pide al modelo
MAX_LETRAS_DURO = 300       # si se pasa de esto se le pide reescribir y, si no, se recorta

IMAGENES_PLANES = {
    "libre_400": "img_libre_400",
    "libre_lineanueva": "img_libre_lineanueva",
    "libre_portabilidad": "img_libre_portabilidad",
}


# --------------------------------------------------------------------------
# Utilidades
# --------------------------------------------------------------------------

def _env(nombre: str) -> str:
    return (os.getenv(nombre) or "").strip()


def _leer_config(db) -> dict:
    filas = db.execute(text("SELECT clave, valor FROM bot_config")).fetchall()
    return {f[0]: f[1] for f in filas}


def _firma_valida(cuerpo: bytes, firma: Optional[str]) -> bool:
    secreto = _env("BOT_WA_APP_SECRET")
    if not secreto:
        # Sin secreto no se puede validar que el mensaje venga de Meta: se rechaza.
        log.error("BOT_WA_APP_SECRET no configurado: se rechazan los mensajes del webhook")
        return False
    if not firma or not firma.startswith("sha256="):
        return False
    esperado = hmac.new(secreto.encode(), cuerpo, hashlib.sha256).hexdigest()
    return hmac.compare_digest(esperado, firma.split("=", 1)[1])


def _texto_de_mensaje(msg: dict) -> Optional[str]:
    """Convierte un mensaje de WhatsApp a texto para el historial.
    Regresa None si no amerita respuesta (reacciones, etc.)."""
    tipo = msg.get("type")
    if tipo == "text":
        texto = (msg.get("text") or {}).get("body", "")
    elif tipo == "image":
        cap = (msg.get("image") or {}).get("caption")
        texto = "[El cliente envió una foto]" + (f" {cap}" if cap else "")
    elif tipo == "document":
        cap = (msg.get("document") or {}).get("caption")
        texto = "[El cliente envió un documento]" + (f" {cap}" if cap else "")
    elif tipo == "audio":
        texto = "[El cliente envió un audio; pídele amable que lo escriba por mensaje]"
    elif tipo == "video":
        texto = "[El cliente envió un video]"
    elif tipo == "sticker":
        texto = "[El cliente envió un sticker]"
    elif tipo == "location":
        loc = msg.get("location") or {}
        texto = f"[El cliente envió su ubicación: {loc.get('name') or ''} {loc.get('address') or ''}]".strip()
    elif tipo == "contacts":
        partes = []
        for c in msg.get("contacts") or []:
            nombre = ((c.get("name") or {}).get("formatted_name") or "").strip()
            tels = ", ".join(t.get("phone") or t.get("wa_id") or "" for t in (c.get("phones") or []) if t)
            partes.append(" ".join(x for x in (nombre, tels) if x))
        texto = "[El cliente envió un contacto: " + ("; ".join(p for p in partes if p) or "sin datos") + "]"
    elif tipo == "button":
        texto = (msg.get("button") or {}).get("text", "")
    elif tipo == "interactive":
        inter = msg.get("interactive") or {}
        texto = (inter.get("button_reply") or inter.get("list_reply") or {}).get("title", "")
    elif tipo == "reaction":
        return None
    else:
        texto = f"[El cliente envió un mensaje de tipo {tipo}]"

    ref = msg.get("referral")
    if ref:
        anuncio = ref.get("headline") or ref.get("body") or ""
        texto = f"[Llegó desde el anuncio: {anuncio[:200]}] " + texto
    return texto


def _media_id(msg: dict) -> Optional[str]:
    tipo = msg.get("type")
    if tipo in ("image", "document", "audio", "video", "sticker"):
        return (msg.get(tipo) or {}).get("id")
    return None


def _enviar(payload: dict) -> Optional[str]:
    """Envia a la API de WhatsApp. Regresa el id del mensaje o None."""
    token = _env("BOT_WA_TOKEN")
    phone_id = _env("BOT_WA_PHONE_NUMBER_ID")
    ULTIMO_ERROR_ENVIO["texto"] = None
    if not token or not phone_id:
        ULTIMO_ERROR_ENVIO["texto"] = "error: faltan BOT_WA_TOKEN o BOT_WA_PHONE_NUMBER_ID"
        log.error("[bot-whatsapp] Faltan BOT_WA_TOKEN o BOT_WA_PHONE_NUMBER_ID")
        return None
    try:
        r = requests.post(
            f"{GRAPH_URL}/{phone_id}/messages",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json={"messaging_product": "whatsapp", **payload},
            timeout=20,
        )
        if r.status_code >= 300:
            ULTIMO_ERROR_ENVIO["texto"] = f"error {r.status_code}: {r.text[:300]}"
            log.error("[bot-whatsapp] Error al enviar WhatsApp %s: %s", r.status_code, r.text[:500])
            return None
        return ((r.json().get("messages") or [{}])[0]).get("id")
    except Exception as e:
        ULTIMO_ERROR_ENVIO["texto"] = f"error: {e}"[:300]
        log.exception("[bot-whatsapp] Excepcion al enviar WhatsApp")
        return None


def enviar_texto(wa_id: str, texto: str) -> Optional[str]:
    return _enviar({"to": wa_id, "type": "text", "text": {"body": texto, "preview_url": False}})


def enviar_imagen(wa_id: str, url: str) -> Optional[str]:
    return _enviar({"to": wa_id, "type": "image", "image": {"link": url}})


def subir_media(contenido: bytes, tipo: str, nombre: str) -> Optional[str]:
    """Sube un archivo a WhatsApp (se guarda alla 30 dias). Regresa su media_id o None."""
    token = _env("BOT_WA_TOKEN")
    phone_id = _env("BOT_WA_PHONE_NUMBER_ID")
    ULTIMO_ERROR_ENVIO["texto"] = None
    if not token or not phone_id:
        ULTIMO_ERROR_ENVIO["texto"] = "error: faltan BOT_WA_TOKEN o BOT_WA_PHONE_NUMBER_ID"
        log.error("[bot-whatsapp] Faltan BOT_WA_TOKEN o BOT_WA_PHONE_NUMBER_ID")
        return None
    try:
        r = requests.post(
            f"{GRAPH_URL}/{phone_id}/media",
            headers={"Authorization": f"Bearer {token}"},
            data={"messaging_product": "whatsapp", "type": tipo},
            files={"file": (nombre, contenido, tipo)},
            timeout=60,
        )
        if r.status_code >= 300:
            ULTIMO_ERROR_ENVIO["texto"] = f"error {r.status_code} al subir la foto: {r.text[:300]}"
            log.error("[bot-whatsapp] Error al subir media %s: %s", r.status_code, r.text[:500])
            return None
        return r.json().get("id")
    except Exception as e:
        ULTIMO_ERROR_ENVIO["texto"] = f"error al subir la foto: {e}"[:300]
        log.exception("[bot-whatsapp] Excepcion al subir media")
        return None


def enviar_imagen_media(wa_id: str, media_id: str, pie: str = "") -> Optional[str]:
    imagen = {"id": media_id}
    if pie:
        imagen["caption"] = pie
    return _enviar({"to": wa_id, "type": "image", "image": imagen})


def enviar_documento_media(wa_id: str, media_id: str, nombre: str, pie: str = "") -> Optional[str]:
    documento = {"id": media_id, "filename": nombre}
    if pie:
        documento["caption"] = pie
    return _enviar({"to": wa_id, "type": "document", "document": documento})


def marcar_leido(wa_message_id: str) -> None:
    _enviar({"status": "read", "message_id": wa_message_id})


# --------------------------------------------------------------------------
# Aviso al celular del asesor
# --------------------------------------------------------------------------

PLANTILLA_AVISO = "aviso_chat_pendiente"
VENTANA_GRATIS_SEG = 23 * 3600          # margen antes de las 24 h de Meta
SILENCIO_AVISO_SEG = 10 * 60            # no repetir aviso del mismo chat antes de 10 min
_ULTIMO_AVISO: dict = {}                # conv_id -> time.time() del ultimo aviso

MOTIVOS_AVISO = {
    "datos_completos": "ya mandó sus datos completos",
    "credito": "pregunta por su crédito o buró",
    "promocion": "pide una promoción especial",
    "precio_o_equipo": "pregunta un precio o equipo que el bot no sabe",
    "caso_especial": "tiene un caso especial",
    "persona": "pide hablar con una persona",
    "fuera_de_zona": "vive fuera de la zona de entrega",
    "entrega": "quiere quedar en día, hora o lugar de entrega",
    "promesa": "el bot dijo que lo atendería una persona",
    "nuevo_mensaje": "te escribió de nuevo",
}


def _diez_digitos(numero: str) -> str:
    solo = "".join(ch for ch in (numero or "") if ch.isdigit())
    return solo[-10:]


def es_numero_aviso(db, wa_id: str) -> bool:
    cfg_num = db.execute(text("SELECT valor FROM bot_config WHERE clave = 'aviso_numero'")).scalar()
    d = _diez_digitos(cfg_num or "")
    return len(d) == 10 and _diez_digitos(wa_id) == d


def _guardar_config(db, clave: str, valor: str) -> None:
    db.execute(
        text("""
            INSERT INTO bot_config (clave, valor, updated_at) VALUES (:k, :v, NOW())
            ON CONFLICT (clave) DO UPDATE SET valor = EXCLUDED.valor, updated_at = NOW()
        """),
        {"k": clave, "v": valor},
    )


def registrar_mensaje_de_aviso(wa_id: str, wa_message_id: Optional[str]) -> None:
    """El asesor escribio al bot desde su celular: abre la ventana de 24 h para avisos gratis."""
    db = SessionLocal()
    try:
        ya_abierta = _ventana_aviso_abierta(_leer_config(db))
        _guardar_config(db, "aviso_ultimo_msg", str(int(time.time())))
        _guardar_config(db, "aviso_wa_id", wa_id)
        db.commit()
    except Exception:
        db.rollback()
        log.exception("[bot-whatsapp] Error al guardar la ventana de avisos")
        return
    finally:
        db.close()
    if wa_message_id:
        marcar_leido(wa_message_id)
    if not ya_abierta:
        enviar_texto(wa_id, "✅ Listo, los avisos de chats pendientes te llegan gratis las próximas 24 horas.")


def _ventana_aviso_abierta(cfg: dict) -> bool:
    try:
        return time.time() - int(cfg.get("aviso_ultimo_msg") or 0) < VENTANA_GRATIS_SEG
    except ValueError:
        return False


def avisar_asesor(conv_id: int, motivo: str) -> None:
    """Manda WhatsApp al celular del asesor. Nunca truena el flujo del bot."""
    try:
        _avisar_asesor(conv_id, motivo)
    except Exception:
        log.exception("[bot-whatsapp] Error al avisar al asesor")


def _avisar_asesor(conv_id: int, motivo: str) -> None:
    ahora = time.time()
    if ahora - _ULTIMO_AVISO.get(conv_id, 0) < SILENCIO_AVISO_SEG:
        return
    db = SessionLocal()
    try:
        cfg = _leer_config(db)
        diez = _diez_digitos(cfg.get("aviso_numero") or "")
        if len(diez) != 10:
            return
        conv = db.execute(
            text("SELECT wa_id, nombre_perfil FROM bot_conversaciones WHERE id = :c"), {"c": conv_id}
        ).mappings().first()
        if not conv:
            return
    finally:
        db.close()

    tel = _diez_digitos(conv["wa_id"])
    tel_fmt = f"{tel[:3]} {tel[3:6]} {tel[6:]}" if len(tel) == 10 else conv["wa_id"]
    nombre = " ".join((conv["nombre_perfil"] or "").split())[:40]
    cliente = f"{nombre} ({tel_fmt})" if nombre else tel_fmt
    texto_motivo = MOTIVOS_AVISO.get(motivo, "necesita asesor")
    destino = cfg.get("aviso_wa_id") or ("52" + diez)
    if _diez_digitos(destino) != diez:
        destino = "52" + diez

    _ULTIMO_AVISO[conv_id] = ahora
    if _ventana_aviso_abierta(cfg):
        wid = enviar_texto(destino, f"🔔 Tienes un chat pendiente en ATO.\nCliente: {cliente}\n"
                                    f"Motivo: {texto_motivo}\nEntra a ATO Sistema → Chats WhatsApp.")
        if wid:
            return
    wid = _enviar({
        "to": destino,
        "type": "template",
        "template": {
            "name": PLANTILLA_AVISO,
            "language": {"code": "es_MX"},
            "components": [{"type": "body", "parameters": [
                {"type": "text", "text": cliente},
                {"type": "text", "text": texto_motivo},
            ]}],
        },
    })
    if not wid:
        log.error("[bot-whatsapp] No se pudo mandar el aviso al asesor: %s", ULTIMO_ERROR_ENVIO["texto"])


def guardar_saliente(db, conv_id: int, wa_message_id: Optional[str], autor: str,
                     tipo: str, texto: str, media_id: Optional[str] = None) -> Optional[int]:
    """Guarda un mensaje que mandamos. Regresa el id de la fila (o None si ya existia)."""
    return db.execute(
        text("""
            INSERT INTO bot_mensajes (conversacion_id, wa_message_id, direccion, autor, tipo, texto, media_id, estado_envio)
            VALUES (:c, :w, 'saliente', :a, :t, :x, :m, :e)
            ON CONFLICT (wa_message_id) DO NOTHING
            RETURNING id
        """),
        {"c": conv_id, "w": wa_message_id, "a": autor, "t": tipo, "x": texto, "m": media_id,
         "e": "enviado" if wa_message_id else (ULTIMO_ERROR_ENVIO["texto"] or "error")},
    ).scalar()


# --------------------------------------------------------------------------
# Claude
# --------------------------------------------------------------------------

def _historial_para_claude(db, conv_id: int) -> list:
    filas = db.execute(
        text("""
            SELECT autor, texto FROM (
                SELECT id, autor, texto FROM bot_mensajes
                WHERE conversacion_id = :c AND texto IS NOT NULL AND texto <> ''
                  AND (direccion = 'entrante' OR estado_envio IS NULL OR estado_envio NOT LIKE 'error%')
                ORDER BY id DESC LIMIT :n
            ) t ORDER BY id ASC
        """),
        {"c": conv_id, "n": MAX_HISTORIAL},
    ).fetchall()

    mensajes: list = []
    for autor, texto in filas:
        rol = "user" if autor == "cliente" else "assistant"
        if mensajes and mensajes[-1]["role"] == rol:
            mensajes[-1]["content"] += "\n" + texto
        else:
            mensajes.append({"role": rol, "content": texto})
    # La conversacion para Claude debe empezar con el cliente.
    while mensajes and mensajes[0]["role"] != "user":
        mensajes.pop(0)
    return mensajes


PAYJOY_MINIMO = 1500   # equipos de menos de $1,500 no entran en PayJoy


def _formas_de_pago(tipo: str, precio) -> str:
    """Telcel: plan, Paguitos, PayJoy (desde $1,500) y contado. Libre: solo contado y PayJoy (desde $1,500)."""
    payjoy = bool(precio) and float(precio) >= PAYJOY_MINIMO
    if tipo == "libre":
        return "contado o PayJoy" if payjoy else "solo contado"
    return "plan, Paguitos, PayJoy o contado" if payjoy else "plan, Paguitos o contado"


def _equipos_en_existencia(db) -> dict:
    """Telefonos disponibles hoy (por IMEI) con precio de contado del sistema, separados en Telcel y libres."""
    try:
        filas = db.execute(text("""
            SELECT e.producto, COUNT(*) AS piezas, MAX(g.precio) AS precio
            FROM equipos_telcel e
            LEFT JOIN inventario_general g ON UPPER(TRIM(g.clave)) = UPPER(TRIM(e.clave))
            WHERE e.estatus IN ('surtido', 'en_bodega')
              AND (UPPER(e.producto) LIKE 'TELEFONO TELCEL%' OR UPPER(e.producto) LIKE 'TELEFONO LIBRE%')
            GROUP BY e.producto
            ORDER BY MAX(g.precio) NULLS LAST, e.producto
        """)).fetchall()
    except Exception:
        db.rollback()
        log.exception("[bot-whatsapp] No se pudo leer el inventario de equipos")
        return {"telcel": "", "libre": ""}
    listas = {"telcel": [], "libre": []}
    for producto, piezas, precio in filas:
        p = producto.upper()
        tipo = "libre" if p.startswith("TELEFONO LIBRE") else "telcel"
        nombre = p.replace("TELEFONO TELCEL", "").replace("TELEFONO LIBRE", "").strip()
        precio_txt = f"${float(precio):,.0f}" if precio else "precio por confirmar"
        listas[tipo].append(f"- {nombre}: contado {precio_txt} ({_formas_de_pago(tipo, precio)})")
    return {k: "\n".join(v) for k, v in listas.items()}


def _prompt_sistema(cfg: dict, paso: int, datos: dict, equipos=None) -> str:
    if isinstance(equipos, str):
        equipos = {"telcel": equipos, "libre": ""}
    equipos = equipos or {"telcel": "", "libre": ""}
    partes = [PROMPT_BASE]
    if cfg.get("ofertas"):
        partes.append("## Ofertas vigentes / promoción (es lo PRIMERO que ofreces; úsalas tal cual, no inventes otras)\n" + cfg["ofertas"])
    if equipos.get("telcel"):
        partes.append(
            "## Otros equipos Telcel en existencia hoy (inventario real de ATO)\n"
            "PRIORIDAD: siempre ofrece primero el equipo de la promoción vigente (sección \"Ofertas vigentes\"). "
            "NO menciones esta lista por tu cuenta. Úsala SOLO si el cliente pide ver otros modelos, pregunta por un modelo en específico, "
            "o dice que el de la promoción no le interesa. Aun así, recuérdale amable la promoción.\n"
            "Si pregunta por un modelo que no está en la lista, di que por ahora no lo tenemos y ofrece la promoción o uno parecido.\n"
            "- Precio de contado: dalo SOLO si el cliente pregunta por contado o por cuánto cuesta el equipo de contado.\n"
            "- En plan: el pago inicial y la mensualidad dependen de la evaluación de Telcel; no des cifras, se las manda el asesor en su cotización.\n"
            "- Colores: no los tenemos en sistema; dile que el asesor le confirma colores disponibles.\n"
            "- Formas de pago: van entre paréntesis en cada equipo. PayJoy solo en equipos desde $1,500.\n"
            "- Si pide equipos por precio (ej. \"menores de 2 mil\"), da solo los que entran, con su precio de contado.\n"
            + equipos["telcel"]
        )
    if equipos.get("libre"):
        partes.append(
            "## Equipos LIBRES en existencia hoy (inventario real de ATO)\n"
            "Úsala SOLO si el cliente pide ver modelos, pregunta por un modelo en específico o por precios. Nunca los ofrezcas por tu cuenta.\n"
            "- Los libres NO entran en plan Telcel ni en Paguitos. Solo de contado, o PayJoy si el equipo cuesta $1,500 o más.\n"
            "- Si el cliente quiere plan, ofrécele un equipo Telcel o la promoción.\n"
            "- PayJoy y contado se hacen en nuestros módulos.\n"
            + equipos["libre"]
        )
    if cfg.get("preguntas_frecuentes"):
        partes.append("## Preguntas frecuentes (responde así)\n" + cfg["preguntas_frecuentes"])
    if cfg.get("reglas_extra"):
        partes.append("## Reglas extra de ATO (tienen prioridad)\n" + cfg["reglas_extra"])
    partes.append(
        "## Ficha actual del cliente\n"
        f"Paso actual: {paso}\n"
        f"Datos que ya dio: {json.dumps(datos, ensure_ascii=False)}"
    )
    partes.append(RECORDATORIO_FINAL)
    return "\n\n".join(partes)


RECORDATORIO_FINAL = (
    "## Recuerda antes de contestar\n"
    f"Un solo mensaje, máximo {MAX_LETRAS} letras y 3 renglones, una sola pregunta al final. "
    "No repitas lo que ya dijiste en la plática."
)


def _recortar(texto: str, limite: int = MAX_LETRAS_DURO) -> str:
    """Ultimo recurso si el modelo se pasa de largo: corta por oraciones y conserva la pregunta final."""
    texto = (texto or "").strip()
    if len(texto) <= limite:
        return texto
    import re
    oraciones = [o.strip() for o in re.split(r"(?<=[.!?])\s+|\n+", texto) if o.strip()]
    pregunta = next((o for o in reversed(oraciones) if o.endswith("?")), "")
    cuerpo = [o for o in oraciones if o != pregunta]
    salida = ""
    for o in cuerpo:
        prueba = (salida + " " + o).strip()
        if len(prueba) + len(pregunta) + 1 > limite:
            break
        salida = prueba
    resultado = (salida + " " + pregunta).strip()
    if not resultado:
        resultado = texto[:limite].rsplit(" ", 1)[0]
    return resultado


def _llamar_claude(cliente, cfg, system, historial):
    resp = cliente.messages.create(
        model=cfg.get("modelo") or MODELO_DEFAULT,
        max_tokens=700,
        system=system,
        tools=[TOOL_RESPONDER],
        tool_choice={"type": "tool", "name": "responder"},
        messages=historial,
    )
    for bloque in resp.content:
        if getattr(bloque, "type", None) == "tool_use" and bloque.name == "responder":
            return bloque.input
    return None


def pedir_respuesta_a_claude(cfg: dict, historial: list, paso: int, datos: dict,
                             equipos=None) -> Optional[dict]:
    api_key = _env("BOT_ANTHROPIC_API_KEY") or _env("ANTHROPIC_API_KEY")
    if not api_key:
        log.error("Falta BOT_ANTHROPIC_API_KEY")
        return None
    cliente = anthropic.Anthropic(api_key=api_key, timeout=60)
    system = _prompt_sistema(cfg, paso, datos, equipos)
    resultado = _llamar_claude(cliente, cfg, system, historial)
    if not resultado:
        return None
    mensajes = [m for m in (resultado.get("mensajes") or []) if m and m.strip()]
    if mensajes and (len(mensajes) > 1 or len(mensajes[0]) > MAX_LETRAS_DURO):
        # Se paso de largo: se le pide una sola vez que lo reescriba mas corto.
        largo = " ".join(mensajes)
        reintento = historial + [
            {"role": "assistant", "content": f"(borrador demasiado largo) {largo}"},
            {"role": "user", "content": (
                f"[Instrucción interna, no la menciones] Tu respuesta tiene {len(largo)} letras. "
                f"Reescríbela en UN solo mensaje de máximo {MAX_LETRAS} letras, con la misma pregunta final.")},
        ]
        try:
            corto = _llamar_claude(cliente, cfg, system, reintento)
        except Exception:
            log.exception("[bot-whatsapp] Fallo el reintento para acortar")
            corto = None
        if corto and corto.get("mensajes"):
            resultado["mensajes"] = corto["mensajes"]
        mensajes = [m for m in (resultado.get("mensajes") or []) if m and m.strip()]
    resultado["mensajes"] = [_recortar(" ".join(mensajes))] if mensajes else []
    return resultado


# --------------------------------------------------------------------------
# Proceso de un mensaje entrante (corre en segundo plano)
# --------------------------------------------------------------------------

# --------------------------------------------------------------------------
# Candado: el bot solo pasa "datos completos" si de verdad estan todos
# --------------------------------------------------------------------------

NOMBRES_FALTANTES = {
    "ine": "la foto de tu INE por ambos lados",
    "correo": "tu correo electrónico",
    "tel_casa": "un teléfono de casa",
    "tel_trabajo": "un teléfono de trabajo",
    "referencia_1": "dos referencias personales con nombre completo y teléfono",
    "referencia_2": "el nombre completo y teléfono de tu segunda referencia",
}


def _tiene_telefono(valor) -> bool:
    return len("".join(ch for ch in str(valor or "") if ch.isdigit())) >= 10


def _tiene_correo(valor) -> bool:
    v = str(valor or "").strip()
    return "@" in v and "." in v.split("@")[-1] and " " not in v


def faltantes_para_cotizacion(datos: dict, fotos: int) -> list:
    """El telefono de casa no se exige: si falta, se usa el celular del cliente (ver _validar_datos_completos)."""
    falta = []
    if max(fotos, int(datos.get("fotos_ine") or 0)) < 2:
        falta.append("ine")
    if not _tiene_correo(datos.get("correo")):
        falta.append("correo")
    if not _tiene_telefono(datos.get("tel_trabajo")):
        falta.append("tel_trabajo")
    r1, r2 = _tiene_telefono(datos.get("referencia_1")), _tiene_telefono(datos.get("referencia_2"))
    if not r1 and not r2:
        falta.append("referencia_1")
    elif not (r1 and r2):
        falta.append("referencia_2")
    return falta


def _mensaje_faltantes(falta: list) -> str:
    partes = [NOMBRES_FALTANTES[f] for f in falta]
    if len(partes) == 1:
        lista = partes[0]
    else:
        lista = ", ".join(partes[:-1]) + " y " + partes[-1]
    return f"¡Gracias! 😊 Para tu cotización solo me falta {lista}. ¿Me lo pasas?"


def _validar_datos_completos(db, conv_id: int, datos: dict, resultado: dict) -> dict:
    """Si el modelo dice datos_completos pero falta algo, no se pasa al asesor y se pide lo que falta."""
    if not (resultado.get("pasar_a_asesor") and resultado.get("motivo") == "datos_completos"):
        return resultado
    nuevos = {k: v for k, v in (resultado.get("datos") or {}).items() if v not in (None, "")}
    juntos = {**(datos or {}), **nuevos}
    fotos = db.execute(
        text("""SELECT COUNT(*) FROM bot_mensajes WHERE conversacion_id = :c
                AND direccion = 'entrante' AND tipo IN ('image', 'document')"""),
        {"c": conv_id},
    ).scalar() or 0
    falta = faltantes_para_cotizacion(juntos, int(fotos))
    if not falta:
        if not _tiene_telefono(juntos.get("tel_casa")):
            # Sin telefono de casa: se usa el celular del cliente (indicacion de Josue).
            wa = db.execute(text("SELECT wa_id FROM bot_conversaciones WHERE id = :c"), {"c": conv_id}).scalar()
            cel = "".join(ch for ch in str(wa or "") if ch.isdigit())[-10:]
            if len(cel) == 10:
                resultado = dict(resultado)
                resultado["datos"] = {**(resultado.get("datos") or {}), "tel_casa": f"{cel} (su celular)"}
        return resultado
    log.info("[bot-whatsapp] Conv %s: el bot quiso pasar datos completos pero falta %s", conv_id, falta)
    corregido = dict(resultado)
    corregido.update({
        "mensajes": [_mensaje_faltantes(falta)],
        "pasar_a_asesor": False,
        "motivo": "ninguno",
        "paso": 4,
        "imagen_planes": "ninguna",
    })
    return corregido


def registrar_entrante(wa_id: str, nombre: Optional[str], msg: dict) -> Optional[int]:
    """Guarda el mensaje. Regresa el id de la fila nueva, o None si ya existia."""
    wa_message_id = msg.get("id")
    texto = _texto_de_mensaje(msg)
    db = SessionLocal()
    try:
        ya = db.execute(text("SELECT 1 FROM bot_mensajes WHERE wa_message_id = :w"),
                        {"w": wa_message_id}).first()
        if ya:
            return None
        conv_id = db.execute(
            text("""
                INSERT INTO bot_conversaciones (wa_id, nombre_perfil, no_leidos)
                VALUES (:wa, :n, 1)
                ON CONFLICT (wa_id) DO UPDATE SET
                    nombre_perfil = COALESCE(EXCLUDED.nombre_perfil, bot_conversaciones.nombre_perfil),
                    no_leidos = bot_conversaciones.no_leidos + 1,
                    -- Un chat cerrado NO regresa al bot: le toca a una persona.
                    -- El bot solo vuelve si alguien pica "Regresar al bot".
                    estado = CASE WHEN bot_conversaciones.estado = 'cerrado' THEN 'asesor'
                                  ELSE bot_conversaciones.estado END,
                    -- Si el cliente vuelve a escribir, el chat sale del archivo
                    archivado = FALSE,
                    archivado_at = NULL,
                    ultimo_mensaje_at = NOW(),
                    updated_at = NOW()
                RETURNING id
            """),
            {"wa": wa_id, "n": nombre},
        ).scalar()
        msg_id = db.execute(
            text("""
                INSERT INTO bot_mensajes (conversacion_id, wa_message_id, direccion, autor, tipo, texto, media_id,
                                          contenido)
                VALUES (:c, :w, 'entrante', 'cliente', :t, :x, :m, CAST(:raw AS jsonb))
                ON CONFLICT (wa_message_id) DO NOTHING
                RETURNING id
            """),
            {"c": conv_id, "w": wa_message_id, "t": msg.get("type") or "text",
             "x": texto, "m": _media_id(msg), "raw": json.dumps(msg, ensure_ascii=False)},
        ).scalar()
        if msg_id and _media_id(msg):
            # Se guarda el archivo ya (Meta lo borra a las ~2 semanas)
            db.commit()
            guardar_archivo_mensaje(msg_id)
        db.commit()
        if texto is None:  # reacciones: se guardan pero no se contestan
            return None
        return msg_id
    except Exception:
        db.rollback()
        log.exception("Error al registrar mensaje entrante")
        return None
    finally:
        db.close()


# --------------------------------------------------------------------------
# Candado: el bot no promete cosas que solo una persona puede cumplir
# --------------------------------------------------------------------------

import re as _re

# Si el bot escribe algo asi, el chat pasa a una persona aunque el modelo no lo marque.
# Frases donde el bot dice que una persona lo va a atender: estan bien solo si de verdad
# se le pasa el chat a una persona.
_DICE_PERSONA = [
    r"\bte (atiende|atender[aá]|contacta|contactar[aá]|marca|marcar[aá]|llama|llamar[aá]|escribe|escribir[aá]) "
    r"(un|una|nuestr[oa]|alguien|el asesor|la asesora|el equipo)\b",
    r"\bte (paso|comunico|canalizo) con\b",
    r"\b(un|una|el|la|nuestr[oa]) (asesor|asesora|compañer[oa]|ejecutiv[oa]) te\b",
]
# Entregas, visitas y citas: el bot nunca las puede prometer (nadie se entera).
_PROMETE_CITA = [
    r"\b(pasamos|pasaremos|vamos|iremos) por (ti|usted)\b",
    r"\bpara ir por (ti|usted)\b",
    r"\b(pasamos|pasaremos|llegamos|llegaremos) (a|hasta) (tu|su) (casa|trabajo|domicilio|direcci[oó]n)",
    r"\b(hoy|mañana) pasamos\b",
    r"\bte (localizamos|buscamos|ubicamos|localizaremos)\b",
    r"\bte (lo|la|los|las) (llevamos|llevaremos|entregamos|entregaremos) (hoy|mañana|el (lunes|martes|mi[eé]rcoles|jueves|viernes|s[aá]bado|domingo))",
    r"\b(nos vemos|te vemos|te esperamos|lo esperamos|la esperamos) (hoy|mañana|el (lunes|martes|mi[eé]rcoles|jueves|viernes|s[aá]bado|domingo))",
    r"\bte (confirmamos|confirmaremos|confirma|confirmar[aá]) (la |el )?(hora|d[ií]a|fecha|zona|entrega)",
]
_PROMESAS = _DICE_PERSONA + _PROMETE_CITA

MENSAJE_PASO_A_PERSONA = "¡Claro! Permíteme un momento, te atiende un asesor de ATO para confirmarte 😊"


def _limpiar_para_revisar(texto: str) -> str:
    t = (texto or "").lower()
    # Esto si lo dice el bot por instruccion (los colores los confirma el asesor con la cotizacion)
    return _re.sub(r"te confirmar?[aá]? (los |el )?colou?r(es)?", "", t)


def promete_cita(texto: str) -> bool:
    t = _limpiar_para_revisar(texto)
    return any(_re.search(p, t) for p in _PROMETE_CITA)


def promete_persona(texto: str) -> bool:
    t = _limpiar_para_revisar(texto)
    return any(_re.search(p, t) for p in _PROMESAS)


def revisar_promesas(resultado: dict) -> dict:
    """Si el bot promete una entrega, visita o cita, no se manda eso: se manda que lo
    atiende un asesor y se le pasa el chat. Si dice que lo atiende una persona, se pasa."""
    texto_bot = " ".join(m for m in (resultado.get("mensajes") or []) if m)
    if promete_cita(texto_bot):
        r = dict(resultado)
        r["mensajes"] = [MENSAJE_PASO_A_PERSONA]
        r["imagen_planes"] = "ninguna"
        if not r.get("pasar_a_asesor"):
            r["pasar_a_asesor"] = True
            r["motivo"] = "entrega"
        return r
    if not resultado.get("pasar_a_asesor") and promete_persona(texto_bot):
        r = dict(resultado)
        r["pasar_a_asesor"] = True
        r["motivo"] = "promesa"
        return r
    return resultado


def _sigue_siendo_del_bot(db, conv_id: int, msg_id: int) -> bool:
    """Se revisa otra vez justo antes de mandar: mientras Claude pensaba, alguien pudo
    tomar o cerrar el chat, contestarle al cliente, o el cliente pudo escribir otra vez."""
    fila = db.execute(
        text("""
            SELECT c.estado,
                   (SELECT MAX(id) FROM bot_mensajes m
                     WHERE m.conversacion_id = c.id AND m.direccion = 'entrante') AS ultimo_entrante,
                   (SELECT MAX(id) FROM bot_mensajes m
                     WHERE m.conversacion_id = c.id AND m.direccion = 'saliente') AS ultimo_saliente
            FROM bot_conversaciones c WHERE c.id = :c
        """),
        {"c": conv_id},
    ).mappings().first()
    if not fila or fila["estado"] != "bot":
        return False
    if fila["ultimo_entrante"] != msg_id:
        return False
    if fila["ultimo_saliente"] and fila["ultimo_saliente"] > msg_id:
        return False
    return True


def responder_si_toca(msg_id: int, wa_message_id: str) -> None:
    # Espera unos segundos por si el cliente manda varios mensajes seguidos;
    # solo contesta el ultimo.
    time.sleep(ESPERA_AGRUPAR_SEG)
    db = SessionLocal()
    try:
        fila = db.execute(
            text("""
                SELECT c.id, c.wa_id, c.estado, c.paso, c.datos,
                       (SELECT MAX(id) FROM bot_mensajes m
                         WHERE m.conversacion_id = c.id AND m.direccion = 'entrante') AS ultimo_entrante,
                       (SELECT MAX(id) FROM bot_mensajes m
                         WHERE m.conversacion_id = c.id AND m.direccion = 'saliente') AS ultimo_saliente
                FROM bot_conversaciones c
                JOIN bot_mensajes m0 ON m0.conversacion_id = c.id AND m0.id = :mid
            """),
            {"mid": msg_id},
        ).mappings().first()
        if not fila:
            return
        if fila["ultimo_entrante"] != msg_id:
            return  # llego otro mensaje despues; ese se encarga
        if fila["ultimo_saliente"] and fila["ultimo_saliente"] > msg_id:
            return  # alguien ya contesto (asesor)
        if fila["estado"] != "bot":
            return

        cfg = _leer_config(db)
        if (cfg.get("bot_activo") or "").strip().lower() != "true":
            return

        conv_id = fila["id"]
        wa_id = fila["wa_id"]
        datos = fila["datos"] or {}
        historial = _historial_para_claude(db, conv_id)
        if not historial:
            return

        equipos = _equipos_en_existencia(db)
        resultado = pedir_respuesta_a_claude(cfg, historial, fila["paso"], datos, equipos)
        if not resultado:
            return
        resultado = _validar_datos_completos(db, conv_id, datos, resultado)

        # El bot no puede prometer entregas o citas, ni decir que lo atiende una persona
        # sin que de verdad se le pase el chat.
        revisado = revisar_promesas(resultado)
        if revisado is not resultado:
            log.info("[bot-whatsapp] Conv %s: el bot prometio algo que solo una persona cumple; se pasa el chat", conv_id)
            resultado = revisado

        db.rollback()  # suelta la lectura anterior para ver el estado de este momento
        if not _sigue_siendo_del_bot(db, conv_id, msg_id):
            log.info("[bot-whatsapp] Conv %s: una persona tomo el chat mientras el bot pensaba; no se manda", conv_id)
            return

        marcar_leido(wa_message_id)

        mensajes = [m for m in (resultado.get("mensajes") or []) if m and m.strip()][:2]
        for i, texto_msg in enumerate(mensajes):
            wid = enviar_texto(wa_id, texto_msg.strip())
            guardar_saliente(db, conv_id, wid, "bot", "text", texto_msg.strip())
            if i == 0:
                img = resultado.get("imagen_planes") or "ninguna"
                url = cfg.get(IMAGENES_PLANES.get(img, ""), "") if img != "ninguna" else ""
                if url:
                    wid_img = enviar_imagen(wa_id, url)
                    guardar_saliente(db, conv_id, wid_img, "bot", "image", f"[Imagen de planes: {img}]")

        nuevos = {k: v for k, v in (resultado.get("datos") or {}).items() if v not in (None, "")}
        pasar = bool(resultado.get("pasar_a_asesor"))
        motivo = resultado.get("motivo") or "ninguno"
        if pasar:
            nuevos["motivo_asesor"] = motivo
        db.execute(
            text("""
                UPDATE bot_conversaciones SET
                    paso = :paso,
                    datos = datos || CAST(:nuevos AS jsonb),
                    estado = CASE WHEN :pasar OR estado <> 'bot' THEN
                                      CASE WHEN estado = 'cerrado' THEN 'cerrado' ELSE 'asesor' END
                                  ELSE estado END,
                    datos_completos = datos_completos OR :completos,
                    no_leidos = CASE WHEN :pasar THEN no_leidos ELSE 0 END,
                    ultimo_mensaje_at = NOW(),
                    updated_at = NOW()
                WHERE id = :c
            """),
            {"paso": int(resultado.get("paso") or fila["paso"]),
             "nuevos": json.dumps(nuevos, ensure_ascii=False),
             "pasar": pasar,
             "completos": motivo == "datos_completos",
             "c": conv_id},
        )
        db.commit()
        if pasar:
            avisar_asesor(conv_id, motivo)
    except Exception:
        db.rollback()
        log.exception("Error al responder con el bot")
    finally:
        db.close()


def procesar_entrante(wa_id: str, nombre: Optional[str], msg: dict) -> None:
    db = SessionLocal()
    try:
        del_asesor = es_numero_aviso(db, wa_id)
    except Exception:
        log.exception("[bot-whatsapp] Error al revisar el numero de avisos")
        del_asesor = False
    finally:
        db.close()
    if del_asesor:
        registrar_mensaje_de_aviso(wa_id, msg.get("id"))
        return

    msg_id = registrar_entrante(wa_id, nombre, msg)
    if not msg_id:
        return
    db = SessionLocal()
    try:
        conv = db.execute(
            text("""SELECT c.id, c.estado FROM bot_conversaciones c
                    JOIN bot_mensajes m ON m.conversacion_id = c.id WHERE m.id = :m"""),
            {"m": msg_id},
        ).mappings().first()
    finally:
        db.close()
    if conv and conv["estado"] == "asesor":
        avisar_asesor(conv["id"], "nuevo_mensaje")
        return
    responder_si_toca(msg_id, msg.get("id"))


def actualizar_estado(status: dict) -> None:
    db = SessionLocal()
    try:
        db.execute(
            text("UPDATE bot_mensajes SET estado_envio = :e WHERE wa_message_id = :w"),
            {"e": status.get("status"), "w": status.get("id")},
        )
        db.commit()
    except Exception:
        db.rollback()
        log.exception("Error al actualizar estado de envio")
    finally:
        db.close()


# --------------------------------------------------------------------------
# Rutas
# --------------------------------------------------------------------------

@router.get("/webhook")
def verificar_webhook(
    hub_mode: str = Query(None, alias="hub.mode"),
    hub_verify_token: str = Query(None, alias="hub.verify_token"),
    hub_challenge: str = Query(None, alias="hub.challenge"),
):
    esperado = _env("BOT_WA_VERIFY_TOKEN")
    if hub_mode == "subscribe" and esperado and hub_verify_token == esperado:
        return PlainTextResponse(hub_challenge or "")
    raise HTTPException(status_code=403, detail="Token de verificación incorrecto")


@router.post("/webhook")
async def recibir_webhook(request: Request, background: BackgroundTasks):
    cuerpo = await request.body()
    if not _firma_valida(cuerpo, request.headers.get("X-Hub-Signature-256")):
        raise HTTPException(status_code=403, detail="Firma inválida")
    try:
        data = json.loads(cuerpo or b"{}")
    except ValueError:
        return {"ok": True}

    phone_id_bot = _env("BOT_WA_PHONE_NUMBER_ID")
    for entry in data.get("entry") or []:
        for change in entry.get("changes") or []:
            value = change.get("value") or {}
            if (value.get("metadata") or {}).get("phone_number_id") != phone_id_bot:
                continue  # otro numero (p. ej. reportes): no es del bot
            nombres = {
                c.get("wa_id"): (c.get("profile") or {}).get("name")
                for c in value.get("contacts") or []
            }
            for msg in value.get("messages") or []:
                wa_id = msg.get("from")
                if wa_id:
                    background.add_task(procesar_entrante, wa_id, nombres.get(wa_id), msg)
            for st in value.get("statuses") or []:
                background.add_task(actualizar_estado, st)

    # Meta necesita un 200 rapido; el trabajo sigue en segundo plano.
    return {"ok": True}
