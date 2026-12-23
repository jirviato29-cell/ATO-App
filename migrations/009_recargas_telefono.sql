-- ============================================================
-- MIGRACIÓN 009 — Número de celular en el control de recargas
-- Correr en Supabase ANTES de publicar app/routers/recargas.py.
-- ============================================================
-- Número al que se le manda la recarga: uno por compañía para cada módulo o persona.
-- Los números se cargan directo en Supabase, no van en el repositorio.

CREATE TABLE IF NOT EXISTS recargas_telefonos (
    id          serial PRIMARY KEY,
    compania    text NOT NULL CHECK (compania IN ('telcel', 'yovoy')),
    modulo_id   integer REFERENCES modulos(id),
    persona_id  integer REFERENCES recargas_personas(id),
    telefono    text NOT NULL CHECK (telefono ~ '^[0-9]{10}$'),
    CHECK ((modulo_id IS NULL) <> (persona_id IS NULL)),
    UNIQUE (compania, modulo_id),
    UNIQUE (compania, persona_id)
);
ALTER TABLE recargas_telefonos ENABLE ROW LEVEL SECURITY;

-- Número que se usó en cada recarga
ALTER TABLE recargas_control ADD COLUMN IF NOT EXISTS telefono text;

-- Para deshacer: DROP TABLE recargas_telefonos; ALTER TABLE recargas_control DROP COLUMN telefono;
