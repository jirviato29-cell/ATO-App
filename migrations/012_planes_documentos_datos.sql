-- MIGRACIÓN 012 — Datos leídos del contrato (nombre, RFC, domicilio, equipo) para llenar
-- los formatos del CAD. Correr en Supabase ANTES de publicar el servidor.
-- Solo agrega una columna vacía a planes_documentos.
ALTER TABLE planes_documentos ADD COLUMN IF NOT EXISTS datos jsonb;
