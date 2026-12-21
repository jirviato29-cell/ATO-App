"""Limpieza diaria de Incubadora: quita las líneas que ya cumplieron 7 meses sin pagarse.

Corre una vez al día a las 6:00 am (hora de México) en un hilo de fondo:
  1. Busca venta_chips con es_incubadora=true, validado=false, cancelada=false y fecha < hoy - 7 meses.
  2. Las copia a respaldo_incubadora_7meses (se crea si no existe, con columna respaldado_at).
  3. Las cancela: cancelada=true, es_incubadora=false, descripcion_rechazo='Cumplió 7 meses en Incubadora'.
  4. Manda un solo mensaje por empleado activo (tabla mensajes, canal operaciones, autor 137).
Todo en UNA transacción: si algo falla, no se cambia nada.

Para apagarlo: variable de entorno INCUBADORA_7MESES=0.
"""
import logging
import os
import threading
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import text

from app.database import SessionLocal

log = logging.getLogger("uvicorn.error")  # así sale en el log de Render

ZONA_MX = ZoneInfo("America/Mexico_City")
HORA_CORRIDA = 6  # 6:00 am hora de México
AUTOR_ID = 137
CANAL = "operaciones"
MOTIVO = "Cumplió 7 meses en Incubadora"
MAX_CARACTERES = 2000
TABLA_RESPALDO = "respaldo_incubadora_7meses"

_hilo_iniciado = {"si": False}


def armar_mensaje(nombre: str, lineas: list[dict]) -> str:
    """lineas: dicts con numero_telefono, fecha (date) y tipo_chip, ya ordenadas."""
    una = len(lineas) == 1
    encabezado = (
        f"Hola, {nombre}. Te aviso que quité de Incubadora "
        f"{'esta línea' if una else 'estas líneas'} que registraste, porque ya "
        f"{'cumplió' if una else 'cumplieron'} 7 meses de espera y Telcel no "
        f"{'la' if una else 'las'} pagó:"
    )
    cierre = (
        "Ya no se va a pagar. Para tus siguientes ventas, recuérdale al cliente usar el chip "
        "en su equipo y hacer su recarga.\nSaludos, Josué."
    )
    renglones = [
        f"• {l['numero_telefono']} ({l['fecha'].strftime('%d/%m')}, {l['tipo_chip']})" for l in lineas
    ]

    def componer(lista: list[str]) -> str:
        return "\n".join([encabezado, *lista, cierre])

    texto = componer(renglones)
    if len(texto) <= MAX_CARACTERES:
        return texto
    # No cabe: se recortan renglones y se avisa cuántos faltan.
    for n in range(len(renglones) - 1, -1, -1):
        faltan = len(renglones) - n
        texto = componer(renglones[:n] + [f"• … y {faltan} más"])
        if len(texto) <= MAX_CARACTERES:
            return texto
    return texto[:MAX_CARACTERES]


def _primer_nombre(nombre_completo: str | None, clave: str) -> str:
    partes = (nombre_completo or "").split()
    return partes[0].capitalize() if partes else clave


def _crear_respaldo_si_falta(db) -> None:
    db.execute(text(
        f"CREATE TABLE IF NOT EXISTS {TABLA_RESPALDO} (LIKE venta_chips)"
    ))
    db.execute(text(
        f"ALTER TABLE {TABLA_RESPALDO} "
        "ADD COLUMN IF NOT EXISTS respaldado_at timestamptz NOT NULL DEFAULT now()"
    ))


def _columnas_respaldo(db) -> list[str]:
    """Columnas que existen en venta_chips y en el respaldo (por si venta_chips crece después)."""
    filas = db.execute(text("""
        SELECT r.column_name
        FROM information_schema.columns r
        JOIN information_schema.columns v
          ON v.table_schema = 'public' AND v.table_name = 'venta_chips' AND v.column_name = r.column_name
        WHERE r.table_schema = 'public' AND r.table_name = :tabla
        ORDER BY v.ordinal_position
    """), {"tabla": TABLA_RESPALDO}).scalars().all()
    return [f'"{c}"' for c in filas]


def ejecutar(hoy: date | None = None) -> dict:
    """Hace la limpieza en una sola transacción. Devuelve los conteos."""
    hoy = hoy or datetime.now(ZONA_MX).date()
    db = SessionLocal()
    try:
        # Evita dos corridas a la vez (p. ej. dos instancias durante un deploy).
        db.execute(text("SELECT pg_advisory_xact_lock(hashtext('incubadora_7meses'))"))

        ids = db.execute(text("""
            SELECT id FROM venta_chips
            WHERE es_incubadora = true AND validado = false AND cancelada = false
              AND fecha < (CAST(:hoy AS date) - interval '7 months')
            ORDER BY id
            FOR UPDATE
        """), {"hoy": hoy}).scalars().all()

        if not ids:
            db.rollback()
            log.info("[incubadora-7m] %s: 0 líneas quitadas, 0 mensajes mandados", hoy)
            return {"lineas": 0, "mensajes": 0}

        _crear_respaldo_si_falta(db)
        cols = ", ".join(_columnas_respaldo(db))
        db.execute(
            text(f"""
                INSERT INTO {TABLA_RESPALDO} ({cols}, respaldado_at)
                SELECT {cols}, now() FROM venta_chips WHERE id = ANY(:ids)
            """),
            {"ids": ids},
        )

        db.execute(text("""
            UPDATE venta_chips
            SET cancelada = true, es_incubadora = false, descripcion_rechazo = :motivo
            WHERE id = ANY(:ids)
        """), {"ids": ids, "motivo": MOTIVO})

        filas = db.execute(text("""
            SELECT v.empleado_id, v.numero_telefono, v.fecha, v.tipo_chip,
                   u.nombre_completo, UPPER(TRIM(u.nombre_englobado)) AS clave
            FROM venta_chips v
            JOIN usuarios u ON u.id = v.empleado_id
            WHERE v.id = ANY(:ids) AND u.activo = true
            ORDER BY v.empleado_id, v.fecha, v.hora, v.id
        """), {"ids": ids}).mappings().all()

        por_empleado: dict[int, list] = {}
        for f in filas:
            por_empleado.setdefault(f["empleado_id"], []).append(f)

        mensajes = 0
        sin_clave = []
        for empleado_id, lineas in por_empleado.items():
            clave = lineas[0]["clave"]
            if not clave:
                sin_clave.append(empleado_id)
                continue
            texto = armar_mensaje(_primer_nombre(lineas[0]["nombre_completo"], clave), lineas)
            db.execute(text("""
                INSERT INTO mensajes (clave, de_admin, autor_id, texto, canal)
                VALUES (:clave, true, :autor, :texto, :canal)
            """), {"clave": clave, "autor": AUTOR_ID, "texto": texto, "canal": CANAL})
            mensajes += 1

        db.commit()
        if sin_clave:
            log.warning("[incubadora-7m] Empleados activos sin nombre_englobado (sin mensaje): %s", sin_clave)
        log.info("[incubadora-7m] %s: %d líneas quitadas, %d mensajes mandados", hoy, len(ids), mensajes)
        return {"lineas": len(ids), "mensajes": mensajes}
    except Exception:
        db.rollback()
        log.exception("[incubadora-7m] Falló; no se cambió nada")
        raise
    finally:
        db.close()


def _segundos_hasta_la_siguiente(ahora: datetime) -> float:
    dia = ahora.date()
    if ahora.hour >= HORA_CORRIDA:
        dia += timedelta(days=1)
    siguiente = datetime(dia.year, dia.month, dia.day, HORA_CORRIDA, tzinfo=ZONA_MX)
    return max((siguiente - ahora).total_seconds(), 1)


def _trabajo_de_fondo() -> None:
    while True:
        espera = _segundos_hasta_la_siguiente(datetime.now(ZONA_MX))
        log.info("[incubadora-7m] Siguiente corrida en %.0f min", espera / 60)
        time.sleep(espera)
        try:
            ejecutar()
        except Exception:
            pass  # ya quedó en el log; se reintenta mañana
        time.sleep(60)  # no repetir dentro del mismo minuto


def iniciar() -> None:
    if _hilo_iniciado["si"] or os.getenv("INCUBADORA_7MESES") == "0":
        return
    _hilo_iniciado["si"] = True
    threading.Thread(target=_trabajo_de_fondo, name="incubadora-7m", daemon=True).start()
