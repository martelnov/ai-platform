#!/usr/bin/env python3
"""Read-only filesystem inventory into migration-023 PostgreSQL tables.

No unlink, rename, copy, chmod, or changes to InvokeAI databases occur here.
This program is deliberately a one-shot scanner; run periodically via the
AI Platform scheduler once its database credentials are wired in.
"""

import argparse
import hashlib
import os
import stat
import time
from pathlib import Path

MODEL_EXTENSIONS = frozenset({
    '.safetensors', '.ckpt', '.pt', '.pth', '.bin', '.gguf', '.onnx',
})


def iter_models(models_root):
    """Yield (absolute path, owner, visibility), never crossing symlink dirs.

    /users/test/mnt is the legacy disk and must not enter the inventory.
    Only direct user directories are considered. No private directory contents
    are included in output intended for another user.
    """
    root = Path(models_root)
    for name in ('common', 'users'):
        top = root / name
        if top.is_symlink() or not top.is_dir():
            continue
        stack = [(top, None if name == 'common' else '')]
        while stack:
            folder, owner = stack.pop()
            with os.scandir(folder) as entries:
                for entry in entries:
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if owner == '':
                            # Only directories immediately beneath users/ are users.
                            if entry.name in ('.', '..') or not entry.name:
                                continue
                            stack.append((Path(entry.path), entry.name))
                        elif owner == 'test' and entry.name == 'mnt' and Path(folder) == root / 'users' / 'test':
                            # Exclude only the known legacy mounted HDD.
                            continue
                        else:
                            stack.append((Path(entry.path), owner))
                    elif owner != '' and entry.is_file(follow_symlinks=False):
                        path = Path(entry.path)
                        if path.suffix.lower() in MODEL_EXTENSIONS:
                            yield path, owner, 'common' if owner is None else 'private'


def identity(st):
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def hash_stable_file(path, min_age_seconds=60, clock=time.time):
    """Hash completed regular files only, rejecting symlinks and concurrent writes.

    Return (sha256 hex, fstat) or None if file is too recent / changed.
    """
    try:
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
        fd = os.open(path, flags)
        try:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode):
                return None
            if clock() - before.st_mtime < min_age_seconds:
                return None
            digest = hashlib.sha256()
            with os.fdopen(fd, 'rb', closefd=False) as handle:
                for block in iter(lambda: handle.read(4 * 1024 * 1024), b''):
                    digest.update(block)
            after = os.fstat(fd)
            current = os.stat(path, follow_symlinks=False)
            if identity(before) != identity(after) or identity(before) != identity(current):
                return None
            if not stat.S_ISREG(current.st_mode):
                return None
            return digest.hexdigest(), current
        finally:
            os.close(fd)
    except (FileNotFoundError, PermissionError, IsADirectoryError, OSError):
        return None


class InventoryRepository:
    """Adapter for the actual migration 023 schema (psycopg3 connection)."""

    def __init__(self, conn):
        self.conn = conn

    def known_unchanged(self, path, st):
        row = self.conn.execute(
            """SELECT device_id, inode, size_bytes, mtime_ns, ctime_ns
               FROM model_files WHERE path = %s AND state = 'verified'""",
            (str(path),),
        ).fetchone()
        return row == identity(st) if row is not None else False

    def register(self, path, owner, visibility, sha, st):
        # Atomic registration; SHA uniqueness is enforced by PostgreSQL.
        with self.conn.transaction():
            self.conn.execute(
                """INSERT INTO model_blobs (sha256, size_bytes)
                   VALUES (%s, %s) ON CONFLICT (sha256) DO NOTHING""",
                (sha, st.st_size),
            )
            blob_id = self.conn.execute(
                'SELECT id FROM model_blobs WHERE sha256 = %s', (sha,),
            ).fetchone()[0]
            self.conn.execute(
                """INSERT INTO model_files
                   (path, filename, owner_code, visibility, size_bytes,
                    device_id, inode, mtime_ns, ctime_ns, blob_id,
                    state, verified_at, last_seen_at, updated_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,
                           'verified', now(), now(), now())
                   ON CONFLICT (path) DO UPDATE SET
                     filename = EXCLUDED.filename,
                     owner_code = EXCLUDED.owner_code,
                     visibility = EXCLUDED.visibility,
                     size_bytes = EXCLUDED.size_bytes,
                     device_id = EXCLUDED.device_id,
                     inode = EXCLUDED.inode,
                     mtime_ns = EXCLUDED.mtime_ns,
                     ctime_ns = EXCLUDED.ctime_ns,
                     blob_id = EXCLUDED.blob_id,
                     state = 'verified',
                     verified_at = now(),
                     last_seen_at = now(),
                     updated_at = now()""",
                (str(path), path.name, owner, visibility, st.st_size,
                 st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, blob_id),
            )
            count = self.conn.execute(
                "SELECT count(*) FROM model_files WHERE blob_id = %s AND state = 'verified'",
                (blob_id,),
            ).fetchone()[0]
        return count > 1


def scan(models_root, repo, min_age_seconds=60):
    stats = {'unchanged': 0, 'hashed': 0, 'duplicates': 0, 'deferred': 0}
    for path, owner, visibility in iter_models(models_root):
        try:
            st = os.stat(path, follow_symlinks=False)
            if not stat.S_ISREG(st.st_mode):
                continue
            if repo.known_unchanged(path, st):
                stats['unchanged'] += 1
                continue
            result = hash_stable_file(path, min_age_seconds=min_age_seconds)
            if result is None:
                stats['deferred'] += 1
                continue
            sha, st = result
            duplicate = repo.register(path, owner, visibility, sha, st)
            stats['hashed'] += 1
            stats['duplicates'] += int(duplicate)
        except FileNotFoundError:
            stats['deferred'] += 1
    return stats


def connection_kwargs(env=None):
    """Use the same DB_* environment and Docker password secret as control-plane.

    DATABASE_URL remains supported for standalone deployments.
    """
    env = os.environ if env is None else env
    if env.get('DATABASE_URL'):
        return {'conninfo': env['DATABASE_URL']}
    required = ('DB_HOST', 'DB_NAME', 'DB_USER', 'DB_PASSWORD_FILE')
    missing = [key for key in required if not env.get(key)]
    if missing:
        raise ValueError('Missing database configuration: ' + ', '.join(missing))
    password_file = Path(env['DB_PASSWORD_FILE'])
    password = password_file.read_text(encoding='utf-8').rstrip('\r\n')
    if not password:
        raise ValueError('Database password file is empty')
    port = int(env.get('DB_PORT') or '5432')
    if not 1 <= port <= 65535:
        raise ValueError('Invalid DB_PORT')
    return {
        'host': env['DB_HOST'], 'dbname': env['DB_NAME'],
        'user': env['DB_USER'], 'password': password, 'port': port,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description='AI Platform model inventory (no filesystem mutations)')
    parser.add_argument('--models-root', default='/AI/models')
    parser.add_argument('--min-age-seconds', type=int, default=60)
    args = parser.parse_args(argv)
    if args.min_age_seconds < 0:
        parser.error('min-age-seconds must be nonnegative')
    root = Path(args.models_root)
    if root.is_symlink() or not (root / 'common').is_dir() or not (root / 'users').is_dir():
        parser.error('model root must contain real common/ and users/ directories')
    try:
        db_args = connection_kwargs()
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    import psycopg
    with psycopg.connect(**db_args, autocommit=True) as conn:
        result = scan(root, InventoryRepository(conn), args.min_age_seconds)
    print(' '.join(f'{key}={value}' for key, value in result.items()))


if __name__ == '__main__':
    main()
