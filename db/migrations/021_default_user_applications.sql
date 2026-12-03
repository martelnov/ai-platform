-- AI Platform migration 021: automatically assign every enabled application
-- to every user through one stopped default workload per application.
-- A workload is the existing per-user application assignment/runtime record;
-- it is created stopped and does not start a container or reserve a GPU.
BEGIN;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM schema_migrations WHERE version = 20) THEN
        RAISE EXCEPTION 'Migration 020 must be applied before 021';
    END IF;
    IF EXISTS (SELECT 1 FROM schema_migrations WHERE version = 21) THEN
        RAISE EXCEPTION 'Migration 021 already applied';
    END IF;
END;
$$;

ALTER TABLE application_profiles
    ADD COLUMN is_default_for_user boolean NOT NULL DEFAULT false;

-- Every application must expose exactly one safe, non-running default profile
-- to users. ComfyUI starts from cpu-prep and may switch that same workload to
-- a reservation-backed GPU profile. Utility applications use their default
-- profile and mode=utility.
UPDATE application_profiles p
SET is_default_for_user = true
FROM applications a
WHERE a.id = p.application_id
  AND ((a.code = 'salamander' AND p.name = 'default')
    OR (a.code = 'comfyui' AND p.name = 'cpu-prep'));

DO $$
BEGIN
    IF EXISTS (
        SELECT a.id
        FROM applications a
        LEFT JOIN application_profiles p
          ON p.application_id = a.id
         AND p.enabled = true
         AND p.is_default_for_user = true
        WHERE a.enabled = true
        GROUP BY a.id
        HAVING count(p.id) <> 1
    ) THEN
        RAISE EXCEPTION 'Every enabled application must have exactly one enabled default user profile';
    END IF;
    IF EXISTS (
        SELECT 1 FROM application_profiles p
        JOIN applications a ON a.id = p.application_id
        WHERE a.enabled = true AND p.enabled = true
          AND p.is_default_for_user = true
          AND (p.requires_reservation = true OR p.gpu_min <> 0)
    ) THEN
        RAISE EXCEPTION 'Default user profiles must not require a GPU reservation';
    END IF;
END;
$$;

CREATE UNIQUE INDEX application_profiles_one_default_per_app
    ON application_profiles(application_id)
    WHERE is_default_for_user = true;

-- Protect idempotent assignment even if two provisioning events race.
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM workloads
        GROUP BY user_id, application_profile_id
        HAVING count(*) > 1
    ) THEN
        RAISE EXCEPTION 'Duplicate user/application-profile workloads exist; reconcile before migration 021';
    END IF;
END;
$$;

CREATE UNIQUE INDEX workloads_user_application_profile_unique
    ON workloads(user_id, application_profile_id);

CREATE OR REPLACE FUNCTION assert_application_has_default_profile(p_application_id bigint)
RETURNS void
LANGUAGE plpgsql
AS $$
DECLARE
    v_enabled boolean;
    v_default_count integer;
BEGIN
    SELECT enabled INTO v_enabled
    FROM applications WHERE id = p_application_id;
    IF NOT FOUND OR v_enabled = false THEN
        RETURN;
    END IF;

    SELECT count(*) INTO v_default_count
    FROM application_profiles
    WHERE application_id = p_application_id
      AND enabled = true AND is_default_for_user = true;

    IF v_default_count <> 1 THEN
        RAISE EXCEPTION 'Enabled application % must have exactly one enabled default user profile', p_application_id;
    END IF;
END;
$$;

CREATE OR REPLACE FUNCTION assert_application_default_from_application_trigger()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    PERFORM assert_application_has_default_profile(NEW.id);
    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION assert_application_default_from_profile_trigger()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    PERFORM assert_application_has_default_profile(NEW.application_id);
    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION assert_application_default_after_profile_delete_trigger()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    PERFORM assert_application_has_default_profile(OLD.application_id);
    RETURN OLD;
END;
$$;

CREATE OR REPLACE FUNCTION provision_default_workloads_for_user(p_user_id bigint)
RETURNS void
LANGUAGE plpgsql
AS $$
DECLARE
    v_host_count integer;
    v_host_id bigint;
    v_application_id bigint;
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM users u
        JOIN user_connectors uc ON uc.user_id = u.id
        WHERE u.id = p_user_id AND u.enabled = true
          AND uc.connector_type = 'tailscale' AND uc.enabled = true
    ) THEN
        RETURN;
    END IF;

    SELECT count(*), min(id)
      INTO v_host_count, v_host_id
      FROM hosts WHERE enabled = true;
    IF v_host_count <> 1 THEN
        RAISE EXCEPTION 'Default application assignment requires exactly one enabled host';
    END IF;

    IF EXISTS (
        SELECT 1 FROM application_profiles p
        JOIN applications a ON a.id = p.application_id
        WHERE a.enabled = true AND p.enabled = true
          AND p.is_default_for_user = true
          AND (p.requires_reservation = true OR p.gpu_min <> 0)
    ) THEN
        RAISE EXCEPTION 'Default user profiles must not require a GPU reservation';
    END IF;

    FOR v_application_id IN
        SELECT a.id
        FROM applications a
        JOIN application_profiles p ON p.application_id = a.id
        WHERE a.enabled = true AND p.enabled = true
          AND p.is_default_for_user = true
        ORDER BY a.id
    LOOP
        -- Serialize assignment per user/application. This also makes retries
        -- and concurrent user/app provisioning deterministic.
        PERFORM pg_advisory_xact_lock(
            hashtextextended('default-workload:' || p_user_id::text || ':' || v_application_id::text, 0)
        );

        INSERT INTO workloads (
            user_id, host_id, application_profile_id, connector_id,
            reservation_id, mode, status
        )
        SELECT
            u.id,
            v_host_id,
            p.id,
            uc.id,
            NULL,
            CASE
                WHEN a.config->>'kind' = 'utility' THEN 'utility'
                WHEN p.gpu_min > 0 THEN 'gpu'
                ELSE 'preparation'
            END,
            'stopped'
        FROM users u
        JOIN user_connectors uc ON uc.user_id = u.id
        JOIN applications a ON a.id = v_application_id AND a.enabled = true
        JOIN application_profiles p ON p.application_id = a.id
             AND p.is_default_for_user = true AND p.enabled = true
        WHERE u.id = p_user_id AND u.enabled = true
          AND uc.connector_type = 'tailscale' AND uc.enabled = true
          -- A non-default ComfyUI profile may already be the user's single
          -- workload. Never create a second workload for the same app.
          AND NOT EXISTS (
              SELECT 1
              FROM workloads existing
              JOIN application_profiles existing_profile
                ON existing_profile.id = existing.application_profile_id
              WHERE existing.user_id = u.id
                AND existing_profile.application_id = a.id
          )
        ON CONFLICT DO NOTHING;
    END LOOP;
END;
$$;

CREATE OR REPLACE FUNCTION provision_default_workloads_for_connector_trigger()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF NEW.connector_type = 'tailscale' AND NEW.enabled = true THEN
        PERFORM provision_default_workloads_for_user(NEW.user_id);
    END IF;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION provision_default_workloads_for_user_trigger()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF NEW.enabled = true THEN
        PERFORM provision_default_workloads_for_user(NEW.id);
    END IF;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION provision_default_workloads_for_profile_trigger()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    v_enabled boolean;
    v_user_id bigint;
BEGIN
    IF NEW.is_default_for_user = true AND NEW.enabled = true THEN
        SELECT enabled INTO v_enabled FROM applications WHERE id = NEW.application_id;
        IF v_enabled = true THEN
            FOR v_user_id IN
                SELECT uc.user_id
                FROM user_connectors uc
                JOIN users u ON u.id = uc.user_id
                WHERE uc.connector_type = 'tailscale'
                  AND uc.enabled = true AND u.enabled = true
                ORDER BY uc.user_id
            LOOP
                PERFORM provision_default_workloads_for_user(v_user_id);
            END LOOP;
        END IF;
    END IF;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION provision_default_workloads_for_application_trigger()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    v_user_id bigint;
BEGIN
    IF NEW.enabled = true THEN
        FOR v_user_id IN
            SELECT uc.user_id
            FROM user_connectors uc
            JOIN users u ON u.id = uc.user_id
            WHERE uc.connector_type = 'tailscale'
              AND uc.enabled = true AND u.enabled = true
            ORDER BY uc.user_id
        LOOP
            PERFORM provision_default_workloads_for_user(v_user_id);
        END LOOP;
    END IF;
    RETURN NEW;
END;
$$;

-- Deferred checks allow an application and its default profile to be
-- registered in either order inside one migration transaction, but prevent
-- committing an enabled application without exactly one enabled default.
DROP TRIGGER IF EXISTS applications_require_default_profile ON applications;
CREATE CONSTRAINT TRIGGER applications_require_default_profile
AFTER INSERT OR UPDATE ON applications
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW EXECUTE FUNCTION assert_application_default_from_application_trigger();

DROP TRIGGER IF EXISTS application_profiles_require_default_profile ON application_profiles;
CREATE CONSTRAINT TRIGGER application_profiles_require_default_profile
AFTER INSERT OR UPDATE ON application_profiles
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW EXECUTE FUNCTION assert_application_default_from_profile_trigger();

DROP TRIGGER IF EXISTS application_profiles_require_default_after_delete ON application_profiles;
CREATE CONSTRAINT TRIGGER application_profiles_require_default_after_delete
AFTER DELETE ON application_profiles
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW EXECUTE FUNCTION assert_application_default_after_profile_delete_trigger();

DROP TRIGGER IF EXISTS users_default_workloads_insert ON users;
CREATE TRIGGER users_default_workloads_insert
AFTER INSERT ON users
FOR EACH ROW EXECUTE FUNCTION provision_default_workloads_for_user_trigger();

DROP TRIGGER IF EXISTS users_default_workloads_enable ON users;
CREATE TRIGGER users_default_workloads_enable
AFTER UPDATE OF enabled ON users
FOR EACH ROW EXECUTE FUNCTION provision_default_workloads_for_user_trigger();

DROP TRIGGER IF EXISTS user_connectors_default_workloads_insert ON user_connectors;
CREATE TRIGGER user_connectors_default_workloads_insert
AFTER INSERT ON user_connectors
FOR EACH ROW EXECUTE FUNCTION provision_default_workloads_for_connector_trigger();

DROP TRIGGER IF EXISTS user_connectors_default_workloads_enable ON user_connectors;
CREATE TRIGGER user_connectors_default_workloads_enable
AFTER UPDATE OF enabled ON user_connectors
FOR EACH ROW EXECUTE FUNCTION provision_default_workloads_for_connector_trigger();

DROP TRIGGER IF EXISTS application_profiles_default_workloads_insert ON application_profiles;
CREATE TRIGGER application_profiles_default_workloads_insert
AFTER INSERT ON application_profiles
FOR EACH ROW EXECUTE FUNCTION provision_default_workloads_for_profile_trigger();

DROP TRIGGER IF EXISTS application_profiles_default_workloads_update ON application_profiles;
CREATE TRIGGER application_profiles_default_workloads_update
AFTER UPDATE OF is_default_for_user, enabled ON application_profiles
FOR EACH ROW EXECUTE FUNCTION provision_default_workloads_for_profile_trigger();

DROP TRIGGER IF EXISTS applications_default_workloads_insert ON applications;
CREATE TRIGGER applications_default_workloads_insert
AFTER INSERT ON applications
FOR EACH ROW EXECUTE FUNCTION provision_default_workloads_for_application_trigger();

DROP TRIGGER IF EXISTS applications_default_workloads_enable ON applications;
CREATE TRIGGER applications_default_workloads_enable
AFTER UPDATE OF enabled ON applications
FOR EACH ROW EXECUTE FUNCTION provision_default_workloads_for_application_trigger();

-- Backfill every existing enabled user with a Tailscale connector. Existing
-- workloads (including an active ComfyUI GPU profile) are preserved.
DO $$
DECLARE
    v_user_id bigint;
BEGIN
    FOR v_user_id IN
        SELECT uc.user_id
        FROM user_connectors uc
        JOIN users u ON u.id = uc.user_id
        WHERE uc.connector_type = 'tailscale'
          AND uc.enabled = true AND u.enabled = true
        ORDER BY uc.user_id
    LOOP
        PERFORM provision_default_workloads_for_user(v_user_id);
    END LOOP;
END;
$$;

INSERT INTO schema_migrations(version) VALUES (21);
COMMIT;
