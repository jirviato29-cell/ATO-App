-- ============================================================
-- MIGRACIÓN 011 — Pagos de recargas que vienen en el corte del módulo
-- Correr en Supabase ANTES de publicar app/recargas_cortes.py.
-- ============================================================
-- Un renglón por cada parte de un corte que se descontó de una recarga. No toca cortes_dia.

CREATE TABLE IF NOT EXISTS recargas_pagos (
    id          bigserial PRIMARY KEY,
    recarga_id  bigint NOT NULL REFERENCES recargas_control(id),
    corte_id    integer NOT NULL,   -- cortes_dia.id, sin FK para no estorbar a los cortes
    canal       text NOT NULL CHECK (canal IN ('telcel', 'yovoy', 'mayoreo')),
    monto       numeric(12,2) NOT NULL CHECK (monto > 0),
    creado_at   timestamptz NOT NULL DEFAULT NOW(),
    UNIQUE (recarga_id, corte_id, canal)
);
CREATE INDEX IF NOT EXISTS recargas_pagos_corte ON recargas_pagos (corte_id, canal);
ALTER TABLE recargas_pagos ENABLE ROW LEVEL SECURITY;

-- Para deshacer: DROP TABLE IF EXISTS recargas_pagos;
