-- ============================================================
-- MIGRACIÓN 007 — Documentación de planes tarifarios
-- Correr en Supabase ANTES de publicar el servidor con
-- app/routers/planes_documentacion.py.
-- ============================================================
-- Quien vende el plan sube 4 documentos: INE frente, INE reverso (fotos),
-- contrato y hoja de buró (PDF). Administración los revisa; al aprobarlos,
-- planes_tarifarios.contrato_listo pasa a true y el plan aparece en PLANES.
--
-- Solo crea una tabla y un bucket nuevos; no cambia nada de lo que ya existe.
-- RLS encendido y sin políticas: solo entra el servidor. Bucket PRIVADO.

CREATE TABLE IF NOT EXISTS planes_documentos (
    id              bigserial PRIMARY KEY,
    plan_id         integer NOT NULL REFERENCES planes_tarifarios(id) ON DELETE CASCADE,
    tipo            text NOT NULL CHECK (tipo IN ('ine_frente', 'ine_reverso', 'contrato', 'buro')),
    ruta            text NOT NULL,          -- ruta dentro del bucket planes-documentos
    archivo_tipo    text NOT NULL,
    archivo_nombre  text,
    motivo_rechazo  text,                   -- lleno = administración pidió volver a subirlo
    subido_por_id   integer REFERENCES usuarios(id),
    subido_at       timestamptz NOT NULL DEFAULT NOW(),
    UNIQUE (plan_id, tipo)
);

ALTER TABLE planes_documentos ENABLE ROW LEVEL SECURITY;

INSERT INTO storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
VALUES ('planes-documentos', 'planes-documentos', false, 10485760,
        ARRAY['image/jpeg', 'image/png', 'application/pdf'])
ON CONFLICT (id) DO NOTHING;

-- Para deshacer: DROP TABLE IF EXISTS planes_documentos;
