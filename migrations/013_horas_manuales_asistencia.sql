-- ============================================================
-- MIGRACIÓN 013 — Horas corregidas a mano en Acumulado semanal
-- Correr en Supabase ANTES de publicar el backend que la usa.
-- ============================================================
-- No toca la tabla asistencia: las checadas originales quedan intactas.
-- Cada corrección es un renglón nuevo; al cambiarla o quitarla, el anterior se marca anulado (historial).

CREATE TABLE IF NOT EXISTS horas_manuales_asistencia (
    id              bigserial PRIMARY KEY,
    clave           text NOT NULL,      -- UPPER(TRIM(nombre_englobado)) o username si no tiene
    usuario_id      integer NOT NULL REFERENCES usuarios(id),
    fecha           date NOT NULL,
    entrada         time NOT NULL,
    salida          time NOT NULL,
    minutos_comida  integer NOT NULL DEFAULT 0 CHECK (minutos_comida >= 0),
    nota            text,
    creado_por      integer REFERENCES usuarios(id),
    creado_at       timestamptz NOT NULL DEFAULT NOW(),
    anulado_por     integer REFERENCES usuarios(id),
    anulado_at      timestamptz,
    CHECK (salida > entrada)
);
-- Una sola corrección vigente por persona y día
CREATE UNIQUE INDEX IF NOT EXISTS horas_manuales_vigente
    ON horas_manuales_asistencia (clave, fecha) WHERE anulado_at IS NULL;
ALTER TABLE horas_manuales_asistencia ENABLE ROW LEVEL SECURITY;

-- Para deshacer: DROP TABLE IF EXISTS horas_manuales_asistencia;
