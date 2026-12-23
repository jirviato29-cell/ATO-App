from fastapi import FastAPI, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session
from app.database import Base, SessionLocal, engine
from app import models
from app.routers import asistencias, asistencia, auth, comisiones, inventario, inventarioTelefonos, traspasos, kardex, usuarios, ventas, nomina, ajustes
from app.routers import dashboard, direccion, sueldos, caja_chica, estadisticas, admin_nomina, nomina_empleado, configuracion
from app.routers import conteos_fisicos
from app.routers import planes_tarifarios
from app.routers import checkin
from app.routers import gastos
from app.routers import equipos_telcel
from app.routers import capturas_telcel
from app.routers import cadenas_ventas
from app.routers import metas
from app.routers import metas_cadenas
from app.routers import vacaciones
from app.routers import mi_perfil
from app.routers import promociones
from app.routers import bot_whatsapp
from app.routers import bot_chats
from app.routers import bot_catalogo
from app.routers import mensajes
from app.routers import aprobaciones
from app.routers import buzon_planes
from app.routers import planes_documentacion
from app.routers import recargas
from fastapi.middleware.cors import CORSMiddleware
Base.metadata.create_all(bind=engine)
app = FastAPI()
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.on_event("startup")
def _rescatar_archivos_whatsapp():
    # Guarda en Storage las fotos/audios del bot que aun no esten guardados (ver app/whatsapp_archivos.py)
    from app.whatsapp_archivos import iniciar_rescate
    iniciar_rescate()


@app.on_event("startup")
def _limpieza_incubadora_7meses():
    # Cada día a las 6:00 am (México) quita de Incubadora lo que cumplió 7 meses (ver app/incubadora_7meses.py)
    from app.incubadora_7meses import iniciar
    iniciar()


@app.get("/")
def health_check():
    return {"status": "ok"}

@app.exception_handler(Exception)
async def generic_exception_handler(request: Request, exc: Exception):
    origin = request.headers.get("origin", "")
    headers = {}
    headers["Access-Control-Allow-Origin"] = origin
    headers["Access-Control-Allow-Credentials"] = "true"
    return JSONResponse(
        status_code=500,
        content={"detail": str(exc)},
        headers=headers,
    )
# Incluir los routers
app.include_router(auth.router, prefix="/auth", tags=["Autenticación"])
app.include_router(usuarios.router, prefix="/registro", tags=["Usuarios"])
app.include_router(asistencias.router, prefix="/asistencias", tags=["Asistencias"])
app.include_router(asistencia.router)
app.include_router(asistencia.modulos_router)
app.include_router(asistencia.promotores_router)
app.include_router(ventas.router, prefix="/ventas", tags=["Ventas"])
app.include_router(comisiones.router, prefix="/comisiones", tags=["Comisiones"])
app.include_router(traspasos.router, prefix="/traspasos", tags=["Traspasos"])
app.include_router(inventario.router, prefix="/inventario", tags=["Inventario"])
app.include_router(inventarioTelefonos.router, prefix="/inventario_telefonos", tags=["Inventario Telefonos"])
app.include_router(nomina.router, prefix="/nomina", tags=["Nomina"])
app.include_router(kardex.router, prefix="/kardex", tags=["Kardex"])
app.include_router(dashboard.router, prefix="/dashboard", tags=["Dashboard"])
app.include_router(direccion.router, prefix="/direccion", tags=["Dirección"])
app.include_router(sueldos.router, prefix="/sueldos", tags=["Sueldos"])
app.include_router(caja_chica.router, tags=["Caja Chica"])
app.include_router(estadisticas.router, prefix="/estadisticas", tags=["Estadísticas"])
app.include_router(admin_nomina.router, prefix="/admin", tags=["Admin"])
app.include_router(nomina_empleado.router, prefix="/nomina", tags=["Nomina Empleado"])
app.include_router(configuracion.router, tags=["Configuración"])
app.include_router(ajustes.router, prefix="/ajustes", tags=["Ajustes de Inventario"])
app.include_router(conteos_fisicos.router, prefix="/conteos-fisicos", tags=["Conteos Físicos"])
app.include_router(planes_tarifarios.router, prefix="/planes-tarifarios", tags=["Planes Tarifarios"])
app.include_router(checkin.router, prefix="/checkin", tags=["Check In"])
app.include_router(gastos.router, tags=["Gastos"])
app.include_router(equipos_telcel.router, prefix="/equipos_telcel", tags=["Equipos Telcel"])
app.include_router(capturas_telcel.router)
app.include_router(cadenas_ventas.router, prefix="/ventas-cadenas", tags=["Ventas Cadenas"])
app.include_router(metas.router, prefix="/api/metas", tags=["Metas"])
app.include_router(metas_cadenas.router, prefix="/metas-cadenas", tags=["Metas Cadenas"])
app.include_router(vacaciones.router, prefix="/vacaciones", tags=["Vacaciones"])
app.include_router(mi_perfil.router, prefix="/mi-perfil", tags=["Mi Perfil"])
app.include_router(promociones.router, prefix="/promociones", tags=["Promociones"])
app.include_router(bot_whatsapp.router, prefix="/bot-whatsapp", tags=["Bot WhatsApp"])
app.include_router(bot_chats.router, prefix="/bot-whatsapp/admin", tags=["Bot WhatsApp admin"])
app.include_router(bot_catalogo.router, prefix="/bot-whatsapp/catalogo", tags=["Catálogo WhatsApp"])
app.include_router(mensajes.router, prefix="/mensajes", tags=["Mensajes"])
app.include_router(aprobaciones.router, prefix="/aprobaciones", tags=["Aprobaciones"])
app.include_router(buzon_planes.router, prefix="/buzon-planes", tags=["Buzón de planes"])
app.include_router(planes_documentacion.router, prefix="/planes-documentacion", tags=["Documentación de planes"])
app.include_router(recargas.router, prefix="/recargas", tags=["Control de recargas"])
