-- ============================================================
-- MIGRACIÓN 006 — Guardar para siempre los archivos de WhatsApp
-- SIN EJECUTAR. Se corre en Supabase ANTES de publicar el servidor.
-- ============================================================
--
-- Hasta hoy bot_mensajes solo guardaba el media_id de Meta, y Meta borra
-- los archivos a las ~2 semanas. Desde esta migración el servidor baja cada
-- foto, audio, video o documento en cuanto llega y lo guarda en el bucket
-- privado "whatsapp-archivos". La pantalla lo lee de ahí.
--
-- Solo agrega columnas (tabla con RLS ya encendido) y un bucket privado nuevo
-- sin políticas: solo el servidor (service_role) lo puede leer o escribir.
-- No cambia ni borra nada que ya exista.

ALTER TABLE bot_mensajes
ADD COLUMN IF NOT EXISTS archivo_ruta text,            -- ruta dentro del bucket whatsapp-archivos
ADD COLUMN IF NOT EXISTS archivo_tipo text,            -- content-type (image/jpeg, audio/ogg, ...)
ADD COLUMN IF NOT EXISTS archivo_nombre text,          -- nombre del documento, si el cliente lo mandó
ADD COLUMN IF NOT EXISTS archivo_bytes integer,
ADD COLUMN IF NOT EXISTS archivo_guardado_at timestamptz,
ADD COLUMN IF NOT EXISTS archivo_error text,           -- 'caducado' si Meta ya lo borró; otro texto si falló
ADD COLUMN IF NOT EXISTS archivo_intentos integer NOT NULL DEFAULT 0,
ADD COLUMN IF NOT EXISTS contenido jsonb;              -- el mensaje completo tal como lo mandó WhatsApp

CREATE INDEX IF NOT EXISTS bot_mensajes_archivo_pendiente_idx
    ON bot_mensajes (id)
    WHERE media_id IS NOT NULL AND archivo_ruta IS NULL;

INSERT INTO storage.buckets (id, name, public, file_size_limit)
VALUES ('whatsapp-archivos', 'whatsapp-archivos', false, 52428800)   -- 50 MB por archivo
ON CONFLICT (id) DO NOTHING;
