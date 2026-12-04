"""Idempotent shared-model synchronization against InvokeAI 7 HTTP API.

Uses InvokeAI's own recursive scan_folder endpoint. Runs against an isolated
single-user instance (multiuser: false). Does not copy or delete models.

A small persistent journal avoids enqueuing duplicate asynchronous installs
across invocations/restarts. One instance must have one journal and caller
must serialize invocations (e.g. host-agent lock).
"""

import argparse
import fcntl
import json
import os
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

ROOT = '/models/common'
ACTIVE = {'waiting', 'pending', 'running', 'downloading', 'installing', 'queued', 'processing'}
SUCCESS = {'completed', 'complete', 'success', 'succeeded'}
FAILURE = {'failed', 'error', 'cancelled', 'canceled'}


def http_json(base_url, method, path, *, params=None, body=None, timeout=30):
    url = base_url.rstrip('/') + path
    if params:
        url += '?' + urlencode(params)
    payload = None if body is None else json.dumps(body).encode('utf-8')
    request = Request(url, method=method, data=payload, headers={
        'Accept': 'application/json',
        **({'Content-Type': 'application/json'} if payload is not None else {}),
    })
    try:
        with urlopen(request, timeout=timeout) as response:
            data = response.read()
            return response.status, json.loads(data) if data else None
    except HTTPError as exc:
        raise RuntimeError(f'InvokeAI HTTP {exc.code} on {path}: {exc.read(500)!r}') from exc
    except URLError as exc:
        raise RuntimeError(f'InvokeAI unreachable: {exc.reason}') from exc


def load_journal(path):
    path = Path(path)
    if not path.exists():
        return {}
    if path.is_symlink():
        raise RuntimeError('refusing symlink model sync journal')
    data = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(data, dict) or any(not isinstance(k, str) or type(v) is not int or v < 1
                                         for k, v in data.items()):
        raise RuntimeError('invalid model sync journal')
    return data


def save_journal(path, data):
    """Atomic replacement inside private InvokeAI workspace; never shared RO tree."""
    path = Path(path)
    if path.is_symlink() or path.parent.is_symlink():
        raise RuntimeError('unsafe journal path')
    tmp = path.with_name(path.name + '.tmp.' + str(os.getpid()))
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as fp:
            json.dump(data, fp, sort_keys=True)
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def sync_once(api, journal, *, shared_root=ROOT, on_submit=None):
    """Submit missing models once; return updated journal and an action report.

    Previous jobs are checked before submitting new ones. Unknown job state
    is kept rather than risking duplicate registrations.
    """
    _, scanned = api('GET', '/api/v2/models/scan_folder', params={'scan_path': shared_root})
    if not isinstance(scanned, list):
        raise RuntimeError('invalid scan_folder response')
    paths = {}
    prefix = shared_root.rstrip('/') + '/'
    for item in scanned:
        if not isinstance(item, dict) or type(item.get('is_installed')) is not bool:
            raise RuntimeError('invalid scan_folder entry')
        path = item.get('path')
        if not isinstance(path, str) or not path.startswith(prefix) or '..' in Path(path).parts:
            raise RuntimeError('scan_folder returned path outside common models')
        paths[path] = item['is_installed']
    updated = dict(journal)
    result = {'found': len(paths), 'installed': sum(paths.values()),
              'submitted': [], 'pending': [], 'failed': []}
    for path in sorted(paths):
        if paths[path]:
            updated.pop(path, None)
            continue
        if path in updated:
            _, job = api('GET', f'/api/v2/models/install/{updated[path]}')
            if not isinstance(job, dict) or job.get('id') != updated[path]:
                raise RuntimeError('unexpected InvokeAI install job response')
            state = job.get('status')
            if state in FAILURE:
                result['failed'].append({'path': path, 'id': updated[path], 'status': state})
                continue
            if state in SUCCESS:
                # Wait until scan_folder confirms installed; do not resubmit.
                result['pending'].append({'path': path, 'id': updated[path], 'status': state})
                continue
            if state not in ACTIVE:
                raise RuntimeError(f'unknown install status {state!r}; retaining job')
            result['pending'].append({'path': path, 'id': updated[path], 'status': state})
            continue
        status, job = api('POST', '/api/v2/models/install',
                          params={'source': path, 'inplace': 'true'}, body={})
        if status not in (200, 201, 202) or not isinstance(job, dict) or type(job.get('id')) is not int:
            raise RuntimeError('unexpected InvokeAI install acceptance')
        if job.get('inplace') is not True:
            raise RuntimeError('InvokeAI did not confirm in-place registration')
        updated[path] = job['id']
        if on_submit is not None:
            on_submit(updated)
        result['submitted'].append({'path': path, 'id': job['id']})
    return updated, result


def run_sync(base_url, journal_path, *, api=None):
    if api is None:
        api = lambda method, path, **kw: http_json(base_url, method, path, **kw)
    lock_path = Path(str(journal_path) + '.lock')
    if lock_path.is_symlink():
        raise RuntimeError('unsafe model sync lock path')
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        journal = load_journal(journal_path)
        pending, report = sync_once(
            api, journal, on_submit=lambda jobs: save_journal(journal_path, jobs))
        save_journal(journal_path, pending)
        return report
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--url', default='http://127.0.0.1:9090')
    parser.add_argument('--journal', default='/invokeai/.ai-platform-model-sync.json')
    args = parser.parse_args()
    print(json.dumps(run_sync(args.url, args.journal), ensure_ascii=False))


if __name__ == '__main__':
    main()
