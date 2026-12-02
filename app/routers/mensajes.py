"""MENSAJES: avisos automáticos y conversación empleado <-> administración.

Tablas hechas a mano en Supabase (avisos, mensajes); sus modelos viven en BaseManual,
fuera del create_all. Solo entran admin y quien tenga acceso (hoy, el piloto de
Mi Perfil; ver app/avisos.py). La clave del empleado SIEMPRE sale del token.
La bandeja de administración es compartida: lo que lee un admin queda leído para todos.

Canales (tipo WhatsApp): cada empleado tiene un hilo por canal. 'operaciones' lo atiende
administración (los endpoints de siempre usan solo ese canal); 'cadenas' y 'rh' los atiende
el usuario con usuarios.canal_chat igual al canal. Los mensajes pueden llevar una foto o PDF
en el bucket privado mensajes-archivos (se guarda la ruta; se regresa URL firmada de 1 hora).
"""
import logging
import os
import uuid
from datetime import datetime
from typing import List, Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, Query, UploadFile
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import false, func, or_, select, true
from sqlalchemy.orm import Session

from app import avisos as avisos_auto
from app import cubre_por_dia, models, permisos_vacaciones
from app.avisos import clave_de, claves_con_mensajes, es_admin, normalizar, tiene_mensajes
from app.routers.vacaciones import autorizar_si_completa, es_pendiente_con_aprobacion, registrar_respuesta_cubre
from app.config import get_current_user
from app.database import get_db

router = APIRouter()
log = logging.getLogger(__name__)

ZONA_MX = ZoneInfo("America/Mexico_City")

# Canales fijos del chat: clave -> etiqueta que ve el empleado
CANAL_DEFECTO = "operaciones"
CANALES = {
    "operaciones": "Gerente de Operaciones y Comisiones",  # lo atiende rol admin
    "cadenas": "Eli · Gerente de Cadenas",                  # usuarios.canal_chat = 'cadenas'
    "rh": "Evelyn · Recursos Humanos",                      # usuarios.canal_chat = 'rh'
}

# Archivos adjuntos (bucket privado; mismos límites que el bucket)
BUCKET_ARCHIVOS = "mensajes-archivos"
ARCHIVO_MAXIMO = 5 * 1024 * 1024
URL_FIRMADA_SEGUNDOS = 3600
TIPOS_ARCHIVO = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "application/pdf": "pdf",
}

LIMITE_DEFECTO = 30
LIMITE_MAXIMO = 100
TEXTO_MAXIMO = 2000


def usuario_mensajes(
    usuario: models.Usuario = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> models.Usuario:
    if not tiene_mensajes(usuario, db):
        raise HTTPException(status_code=403, detail="MENSAJES todavía no está disponible para tu usuario")
    return usuario


def solo_admin_mensajes(usuario: models.Usuario = Depends(usuario_mensajes)) -> models.Usuario:
    if not es_admin(usuario):
        raise HTTPException(status_code=403, detail="Solo administración")
    return usuario


def canal_que_atiende(usuario: models.Usuario) -> Optional[str]:
    # Solo 'cadenas' o 'rh' (operaciones es de admin); otro valor = no atiende nada
    canal = (getattr(usuario, "canal_chat", None) or "").strip().lower()
    return canal if canal in CANALES and canal != CANAL_DEFECTO else None


def usuario_mensajes_o_atiende(
    usuario: models.Usuario = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> models.Usuario:
    # Quien atiende un canal pasa aunque no esté en el piloto ni en los grupos
    if canal_que_atiende(usuario) or tiene_mensajes(usuario, db):
        return usuario
    raise HTTPException(status_code=403, detail="MENSAJES todavía no está disponible para tu usuario")


def usuario_atiende(usuario: models.Usuario = Depends(get_current_user)) -> models.Usuario:
    if es_admin(usuario) or canal_que_atiende(usuario):
        return usuario
    raise HTTPException(status_code=403, detail="No atiendes ningún canal de mensajes")


def canal_de_atencion(usuario: models.Usuario, canal: Optional[str]) -> str:
    """Admin: operaciones por defecto y puede consultar cualquier canal.
    Quien tiene canal_chat: SOLO el suyo; cualquier otro -> 403. Los demás -> 403."""
    pedido = (canal or "").strip().lower() or None
    if pedido is not None and pedido not in CANALES:
        raise HTTPException(status_code=400, detail="Ese canal no existe")
    if es_admin(usuario):
        return pedido or CANAL_DEFECTO
    propio = canal_que_atiende(usuario)
    if propio is None:
        raise HTTPException(status_code=403, detail="No atiendes ningún canal de mensajes")
    if pedido is not None and pedido != propio:
        raise HTTPException(status_code=403, detail="Solo puedes atender tu canal")
    return propio


def canal_de_empleado(usuario: models.Usuario, canal: Optional[str]) -> str:
    pedido = (canal or "").strip().lower() or CANAL_DEFECTO
    if pedido not in CANALES:
        raise HTTPException(status_code=400, detail="Ese canal no existe")
    if pedido == canal_que_atiende(usuario):
        raise HTTPException(status_code=403, detail="Este canal lo atiendes tú; usa la bandeja de atención")
    return pedido


def solo_empleado_mensajes(usuario: models.Usuario = Depends(usuario_mensajes)) -> models.Usuario:
    if es_admin(usuario):
        raise HTTPException(status_code=403, detail="Administración usa /mensajes/conversaciones")
    if not clave_de(usuario):
        raise HTTPException(status_code=400, detail="Tu usuario no tiene clave")
    return usuario


# ------------------------------- schemas -------------------------------

class NoLeidosResponse(BaseModel):
    avisos: int
    mensajes: int
    total: int
    # Solo RH y encargados: solicitudes donde les falta marcar su columna (null = no revisa)
    por_revisar: Optional[int] = None
    # Solo quien atiende un canal (canal_chat): mensajes de empleados sin leer en su canal
    canal_atiende: Optional[int] = None


class CoberturaAviso(BaseModel):
    # Botones CONFIRMO / NO PUEDO del aviso "¿Confirmas que vas a cubrir...?"
    vacacion_id: int
    puede_responder: bool
    respuesta: Optional[bool] = None


class AvisoResponse(BaseModel):
    id: int
    tipo: str
    texto: str
    enlace: Optional[str] = None
    sobre_clave: Optional[str] = None
    creado_at: Optional[datetime] = None
    leido_at: Optional[datetime] = None
    cobertura: Optional[CoberturaAviso] = None


class MensajeResponse(BaseModel):
    id: int
    clave: str
    de_admin: bool
    autor: str
    texto: str
    creado_at: Optional[datetime] = None
    leido_at: Optional[datetime] = None
    # Agregados con los canales (los de arriba no cambian)
    canal: str = CANAL_DEFECTO
    canal_etiqueta: str = CANALES[CANAL_DEFECTO]
    autor_nombre: Optional[str] = None
    archivo_url: Optional[str] = None  # URL firmada (1 hora); null = mensaje sin archivo
    archivo_nombre: Optional[str] = None
    archivo_tipo: Optional[str] = None


class ConversacionResponse(BaseModel):
    clave: str
    nombre: Optional[str] = None
    tiene_acceso: bool
    ultimo_texto: Optional[str] = None
    ultimo_at: Optional[datetime] = None
    ultimo_de_admin: Optional[bool] = None
    # Si el último es de administración: cuándo lo abrió la persona (null = no lo ha visto)
    ultimo_leido_at: Optional[datetime] = None
    no_leidos: int
    # Agregados con los canales
    canal: str = CANAL_DEFECTO
    canal_etiqueta: str = CANALES[CANAL_DEFECTO]
    ultimo_archivo_tipo: Optional[str] = None


class MensajeCrear(BaseModel):
    model_config = ConfigDict(extra="forbid")
    texto: str = Field(..., max_length=TEXTO_MAXIMO)


class EnviadoATodosResponse(BaseModel):
    enviados: int


def _texto_limpio(body: MensajeCrear) -> str:
    texto = body.texto.strip()
    if not texto:
        raise HTTPException(status_code=400, detail="El mensaje está vacío")
    return texto


def _ahora() -> datetime:
    # Hora de México CON zona: las columnas son timestamptz y así se guarda el instante correcto
    return datetime.now(ZONA_MX)


# ------------------------------- contador -------------------------------

# exclude_none: para quien no revisa, la respuesta queda igual que antes (sin por_revisar)
@router.get("/no-leidos", response_model=NoLeidosResponse, response_model_exclude_none=True)
def no_leidos(
    db: Session = Depends(get_db),
    usuario: models.Usuario = Depends(usuario_mensajes_o_atiende),
):
    M = models.Mensaje
    propio = canal_que_atiende(usuario)
    canal_atiende = None
    if propio:
        canal_atiende = int(
            db.query(func.count(M.id))
            .filter(M.canal == propio, M.de_admin == false(), M.leido_at.is_(None))
            .scalar() or 0
        )
        if not tiene_mensajes(usuario, db):
            # Solo atiende su canal: sin avisos ni conversación propia
            return {"avisos": 0, "mensajes": 0, "total": 0, "canal_atiende": canal_atiende}
    # Una sola consulta con dos COUNT sobre los índices parciales WHERE leido_at IS NULL
    A = models.Aviso
    if es_admin(usuario):
        filtro_avisos = A.para_clave.is_(None)
        # La bandeja de administración es solo el canal operaciones
        filtro_mensajes = (M.de_admin == false()) & (M.canal == CANAL_DEFECTO)
    else:
        clave = clave_de(usuario)
        filtro_avisos = A.para_clave == clave
        filtro_mensajes = (M.clave == clave) & (M.de_admin == true())
    fila = db.execute(
        select(
            select(func.count()).select_from(A).where(filtro_avisos, A.leido_at.is_(None)).scalar_subquery(),
            select(func.count()).select_from(M).where(filtro_mensajes, M.leido_at.is_(None)).scalar_subquery(),
        )
    ).one()
    avisos, mensajes = int(fila[0] or 0), int(fila[1] or 0)
    respuesta = {"avisos": avisos, "mensajes": mensajes, "total": avisos + mensajes}
    if canal_atiende is not None:
        respuesta["canal_atiende"] = canal_atiende
    if not es_admin(usuario):
        alcance = permisos_vacaciones.alcance(db, usuario)
        if alcance.es_revisor:
            respuesta["por_revisar"] = permisos_vacaciones.contar_por_revisar(db, alcance)
    return respuesta


# ------------------------------- avisos -------------------------------

def _filtro_avisos(usuario: models.Usuario):
    if es_admin(usuario):
        return models.Aviso.para_clave.is_(None)
    return models.Aviso.para_clave == clave_de(usuario)


@router.get("/avisos", response_model=List[AvisoResponse])
def listar_avisos(
    antes_de: Optional[int] = Query(None, ge=1),
    limite: int = Query(LIMITE_DEFECTO, ge=1, le=LIMITE_MAXIMO),
    db: Session = Depends(get_db),
    usuario: models.Usuario = Depends(usuario_mensajes),
):
    q = db.query(models.Aviso).filter(_filtro_avisos(usuario))
    if antes_de is not None:
        q = q.filter(models.Aviso.id < antes_de)
    filas = q.order_by(models.Aviso.id.desc()).limit(limite).all()
    # Avisos de cobertura: si todavía puede responder (1 consulta para toda la página)
    ids = {a.vacacion_id for a in filas if a.tipo == "cubrir_solicitud" and a.vacacion_id}
    vacs = {v.id: v for v in db.query(models.Vacacion).filter(models.Vacacion.id.in_(ids)).all()} if ids else {}
    # Solicitudes con quién cubre por día: cada quien responde solo por sus días
    dias = cubre_por_dia.dias_de(db, ids) if ids else {}
    salida = []
    for a in filas:
        datos = AvisoResponse.model_validate(a, from_attributes=True).model_dump()
        if a.tipo == "cubrir_solicitud" and a.vacacion_id:
            v = vacs.get(a.vacacion_id)
            filas_dia = dias.get(a.vacacion_id)
            if filas_dia:
                mias = cubre_por_dia.de_persona(filas_dia, a.para_clave)
                sigue = v is not None and bool(mias)
                pendiente = any(f.confirmado is None for f in mias)
                respuesta = cubre_por_dia.respuesta_de(mias) if sigue else None
            else:
                sigue = v is not None and normalizar(v.cubre_clave) == normalizar(a.para_clave)
                pendiente = sigue and v.cubre_confirmado is None
                respuesta = v.cubre_confirmado if sigue else None
            datos["cobertura"] = {
                "vacacion_id": a.vacacion_id,
                "puede_responder": bool(sigue and es_pendiente_con_aprobacion(v) and pendiente),
                "respuesta": respuesta,
            }
        salida.append(datos)
    return salida


@router.post("/avisos/leer-todos")
def leer_todos_los_avisos(
    db: Session = Depends(get_db),
    usuario: models.Usuario = Depends(usuario_mensajes),
):
    n = (
        db.query(models.Aviso)
        .filter(_filtro_avisos(usuario), models.Aviso.leido_at.is_(None))
        .update({"leido_at": _ahora(), "leido_por": usuario.id}, synchronize_session=False)
    )
    db.commit()
    return {"ok": True, "marcados": n}


@router.post("/avisos/{aviso_id}/leido", response_model=AvisoResponse)
def marcar_aviso_leido(
    aviso_id: int,
    db: Session = Depends(get_db),
    usuario: models.Usuario = Depends(usuario_mensajes),
):
    # De otra persona o inexistente: misma respuesta, para no revelar avisos ajenos
    aviso = db.query(models.Aviso).filter(models.Aviso.id == aviso_id, _filtro_avisos(usuario)).first()
    if aviso is None:
        raise HTTPException(status_code=404, detail="Aviso no encontrado")
    if aviso.leido_at is None:
        aviso.leido_at = _ahora()
        aviso.leido_por = usuario.id
        db.commit()
        db.refresh(aviso)
    return aviso


# Borrar avisos: solo admin y solo de la bandeja de administración (para_clave NULL).
# Nunca avisos de un empleado ni los de cobertura (CONFIRMO / NO PUEDO). Solo se borra
# el aviso: la solicitud de vacaciones o el día extra no cambian.
TIPOS_AVISO_NO_BORRABLES = ("cubrir_solicitud",)


def _avisos_borrables():
    return (models.Aviso.para_clave.is_(None), models.Aviso.tipo.notin_(TIPOS_AVISO_NO_BORRABLES))


@router.get("/avisos/leidos/total")
def contar_avisos_leidos(
    db: Session = Depends(get_db),
    usuario: models.Usuario = Depends(solo_admin_mensajes),
):
    n = db.query(func.count(models.Aviso.id)).filter(*_avisos_borrables(), models.Aviso.leido_at.isnot(None)).scalar()
    return {"total": int(n or 0)}


@router.delete("/avisos/leidos")
def eliminar_avisos_leidos(
    db: Session = Depends(get_db),
    usuario: models.Usuario = Depends(solo_admin_mensajes),
):
    n = (
        db.query(models.Aviso)
        .filter(*_avisos_borrables(), models.Aviso.leido_at.isnot(None))
        .delete(synchronize_session=False)
    )
    db.commit()
    return {"ok": True, "eliminados": n}


@router.delete("/avisos/{aviso_id}")
def eliminar_aviso(
    aviso_id: int,
    db: Session = Depends(get_db),
    usuario: models.Usuario = Depends(solo_admin_mensajes),
):
    # De un empleado, de cobertura o inexistente: misma respuesta
    n = (
        db.query(models.Aviso)
        .filter(models.Aviso.id == aviso_id, *_avisos_borrables())
        .delete(synchronize_session=False)
    )
    if not n:
        raise HTTPException(status_code=404, detail="Aviso no encontrado")
    db.commit()
    return {"ok": True, "eliminado": aviso_id}


# ------------------------------- mensajes -------------------------------

class Autores(dict):
    """usuarios.id -> clave corta (como siempre); .nombres: usuarios.id -> nombre completo."""

    def __init__(self):
        super().__init__()
        self.nombres: dict = {}


def _autores(db: Session, filas: List[models.Mensaje]) -> Autores:
    autores = Autores()
    ids = {m.autor_id for m in filas}
    if not ids:
        return autores
    usuarios = (
        db.query(models.Usuario.id, models.Usuario.nombre_englobado, models.Usuario.username,
                 models.Usuario.nombre_completo)
        .filter(models.Usuario.id.in_(ids))
        .all()
    )
    for u in usuarios:
        corto = (u.nombre_englobado or "").strip() or u.username
        autores[u.id] = corto
        autores.nombres[u.id] = (u.nombre_completo or "").strip() or corto
    return autores


def _supabase_admin():
    # Mismo cliente que las fotos de asistencia (app/routers/asistencia.py)
    from supabase import create_client

    url = os.getenv("SUPABASE_URL", "")
    key = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")
    if not url or not key:
        raise HTTPException(500, "SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY no configurados")
    return create_client(url, key)


def _urls_firmadas(filas: List[models.Mensaje]) -> dict:
    """ruta -> URL firmada de 1 hora. Si Storage falla, el mensaje sale sin URL (no truena la lista)."""
    rutas = sorted({m.archivo_url for m in filas if m.archivo_url})
    if not rutas:
        return {}
    try:
        bucket = _supabase_admin().storage.from_(BUCKET_ARCHIVOS)
    except Exception:
        log.exception("[mensajes] Sin cliente de Storage para firmar archivos")
        return {}
    salida = {}
    try:
        for f in bucket.create_signed_urls(rutas, URL_FIRMADA_SEGUNDOS) or []:
            url = f.get("signedURL") or f.get("signedUrl")
            if f.get("path") and url and not f.get("error"):
                salida[f["path"]] = url
    except Exception:
        # La librería truena todo el lote si falta un archivo: se firman uno por uno
        log.exception("[mensajes] Falló la firma en lote; se firman uno por uno")
        for ruta in rutas:
            try:
                r = bucket.create_signed_url(ruta, URL_FIRMADA_SEGUNDOS)
                url = r.get("signedURL") or r.get("signedUrl")
                if url:
                    salida[ruta] = url
            except Exception:
                log.warning("[mensajes] No se pudo firmar %s", ruta)
    return salida


def _serializar(m: models.Mensaje, autores: dict, para_empleado: bool, urls: Optional[dict] = None) -> dict:
    canal = m.canal or CANAL_DEFECTO
    if para_empleado and m.de_admin:
        # El empleado ve la etiqueta del canal: "Gerente de Operaciones y Comisiones", "Eli · ...", "Evelyn · ..."
        autor = CANALES.get(canal, CANALES[CANAL_DEFECTO])
    else:
        autor = autores.get(m.autor_id, "")
    nombres = getattr(autores, "nombres", {})
    ruta = m.archivo_url
    return {
        "id": m.id,
        "clave": m.clave,
        "de_admin": m.de_admin,
        "autor": autor,
        "texto": m.texto,
        "creado_at": m.creado_at,
        "leido_at": m.leido_at,
        "canal": canal,
        "canal_etiqueta": CANALES.get(canal, canal),
        "autor_nombre": nombres.get(m.autor_id) or autores.get(m.autor_id) or None,
        "archivo_url": (urls or {}).get(ruta) if ruta else None,
        "archivo_nombre": m.archivo_nombre if ruta else None,
        "archivo_tipo": m.archivo_tipo if ruta else None,
    }


def _serializar_lista(db: Session, filas: List[models.Mensaje], para_empleado: bool) -> List[dict]:
    autores = _autores(db, filas)
    urls = _urls_firmadas(filas)
    return [_serializar(m, autores, para_empleado, urls) for m in filas]


def _conversacion(
    db: Session, clave: str, antes_de: Optional[int], limite: int, lee_admin: bool, canal: str = CANAL_DEFECTO,
) -> List[models.Mensaje]:
    # Al abrir se marcan leídos los mensajes del OTRO lado, solo en ese canal
    marcadas = (
        db.query(models.Mensaje)
        .filter(
            models.Mensaje.clave == clave,
            models.Mensaje.canal == canal,
            models.Mensaje.de_admin == (false() if lee_admin else true()),
            models.Mensaje.leido_at.is_(None),
        )
        .update({"leido_at": _ahora()}, synchronize_session=False)
    )
    if marcadas:
        db.commit()
    q = db.query(models.Mensaje).filter(models.Mensaje.clave == clave, models.Mensaje.canal == canal)
    if antes_de is not None:
        q = q.filter(models.Mensaje.id < antes_de)
    # Los más recientes, devueltos del más viejo al más nuevo (orden de chat)
    return list(reversed(q.order_by(models.Mensaje.id.desc()).limit(limite).all()))


def _nombres(db: Session, claves: set) -> dict:
    if not claves:
        return {}
    usuarios = (
        db.query(models.Usuario)
        .filter(
            or_(
                func.upper(func.trim(models.Usuario.nombre_englobado)).in_(claves),
                func.upper(func.trim(models.Usuario.username)).in_(claves),
            )
        )
        .order_by(models.Usuario.activo.desc(), models.Usuario.id)
        .all()
    )
    nombres: dict = {}
    for u in usuarios:
        c = clave_de(u)
        if c in claves and c not in nombres and (u.nombre_completo or "").strip():
            nombres[c] = u.nombre_completo.strip()
    return nombres


def _resumen_conversaciones(db: Session, canal: str) -> List[dict]:
    M = models.Mensaje
    resumen = (
        db.query(
            M.clave,
            func.max(M.id),
            func.count(M.id).filter(M.de_admin == false(), M.leido_at.is_(None)),
        )
        .filter(M.canal == canal)
        .group_by(M.clave)
        .all()
    )
    ultimos_ids = [r[1] for r in resumen]
    ultimos = {m.id: m for m in db.query(M).filter(M.id.in_(ultimos_ids)).all()} if ultimos_ids else {}
    con_acceso = claves_con_mensajes(db)
    claves = con_acceso | {r[0] for r in resumen}
    nombres = _nombres(db, claves)
    por_clave = {r[0]: (ultimos.get(r[1]), int(r[2] or 0)) for r in resumen}
    filas = []
    for c in claves:
        ultimo, sin_leer = por_clave.get(c, (None, 0))
        filas.append({
            "clave": c,
            "nombre": nombres.get(c),
            "tiene_acceso": c in con_acceso,
            "ultimo_texto": ultimo.texto if ultimo else None,
            "ultimo_at": ultimo.creado_at if ultimo else None,
            "ultimo_de_admin": ultimo.de_admin if ultimo else None,
            "ultimo_leido_at": ultimo.leido_at if ultimo and ultimo.de_admin else None,
            "no_leidos": sin_leer,
            "canal": canal,
            "canal_etiqueta": CANALES[canal],
            "ultimo_archivo_tipo": ultimo.archivo_tipo if ultimo and ultimo.archivo_url else None,
        })
    # Primero lo que tiene pendiente, luego lo más reciente, luego por clave
    filas.sort(key=lambda f: (f["no_leidos"] == 0, -(f["ultimo_at"].timestamp() if f["ultimo_at"] else 0), f["clave"]))
    return filas


@router.get("/conversaciones", response_model=List[ConversacionResponse])
def listar_conversaciones(
    db: Session = Depends(get_db),
    _admin: models.Usuario = Depends(solo_admin_mensajes),
):
    return _resumen_conversaciones(db, CANAL_DEFECTO)


@router.get("/conversaciones/{clave}", response_model=List[MensajeResponse])
def ver_conversacion(
    clave: str,
    antes_de: Optional[int] = Query(None, ge=1),
    limite: int = Query(LIMITE_DEFECTO, ge=1, le=LIMITE_MAXIMO),
    db: Session = Depends(get_db),
    _admin: models.Usuario = Depends(solo_admin_mensajes),
):
    filas = _conversacion(db, normalizar(clave), antes_de, limite, lee_admin=True)
    return _serializar_lista(db, filas, para_empleado=False)


@router.post("/conversaciones/{clave}", response_model=MensajeResponse, status_code=201)
def escribir_a_empleado(
    clave: str,
    body: MensajeCrear,
    db: Session = Depends(get_db),
    admin: models.Usuario = Depends(solo_admin_mensajes),
):
    texto = _texto_limpio(body)
    clave = normalizar(clave)
    if clave not in claves_con_mensajes(db):
        raise HTTPException(status_code=400, detail="Esta persona todavía no tiene MENSAJES")
    m = models.Mensaje(clave=clave, de_admin=True, autor_id=admin.id, texto=texto, creado_at=_ahora(),
                       canal=CANAL_DEFECTO)
    db.add(m)
    db.commit()
    db.refresh(m)
    return _serializar(m, _autores(db, [m]), para_empleado=False)


@router.post("/todos", response_model=EnviadoATodosResponse, status_code=201)
def escribir_a_todos(
    body: MensajeCrear,
    db: Session = Depends(get_db),
    admin: models.Usuario = Depends(solo_admin_mensajes),
):
    texto = _texto_limpio(body)
    claves = sorted(claves_con_mensajes(db))
    if not claves:
        raise HTTPException(status_code=400, detail="No hay empleados con MENSAJES")
    lote, ahora = str(uuid.uuid4()), _ahora()
    db.add_all(
        models.Mensaje(clave=c, de_admin=True, autor_id=admin.id, texto=texto, lote=lote, creado_at=ahora,
                       canal=CANAL_DEFECTO)
        for c in claves
    )
    db.commit()
    return {"enviados": len(claves)}


# ------------------------------- escribir por grupo -------------------------------
# Personas activas (una vez cada una aunque tenga varias cuentas), por su cuenta PRINCIPAL:
# - cadenas: principal en un módulo de Cadenas (los promotores C-)
# - encargados: alguna cuenta activa de rol encargado
# - asesores: los demás (principal fuera de Cadenas, sin cuenta de encargado; BO incluido)
# Igual que "Escribir a todos", solo le llega a quien hoy tiene MENSAJES.
GRUPOS_MENSAJES = {"cadenas": "Cadenas", "asesores": "Asesores", "encargados": "Encargados"}


def personas_por_grupo(db: Session) -> dict:
    from app.routers.mi_perfil import GRUPOS_VACACIONES

    modulos_cadenas = set(GRUPOS_VACACIONES["cadenas"])
    grupos = {g: set() for g in GRUPOS_MENSAJES}
    for clave, p in permisos_vacaciones.personas_activas(db).items():
        if p.es_encargado:
            grupos["encargados"].add(clave)
        elif p.modulo in modulos_cadenas:
            grupos["cadenas"].add(clave)
        else:
            grupos["asesores"].add(clave)
    return grupos


class GrupoResponse(BaseModel):
    grupo: str
    titulo: str
    # Les llega el mensaje (tienen MENSAJES)
    personas: int
    claves: List[str]
    # Todas las del grupo, tengan o no MENSAJES
    en_grupo: int


@router.get("/grupos", response_model=List[GrupoResponse])
def listar_grupos(
    db: Session = Depends(get_db),
    admin: models.Usuario = Depends(solo_admin_mensajes),
):
    con_acceso = claves_con_mensajes(db)
    salida = []
    for grupo, claves in personas_por_grupo(db).items():
        destino = sorted(claves & con_acceso)
        salida.append({"grupo": grupo, "titulo": GRUPOS_MENSAJES[grupo], "personas": len(destino),
                       "claves": destino, "en_grupo": len(claves)})
    return salida


@router.post("/grupos/{grupo}", response_model=EnviadoATodosResponse, status_code=201)
def escribir_a_grupo(
    grupo: str,
    body: MensajeCrear,
    db: Session = Depends(get_db),
    admin: models.Usuario = Depends(solo_admin_mensajes),
):
    grupo = grupo.strip().lower()
    if grupo not in GRUPOS_MENSAJES:
        raise HTTPException(status_code=404, detail="Ese grupo no existe")
    texto = _texto_limpio(body)
    claves = sorted(personas_por_grupo(db)[grupo] & claves_con_mensajes(db))
    if not claves:
        raise HTTPException(status_code=400, detail=f"Nadie de {GRUPOS_MENSAJES[grupo]} tiene MENSAJES todavía")
    lote, ahora = str(uuid.uuid4()), _ahora()
    db.add_all(
        models.Mensaje(clave=c, de_admin=True, autor_id=admin.id, texto=texto, lote=lote, creado_at=ahora,
                       canal=CANAL_DEFECTO)
        for c in claves
    )
    db.commit()
    return {"enviados": len(claves)}


@router.get("/mi-conversacion", response_model=List[MensajeResponse])
def mi_conversacion(
    antes_de: Optional[int] = Query(None, ge=1),
    limite: int = Query(LIMITE_DEFECTO, ge=1, le=LIMITE_MAXIMO),
    db: Session = Depends(get_db),
    usuario: models.Usuario = Depends(solo_empleado_mensajes),
):
    filas = _conversacion(db, clave_de(usuario), antes_de, limite, lee_admin=False)
    return _serializar_lista(db, filas, para_empleado=True)


@router.post("/mi-conversacion", response_model=MensajeResponse, status_code=201)
def escribir_a_administracion(
    body: MensajeCrear,
    db: Session = Depends(get_db),
    usuario: models.Usuario = Depends(solo_empleado_mensajes),
):
    texto = _texto_limpio(body)
    m = models.Mensaje(clave=clave_de(usuario), de_admin=False, autor_id=usuario.id, texto=texto, creado_at=_ahora(),
                       canal=CANAL_DEFECTO)
    db.add(m)
    db.commit()
    db.refresh(m)
    return _serializar(m, _autores(db, [m]), para_empleado=True)


# ------------------------------- canales (tipo WhatsApp) -------------------------------
# Lado empleado: /canales, /mis-mensajes (mismo candado tiene_mensajes de siempre).
# Lado atención: /atencion/... (admin: operaciones por defecto y cualquier canal con ?canal=;
# quien tiene canal_chat: solo el suyo). Archivos: POST /archivo (los dos lados).

class CanalResponse(BaseModel):
    canal: str
    etiqueta: str
    ultimo_texto: Optional[str] = None
    ultimo_at: Optional[datetime] = None
    ultimo_de_admin: Optional[bool] = None
    ultimo_archivo_tipo: Optional[str] = None
    no_leidos: int


class MensajeCanalCrear(BaseModel):
    model_config = ConfigDict(extra="forbid")
    texto: str = Field(..., max_length=TEXTO_MAXIMO)
    canal: str = CANAL_DEFECTO


@router.get("/canales", response_model=List[CanalResponse])
def mis_canales(
    db: Session = Depends(get_db),
    usuario: models.Usuario = Depends(solo_empleado_mensajes),
):
    M = models.Mensaje
    clave = clave_de(usuario)
    resumen = (
        db.query(
            M.canal,
            func.max(M.id),
            func.count(M.id).filter(M.de_admin == true(), M.leido_at.is_(None)),
        )
        .filter(M.clave == clave)
        .group_by(M.canal)
        .all()
    )
    ultimos_ids = [r[1] for r in resumen]
    ultimos = {m.id: m for m in db.query(M).filter(M.id.in_(ultimos_ids)).all()} if ultimos_ids else {}
    por_canal = {r[0]: (ultimos.get(r[1]), int(r[2] or 0)) for r in resumen}
    propio = canal_que_atiende(usuario)
    salida = []
    # Siempre los 3 canales fijos, en el mismo orden (menos el que la persona atiende)
    for canal, etiqueta in CANALES.items():
        if canal == propio:
            continue
        ultimo, sin_leer = por_canal.get(canal, (None, 0))
        salida.append({
            "canal": canal,
            "etiqueta": etiqueta,
            "ultimo_texto": ultimo.texto if ultimo else None,
            "ultimo_at": ultimo.creado_at if ultimo else None,
            "ultimo_de_admin": ultimo.de_admin if ultimo else None,
            "ultimo_archivo_tipo": ultimo.archivo_tipo if ultimo and ultimo.archivo_url else None,
            "no_leidos": sin_leer,
        })
    return salida


@router.get("/mis-mensajes", response_model=List[MensajeResponse])
def mis_mensajes(
    canal: Optional[str] = Query(None),
    antes_de: Optional[int] = Query(None, ge=1),
    limite: int = Query(LIMITE_DEFECTO, ge=1, le=LIMITE_MAXIMO),
    db: Session = Depends(get_db),
    usuario: models.Usuario = Depends(solo_empleado_mensajes),
):
    canal = canal_de_empleado(usuario, canal)
    filas = _conversacion(db, clave_de(usuario), antes_de, limite, lee_admin=False, canal=canal)
    return _serializar_lista(db, filas, para_empleado=True)


@router.post("/mis-mensajes", response_model=MensajeResponse, status_code=201)
def escribir_en_canal(
    body: MensajeCanalCrear,
    db: Session = Depends(get_db),
    usuario: models.Usuario = Depends(solo_empleado_mensajes),
):
    canal = canal_de_empleado(usuario, body.canal)
    texto = _texto_limpio(MensajeCrear(texto=body.texto))
    m = models.Mensaje(clave=clave_de(usuario), de_admin=False, autor_id=usuario.id, texto=texto,
                       creado_at=_ahora(), canal=canal)
    db.add(m)
    db.commit()
    db.refresh(m)
    return _serializar(m, _autores(db, [m]), para_empleado=True)


@router.get("/atencion/conversaciones", response_model=List[ConversacionResponse])
def atencion_conversaciones(
    canal: Optional[str] = Query(None),
    db: Session = Depends(get_db),
    usuario: models.Usuario = Depends(usuario_atiende),
):
    return _resumen_conversaciones(db, canal_de_atencion(usuario, canal))


@router.get("/atencion/conversaciones/{clave}", response_model=List[MensajeResponse])
def atencion_ver_conversacion(
    clave: str,
    canal: Optional[str] = Query(None),
    antes_de: Optional[int] = Query(None, ge=1),
    limite: int = Query(LIMITE_DEFECTO, ge=1, le=LIMITE_MAXIMO),
    db: Session = Depends(get_db),
    usuario: models.Usuario = Depends(usuario_atiende),
):
    canal = canal_de_atencion(usuario, canal)
    filas = _conversacion(db, normalizar(clave), antes_de, limite, lee_admin=True, canal=canal)
    return _serializar_lista(db, filas, para_empleado=False)


def _clave_destino(db: Session, clave: str) -> str:
    clave = normalizar(clave)
    if not clave or clave not in claves_con_mensajes(db):
        raise HTTPException(status_code=400, detail="Esta persona todavía no tiene MENSAJES")
    return clave


@router.post("/atencion/conversaciones/{clave}", response_model=MensajeResponse, status_code=201)
def atencion_responder(
    clave: str,
    body: MensajeCrear,
    canal: Optional[str] = Query(None),
    db: Session = Depends(get_db),
    usuario: models.Usuario = Depends(usuario_atiende),
):
    canal = canal_de_atencion(usuario, canal)
    texto = _texto_limpio(body)
    clave = _clave_destino(db, clave)
    m = models.Mensaje(clave=clave, de_admin=True, autor_id=usuario.id, texto=texto,
                       creado_at=_ahora(), canal=canal)
    db.add(m)
    db.commit()
    db.refresh(m)
    return _serializar(m, _autores(db, [m]), para_empleado=False)


# ------------------------------- archivos -------------------------------

def _tipo_real(contenido: bytes) -> Optional[str]:
    # Firma de los primeros bytes: el content-type del navegador no basta
    if contenido[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if contenido[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if contenido[:4] == b"RIFF" and contenido[8:12] == b"WEBP":
        return "image/webp"
    if contenido[:5] == b"%PDF-":
        return "application/pdf"
    return None


async def _leer_archivo(archivo: UploadFile) -> tuple:
    tipo = (archivo.content_type or "").split(";")[0].strip().lower()
    if tipo not in TIPOS_ARCHIVO:
        raise HTTPException(status_code=400, detail="Solo se pueden enviar fotos (JPG, PNG o WEBP) o archivos PDF")
    contenido = await archivo.read(ARCHIVO_MAXIMO + 1)
    if not contenido:
        raise HTTPException(status_code=400, detail="El archivo está vacío")
    if len(contenido) > ARCHIVO_MAXIMO:
        raise HTTPException(status_code=400, detail="El archivo pesa más de 5 MB. Envía uno más ligero")
    if _tipo_real(contenido) != tipo:
        raise HTTPException(status_code=400, detail="El archivo no es una foto o PDF válido")
    nombre = os.path.basename((archivo.filename or "").replace("\\", "/")).strip()[:255] or f"archivo.{TIPOS_ARCHIVO[tipo]}"
    return contenido, tipo, nombre


@router.post("/archivo", response_model=MensajeResponse, status_code=201)
async def enviar_archivo(
    archivo: UploadFile = File(...),
    texto: Optional[str] = Form(None),
    canal: Optional[str] = Form(None),
    clave: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    usuario: models.Usuario = Depends(get_current_user),
):
    """Sin clave: el empleado manda al canal (de_admin=false).
    Con clave: quien atiende responde ese hilo (de_admin=true; admin o canal_chat del canal)."""
    texto = (texto or "").strip()
    if len(texto) > TEXTO_MAXIMO:
        raise HTTPException(status_code=400, detail=f"El texto pasa de {TEXTO_MAXIMO} caracteres")
    if (clave or "").strip():
        canal = canal_de_atencion(usuario, canal)
        clave_hilo = _clave_destino(db, clave)
        de_admin = True
    else:
        if es_admin(usuario):
            raise HTTPException(status_code=400, detail="Indica la clave de la persona a la que respondes")
        if not tiene_mensajes(usuario, db):
            raise HTTPException(status_code=403, detail="MENSAJES todavía no está disponible para tu usuario")
        clave_hilo = clave_de(usuario)
        if not clave_hilo:
            raise HTTPException(status_code=400, detail="Tu usuario no tiene clave")
        canal = canal_de_empleado(usuario, canal)
        de_admin = False

    contenido, tipo, nombre = await _leer_archivo(archivo)
    ruta = f"{clave_hilo}/{uuid.uuid4().hex}.{TIPOS_ARCHIVO[tipo]}"
    bucket = _supabase_admin().storage.from_(BUCKET_ARCHIVOS)
    try:
        bucket.upload(path=ruta, file=contenido, file_options={"content-type": tipo, "upsert": "false"})
    except Exception:
        log.exception("[mensajes] Falló la subida de %s", ruta)
        raise HTTPException(status_code=502, detail="No se pudo subir el archivo, intenta de nuevo")

    m = models.Mensaje(
        clave=clave_hilo, de_admin=de_admin, autor_id=usuario.id, texto=texto, creado_at=_ahora(),
        canal=canal, archivo_url=ruta, archivo_nombre=nombre, archivo_tipo=tipo,
    )
    try:
        db.add(m)
        db.commit()
    except Exception:
        db.rollback()
        try:
            bucket.remove([ruta])  # sin mensaje no debe quedar el archivo huérfano
        except Exception:
            log.exception("[mensajes] No se pudo borrar el archivo huérfano %s", ruta)
        raise
    db.refresh(m)
    return _serializar(m, _autores(db, [m]), para_empleado=not de_admin, urls=_urls_firmadas([m]))


# ------------------------------- cobertura -------------------------------

class RespuestaCobertura(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmo: bool


class CoberturaResponse(BaseModel):
    vacacion_id: int
    cubre_confirmado: Optional[bool] = None
    estado: Optional[str] = None


@router.post("/cobertura/{vacacion_id}", response_model=CoberturaResponse)
def responder_cobertura(
    vacacion_id: int,
    body: RespuestaCobertura,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    usuario: models.Usuario = Depends(usuario_mensajes),
):
    # Solo responde quien cubre (su clave sale del token), una vez por asignación
    vacacion = (
        db.query(models.Vacacion).filter(models.Vacacion.id == vacacion_id).with_for_update().first()
    )
    # Por día (después del candado de la solicitud): solo los días de quien responde
    dias = cubre_por_dia.dias_de_una(db, vacacion_id) if vacacion is not None else []
    if dias:
        mias = cubre_por_dia.de_persona(dias, clave_de(usuario))
        if es_admin(usuario) or not mias:
            raise HTTPException(status_code=403, detail="No te toca responder esta cobertura")
        if not es_pendiente_con_aprobacion(vacacion):
            raise HTTPException(status_code=409, detail="La solicitud ya no está pendiente")
        pendientes = [f for f in mias if f.confirmado is None]
        if not pendientes:
            raise HTTPException(status_code=409, detail="Ya respondiste esta cobertura")
        cubre_por_dia.responder(pendientes, body.confirmo, usuario.id)
        cubre_por_dia.sincronizar(vacacion, dias)
        fechas_respondidas = [f.fecha for f in pendientes]
    else:
        if vacacion is None or es_admin(usuario) or normalizar(vacacion.cubre_clave) != clave_de(usuario):
            raise HTTPException(status_code=403, detail="No te toca responder esta cobertura")
        if not es_pendiente_con_aprobacion(vacacion):
            raise HTTPException(status_code=409, detail="La solicitud ya no está pendiente")
        if vacacion.cubre_confirmado is not None:
            raise HTTPException(status_code=409, detail="Ya respondiste esta cobertura")
        registrar_respuesta_cubre(vacacion, body.confirmo, usuario.id)
        fechas_respondidas = None
    autorizada = autorizar_si_completa(vacacion, dias)
    # El aviso de la pregunta queda leído
    (
        db.query(models.Aviso)
        .filter(
            models.Aviso.tipo == "cubrir_solicitud",
            models.Aviso.vacacion_id == vacacion.id,
            models.Aviso.para_clave == clave_de(usuario),
            models.Aviso.leido_at.is_(None),
        )
        .update({"leido_at": _ahora(), "leido_por": usuario.id}, synchronize_session=False)
    )
    db.commit()
    db.refresh(vacacion)
    datos = (vacacion.clave, vacacion.fecha_inicio, vacacion.fecha_fin, vacacion.id)
    if not body.confirmo:
        # A administración y al empleado; solo admin reasigna
        if fechas_respondidas is not None:
            background_tasks.add_task(
                avisos_auto.cubre_no_puede_dias, clave_de(usuario), vacacion.clave, fechas_respondidas, vacacion.id
            )
        else:
            background_tasks.add_task(avisos_auto.cubre_no_puede, clave_de(usuario), *datos)
            background_tasks.add_task(avisos_auto.cubre_no_puede_al_empleado, clave_de(usuario), *datos)
    if autorizada:
        background_tasks.add_task(
            avisos_auto.solicitud_aprobada, vacacion.clave, vacacion.tipo, vacacion.fecha_inicio, vacacion.fecha_fin, vacacion.id
        )
    return {"vacacion_id": vacacion.id, "cubre_confirmado": vacacion.cubre_confirmado, "estado": vacacion.estado}
