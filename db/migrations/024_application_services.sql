-- AI Platform migration 024: database-driven public service definitions.
-- Services are presentation/routing metadata stored in applications.config JSONB.
-- The existing Salamander proxy remains unchanged; this migration stores metadata only.
-- Direct services are never proxied by the user gateway.
BEGIN;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM schema_migrations WHERE version = 23) THEN
        RAISE EXCEPTION 'Migration 023 must be applied before 024';
    END IF;
    IF EXISTS (SELECT 1 FROM schema_migrations WHERE version = 24) THEN
        RAISE EXCEPTION 'Migration 024 already applied';
    END IF;
END;
$$;

UPDATE applications
SET config = config || '{"services":[{"id":"webui","name":"ComfyUI","port":8188,"target_port":8188,"exposure":"direct","scheme":"https","public":true,"primary":true}]}'::jsonb,
    updated_at = now()
WHERE code = 'comfyui';

UPDATE applications
SET config = config || '{"services":[{"id":"webui","name":"InvokeAI","port":9090,"target_port":9090,"exposure":"direct","scheme":"https","public":true,"primary":true}]}'::jsonb,
    updated_at = now()
WHERE code = 'invokeai';

UPDATE applications
SET config = config || '{"services":[{"id":"webui","name":"WebUI","port":8443,"target_port":8090,"exposure":"proxy","scheme":"https","public":true,"primary":true}]}'::jsonb,
    updated_at = now()
WHERE code = 'salamander';

INSERT INTO schema_migrations(version) VALUES (24);
COMMIT;
