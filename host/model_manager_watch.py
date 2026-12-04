#!/usr/bin/env python3
"""Non-destructive model inventory watcher (inotify plus periodic reconciliation).

Run on AILAB1, where /AI/models is mounted. Watches are installed on each
real subdirectory, including nested mountpoints. NFS changes from another
machine are discovered by periodic scans rather than inotify.
"""

import argparse
import ctypes
import errno
import os
import select
import signal
import struct
import time
from pathlib import Path

from model_manager_scanner import InventoryRepository, connection_kwargs, scan

# Linux inotify API, using only the Python standard library.
IN_MODIFY = 0x00000002
IN_ATTRIB = 0x00000004
IN_CLOSE_WRITE = 0x00000008
IN_MOVED_FROM = 0x00000040
IN_MOVED_TO = 0x00000080
IN_CREATE = 0x00000100
IN_DELETE = 0x00000200
IN_DELETE_SELF = 0x00000400
IN_MOVE_SELF = 0x00000800
IN_Q_OVERFLOW = 0x00004000
IN_IGNORED = 0x00008000
IN_ISDIR = 0x40000000
MASK = (IN_CLOSE_WRITE | IN_MOVED_FROM | IN_MOVED_TO | IN_CREATE |
        IN_DELETE | IN_DELETE_SELF | IN_MOVE_SELF | IN_ATTRIB)
EVENT = struct.Struct('iIII')
LIBC = ctypes.CDLL(None, use_errno=True)
LIBC.inotify_init1.argtypes = [ctypes.c_int]
LIBC.inotify_init1.restype = ctypes.c_int
LIBC.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
LIBC.inotify_add_watch.restype = ctypes.c_int
LIBC.inotify_rm_watch.argtypes = [ctypes.c_int, ctypes.c_int]
LIBC.inotify_rm_watch.restype = ctypes.c_int


def watch_directories(root):
    """Find real directories, crossing mountpoints but not following symlinks."""
    root = Path(root)
    for top in (root / 'common', root / 'users'):
        if top.is_symlink() or not top.is_dir():
            continue
        for folder, dirs, _files in os.walk(top, topdown=True, followlinks=False):
            folder_path = Path(folder)
            if folder_path == root / 'users':
                # User homes only, not loose subdirectories under users/.
                dirs[:] = [d for d in dirs if not (folder_path / d).is_symlink()]
            else:
                dirs[:] = [d for d in dirs if not (folder_path / d).is_symlink()
                           and not (folder_path == root / 'users' / 'test' and d == 'mnt')]
            yield folder_path


class DirectoryWatcher:
    def __init__(self):
        fd = LIBC.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK)
        if fd < 0:
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code))
        self.fd = fd
        self.paths = {}  # path -> (watch descriptor, device, inode)

    def close(self):
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1

    def refresh(self, root):
        """Refresh watches, including mounts and directories created since last scan."""
        desired = set(watch_directories(root))
        for path, (wd, dev, ino) in list(self.paths.items()):
            try:
                st = path.stat()
                stale = (st.st_dev, st.st_ino) != (dev, ino)
            except OSError:
                stale = True
            if path not in desired or stale:
                LIBC.inotify_rm_watch(self.fd, wd)
                del self.paths[path]
        for path in desired - self.paths.keys():
            wd = LIBC.inotify_add_watch(self.fd, os.fsencode(path), MASK)
            if wd < 0:
                code = ctypes.get_errno()
                if code in (errno.ENOENT, errno.EACCES):
                    continue  # transient mount or permissions; retry at next refresh
                raise OSError(code, f'inotify watch {path}: {os.strerror(code)}')
            st = path.stat()
            self.paths[path] = (wd, st.st_dev, st.st_ino)
        return len(self.paths)

    def consume(self):
        """Return (model_changed, directories_changed, queue_overflow)."""
        changed = dirs_changed = overflow = False
        while True:
            try:
                data = os.read(self.fd, 1024 * 1024)
            except BlockingIOError:
                break
            if not data:
                break
            cursor = 0
            while cursor + EVENT.size <= len(data):
                wd, mask, cookie, n = EVENT.unpack_from(data, cursor)
                cursor += EVENT.size + n
                if mask & IN_Q_OVERFLOW:
                    overflow = True
                if mask & (IN_ISDIR | IN_DELETE_SELF | IN_MOVE_SELF | IN_IGNORED):
                    dirs_changed = True
                if mask & (IN_CLOSE_WRITE | IN_MOVED_TO | IN_DELETE |
                           IN_MOVED_FROM | IN_CREATE | IN_ATTRIB):
                    changed = True
        return changed, dirs_changed, overflow


def main(argv=None):
    parser = argparse.ArgumentParser(description='AI Platform model watcher (inventory only)')
    parser.add_argument('--models-root', default='/AI/models')
    parser.add_argument('--min-age-seconds', type=int, default=60)
    parser.add_argument('--scan-interval-seconds', type=int, default=300)
    parser.add_argument('--event-delay-seconds', type=int, default=65)
    args = parser.parse_args(argv)
    if args.min_age_seconds < 0 or args.scan_interval_seconds < 1 or args.event_delay_seconds < 1:
        parser.error('invalid timer value')
    root = Path(args.models_root)
    if root.is_symlink() or not (root / 'common').is_dir() or not (root / 'users').is_dir():
        parser.error('model root must contain common/ and users/ directories')

    # Do not attempt to index the underlying empty mountpoint if NFS is absent.
    # The administrator should additionally require the relevant mount in systemd.
    import psycopg
    watcher = DirectoryWatcher()
    quitting = False

    def stop(_signum, _frame):
        nonlocal quitting
        quitting = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    next_event_scan = None
    next_periodic_scan = time.monotonic()
    try:
        with psycopg.connect(**connection_kwargs(), autocommit=True) as conn:
            repo = InventoryRepository(conn)
            while not quitting:
                now = time.monotonic()
                if now >= next_periodic_scan or (next_event_scan is not None and now >= next_event_scan):
                    # Even if inotify misses a remote NFS event, the next periodic scan finds it.
                    watcher.refresh(root)
                    result = scan(root, repo, args.min_age_seconds)
                    print('inventory: ' + ' '.join(f'{k}={v}' for k, v in result.items()), flush=True)
                    next_periodic_scan = time.monotonic() + args.scan_interval_seconds
                    next_event_scan = None
                timeout = max(0, min(5.0, next_periodic_scan - time.monotonic()))
                if next_event_scan is not None:
                    timeout = min(timeout, max(0, next_event_scan - time.monotonic()))
                if select.select([watcher.fd], [], [], timeout)[0]:
                    changed, dirs_changed, overflow = watcher.consume()
                    if dirs_changed or overflow:
                        watcher.refresh(root)
                    if changed or dirs_changed or overflow:
                        # Wait for the file to age; scanner still checks size/time changes.
                        next_event_scan = time.monotonic() + max(args.event_delay_seconds,
                                                                   args.min_age_seconds + 1)
                    if overflow:
                        next_event_scan = time.monotonic()  # reconcile immediately
    finally:
        watcher.close()


if __name__ == '__main__':
    main()
