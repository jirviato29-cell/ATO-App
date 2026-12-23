-- ============================================================
-- MIGRACIÓN 008 — Control de recargas (Telcel y YOVOY)
-- Correr en Supabase ANTES de publicar app/routers/recargas.py.
-- ============================================================
-- Solo crea dos tablas nuevas; no toca cortes_dia ni nada existente.
-- RLS encendido y sin políticas: solo entra el servidor.

-- Personas de mayoreo. porcentaje = recarga extra sobre lo que pagan (5 = paga 600, recibe 630).
CREATE TABLE IF NOT EXISTS recargas_personas (
    id          serial PRIMARY KEY,
    nombre      text NOT NULL UNIQUE,
    modulo_id   integer NOT NULL REFERENCES modulos(id),
    porcentaje  numeric(5,2) NOT NULL DEFAULT 5 CHECK (porcentaje >= 0 AND porcentaje <= 20)
);

CREATE TABLE IF NOT EXISTS recargas_control (
    id                bigserial PRIMARY KEY,
    fecha             date NOT NULL,
    compania          text NOT NULL CHECK (compania IN ('telcel', 'yovoy')),
    modulo_id         integer NOT NULL REFERENCES modulos(id),
    persona_id        integer REFERENCES recargas_personas(id),  -- NULL = la debe el módulo
    deuda             numeric(12,2) NOT NULL CHECK (deuda > 0),    -- lo que tienen que pagar
    recarga           numeric(12,2) NOT NULL CHECK (recarga > 0),  -- saldo que se les mandó
    pagada_fecha      date,                                        -- NULL = todavía la deben
    pagada_por_id     integer REFERENCES usuarios(id),
    cancelada         boolean NOT NULL DEFAULT false,              -- capturada por error
    cancelada_por_id  integer REFERENCES usuarios(id),
    registrada_por_id integer REFERENCES usuarios(id),
    creado_at         timestamptz NOT NULL DEFAULT NOW()
);

ALTER TABLE recargas_personas ENABLE ROW LEVEL SECURITY;
ALTER TABLE recargas_control ENABLE ROW LEVEL SECURITY;

-- Para deshacer: DROP TABLE IF EXISTS recargas_control, recargas_personas;
