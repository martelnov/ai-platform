"""Host-owned, non-user InvokeAI smoke-test instance for application publishing.

This path never uses a user connector, user workspace or GPU reservation.
Only the control plane's authenticated admin routes should invoke these operations.
"""

import ipaddress
import json
import os
import stat
import ssl
import tempfile
import fcntl
import contextlib
import subprocess
import threading
from pathlib import Path


NAME = 'ai-admin-invokeai'
IMAGE = ('ghcr.io/invoke-ai/invokeai@sha256:'
         'b89ffd9a955115dee528ef1511f21d5ba4ac3dd34c402c53db2437373310c3ab')
UID = 19000  # Dedicated administrative test account, outside user range 20000..59999.
BASE = Path('/var/lib/ai-platform-admin-tests')
ROOT = BASE / 'invokeai'
COMMON_MODELS = Path('/AI/models/common')
PORT = 9090
TLS_DIR = Path('/etc/ai-platform/invokeai-admin-tls')
TLS_MOUNT = '/run/ai-platform/invokeai-admin-tls'
TLS_LOCK = Path('/run/ai-platform/invokeai-admin-tls.lock')
LOCK = threading.Lock()


def _run(argv, *, check=True, timeout=90):
    p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    if check and p.returncode:
        raise RuntimeError(p.stderr.strip() or p.stdout.strip() or 'command failed')
    return p


def _docker_inspect():
    p = _run(['docker', 'inspect', NAME], check=False)
    if p.returncode:
        if 'no such object' in p.stderr.lower() or 'no such container' in p.stderr.lower():
            return None
        raise RuntimeError(p.stderr.strip() or 'docker inspect failed')
    result = json.loads(p.stdout)
    if not isinstance(result, list) or len(result) != 1:
        raise RuntimeError('invalid docker inspect response')
    return result[0]


def _host_ip():
    # Bind ONLY to the host's own Tailscale IP. No wildcard listener or proxy.
    raw = _run(['tailscale', 'ip', '-4'], timeout=10).stdout.strip()
    ip = ipaddress.ip_address(raw)
    if ip.version != 4 or not ip in ipaddress.ip_network('100.64.0.0/10'):
        raise RuntimeError('host has no valid Tailscale IPv4')
    return str(ip)


def _tls_hostname():
    info = json.loads(_run(['tailscale', 'status', '--json'], timeout=15).stdout)
    own = info.get('Self') or {}
    name = str(own.get('DNSName') or '').rstrip('.').lower()
    if not name.endswith('.ts.net') or '/' in name or not name:
        raise RuntimeError('invalid host Tailscale DNS name')
    if _host_ip() not in (own.get('TailscaleIPs') or []):
        raise RuntimeError('Tailscale host IP does not match local status')
    return name


@contextlib.contextmanager
def _tls_serialized():
    TLS_LOCK.parent.mkdir(parents=True, exist_ok=True)
    with open(TLS_LOCK, 'a+b') as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _prepare_tls():
    """Refresh the host's Tailscale certificate without exposing its private key."""
    hostname = _tls_hostname()
    if TLS_DIR.is_symlink():
        raise RuntimeError('unsafe TLS directory: symlink')
    TLS_DIR.mkdir(mode=0o750, parents=True, exist_ok=True)
    st = TLS_DIR.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != 0:
        raise RuntimeError('unsafe TLS directory owner')
    os.chown(TLS_DIR, 0, UID)
    os.chmod(TLS_DIR, 0o750)
    with tempfile.TemporaryDirectory(prefix='.cert-', dir=TLS_DIR) as temporary:
        stage = Path(temporary)
        cert = stage / 'cert.pem'
        key = stage / 'key.pem'
        _run(['tailscale', 'cert', '--min-validity=336h',
              f'--cert-file={cert}', f'--key-file={key}', hostname], timeout=90)
        for path in (cert, key):
            if path.is_symlink() or not path.is_file():
                raise RuntimeError('invalid Tailscale TLS output')
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(str(cert), str(key))
        changed = any(not (TLS_DIR / path.name).is_file() or
                      (TLS_DIR / path.name).read_bytes() != path.read_bytes()
                      for path in (cert, key))
        for path in (cert, key):
            os.chown(path, 0, UID)
            os.chmod(path, 0o440)
            os.replace(path, TLS_DIR / path.name)
        hostname_path = stage / 'hostname'
        hostname_path.write_text(hostname + '\n', encoding='ascii')
        os.chown(hostname_path, 0, UID)
        os.chmod(hostname_path, 0o440)
        os.replace(hostname_path, TLS_DIR / 'hostname')
    return hostname, changed


def _tls_enabled(info):
    mounts = info.get('Mounts') or []
    return any(m.get('Source') == str(TLS_DIR) and
               m.get('Destination') == TLS_MOUNT and m.get('RW') is False
               for m in mounts)


def _verify_container(info, *, allow_legacy=False):
    cfg = info.get('Config') or {}
    hc = info.get('HostConfig') or {}
    labels = cfg.get('Labels') or {}
    if (cfg.get('Image') != IMAGE or cfg.get('User') != f'{UID}:{UID}'
            or labels.get('ai.platform.component') != 'admin-app-test'
            or labels.get('ai.platform.application') != 'invokeai'
            or hc.get('NetworkMode') != 'bridge'):
        raise RuntimeError('refusing to manage a foreign or modified container')
    mounts = info.get('Mounts') or []
    if not any(m.get('Source') == str(ROOT) and m.get('Destination') == '/invokeai'
               and m.get('RW') is True for m in mounts):
        raise RuntimeError('admin workspace mount mismatch')
    if hc.get('DeviceRequests'):
        raise RuntimeError('admin test must not use a GPU')
    bindings = (hc.get('PortBindings') or {}).get('9090/tcp') or []
    if len(bindings) != 1 or bindings[0].get('HostPort') != str(PORT):
        raise RuntimeError('admin port binding mismatch')
    host_ip = bindings[0].get('HostIp')
    try:
        ip = ipaddress.ip_address(host_ip)
        if ip.version != 4 or ip not in ipaddress.ip_network('100.64.0.0/10'):
            raise ValueError('not Tailscale')
    except (ValueError, TypeError):
        raise RuntimeError('admin test must bind a specific Tailscale IPv4')
    expected = {(str(ROOT), '/invokeai', True),
                (str(COMMON_MODELS), '/models/common', False),
                (str(TLS_DIR), TLS_MOUNT, False)}
    actual = {(m.get('Source'), m.get('Destination'), m.get('RW')) for m in mounts}
    legacy = {(str(ROOT), '/invokeai', True)}
    http_common = {(str(ROOT), '/invokeai', True),
                   (str(COMMON_MODELS), '/models/common', False)}
    if actual != expected and not (allow_legacy and actual in (legacy, http_common)):
        raise RuntimeError('admin InvokeAI mounts mismatch')
    env = set(cfg.get('Env') or [])
    if actual == expected:
        for variable in (f'INVOKEAI_SSL_CERTFILE={TLS_MOUNT}/cert.pem',
                         f'INVOKEAI_SSL_KEYFILE={TLS_MOUNT}/key.pem'):
            if variable not in env:
                raise RuntimeError('admin InvokeAI TLS environment mismatch')
    if hc.get('Privileged'):
        raise RuntimeError('privileged admin test container')
    return host_ip


def _check_dir(path, uid, gid):
    st = path.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != uid or st.st_gid != gid or stat.S_IMODE(st.st_mode) != 0o700:
        raise RuntimeError(f'unsafe admin directory: {path}')


def _storage():
    # Do not silently chown or delete a previously existing tree.
    # /var/lib is root-controlled; require our dedicated parent to be private.
    try:
        BASE.mkdir(mode=0o700)
    except FileExistsError:
        pass
    _check_dir(BASE, 0, 0)
    try:
        ROOT.mkdir(mode=0o700)
        os.chown(ROOT, UID, UID, follow_symlinks=False)
    except FileExistsError:
        pass
    _check_dir(ROOT, UID, UID)


def status():
    with LOCK:
        info = _docker_inspect()
        if info is None:
            return {'ok': True, 'status': 'not-created', 'url': None}
        bound_ip = _verify_container(info, allow_legacy=True)
        running = bool((info.get('State') or {}).get('Running'))
        scheme = 'https' if _tls_enabled(info) else 'http'
        hostname = (TLS_DIR / 'hostname').read_text(encoding='ascii').strip() if scheme == 'https' else bound_ip
        return {'ok': True, 'status': 'running' if running else 'stopped',
                'url': f'{scheme}://{hostname}:{PORT}' if running else None}


def start():
    with LOCK, _tls_serialized():
        ip = _host_ip()
        info = _docker_inspect()
        if info is not None:
            bound_ip = _verify_container(info, allow_legacy=True)
            if bound_ip != ip:
                raise RuntimeError('admin container bound to another Tailscale IP; stop it first')
        # Fail before touching a running container if TLS renewal is unavailable.
        hostname, changed = _prepare_tls()
        if info is not None:
            if _tls_enabled(info):
                if (info.get('State') or {}).get('Running'):
                    if changed:
                        _run(['docker', 'restart', '--time', '20', NAME], timeout=50)
                    return {'ok': True, 'status': 'running',
                            'url': f'https://{hostname}:{PORT}', 'existing': True}
                _run(['docker', 'start', NAME])
                return {'ok': True, 'status': 'running',
                        'url': f'https://{hostname}:{PORT}', 'existing': True}
            # Migrate the validated old HTTP container, preserving its bind-mounted data.
            if (info.get('State') or {}).get('Running'):
                _run(['docker', 'stop', '--time', '20', NAME], timeout=40)
            _run(['docker', 'rm', NAME])  # NEVER use -v or delete ROOT.
        _storage()
        if COMMON_MODELS.is_symlink() or not COMMON_MODELS.is_dir():
            raise RuntimeError('shared model directory missing or is a symlink')
        _run(['docker', 'image', 'inspect', IMAGE])
        _run([
            'docker', 'run', '-d', '--name', NAME, '--network', 'bridge',
            '--publish', f'{ip}:{PORT}:{PORT}', '--restart', 'no',
            '--user', f'{UID}:{UID}', '--cap-drop', 'ALL',
            '--security-opt', 'no-new-privileges:true', '--pids-limit', '256',
            '--cpus', '2', '--memory', '4g', '--memory-swap', '4g',
            '--label', 'ai.platform.component=admin-app-test',
            '--label', 'ai.platform.application=invokeai',
            '--mount', f'type=bind,src={ROOT},dst=/invokeai',
            '--mount', f'type=bind,src={COMMON_MODELS},dst=/models/common,readonly',
            '--mount', f'type=bind,src={TLS_DIR},dst={TLS_MOUNT},readonly',
            '--env', 'INVOKEAI_ROOT=/invokeai',
            '--env', 'INVOKEAI_HOST=0.0.0.0',
            '--env', 'INVOKEAI_PORT=9090',
            '--env', f'INVOKEAI_SSL_CERTFILE={TLS_MOUNT}/cert.pem',
            '--env', f'INVOKEAI_SSL_KEYFILE={TLS_MOUNT}/key.pem',
            '--env', 'HOME=/invokeai',
            '--env', 'HF_HOME=/invokeai/.cache/huggingface',
            '--env', 'MPLCONFIGDIR=/invokeai/.matplotlib',
            '--entrypoint', '/opt/venv/bin/invokeai-web', IMAGE,
        ], timeout=120)
        info = _docker_inspect()
        if info is None or not (info.get('State') or {}).get('Running'):
            raise RuntimeError('InvokeAI admin test did not remain running; inspect Docker logs')
        _verify_container(info)
        return {'ok': True, 'status': 'running', 'url': f'https://{hostname}:{PORT}', 'existing': False}


def renew_tls():
    """Timer entrypoint: refresh certificate and restart a running TLS instance if changed."""
    with LOCK, _tls_serialized():
        info = _docker_inspect()
        if info is not None:
            _verify_container(info, allow_legacy=True)
        hostname, changed = _prepare_tls()
        restarted = False
        if (info is not None and _tls_enabled(info) and
                (info.get('State') or {}).get('Running') and changed):
            _run(['docker', 'restart', '--time', '20', NAME], timeout=50)
            restarted = True
        return {'ok': True, 'hostname': hostname, 'changed': changed,
                'restarted': restarted}


def stop():
    with LOCK:
        info = _docker_inspect()
        if info is None:
            return {'ok': True, 'status': 'not-created'}
        _verify_container(info, allow_legacy=True)
        if (info.get('State') or {}).get('Running'):
            _run(['docker', 'stop', '--time', '20', NAME], timeout=40)
        return {'ok': True, 'status': 'stopped'}


def perform(action):
    if action == 'status':
        return status()
    if action == 'start':
        return start()
    if action == 'stop':
        return stop()
    raise ValueError('unsupported admin InvokeAI operation')


if __name__ == '__main__':
    import sys
    if sys.argv[1:] != ['renew-tls']:
        raise SystemExit('usage: admin_invokeai_runtime.py renew-tls')
    print(json.dumps(renew_tls(), sort_keys=True))
