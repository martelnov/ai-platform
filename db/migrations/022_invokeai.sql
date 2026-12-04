-- AI Platform migration 022: register InvokeAI in a deliberately DISABLED state.
-- No workloads are created by migration 021 while the application is disabled.
-- Enable only after the actual runtime, first-run admin setup and access controls
-- have been validated on the target host.
BEGIN;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM schema_migrations WHERE version = 21) THEN
        RAISE EXCEPTION 'Migration 021 must be applied before 022';
    END IF;
    IF EXISTS (SELECT 1 FROM schema_migrations WHERE version = 22) THEN
        RAISE EXCEPTION 'Migration 022 already applied';
    END IF;
    IF EXISTS (SELECT 1 FROM applications WHERE code = 'invokeai') THEN
        RAISE EXCEPTION 'InvokeAI already registered: inspect before migration';
    END IF;
END;
$$;

-- Keep disabled: InvokeAI's first-run admin account must be created privately.
-- Image tag is deliberately pinned by the operator before activation; 'latest'
-- is a staging placeholder and must not be used for a production rollout.
INSERT INTO applications (code, name, image, ports, enabled, config)
VALUES (
    'invokeai',
    'InvokeAI',
    'ghcr.io/invoke-ai/invokeai:latest',
    '[9090]'::jsonb,
    false,
    '{"runtime":"generic-docker-v1","kind":"invokeai","start_policy":"on_demand","single_instance_per_user":true}'::jsonb
);

-- Exactly one reservation-free default for the auto-assignment trigger in 021.
-- Each user will receive ONE stopped workload upon later enabling InvokeAI.
-- Existing workload profile selection must be managed separately by the UI.
INSERT INTO application_profiles (
    application_id, name, requires_reservation,
    cpu_limit, memory_limit_bytes, gpu_min, gpu_max,
    command, environment, config, enabled, is_default_for_user
)
SELECT
    a.id, v.name, v.reservation, v.cpus, v.memory,
    v.gpus, v.gpus, NULL,
    '{"INVOKEAI_ROOT":"/invokeai","INVOKEAI_HOST":"0.0.0.0","INVOKEAI_PORT":"9090","INVOKEAI_GENERATION_DEVICES":"auto","HOME":"/invokeai"}'::jsonb,
    '{"pids_limit":256}'::jsonb,
    true, v.is_default
FROM applications a
CROSS JOIN (
    VALUES
        ('cpu-prep'::text, false, 2.00::numeric, 4294967296::bigint, 0, true),
        ('gpu-1'::text, true,  4.00::numeric, 17179869184::bigint, 1, false),
        ('gpu-2'::text, true,  8.00::numeric, 34359738368::bigint, 2, false),
        ('gpu-3'::text, true, 12.00::numeric, 51539607552::bigint, 3, false),
        ('gpu-4'::text, true, 16.00::numeric, 68719476736::bigint, 4, false)
) AS v(name, reservation, cpus, memory, gpus, is_default)
WHERE a.code = 'invokeai';

-- Validate the staged definition before recording the schema version.
DO $$
BEGIN
    IF (SELECT count(*) FROM application_profiles p
        JOIN applications a ON a.id = p.application_id
        WHERE a.code = 'invokeai' AND p.is_default_for_user = true
          AND p.enabled = true AND p.requires_reservation = false
          AND p.gpu_min = 0 AND p.gpu_max = 0) <> 1 THEN
        RAISE EXCEPTION 'InvokeAI must have exactly one safe default profile';
    END IF;
    IF (SELECT enabled FROM applications WHERE code = 'invokeai') IS DISTINCT FROM false THEN
        RAISE EXCEPTION 'InvokeAI must remain disabled after migration 022';
    END IF;
END;
$$;

INSERT INTO schema_migrations(version) VALUES (22);
COMMIT;
