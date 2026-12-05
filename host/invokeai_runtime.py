"""InvokeAI profile validation and private persistent workspace preparation.

This does not register InvokeAI in the database or expose its first-run UI.
"""

import os
import re
import stat
import subprocess
import threading
import time
from pathlib import Path


_IMAGE = re.compile(r"^ghcr\.io/invoke-ai/invokeai(?:\:[A-Za-z0-9._-]+|@sha256:[0-9a-f]{64})$")


def validate_invokeai_spec(spec):
    """Reject unsafe or nonpersistent InvokeAI configurations from DB."""
    if spec.get("application_code") != "invokeai":
        raise ValueError("not an InvokeAI workload")
    image = spec.get("image")
    if not isinstance(image, str) or not _IMAGE.fullmatch(image):
        raise ValueError("unexpected InvokeAI image")
    if spec.get("command") is not None:
        raise ValueError("InvokeAI custom command is disabled")
    env = spec.get("environment")
    expected = {
        "INVOKEAI_ROOT": "/invokeai",
        "INVOKEAI_HOST": "0.0.0.0",
        "INVOKEAI_PORT": "9090",
        "INVOKEAI_GENERATION_DEVICES": "auto",
        "HOME": "/invokeai",
    }
    if env != expected:
        raise ValueError("unexpected InvokeAI environment")
    cfg = spec.get("application_config") or {}
    if cfg.get("runtime") != "generic-docker-v1" or cfg.get("kind") != "invokeai":
        raise ValueError("invalid InvokeAI application configuration")
    if spec.get("mode") == "gpu" and spec.get("gpu_min") != spec.get("gpu_max"):
        raise ValueError("InvokeAI GPU profile requires fixed device count")


def prepare_invokeai_workspace(data_root, uid, gid):
    """Create /data/apps/invokeai safely, without following existing symlinks."""
    if type(uid) is not int or type(gid) is not int or not (20000 <= uid <= 59999 and 20000 <= gid <= 59999):
        raise ValueError("invalid InvokeAI UID/GID")
    root = Path(data_root)
    if not root.is_dir() or root.is_symlink():
        raise RuntimeError("invalid user data root")
    for subdir in (root / "apps", root / "apps" / "invokeai"):
        try:
            subdir.mkdir(mode=0o700)
            os.chown(subdir, uid, gid, follow_symlinks=False)
        except FileExistsError:
            pass
        st = subdir.lstat()
        if (not stat.S_ISDIR(st.st_mode) or st.st_uid != uid or
                st.st_gid != gid or stat.S_IMODE(st.st_mode) != 0o700):
            raise RuntimeError("invalid InvokeAI workspace ownership or permissions")
    return root / "apps" / "invokeai"


def invokeai_docker_overrides():
    """Fixed unprivileged entrypoint override for the upstream root-only script."""
    return [
        "--entrypoint", "/opt/venv/bin/invokeai-web",
        "--env", "HF_HOME=/invokeai/.cache/huggingface",
        "--env", "MPLCONFIGDIR=/invokeai/.matplotlib",
    ]


def ensure_invokeai_single_user(workspace, uid, gid):
    """Initialize an isolated user's config BEFORE first launch.

    Never silently rewrite an existing InvokeAI configuration: if multiuser is
    enabled (or ambiguous), fail closed instead of exposing an unauthenticated
    instance under a different security model.
    """
    path = Path(workspace) / "invokeai.yaml"
    if path.is_symlink():
        raise RuntimeError("InvokeAI configuration must not be a symlink")
    if not path.exists():
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            os.fchown(fd, uid, gid)
            with os.fdopen(fd, "w", encoding="utf-8") as fp:
                fp.write("schema_version: 4.0.3\nmultiuser: false\n")
                fp.flush()
                os.fsync(fp.fileno())
        except BaseException:
            path.unlink(missing_ok=True)
            raise
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode) or st.st_uid != uid or st.st_gid != gid:
        raise RuntimeError("invalid InvokeAI configuration ownership")
    lines = path.read_text(encoding="utf-8").splitlines()
    settings = [line.split(":", 1)[1].strip().split(" #", 1)[0].strip()
                for line in lines if line.startswith("multiuser:")]
    if settings != ["false"]:
        raise RuntimeError("InvokeAI config must explicitly set multiuser: false")


def _sync_container_models(container_name, module_source):
    """Run API sync INSIDE the container, sharing its localhost and mounts.

    A short-lived worker waits for InvokeAI readiness. The module serializes
    registration with its per-instance on-disk journal and flock.
    """
    bootstrap = (
        'import pathlib, sys, time, urllib.request\n'
        'import socket\n'
        'dns = pathlib.Path("/run/ai-platform/comfyui-tls/hostname").read_text(encoding="ascii").strip()\n'
        'if not __import__("re").fullmatch(r"(?:[a-z0-9-]+\\.){2,}ts\\.net", dns):\n'
        '    raise RuntimeError("invalid Tailscale TLS hostname")\n'
        # Resolve the connector DNS name to loopback inside the shared network
        # namespace. Keep the DNS hostname in the URL so urllib retains it for
        # TLS SNI, certificate verification, and the HTTP Host header.
        'original_getaddrinfo = socket.getaddrinfo\n'
        'def local_resolver(host, port, *args, **kwargs):\n'
        '    if host == dns:\n'
        '        host = "127.0.0.1"\n'
        '    return original_getaddrinfo(host, port, *args, **kwargs)\n'
        'socket.getaddrinfo = local_resolver\n'
        'url = "https://" + dns + ":9090"\n'
        'sys.argv = ["-", "--url", url]\n'
        'for attempt in range(90):\n'
        '    try:\n'
        '        with urllib.request.urlopen(url + "/api/v2/models/", timeout=3) as r:\n'
        '            if r.status == 200: break\n'
        '    except Exception: pass\n'
        '    time.sleep(2)\n'
        'else: raise RuntimeError("InvokeAI HTTPS API did not become ready")\n'
    )
    try:
        proc = subprocess.run(
            ["docker", "exec", "-i", container_name, "/opt/venv/bin/python", "-"],
            input=bootstrap + "\n" + module_source, text=True,
            capture_output=True, timeout=240,
        )
        if proc.returncode:
            print(f"InvokeAI model sync failed [{container_name}]: {proc.stderr.strip()}", flush=True)
        else:
            print(f"InvokeAI model sync [{container_name}]: {proc.stdout.strip()}", flush=True)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"InvokeAI model sync failed [{container_name}]: {exc}", flush=True)


def schedule_invokeai_model_sync(container_name):
    """Schedule without blocking workload startup or delaying GPU allocation.

    The agent runs as root; the script is sent via stdin, not installed into
    the container or mounted into a user's writable filesystem.
    """
    if not isinstance(container_name, str) or not re.fullmatch(r"ai-[a-zA-Z0-9_.-]+", container_name):
        raise ValueError("unsafe InvokeAI container name")
    source = (Path(__file__).parent / "invokeai_model_sync.py").read_text(encoding="utf-8")
    thread = threading.Thread(target=_sync_container_models, args=(container_name, source), daemon=True,
                              name="invokeai-model-sync")
    thread.start()
