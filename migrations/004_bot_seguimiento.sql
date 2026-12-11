-- ============================================================
-- MIGRACIÓN 004 — Seguimiento de cada chat de WhatsApp
-- PENDIENTE: se ejecuta a mano en Supabase → SQL Editor ANTES de
-- publicar el servidor con la pantalla nueva. No la ejecuta la app.
-- ============================================================

-- Cada chat del bot lleva:
--   asignado_a        quién del equipo lo está atendiendo (texto libre, ej. "Evely").
--                     Es distinto de atendido_por, que guarda el usuario del sistema
--                     que contestó por última vez.
--   seguimiento       estado del trámite (lista fija en app/routers/bot_chats.py).
--   seguimiento_nota  motivo o comentario libre.
--   seguimiento_por / seguimiento_at   quién y cuándo lo cambió por última vez.
-- Solo agrega columnas a una tabla que ya tiene RLS encendido: no cambia permisos.

ALTER TABLE bot_conversaciones
ADD COLUMN IF NOT EXISTS asignado_a text,
ADD COLUMN IF NOT EXISTS seguimiento text,
ADD COLUMN IF NOT EXISTS seguimiento_nota text,
ADD COLUMN IF NOT EXISTS seguimiento_por text,
ADD COLUMN IF NOT EXISTS seguimiento_at timestamptz;

CREATE INDEX IF NOT EXISTS bot_conversaciones_seguimiento_idx
    ON bot_conversaciones (seguimiento);
