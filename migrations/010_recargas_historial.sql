-- ============================================================
-- MIGRACIÓN 010 — Historial y saldo del teléfono principal de recargas
-- Correr en Supabase ANTES de publicar app/routers/recargas.py.
-- ============================================================
-- El saldo no se guarda: se calcula = saldo inicial + saldo agregado - recargas mandadas.

CREATE TABLE IF NOT EXISTS recargas_saldo (
    id                bigserial PRIMARY KEY,
    compania          text NOT NULL CHECK (compania IN ('telcel', 'yovoy')),
    fecha             date NOT NULL,
    monto             numeric(12,2) NOT NULL CHECK (monto > 0),
    inicial           boolean NOT NULL DEFAULT false,  -- con cuánto se empezó a contar
    orden             numeric,                         -- renglón del Excel; NULL = capturado en el sistema
    cancelada         boolean NOT NULL DEFAULT false,
    cancelada_por_id  integer REFERENCES usuarios(id),
    registrada_por_id integer REFERENCES usuarios(id),
    creado_at         timestamptz NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS recargas_saldo_un_inicial ON recargas_saldo (compania) WHERE inicial AND NOT cancelada;
ALTER TABLE recargas_saldo ENABLE ROW LEVEL SECURITY;

ALTER TABLE recargas_control ADD COLUMN IF NOT EXISTS concepto text;   -- para qué fue, en las internas
ALTER TABLE recargas_control ADD COLUMN IF NOT EXISTS orden numeric;
CREATE UNIQUE INDEX IF NOT EXISTS recargas_control_orden ON recargas_control (compania, orden) WHERE orden IS NOT NULL;
-- deuda = 0: recarga interna, baja el saldo pero nadie la debe
ALTER TABLE recargas_control DROP CONSTRAINT IF EXISTS recargas_control_deuda_check;
ALTER TABLE recargas_control ADD CONSTRAINT recargas_control_deuda_check CHECK (deuda >= 0);
