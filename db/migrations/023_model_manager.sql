-- AI Platform migration 023: model inventory and sync bookkeeping.
-- Schema only: no filesystem writes, hashing, promotion, or user publication.
-- The model scanner must normalize and authorize paths under /AI/models;
-- database constraints alone do not establish filesystem security.
BEGIN;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM schema_migrations WHERE version = 22) THEN
        RAISE EXCEPTION 'Migration 022 must be applied before 023';
    END IF;
    IF EXISTS (SELECT 1 FROM schema_migrations WHERE version = 23) THEN
        RAISE EXCEPTION 'Migration 023 already applied';
    END IF;
END;
$$;

-- Binary identity is independent from pathname or original filename.
-- UNIQUE SHA-256 also serializes concurrent attempts to register the same bytes.
CREATE TABLE model_blobs (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    sha256 CHAR(64) NOT NULL UNIQUE,
    size_bytes BIGINT NOT NULL CHECK (size_bytes >= 0),
    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (sha256 ~ '^[0-9a-f]{64}$')
);

-- Every observed path remains a separate record, even if its content is shared.
-- An unverified file has blob_id NULL; never deduplicate such a file.
CREATE TABLE model_files (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    path TEXT NOT NULL UNIQUE,
    filename TEXT NOT NULL,
    owner_code TEXT,
    visibility TEXT NOT NULL CHECK (visibility IN ('common', 'private')),
    size_bytes BIGINT NOT NULL CHECK (size_bytes >= 0),
    device_id BIGINT,
    inode BIGINT,
    mtime_ns BIGINT,
    ctime_ns BIGINT,
    blob_id BIGINT REFERENCES model_blobs(id) ON DELETE RESTRICT,
    state TEXT NOT NULL DEFAULT 'pending'
        CHECK (state IN ('pending', 'hashing', 'verified', 'changed', 'missing', 'error')),
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    verified_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK ((visibility = 'common' AND owner_code IS NULL)
        OR (visibility = 'private' AND owner_code IS NOT NULL AND length(owner_code) > 0)),
    CHECK (blob_id IS NULL OR state IN ('verified', 'missing')),
    CHECK (blob_id IS NULL OR verified_at IS NOT NULL)
);

CREATE INDEX idx_model_files_blob ON model_files(blob_id) WHERE blob_id IS NOT NULL;
CREATE INDEX idx_model_files_owner ON model_files(owner_code, state);
CREATE INDEX idx_model_files_scan ON model_files(state, last_seen_at);
CREATE INDEX idx_model_files_size ON model_files(size_bytes);

-- Per-instance bookkeeping for InvokeAI's in-place model registration.
-- No direct modifications to InvokeAI's own SQLite database.
CREATE TABLE model_sync (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    model_file_id BIGINT NOT NULL REFERENCES model_files(id) ON DELETE CASCADE,
    application_code TEXT NOT NULL,
    instance_key TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending'
        CHECK (state IN ('pending', 'synced', 'retry', 'unsupported', 'error')),
    remote_model_key TEXT,
    last_error TEXT,
    last_attempt_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (model_file_id, application_code, instance_key)
);

CREATE INDEX idx_model_sync_pending
    ON model_sync(application_code, state, last_attempt_at)
    WHERE state IN ('pending', 'retry');

INSERT INTO schema_migrations(version) VALUES (23);
COMMIT;
