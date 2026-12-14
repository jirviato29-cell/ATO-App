-- ============================================================
-- MIGRACIÓN 005 — Buzón de planes tarifarios
-- AÚN NO EJECUTADA. Correr en Supabase ANTES de publicar el
-- servidor con app/routers/buzon_planes.py.
-- ============================================================

-- Desde CHATS WHATSAPP, administración "asigna" un plan (el chat del cliente con su
-- ficha y sus fotos de INE) a una persona del equipo (ej. Evelyn). Esa persona lo ve
-- en su BUZÓN DE PLANES y los dos platican sobre ese plan con texto e imágenes.
--
-- Solo crea tablas nuevas; no cambia las tablas que ya existen. Las tablas nuevas
-- llevan RLS encendido y sin políticas: nadie entra con la llave pública, solo el
-- servidor (que entra como postgres). Las fotos viven en el bucket PRIVADO
-- mensajes-archivos, carpeta buzon/<id del plan>/.

CREATE TABLE IF NOT EXISTS buzon_planes (
    id                  bigserial PRIMARY KEY,
    conversacion_id     bigint REFERENCES bot_conversaciones(id) ON DELETE SET NULL,
    wa_id               text NOT NULL,
    cliente_nombre      text,
    datos               jsonb NOT NULL DEFAULT '{}'::jsonb,   -- copia de la ficha al asignar
    asignado_a_id       integer NOT NULL REFERENCES usuarios(id),
    asignado_por_id     integer REFERENCES usuarios(id),
    estado              text NOT NULL DEFAULT 'abierto' CHECK (estado IN ('abierto', 'cerrado')),
    no_leidos_asignado  integer NOT NULL DEFAULT 0,   -- lo que la persona asignada no ha visto
    no_leidos_admin     integer NOT NULL DEFAULT 0,   -- lo que administración no ha visto
    ultimo_mensaje_at   timestamptz NOT NULL DEFAULT NOW(),
    creado_at           timestamptz NOT NULL DEFAULT NOW(),
    actualizado_at      timestamptz NOT NULL DEFAULT NOW(),
    cerrado_at          timestamptz,
    cerrado_por_id      integer REFERENCES usuarios(id)
);

-- Un solo plan abierto por chat (reasignar mueve el mismo hilo a otra persona)
CREATE UNIQUE INDEX IF NOT EXISTS buzon_planes_abierto_por_chat
    ON buzon_planes (conversacion_id) WHERE estado = 'abierto';
CREATE INDEX IF NOT EXISTS buzon_planes_asignado_idx
    ON buzon_planes (asignado_a_id, estado);

CREATE TABLE IF NOT EXISTS buzon_planes_fotos (
    id              bigserial PRIMARY KEY,
    plan_id         bigint NOT NULL REFERENCES buzon_planes(id) ON DELETE CASCADE,
    origen_media_id text,          -- media_id de WhatsApp de donde se copió
    ruta            text NOT NULL, -- ruta dentro del bucket privado mensajes-archivos
    tipo            text NOT NULL,
    recibida_at     timestamptz,   -- cuándo la mandó el cliente
    creado_at       timestamptz NOT NULL DEFAULT NOW(),
    UNIQUE (plan_id, origen_media_id)
);

CREATE TABLE IF NOT EXISTS buzon_planes_mensajes (
    id              bigserial PRIMARY KEY,
    plan_id         bigint NOT NULL REFERENCES buzon_planes(id) ON DELETE CASCADE,
    autor_id        integer REFERENCES usuarios(id),
    de_admin        boolean NOT NULL,
    sistema         boolean NOT NULL DEFAULT FALSE,  -- avisos automáticos (asignado, reasignado, cerrado)
    texto           text NOT NULL DEFAULT '',
    archivo_ruta    text,
    archivo_tipo    text,
    archivo_nombre  text,
    creado_at       timestamptz NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS buzon_planes_mensajes_plan_idx
    ON buzon_planes_mensajes (plan_id, id);

ALTER TABLE buzon_planes ENABLE ROW LEVEL SECURITY;
ALTER TABLE buzon_planes_fotos ENABLE ROW LEVEL SECURITY;
ALTER TABLE buzon_planes_mensajes ENABLE ROW LEVEL SECURITY;

-- Para deshacer (borra todo lo del buzón; las fotos copiadas quedan en el bucket):
-- DROP TABLE IF EXISTS buzon_planes_mensajes, buzon_planes_fotos, buzon_planes;
