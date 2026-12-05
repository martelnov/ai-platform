#!/usr/bin/env python3

import hashlib
import json
import os
import re
import socketserver
import ssl
import threading
import subprocess
import tempfile
import time
import tomllib
from pathlib import Path


SOCKET_PATH = "/run/ai-platform/agent.sock"
CONFIG_FILE = "/etc/ai-platform/config.toml"
COMFYUI_TLS_ROOT = Path("/run/ai-platform/comfyui-tls")
COMFYUI_TLS_MOUNT = "/run/ai-platform/comfyui-tls"

MAX_REQUEST = 65536

TAILSCALE_IMAGE = "tailscale/tailscale:v1.104.1"
WORKLOAD_LOCK = threading.Lock()
QUOTA_LOCK = threading.Lock()

NODE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
USERNAME_RE = re.compile(r"^[a-z][a-z0-9._-]{0,63}$")


def run(
    cmd,
    check=True,
    input_text=None,
    timeout=None,
):
    result = subprocess.run(
        cmd,
        input=input_text,
        text=True,
        capture_output=True,
        timeout=timeout,
    )

    if check and result.returncode != 0:
        raise RuntimeError(
            result.stderr.strip()
            or result.stdout.strip()
            or f"command failed: {cmd[0]}"
        )

    return result


def load_config():
    with open(CONFIG_FILE, "rb") as f:
        return tomllib.load(f)


def resolve_user_storage_root(username, tree):
    if (
        not isinstance(username, str)
        or not USERNAME_RE.fullmatch(username)
    ):
        raise ValueError("invalid username")

    if tree not in ("data", "models"):
        raise ValueError("invalid storage tree")

    cfg = load_config()

    root_key = (
        "data_root"
        if tree == "data"
        else "models_root"
    )

    storage_root = Path(
        cfg["paths"][root_key]
    ).resolve()

    users_root = (
        storage_root / "users"
    ).resolve()

    user_root = users_root / username

    if not user_root.is_dir():
        raise ValueError(
            "user storage root does not exist"
        )

    resolved_user_root = user_root.resolve()

    if resolved_user_root != user_root:
        raise ValueError(
            "user storage root must not be a symlink"
        )

    return resolved_user_root


def resolve_user_mount_path(username, tree, mount_path):
    if not isinstance(mount_path, str):
        raise ValueError("invalid mount_path")

    if not mount_path.startswith("/") or mount_path == "/":
        raise ValueError(
            "mount_path must be below the user storage root"
        )

    relative_text = mount_path[1:]
    parts = relative_text.split("/")

    if any(
        not part or part in (".", "..") or "\x00" in part
        for part in parts
    ):
        raise ValueError("invalid mount_path")

    user_root = resolve_user_storage_root(
        username,
        tree,
    )

    target = (
        user_root.joinpath(*parts)
    ).resolve(strict=False)

    if (
        target == user_root
        or user_root not in target.parents
    ):
        raise ValueError(
            "mount_path escapes user storage root"
        )

    return target


def resolve_platform_directory_source(tree, source_ref):
    if tree not in ("data", "models"):
        raise ValueError("invalid storage tree")

    if not isinstance(source_ref, str):
        raise ValueError("invalid source_ref")

    source_path = Path(source_ref)

    if not source_path.is_absolute():
        raise ValueError(
            "directory source_ref must be absolute"
        )

    try:
        source = source_path.resolve(strict=True)
    except FileNotFoundError:
        raise ValueError(
            "directory source does not exist"
        )

    if not source.is_dir():
        raise ValueError(
            "directory source is not a directory"
        )

    forbidden_roots = (
        Path("/"),
        Path("/proc"),
        Path("/sys"),
        Path("/dev"),
        Path("/run"),
    )

    for forbidden in forbidden_roots:
        if (
            source == forbidden
            or (
                forbidden != Path("/")
                and forbidden in source.parents
            )
        ):
            raise ValueError(
                "directory source is a protected system path"
            )

    return source


def resolve_nfs_source(source_ref):
    if not isinstance(source_ref, str):
        raise ValueError("invalid NFS source_ref")

    if (
        not source_ref
        or any(ch.isspace() for ch in source_ref)
        or "\x00" in source_ref
    ):
        raise ValueError("invalid NFS source_ref")

    if ":" not in source_ref:
        raise ValueError(
            "NFS source must be host:/absolute/path"
        )

    host, export = source_ref.split(":", 1)

    if (
        not host
        or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9._-]{0,252}",
            host,
        )
    ):
        raise ValueError("invalid NFS host")

    if (
        not export.startswith("/")
        or export == "/"
        or "//" in export
    ):
        raise ValueError("invalid NFS export path")

    parts = export[1:].split("/")

    if any(
        not part or part in (".", "..")
        for part in parts
    ):
        raise ValueError("invalid NFS export path")

    return f"{host}:{export}"


def resolve_smb_source(source_ref):
    if not isinstance(source_ref, str):
        raise ValueError("invalid SMB source_ref")

    if (
        not source_ref.startswith("//")
        or any(ch.isspace() for ch in source_ref)
        or "\x00" in source_ref
    ):
        raise ValueError("invalid SMB source_ref")

    parts = source_ref[2:].split("/")

    if len(parts) != 2:
        raise ValueError(
            "SMB source must be //host/share"
        )

    host, share = parts

    if not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9._-]{0,252}",
        host,
    ):
        raise ValueError("invalid SMB host")

    if (
        not share
        or share in (".", "..")
        or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9._$-]{0,79}",
            share,
        )
    ):
        raise ValueError("invalid SMB share")

    return f"//{host}/{share}"


def normalize_smb_credentials(credentials):
    if not isinstance(credentials, dict):
        raise ValueError("SMB credentials are required")

    username = credentials.get("username")
    password = credentials.get("password")
    domain = credentials.get("domain")

    if (
        not isinstance(username, str)
        or not username
        or len(username) > 255
        or any(ch in username for ch in "\r\n\x00")
    ):
        raise ValueError("invalid SMB username")

    if (
        not isinstance(password, str)
        or len(password) > 4096
        or any(ch in password for ch in "\r\n\x00")
    ):
        raise ValueError("invalid SMB password")

    if domain is not None:
        if (
            not isinstance(domain, str)
            or not domain
            or len(domain) > 255
            or any(ch in domain for ch in "\r\n\x00")
        ):
            raise ValueError("invalid SMB domain")

    return username, password, domain


def write_smb_credentials(credentials):
    username, password, domain = normalize_smb_credentials(
        credentials
    )

    runtime_dir = Path(
        "/run/ai-platform/smb-credentials"
    )

    runtime_dir.mkdir(
        parents=True,
        exist_ok=True,
        mode=0o700,
    )
    os.chmod(runtime_dir, 0o700)

    fd, filename = tempfile.mkstemp(
        prefix="mount-",
        dir=runtime_dir,
        text=True,
    )

    try:
        os.fchmod(fd, 0o600)

        with os.fdopen(
            fd,
            "w",
            encoding="utf-8",
        ) as f:
            f.write(f"username={username}\n")
            f.write(f"password={password}\n")

            if domain is not None:
                f.write(f"domain={domain}\n")

        return Path(filename)

    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass

        try:
            os.unlink(filename)
        except OSError:
            pass

        raise


def user_mount_status(request):
    username = request.get("username")
    tree = request.get("tree")
    mount_path = request.get("mount_path")

    target = resolve_user_mount_path(
        username,
        tree,
        mount_path,
    )

    result = run(
        [
            "findmnt",
            "-J",
            "-M",
            str(target),
            "-o",
            "TARGET,SOURCE,FSTYPE,OPTIONS",
        ],
        check=False,
    )

    if result.returncode != 0:
        return {
            "ok": True,
            "mounted": False,
            "target": str(target),
        }

    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        raise RuntimeError(
            "invalid findmnt response"
        )

    filesystems = data.get("filesystems") or []

    if len(filesystems) != 1:
        raise RuntimeError(
            "unexpected findmnt response"
        )

    filesystem = filesystems[0]

    return {
        "ok": True,
        "mounted": True,
        "target": str(target),
        "source": filesystem.get("source"),
        "filesystem_type": filesystem.get("fstype"),
        "options": filesystem.get("options"),
    }


def user_mount_nested_targets(target):
    result = run(
        [
            "findmnt",
            "-R",
            "-J",
            "-M",
            str(target),
            "-o",
            "TARGET",
        ],
        check=False,
    )

    if result.returncode != 0:
        return []

    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        raise RuntimeError(
            "invalid recursive findmnt response"
        )

    nested = []

    def visit(filesystems):
        for filesystem in filesystems or []:
            target_text = filesystem.get("target")

            if target_text:
                current = Path(target_text).resolve(
                    strict=False
                )

                if (
                    current != target
                    and target in current.parents
                ):
                    nested.append(str(current))

            visit(filesystem.get("children"))

    visit(data.get("filesystems"))

    return nested


def user_encryption_status(request):
    username = request.get("username")
    tree = request.get("tree")
    root_path = request.get("root_path")

    target = resolve_user_mount_path(
        username,
        tree,
        root_path,
    )

    if not target.exists():
        return {
            "ok": True,
            "state": "not_initialized",
            "target": str(target),
        }

    if not target.is_dir():
        raise RuntimeError(
            "encryption root is not a directory"
        )

    result = run(
        [
            "fscrypt",
            "status",
            str(target),
        ],
        check=False,
    )

    if result.returncode != 0:
        error_text = (
            result.stderr.strip()
            or result.stdout.strip()
        )

        if (
            "is not encrypted" in error_text
            or "not setup for encryption with fscrypt"
            in error_text
        ):
            return {
                "ok": True,
                "state": "not_initialized",
                "target": str(target),
            }

        raise RuntimeError(
            error_text
            or "unable to determine encryption status"
        )

    output = result.stdout

    if "Unlocked: Yes" in output:
        state = "unlocked"
    elif "Unlocked: No" in output:
        state = "locked"
    else:
        raise RuntimeError(
            "unable to determine fscrypt lock state"
        )

    policy = None

    for line in output.splitlines():
        if line.startswith("Policy:"):
            policy = line.split(":", 1)[1].strip()
            break

    return {
        "ok": True,
        "state": state,
        "target": str(target),
        "policy": policy,
        "encryption_type": "fscrypt",
    }


def user_encryption_protector(request):
    status = user_encryption_status(request)

    if status["state"] == "not_initialized":
        raise RuntimeError(
            "encryption is not initialized"
        )

    target = status["target"]

    result = run([
        "fscrypt",
        "status",
        target,
    ])

    protector_ids = []

    for line in result.stdout.splitlines():
        match = re.match(
            r"^([0-9a-fA-F]{16})\s+",
            line.strip(),
        )

        if match:
            protector_ids.append(
                match.group(1).lower()
            )

    if len(protector_ids) != 1:
        raise RuntimeError(
            "expected exactly one fscrypt protector"
        )

    mount_result = run([
        "findmnt",
        "-n",
        "-o",
        "TARGET",
        "--target",
        target,
    ])

    mountpoint = mount_result.stdout.strip()

    if not mountpoint.startswith("/"):
        raise RuntimeError(
            "unable to determine filesystem mountpoint"
        )

    return {
        "target": target,
        "mountpoint": mountpoint,
        "protector": protector_ids[0],
    }


def prepare_user_encryption_directory(
    username,
    tree,
    root_path,
):
    user_root = resolve_user_storage_root(
        username,
        tree,
    )

    target = resolve_user_mount_path(
        username,
        tree,
        root_path,
    )

    root_stat = user_root.stat()
    uid = root_stat.st_uid
    gid = root_stat.st_gid
    mode = root_stat.st_mode & 0o777

    parts = root_path[1:].split("/")
    current = user_root
    created = []

    for part in parts:
        current = current / part

        if current.is_symlink():
            raise RuntimeError(
                "encryption path must not contain symlinks"
            )

        if current.exists():
            if not current.is_dir():
                raise RuntimeError(
                    "encryption path component is not a directory"
                )

            current_stat = current.stat()

            if (
                current_stat.st_uid != uid
                or current_stat.st_gid != gid
            ):
                raise RuntimeError(
                    "existing encryption path has unexpected ownership"
                )

        else:
            current.mkdir(mode=mode)
            os.chown(current, uid, gid)
            os.chmod(current, mode)
            created.append(current)

    if current.resolve() != target:
        raise RuntimeError(
            "encryption path resolution changed unexpectedly"
        )

    return target, created


def validate_encryption_passphrase(passphrase):
    if not isinstance(passphrase, str) or not passphrase:
        raise ValueError(
            "encryption passphrase is required"
        )

    if len(passphrase) > 4096:
        raise ValueError(
            "encryption passphrase is too long"
        )

    if any(
        char in passphrase
        for char in ("\x00", "\n", "\r")
    ):
        raise ValueError(
            "encryption passphrase contains unsupported characters"
        )


def user_encryption_enable(request):
    username = request.get("username")
    tree = request.get("tree")
    root_path = request.get("root_path")
    passphrase = request.get("passphrase")

    validate_encryption_passphrase(passphrase)

    status = user_encryption_status(request)

    if status["state"] != "not_initialized":
        status["changed"] = False
        return status

    target = None
    created = []

    try:
        target, created = prepare_user_encryption_directory(
            username,
            tree,
            root_path,
        )

        if any(target.iterdir()):
            raise RuntimeError(
                "encryption directory must be empty"
            )

        digest = hashlib.sha256(
            (
                f"{username}\0"
                f"{tree}\0"
                f"{root_path}"
            ).encode("utf-8")
        ).hexdigest()[:16]

        protector_name = (
            "ai-platform-"
            + username[:20]
            + "-"
            + tree
            + "-"
            + digest
        )

        run(
            [
                "fscrypt",
                "encrypt",
                str(target),
                "--source=custom_passphrase",
                f"--name={protector_name}",
                "--no-recovery",
            ],
            input_text=(
                passphrase
                + "\n"
                + passphrase
                + "\n"
            ),
        )

        status = user_encryption_status(request)

        if status["state"] != "unlocked":
            raise RuntimeError(
                "encryption initialization verification failed"
            )

        status["changed"] = True
        return status

    except Exception:
        try:
            status = user_encryption_status(request)
        except Exception:
            status = None

        if (
            status
            and status.get("state") == "not_initialized"
        ):
            for path in reversed(created):
                try:
                    path.rmdir()
                except OSError:
                    pass

        raise


def user_encryption_change_passphrase(request):
    old_passphrase = request.get("old_passphrase")
    new_passphrase = request.get("new_passphrase")

    validate_encryption_passphrase(old_passphrase)
    validate_encryption_passphrase(new_passphrase)

    metadata = user_encryption_protector(request)

    try:
        run(
            [
                "fscrypt",
                "metadata",
                "change-passphrase",
                (
                    "--protector="
                    + metadata["mountpoint"]
                    + ":"
                    + metadata["protector"]
                ),
            ],
            input_text=(
                old_passphrase
                + "\n"
                + new_passphrase
                + "\n"
                + new_passphrase
                + "\n"
            ),
            timeout=10,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(
            "passphrase change failed: "
            "invalid old passphrase or fscrypt timed out"
        ) from None

    status = user_encryption_status(request)
    status["changed"] = True
    return status


def user_encryption_lock(request):
    status = user_encryption_status(request)

    if status["state"] == "not_initialized":
        raise RuntimeError(
            "encryption is not initialized"
        )

    if status["state"] == "locked":
        status["changed"] = False
        return status

    target = status["target"]

    run([
        "fscrypt",
        "lock",
        target,
        "--all-users",
    ])

    status = user_encryption_status(request)

    if status["state"] != "locked":
        raise RuntimeError(
            "encryption lock verification failed"
        )

    status["changed"] = True
    return status


def user_encryption_unlock(request):
    passphrase = request.get("passphrase")

    validate_encryption_passphrase(passphrase)

    status = user_encryption_status(request)

    if status["state"] == "not_initialized":
        raise RuntimeError(
            "encryption is not initialized"
        )

    if status["state"] == "unlocked":
        status["changed"] = False
        return status

    target = status["target"]

    try:
        run(
            [
                "fscrypt",
                "unlock",
                target,
            ],
            input_text=passphrase + "\n",
            timeout=10,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(
            "encryption unlock failed: "
            "invalid passphrase or fscrypt timed out"
        ) from None

    status = user_encryption_status(request)

    if status["state"] != "unlocked":
        raise RuntimeError(
            "encryption unlock verification failed"
        )

    status["changed"] = True
    return status


def resolve_user_mount_source(tree, source_type, source_ref):
    if source_type == "directory":
        return resolve_platform_directory_source(
            tree,
            source_ref,
        )

    if source_type == "nfs":
        return resolve_nfs_source(source_ref)

    if source_type == "smb":
        return resolve_smb_source(source_ref)

    raise ValueError(
        "unsupported mount source_type"
    )


def user_mount_source_matches(
    status,
    source_type,
    source,
):
    if not status.get("mounted"):
        return False

    if source_type == "directory":
        try:
            return os.path.samefile(
                source,
                status["target"],
            )
        except OSError:
            return False

    if source_type == "nfs":
        return (
            status.get("filesystem_type")
            in ("nfs", "nfs4")
            and status.get("source") == str(source)
        )

    if source_type == "smb":
        return (
            status.get("filesystem_type") == "cifs"
            and status.get("source") == str(source)
        )

    return False


def mount_smb_source(
    username,
    tree,
    source,
    target,
    credentials,
):
    user_root = resolve_user_storage_root(
        username,
        tree,
    )

    st = user_root.stat()
    uid = st.st_uid
    gid = st.st_gid

    if uid < 1000 or gid < 1000:
        raise ValueError(
            "refusing SMB mount for UID/GID below 1000"
        )

    credentials_path = write_smb_credentials(
        credentials
    )

    try:
        options = ",".join([
            f"credentials={credentials_path}",
            f"uid={uid}",
            f"gid={gid}",
            "forceuid",
            "forcegid",
            "nosuid",
            "nodev",
        ])

        run([
            "mount",
            "-t",
            "cifs",
            "-o",
            options,
            str(source),
            str(target),
        ])

    finally:
        try:
            credentials_path.unlink()
        except FileNotFoundError:
            pass


def user_mount_apply(request):
    username = request.get("username")
    tree = request.get("tree")
    mount_path = request.get("mount_path")
    scope = request.get("scope")
    source_type = request.get("source_type")
    source_ref = request.get("source_ref")

    if scope != "platform":
        raise ValueError(
            "only platform mounts are supported"
        )

    target = resolve_user_mount_path(
        username,
        tree,
        mount_path,
    )

    source = resolve_user_mount_source(
        tree,
        source_type,
        source_ref,
    )

    if source_type == "directory":
        if (
            source == target
            or source in target.parents
            or target in source.parents
        ):
            raise ValueError(
                "directory source and mount target must not contain each other"
            )

    status = user_mount_status(request)

    if status["mounted"]:
        if not user_mount_source_matches(
            status,
            source_type,
            source,
        ):
            raise RuntimeError(
                "target is already mounted from another source"
            )

        status["changed"] = False
        status["source_ref"] = str(source)
        return status

    if target.exists():
        if not target.is_dir():
            raise RuntimeError(
                "mount target is not a directory"
            )

        if any(target.iterdir()):
            raise RuntimeError(
                "refusing to hide non-empty mount target"
            )
    else:
        target.mkdir(
            parents=True,
            mode=0o750,
        )

    os.chmod(target, 0o750)

    if source_type == "directory":
        run([
            "mount",
            "--bind",
            str(source),
            str(target),
        ])

    elif source_type == "nfs":
        run([
            "mount",
            "-t",
            "nfs",
            "-o",
            "nosuid,nodev",
            str(source),
            str(target),
        ])

    elif source_type == "smb":
        mount_smb_source(
            username,
            tree,
            source,
            target,
            request.get("credentials"),
        )

    else:
        raise ValueError(
            "unsupported mount source_type"
        )

    status = user_mount_status(request)

    if not user_mount_source_matches(
        status,
        source_type,
        source,
    ):
        run(
            ["umount", str(target)],
            check=False,
        )
        raise RuntimeError(
            "mount verification failed"
        )

    status["changed"] = True
    status["source_ref"] = str(source)

    return status


def user_mount_remove(request):
    username = request.get("username")
    tree = request.get("tree")
    mount_path = request.get("mount_path")
    scope = request.get("scope")
    source_type = request.get("source_type")
    source_ref = request.get("source_ref")

    if scope != "platform":
        raise ValueError(
            "only platform mounts are supported"
        )

    target = resolve_user_mount_path(
        username,
        tree,
        mount_path,
    )

    source = resolve_user_mount_source(
        tree,
        source_type,
        source_ref,
    )

    status = user_mount_status(request)

    if not status["mounted"]:
        status["changed"] = False
        status["source_ref"] = str(source)
        return status

    if not user_mount_source_matches(
        status,
        source_type,
        source,
    ):
        raise RuntimeError(
            "refusing to unmount unexpected source"
        )

    nested_targets = user_mount_nested_targets(
        target
    )

    if nested_targets:
        raise RuntimeError(
            "refusing to unmount target with nested mounts: "
            + ", ".join(nested_targets)
        )

    run([
        "umount",
        str(target),
    ])

    status = user_mount_status(request)

    if status["mounted"]:
        raise RuntimeError(
            "unmount verification failed"
        )

    try:
        target.rmdir()
    except OSError:
        pass

    status["changed"] = True
    status["source_ref"] = str(source)

    return status


def container_exists(name):
    result = run(
        ["docker", "inspect", name],
        check=False,
    )

    return result.returncode == 0


def container_running(name):
    result = run(
        [
            "docker",
            "inspect",
            "-f",
            "{{.State.Running}}",
            name,
        ],
        check=False,
    )

    return (
        result.returncode == 0
        and result.stdout.strip() == "true"
    )


def remove_container(name):
    if container_exists(name):
        run(
            ["docker", "rm", "-f", name],
            check=False,
        )


def tailscale_status(name):
    result = run(
        [
            "docker",
            "exec",
            name,
            "tailscale",
            "status",
            "--json",
        ],
        check=False,
    )

    if result.returncode != 0:
        return None

    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        return None


def wait_for_tailscale(name, timeout=90):
    deadline = time.monotonic() + timeout

    while time.monotonic() < deadline:
        status = tailscale_status(name)

        if status and status.get("BackendState") == "Running":
            addresses = status.get("TailscaleIPs", [])

            ipv4 = next(
                (
                    value
                    for value in addresses
                    if "." in value
                ),
                None,
            )

            self_info = status.get("Self", {})

            return {
                "status": status,
                "address": ipv4,
                "provider_id": self_info.get("ID"),
                "dns_name": self_info.get("DNSName"),
            }

        time.sleep(1)

    raise RuntimeError(
        "Tailscale connector did not become ready"
    )


def resolve_state_path(state_path):
    cfg = load_config()

    data_root = Path(
        cfg["paths"]["data_root"]
    ).resolve()

    relative = Path(state_path)

    if relative.is_absolute():
        raise ValueError(
            "state_path must be relative to data_root"
        )

    if ".." in relative.parts:
        raise ValueError(
            "state_path must not contain '..'"
        )

    if relative.parts[:2] != (
        "connectors",
        "tailscale",
    ):
        raise ValueError(
            "state_path must be below connectors/tailscale"
        )

    full = (data_root / relative).resolve()

    allowed_root = (
        data_root / "connectors" / "tailscale"
    ).resolve()

    if full != allowed_root and allowed_root not in full.parents:
        raise ValueError(
            "state_path escapes tailscale connector root"
        )

    full.mkdir(
        parents=True,
        exist_ok=True,
        mode=0o700,
    )

    os.chmod(full, 0o700)

    return full


def permanent_container_args(
    container_name,
    node_name,
    state_dir,
):
    return [
        "docker",
        "run",
        "-d",
        "--name",
        container_name,
        "--hostname",
        node_name,
        "--restart",
        "unless-stopped",
        "-e",
        "TS_AUTH_ONCE=true",
        "-e",
        "TS_STATE_DIR=/var/lib/tailscale",
        "-e",
        "TS_USERSPACE=false",
        "-e",
        "TS_BOOT_TIMEOUT=90s",
        "--device",
        "/dev/net/tun:/dev/net/tun",
        "--cap-add",
        "NET_ADMIN",
        "--cap-add",
        "NET_RAW",
        "--mount",
        (
            "type=bind,"
            f"src={state_dir},"
            "dst=/var/lib/tailscale"
        ),
        TAILSCALE_IMAGE,
    ]


def provision_tailscale_connector(request):
    connector_id = request.get("connector_id")
    node_name = request.get("node_name")
    state_path = request.get("state_path")
    auth_key = request.get("auth_key")

    if not isinstance(connector_id, int) or connector_id <= 0:
        raise ValueError("invalid connector_id")

    if (
        not isinstance(node_name, str)
        or not NODE_NAME_RE.fullmatch(node_name)
    ):
        raise ValueError("invalid node_name")

    if not isinstance(state_path, str):
        raise ValueError("invalid state_path")

    if (
        not isinstance(auth_key, str)
        or not auth_key.startswith("tskey-auth-")
        or len(auth_key) > 1024
    ):
        raise ValueError("invalid Tailscale auth key")

    state_dir = resolve_state_path(state_path)

    container_name = f"ai-ts-{connector_id}"

    if container_running(container_name):
        current = tailscale_status(container_name)

        if (
            current
            and current.get("BackendState") == "Running"
        ):
            addresses = current.get(
                "TailscaleIPs",
                [],
            )

            ipv4 = next(
                (
                    value
                    for value in addresses
                    if "." in value
                ),
                None,
            )

            self_info = current.get("Self", {})

            return {
                "ok": True,
                "status": "running",
                "container": container_name,
                "address": ipv4,
                "provider_id": self_info.get("ID"),
                "dns_name": self_info.get("DNSName"),
                "existing": True,
            }

    remove_container(container_name)

    image_check = run(
        [
            "docker",
            "image",
            "inspect",
            TAILSCALE_IMAGE,
        ],
        check=False,
    )

    if image_check.returncode != 0:
        run(
            [
                "docker",
                "pull",
                TAILSCALE_IMAGE,
            ]
        )

    runtime_dir = Path(
        "/run/ai-platform/provision"
    )

    runtime_dir.mkdir(
        parents=True,
        exist_ok=True,
        mode=0o700,
    )

    os.chmod(runtime_dir, 0o700)

    secret_path = None

    try:
        fd, secret_name = tempfile.mkstemp(
            prefix=f"tailscale-{connector_id}-",
            dir=runtime_dir,
        )

        secret_path = Path(secret_name)

        os.fchmod(fd, 0o600)

        with os.fdopen(fd, "w") as f:
            f.write(f"TS_AUTHKEY={auth_key}\n")

        provision_args = permanent_container_args(
            container_name,
            node_name,
            state_dir,
        )

        # The provisioning credential exists only in /run.
        # Docker reads it for the first authentication container.
        provision_args[-1:-1] = [
            "--env-file",
            str(secret_path),
        ]

        run(provision_args)

        wait_for_tailscale(
            container_name,
            timeout=90,
        )

        # Authentication is now stored in TS_STATE_DIR.
        # Recreate the final connector without auth key.
        remove_container(container_name)

        secret_path.unlink(missing_ok=True)
        secret_path = None

        run(
            permanent_container_args(
                container_name,
                node_name,
                state_dir,
            )
        )

        ready = wait_for_tailscale(
            container_name,
            timeout=90,
        )

        return {
            "ok": True,
            "status": "running",
            "container": container_name,
            "address": ready["address"],
            "provider_id": ready["provider_id"],
            "dns_name": ready["dns_name"],
            "existing": False,
        }

    except Exception:
        remove_container(container_name)
        raise

    finally:
        if secret_path is not None:
            secret_path.unlink(missing_ok=True)



def linux_identity_available(request):
    """Check host UID/GID availability using NSS."""

    import pwd
    import grp

    uid = request.get("uid")
    gid = request.get("gid")

    if type(uid) is not int or type(gid) is not int:
        raise ValueError("UID/GID must be integers")

    if not (20000 <= uid <= 59999):
        raise ValueError("UID outside platform range")

    if not (20000 <= gid <= 59999):
        raise ValueError("GID outside platform range")

    try:
        pwd.getpwuid(uid)
        uid_used = True
    except KeyError:
        uid_used = False

    try:
        grp.getgrgid(gid)
        gid_used = True
    except KeyError:
        gid_used = False

    return {
        "ok": True,
        "available": not uid_used and not gid_used,
        "uid_used": uid_used,
        "gid_used": gid_used,
    }

# Workload runtime: the DB specification is read by the existing host
# helper. No image, path or Docker options are accepted from the request.
WORKLOAD_HELPER = "/usr/local/sbin/ai-platform-helper"


def helper_workload_command(command, workload_id):
    if type(workload_id) is not int or workload_id <= 0:
        raise ValueError("invalid workload_id")

    return run(
        [WORKLOAD_HELPER, command, str(workload_id)],
        timeout=30,
    ).stdout.strip()


def load_workload(workload_id):
    spec = json.loads(
        helper_workload_command("workload-describe", workload_id)
    )

    if not isinstance(spec, dict) or spec.get("id") != workload_id:
        raise RuntimeError("unexpected workload specification")

    return spec


def positive_int(value, name, minimum=1, maximum=2**63 - 1):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"invalid {name}")
    return value


def validated_salamander_spec(spec, *, start=False):
    """Initially support utility Salamander only; fail closed otherwise."""
    if spec.get("application_code") != "salamander":
        raise ValueError("only SalamanderRS is supported in this stage")
    if spec.get("mode") != "utility":
        raise ValueError("SalamanderRS requires utility mode")
    if spec.get("requires_reservation") is not False:
        raise ValueError("SalamanderRS must not require GPU reservation")
    if spec.get("gpu_min") != 0 or spec.get("gpu_max") != 0:
        raise ValueError("GPU must be disabled for SalamanderRS")
    if spec.get("command") is not None:
        raise ValueError("custom command not supported for SalamanderRS")

    if spec.get("host_name") != load_config()["node"]["name"]:
        raise ValueError("workload is assigned to another host")

    user_id = positive_int(spec.get("user_id"), "user_id")
    connector_id = positive_int(spec.get("connector_id"), "connector_id")
    uid = positive_int(spec.get("uid"), "uid", 20000, 59999)
    gid = positive_int(spec.get("gid"), "gid", 20000, 59999)
    username = spec.get("username")

    if not isinstance(username, str) or not USERNAME_RE.fullmatch(username):
        raise ValueError("invalid username")

    if start:
        if not all(spec.get(key) is True for key in (
            "user_enabled", "connector_enabled", "application_enabled",
            "profile_enabled",
        )):
            raise RuntimeError("user, connector or application is disabled")
        if spec.get("provisioning_status") != "ready":
            raise RuntimeError("user provisioning not ready")
        if spec.get("connector_status") != "running":
            raise RuntimeError("connector not marked running")

    image = spec.get("image")
    if not isinstance(image, str) or not re.fullmatch(
        r"ai-platform-salamander:[A-Za-z0-9_.-]+", image
    ):
        raise ValueError("unexpected SalamanderRS image")

    return user_id, connector_id, uid, gid, username


def inspect_container(name):
    result = run(["docker", "inspect", name], check=False)
    if result.returncode != 0:
        error = result.stderr.strip()
        if "no such object:" in error.lower() or "no such container:" in error.lower():
            return None
        raise RuntimeError(error or "Docker inspect failed")
    try:
        items = json.loads(result.stdout)
        if not isinstance(items, list) or len(items) != 1:
            raise ValueError("unexpected Docker inspect data")
        return items[0]
    except (ValueError, IndexError, TypeError):
        raise RuntimeError("invalid Docker inspection result")


def salamander_container_name(spec):
    return f"ai-files-{spec['user_id']}"


def validate_salamander_container(info, spec):
    labels = info.get("Config", {}).get("Labels") or {}
    expected = {
        "ai.platform.component": "file-manager",
        "ai.platform.application": "salamander",
        "ai.platform.user_id": str(spec["user_id"]),
        "ai.platform.connector_id": str(spec["connector_id"]),
        "ai.platform.workload_id": str(spec["id"]),
    }
    if any(labels.get(k) != v for k, v in expected.items()):
        raise RuntimeError("refusing to manage a container with different ownership")


# COMFYUI_FSCRYPT_SCOPE_V1

def workload_fscrypt_root_relevant(spec, er):
    """Is an encrypted directory inside/above a directory this workload mounts?

    ComfyUI only binds /data/apps/comfyui and /models/user. Any encrypted
    model root is already rejected by validated_comfyui_spec. SalamanderRS
    binds the whole data tree, so preserve its existing safety restriction.
    Treat malformed paths and unexpected trees as relevant (fail closed).
    """
    if spec.get("application_code") == "salamander":
        return False
    if spec.get("application_code") != "comfyui":
        return True
    if er.get("tree") != "data":
        return True

    root_path = er.get("root_path")
    if not isinstance(root_path, str) or not root_path.startswith("/"):
        return True
    if root_path == "/":
        parts = ()
    else:
        components = root_path[1:].split("/")
        if any(not item or item in (".", "..") or "\x00" in item
               for item in components):
            return True
        parts = tuple(components)

    workspace = ("apps", "comfyui")
    # Both an encrypted ancestor and an encrypted descendant matter.
    return (parts == workspace[:len(parts)] or
            workspace == parts[:len(workspace)])

def workload_storage_preflight(spec, *, validator=validated_salamander_spec):
    user_id, connector_id, uid, gid, username = validator(
        spec, start=True
    )

    roots = {}
    cfg = load_config()
    for tree in ("data", "models"):
        root_key = "data_root" if tree == "data" else "models_root"
        if not os.path.ismount(cfg["paths"][root_key]):
            raise RuntimeError(f"{tree} filesystem is not mounted")
        root = resolve_user_storage_root(username, tree)
        st = root.stat()
        if st.st_uid != uid or st.st_gid != gid:
            raise RuntimeError(f"{tree} root has unexpected UID/GID")
        roots[tree] = root

    # Mounts must be prepared in advance through the existing mount API.
    # Never start with a missing mount and accidentally expose its underlying
    # empty directory in place of the intended filesystem.
    for mount in spec.get("mounts", []):
        if mount.get("scope") != "platform":
            raise RuntimeError("user-managed mount not yet supported")
        status = user_mount_status({
            "username": username,
            "tree": mount["tree"],
            "mount_path": mount["mount_path"],
        })
        if not status["mounted"]:
            raise RuntimeError(f"mount not ready: {mount['tree']}:{mount['mount_path']}")
        source = resolve_user_mount_source(
            mount["tree"], mount["source_type"], mount["source_ref"]
        )
        if not user_mount_source_matches(status, mount["source_type"], source):
            raise RuntimeError(f"mount source mismatch: {mount['mount_path']}")

    # For SalamanderRS the entire data tree is mounted; every locked root
    # matters. ComfyUI mounts only /apps/comfyui, not /private or other data.
    for er in spec.get("encryption_roots", []):
        if not workload_fscrypt_root_relevant(spec, er):
            continue
        status = user_encryption_status({
            "username": username,
            "tree": er["tree"],
            "root_path": er["root_path"],
        })
        if status["state"] == "locked":
            raise RuntimeError(f"fscrypt locked: {er['tree']}:{er['root_path']}")

    return roots


def docker_cpuset_args(spec):
    value = spec.get("cpuset_cpus")
    if value is None or value == "":
        return []

    import re

    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]+(?:-[0-9]+)?(?:,[0-9]+(?:-[0-9]+)?)*", value
    ):
        raise ValueError("invalid cpuset_cpus")

    online_text = Path(
        "/sys/devices/system/cpu/online"
    ).read_text().strip()

    online = set()
    for part in online_text.split(","):
        bounds = [int(x) for x in part.split("-")]
        online.update(range(bounds[0], bounds[-1] + 1))

    selected = set()
    for part in value.split(","):
        bounds = [int(x) for x in part.split("-")]
        cpus = set(range(bounds[0], bounds[-1] + 1))
        if selected.intersection(cpus):
            raise ValueError("duplicate CPU in cpuset_cpus")
        selected.update(cpus)

    if not selected or not selected.issubset(online):
        raise ValueError("cpuset_cpus contains unavailable CPUs")

    return ["--cpuset-cpus", value]


def salamander_docker_args(spec, roots, connector_id, uid, gid):
    env = spec.get("environment")
    expected_env = {
        "SALAMANDER_DATA_ROOT": "/data",
        "SALAMANDER_MODELS_ROOT": "/models",
        "SALAMANDER_ENABLE_WRITES": "1",
        "SALAMANDER_PORT": "8090",
    }
    if env != expected_env:
        raise ValueError("unexpected SalamanderRS environment in DB")

    app_config = spec.get("application_config") or {}
    if app_config.get("include_common") is not False:
        raise ValueError("COMMON models must not be shared with SalamanderRS")

    config = spec.get("profile_config") or {}
    if config.get("cpu_pool") != "interactive":
        raise ValueError("unexpected CPU pool")
    pids = positive_int(config.get("pids_limit"), "pids_limit", 16, 4096)
    memory = positive_int(spec.get("memory_limit_bytes"), "memory", 64 * 1024**2)
    swap = positive_int(config.get("memory_swap_bytes"), "memory_swap_bytes")
    if swap != memory:
        raise ValueError("this utility profile must disable memory swap")
    cpu = spec.get("cpu_limit")
    if type(cpu) not in (int, float) or not (0 < cpu <= 64):
        raise ValueError("invalid cpu_limit")

    args = [
        "docker", "run", "-d",
        "--name", salamander_container_name(spec),
        "--network", f"container:ai-ts-{connector_id}",
        "--restart", "no",
        "--user", f"{uid}:{gid}",
        "--cpus", str(cpu),
        "--memory", str(memory),
        "--memory-swap", str(swap),
        "--pids-limit", str(pids),
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
    ]
    args.extend(docker_cpuset_args(spec))

    for key, value in (
        ("ai.platform.component", "file-manager"),
        ("ai.platform.application", "salamander"),
        ("ai.platform.user_id", str(spec["user_id"])),
        ("ai.platform.connector_id", str(connector_id)),
        ("ai.platform.workload_id", str(spec["id"])),
    ):
        args.extend(["--label", f"{key}={value}"])
    for tree in ("data", "models"):
        args.extend([
            "--mount",
            f"type=bind,src={roots[tree]},dst=/{tree}",
        ])
    for key, value in sorted(expected_env.items()):
        args.extend(["-e", f"{key}={value}"])
    args.append(spec["image"])
    return args


# COMFYUI_CPU_WORKLOAD_V1
# Universal image; profile selects CPU or GPU resources.
def validated_comfyui_spec(spec, *, start=False, require_allocation=True):
    if spec.get("application_code") != "comfyui":
        raise ValueError("not a ComfyUI workload")
    if spec.get("command") is not None:
        raise ValueError("custom command not supported")

    profile = spec.get("profile_name")
    if profile == "cpu-prep":
        expected_image = "ai-platform-comfyui:universal"
        expected_profile_config = {
            "pids_limit": 256,
            "purpose": "preparation",
        }
    elif profile in ("gpu-1", "gpu-2"):
        expected_image = "ai-platform-comfyui:universal"
        expected_profile_config = {
            "pids_limit": 256,
            "purpose": "generation",
        }
    else:
        raise ValueError("unsupported ComfyUI profile")

    gpu_count = {
        "cpu-prep": 0,
        "gpu-1": 1,
        "gpu-2": 2,
    }[profile]

    expected_mode = "gpu" if gpu_count else "preparation"

    if spec.get("mode") != expected_mode:
        raise ValueError(f"ComfyUI workload requires {expected_mode} mode")

    if spec.get("requires_reservation") is not bool(gpu_count):
        raise ValueError("unexpected reservation requirement")

    if (spec.get("gpu_min") != gpu_count
            or spec.get("gpu_max") != gpu_count):
        raise ValueError("unexpected GPU profile capacity")

    allocated = spec.get("allocated_gpus", [])

    if not isinstance(allocated, list):
        raise ValueError("invalid GPU allocation")

    if not gpu_count:
        if spec.get("reservation_id") is not None or allocated:
            raise ValueError("CPU workload must not claim a GPU reservation or allocation")
    elif start:
        reservation = spec.get("reservation")

        if not isinstance(reservation, dict):
            raise ValueError("GPU reservation missing")

        if (
            reservation.get("id") != spec.get("reservation_id")
            or reservation.get("user_id") != spec.get("user_id")
            or reservation.get("valid_now") is not True
            or type(reservation.get("gpu_count")) is not int
            or reservation["gpu_count"] < gpu_count
        ):
            raise ValueError("invalid GPU reservation")

        if require_allocation:
            comfyui_gpu_uuids(spec)

    if spec.get("image") != expected_image:
        raise ValueError("unexpected ComfyUI Docker image")

    if spec.get("application_config") != {
        "kind": "interactive-ai", "start_policy": "on_demand",
        "single_instance_per_user": True,
        "workdir": "/workspace", "models_user": "/models/user",
        "models_common": "/models/common", "models_common_read_only": True,
    }:
        raise ValueError("unexpected ComfyUI application configuration")

    if spec.get("environment") != {
        "HOME": "/workspace", "XDG_CACHE_HOME": "/workspace/.cache"
    }:
        raise ValueError("unexpected ComfyUI environment")

    if spec.get("profile_config") != expected_profile_config:
        raise ValueError("unexpected ComfyUI resource profile")

    if type(spec.get("resource_override_enabled")) is not bool:
        raise ValueError("invalid resource override state")

    cpu = spec.get("cpu_limit")
    if type(cpu) not in (int, float) or not (0 < cpu <= 256):
        raise ValueError("invalid ComfyUI CPU limit")

    positive_int(
        spec.get("memory_limit_bytes"),
        "memory_limit_bytes",
        256 * 1024**2,
    )

    cpuset = spec.get("cpuset_cpus")
    if cpuset is not None and not isinstance(cpuset, str):
        raise ValueError("invalid ComfyUI CPU affinity")

    if spec.get("host_name") != load_config()["node"]["name"]:
        raise ValueError("workload assigned to another host")

    user_id = positive_int(spec.get("user_id"), "user_id")
    connector_id = positive_int(spec.get("connector_id"), "connector_id")
    uid = positive_int(spec.get("uid"), "uid", 20000, 59999)
    gid = positive_int(spec.get("gid"), "gid", 20000, 59999)
    username = spec.get("username")

    if not isinstance(username, str) or not USERNAME_RE.fullmatch(username):
        raise ValueError("invalid username")

    if any(er.get("tree") == "models"
           for er in (spec.get("encryption_roots") or [])):
        raise ValueError("encrypted user models not supported")

    if start:
        if not all(spec.get(key) is True for key in (
            "user_enabled", "connector_enabled",
            "application_enabled", "profile_enabled"
        )):
            raise RuntimeError("user, connector or application is disabled")

        if spec.get("provisioning_status") != "ready":
            raise RuntimeError("user provisioning not ready")
        if spec.get("connector_status") != "running":
            raise RuntimeError("connector not marked running")

    return user_id, connector_id, uid, gid, username



def comfyui_container_name(spec):
    return f"ai-comfy-{positive_int(spec.get('user_id'), 'user_id')}"


def comfyui_container_validate(info, spec):
    config = info.get("Config") or {}
    labels = config.get("Labels") or {}
    expected = {
        "ai.platform.component": "comfyui",
        "ai.platform.application": "comfyui",
        "ai.platform.user_id": str(spec["user_id"]),
        "ai.platform.connector_id": str(spec["connector_id"]),
        "ai.platform.workload_id": str(spec["id"]),
    }
    if any(labels.get(k) != v for k, v in expected.items()):
        raise RuntimeError("refusing to manage ComfyUI container with different ownership")
    if config.get("Image") != spec["image"]:
        raise RuntimeError("unexpected existing ComfyUI image")
    if config.get("User") != f"{spec['uid']}:{spec['gid']}":
        raise RuntimeError("unexpected existing ComfyUI UID/GID")


def comfyui_validate_container_gpus(info, spec):
    """Verify Docker GPU device requests against the DB allocation."""

    expected = set(comfyui_gpu_uuids(spec))
    host_config = info.get("HostConfig") or {}
    requests = host_config.get("DeviceRequests") or []

    if len(requests) != 1:
        raise RuntimeError("unexpected Docker GPU device requests")

    request = requests[0]

    if request.get("Driver") not in ("", "nvidia"):
        raise RuntimeError("unexpected GPU driver")

    if request.get("Count", 0) != 0:
        raise RuntimeError("GPU allocation must use explicit UUIDs")

    devices = request.get("DeviceIDs") or []

    if len(devices) != len(expected) or set(devices) != expected:
        raise RuntimeError("Docker GPU allocation differs from database")

    if not any(
        "gpu" in group
        for group in (request.get("Capabilities") or [])
    ):
        raise RuntimeError("Docker GPU capability missing")


def comfyui_prepare_workspace(roots, uid, gid):
    # Keep traversal explicit: input/output/user/temp are siblings.
    import stat
    def ensure(path):
        try:
            path.mkdir(mode=0o700)
            os.chown(path, uid, gid, follow_symlinks=False)
        except FileExistsError:
            pass
        s = path.lstat()
        if not stat.S_ISDIR(s.st_mode) or s.st_uid != uid or s.st_gid != gid:
            raise RuntimeError("ComfyUI work directory has wrong type or owner")
        if stat.S_IMODE(s.st_mode) != 0o700:
            raise RuntimeError("ComfyUI work directory must have 0700 permissions")
    apps = roots["data"] / "apps"
    workspace = apps / "comfyui"
    ensure(apps)
    ensure(workspace)
    for folder in ("input", "output", "user", "temp"):
        ensure(workspace / folder)
    return workspace


def comfyui_gpu_uuids(spec):
    count = {"gpu-1": 1, "gpu-2": 2}.get(spec.get("profile_name"))

    if count is None:
        raise ValueError("not a GPU profile")

    allocated = spec.get("allocated_gpus")

    if not isinstance(allocated, list) or len(allocated) != count:
        raise ValueError("incorrect number of allocated GPUs")

    host_id = positive_int(spec.get("host_id"), "host_id")
    uuids = []

    for gpu in allocated:
        if not isinstance(gpu, dict):
            raise ValueError("invalid allocated GPU")

        if (
            gpu.get("host_id") != host_id
            or gpu.get("enabled") is not True
            or gpu.get("present") is not True
        ):
            raise ValueError("allocated GPU unavailable on this host")

        uuid = gpu.get("gpu_uuid")

        if not isinstance(uuid, str) or not re.fullmatch(
            r"GPU-[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-"
            r"[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
            uuid
        ):
            raise ValueError("invalid NVIDIA GPU UUID")

        uuids.append(uuid)

    if len(set(uuids)) != count:
        raise ValueError("duplicate allocated GPU")

    return uuids


def comfyui_tls_directory(connector_id):
    return COMFYUI_TLS_ROOT / str(positive_int(connector_id, "connector_id"))


def comfyui_tls_hostname(value):
    name = value.lower().rstrip(".") if isinstance(value, str) else ""
    if len(name) > 253 or not re.fullmatch(
        r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.){2,}ts\.net", name
    ):
        return None
    return name


def comfyui_prepare_tls(connector_id, gid, status, expected_dns_name):
    """Install the connector's certificate outside all user storage.

    Call only for a stopped workload under WORKLOAD_LOCK. Tailscale manages
    issuance/cache; ask for at least 14 days remaining at each new start.
    ComfyUI loads its own SSLContext, not a reverse proxy.
    """
    name = comfyui_tls_hostname((status.get("Self") or {}).get("DNSName"))
    if not name or name != comfyui_tls_hostname(expected_dns_name):
        raise RuntimeError("ComfyUI TLS: connector DNS name missing or mismatched; refresh connector registration")
    gid = positive_int(gid, "gid", 20000, 59999)
    target = comfyui_tls_directory(connector_id)
    COMFYUI_TLS_ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    if COMFYUI_TLS_ROOT.is_symlink() or COMFYUI_TLS_ROOT.stat().st_uid != 0:
        raise RuntimeError("unsafe ComfyUI TLS root")
    os.chmod(COMFYUI_TLS_ROOT, 0o700)
    ts_name = f"ai-ts-{connector_id}"
    prefix = ["docker", "exec", "--user", "0:0", ts_name]
    with tempfile.TemporaryDirectory(prefix="cert-", dir=COMFYUI_TLS_ROOT) as staging:
        stage = Path(staging)
        remote = run(prefix + ["mktemp", "-d", "/tmp/ai-comfy-tls.XXXXXXXX"],
                     timeout=5).stdout.strip()
        if not re.fullmatch(r"/tmp/ai-comfy-tls\.[A-Za-z0-9]{8}", remote):
            raise RuntimeError("invalid temporary TLS path")
        try:
            # Never include the private key in RPC responses, environment
            # variables, command output or application storage.
            result = run(prefix + ["tailscale", "cert", "--min-validity=336h",
                                   f"--cert-file={remote}/cert.pem",
                                   f"--key-file={remote}/key.pem", name],
                         check=False, timeout=70)
            if result.returncode:
                raise RuntimeError("ComfyUI TLS: tailscale cert failed; check HTTPS certificate settings and connector logs")
            for filename in ("cert.pem", "key.pem"):
                path = stage / filename
                run(["docker", "cp", f"{ts_name}:{remote}/{filename}", str(path)],
                    timeout=10)
                if path.is_symlink() or not path.is_file():
                    raise RuntimeError("invalid TLS file")
        finally:
            try:
                result = run(prefix + ["rm", "-rf", remote], check=False, timeout=5)
                if result.returncode:
                    print(f"{ts_name}: TLS temporary-file cleanup failed", flush=True)
            except (OSError, subprocess.TimeoutExpired):
                print(f"{ts_name}: TLS temporary-file cleanup failed", flush=True)

        # Catch a malformed certificate or mismatched key before allocation.
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(str(stage / "cert.pem"), str(stage / "key.pem"))
        (stage / "hostname").write_text(name + "\n", encoding="ascii")
        target.mkdir(mode=0o700, exist_ok=True)
        if target.is_symlink() or target.stat().st_uid != 0:
            raise RuntimeError("unsafe connector TLS directory")
        for filename in ("cert.pem", "key.pem", "hostname"):
            path = stage / filename
            os.chown(path, 0, gid)
            os.chmod(path, 0o440)
            os.replace(path, target / filename)
        os.chown(target, 0, gid)
        os.chmod(target, 0o750)
    return name


def comfyui_docker_args(spec, roots, workspace, connector_id, uid, gid):
    cfg = load_config()
    models_root = Path(cfg["paths"]["models_root"])
    common = models_root / "common"
    if common.is_symlink() or not common.is_dir() or common.resolve() != common:
        raise RuntimeError("common model directory missing or symlinked")
    config = spec.get("profile_config") or {}
    cpu = spec.get("cpu_limit")
    if type(cpu) not in (int, float) or not (0 < cpu <= 256):
        raise ValueError("invalid cpu_limit")

    memory = positive_int(
        spec.get("memory_limit_bytes"), "memory", 256 * 1024**2
    )
    swap = memory

    pids = positive_int(config.get("pids_limit", 256), "pids_limit", 16, 4096)

    args = [
        "docker", "run", "-d", "--name", comfyui_container_name(spec),
        "--network", f"container:ai-ts-{connector_id}",
        "--restart", "no", "--user", f"{uid}:{gid}",
        "--cpus", str(cpu),
        "--memory", str(memory),
        "--memory-swap", str(swap),
        "--pids-limit", str(pids),
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
    ]
    args.extend(docker_cpuset_args(spec))
    for key, val in (
        ("ai.platform.component", "comfyui"),
        ("ai.platform.application", "comfyui"),
        ("ai.platform.user_id", str(spec["user_id"])),
        ("ai.platform.connector_id", str(connector_id)),
        ("ai.platform.workload_id", str(spec["id"])),
    ):
        args.extend(["--label", f"{key}={val}"])
    for source, target, ro in (
        (workspace, "/workspace", False),
        (roots["models"], "/models/user", False),
        (common, "/models/common", True),
        (comfyui_tls_directory(connector_id), COMFYUI_TLS_MOUNT, True),
    ):
        mount = f"type=bind,src={source},dst={target}"
        if ro:
            mount += ",readonly"
        args.extend(["--mount", mount])
    for key, val in sorted(spec["environment"].items()):
        args.extend(["-e", f"{key}={val}"])
    if spec["profile_name"] in ("gpu-1", "gpu-2"):
        uuids = comfyui_gpu_uuids(spec)
        args.extend(["--gpus", '"device=' + ",".join(uuids) + '"'])
        args.extend(["-e", "COMFYUI_MODE=gpu"])
        args.append(spec["image"])
    elif spec["profile_name"] == "cpu-prep":
        # Universal image uses its own ENTRYPOINT and directory configuration.
        args.extend(["-e", "COMFYUI_MODE=cpu"])
        args.append(spec["image"])
    else:
        raise ValueError("unsupported ComfyUI profile")
    return args


def comfyui_workload_start(spec):
    gpu_mode = spec.get("mode") == "gpu"
    _, connector_id, uid, gid, _ = validated_comfyui_spec(
        spec, start=True, require_allocation=False
    )
    roots = workload_storage_preflight(spec, validator=lambda spec, **kwargs: validated_comfyui_spec(spec, require_allocation=False, **kwargs))
    ts_info = inspect_container(f"ai-ts-{connector_id}")
    if ts_info is None or not ts_info["State"]["Running"]:
        raise RuntimeError("Tailscale connector not running")
    status = tailscale_status(f"ai-ts-{connector_id}")
    if not status or status.get("BackendState") != "Running":
        raise RuntimeError("Tailscale connector not ready")
    name = comfyui_container_name(spec)
    run(["docker", "image", "inspect", spec["image"]])
    existing = inspect_container(name)
    if existing is not None:
        comfyui_container_validate(existing, spec)
        if existing["State"]["Running"]:
            if gpu_mode:
                validated_comfyui_spec(spec, start=True)
                comfyui_validate_container_gpus(existing, spec)
            if existing["HostConfig"]["NetworkMode"] != "container:" + ts_info["Id"]:
                raise RuntimeError("existing ComfyUI container is on wrong network")
            helper_workload_command("workload-set-running", spec["id"])
            return {"ok": True, "status": "running", "container": name, "existing": True}
        run(["docker", "rm", name])
    workspace = comfyui_prepare_workspace(roots, uid, gid)
    # Issue or renew before acquiring a GPU or setting workload-starting.
    # Failure leaves the workload stopped; never silently fall back to HTTP.
    comfyui_prepare_tls(connector_id, gid, status, spec.get("connector_dns_name"))
    workload_id = spec["id"]

    if gpu_mode:
        helper_workload_command("workload-allocate-gpus", workload_id)
    else:
        helper_workload_command("workload-set-starting", workload_id)

    try:
        if gpu_mode:
            spec = load_workload(workload_id)
            validated_comfyui_spec(spec, start=True)

        args = comfyui_docker_args(
            spec, roots, workspace, connector_id, uid, gid
        )
        run(args, timeout=90)
        if not container_running(name):
            raise RuntimeError("ComfyUI exited immediately")

        if gpu_mode:
            info = inspect_container(name)
            if info is None:
                raise RuntimeError("ComfyUI container disappeared")
            comfyui_container_validate(info, spec)
            comfyui_validate_container_gpus(info, spec)

        helper_workload_command("workload-set-running", spec["id"])
    except Exception:
        info = inspect_container(name)
        if info is not None:
            comfyui_container_validate(info, spec)
            run(["docker", "rm", "-f", name], check=False)

        if gpu_mode and inspect_container(name) is not None:
            raise RuntimeError(
                "ComfyUI cleanup failed; GPU allocation retained"
            )

        helper_workload_command("workload-set-failed", spec["id"])

        if gpu_mode:
            helper_workload_command(
                "workload-release-gpus", spec["id"]
            )

        raise
    return {"ok": True, "status": "running", "container": name, "existing": False}


def comfyui_http_ready(name):
    # Use loopback for transport, but verify the actual DNS name with SNI and
    # the system CA store. No external proxy or unverified TLS context.
    probe = r"""
import http.client, socket, ssl
from pathlib import Path
hostname = Path('/run/ai-platform/comfyui-tls/hostname').read_text().strip()
with socket.create_connection(('127.0.0.1', 8188), timeout=2) as raw:
    with ssl.create_default_context().wrap_socket(raw, server_hostname=hostname) as conn:
        conn.sendall(('GET / HTTP/1.1\r\nHost: ' + hostname + ':8188\r\nConnection: close\r\n\r\n').encode('ascii'))
        response = http.client.HTTPResponse(conn)
        response.begin()
        raise SystemExit(0 if response.status == 200 else 1)
"""
    try:
        result = run(["docker", "exec", name, "python", "-c", probe],
                     check=False, timeout=5)
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def comfyui_workload_status(spec):
    validated_comfyui_spec(spec)
    name = comfyui_container_name(spec)
    info = inspect_container(name)
    if info is None:
        return {"ok": True, "status": "stopped", "container": name,
                "database_status": spec["status"]}
    comfyui_container_validate(info, spec)
    return {"ok": True,
            "status": "running" if info["State"]["Running"] else "stopped",
            "ready": info["State"]["Running"] and comfyui_http_ready(name),
            "container": name, "database_status": spec["status"]}


def comfyui_workload_stop(spec):
    validated_comfyui_spec(spec)
    name = comfyui_container_name(spec)
    info = inspect_container(name)
    if info is None:
        helper_workload_command("workload-set-stopped", spec["id"])
        if spec.get("mode") == "gpu":
            helper_workload_command(
                "workload-release-gpus", spec["id"]
            )
        return {"ok": True, "status": "stopped", "existing": False}
    comfyui_container_validate(info, spec)
    helper_workload_command("workload-set-stopping", spec["id"])
    try:
        if info["State"]["Running"]:
            run(["docker", "stop", "--time", "20", name], timeout=40)
        run(["docker", "rm", name])

        if spec.get("mode") == "gpu":
            if inspect_container(name) is not None:
                raise RuntimeError(
                    "ComfyUI container still exists; GPUs retained"
                )

        helper_workload_command("workload-set-stopped", spec["id"])

        if spec.get("mode") == "gpu":
            helper_workload_command(
                "workload-release-gpus", spec["id"]
            )
    except Exception:
        helper_workload_command("workload-set-failed", spec["id"])
        raise
    return {"ok": True, "status": "stopped", "existing": True}


# GENERIC_DOCKER_WORKLOAD_V1
# The DB/helper is the only source of runtime settings; requests supply only ID.
def is_generic_workload(spec):
    cfg = spec.get("application_config")
    return (spec.get("application_code") not in ("salamander", "comfyui")
            and isinstance(cfg, dict) and cfg.get("runtime") == "generic-docker-v1")


def generic_validate(spec, *, start=False, require_allocation=True):
    if not is_generic_workload(spec):
        raise ValueError("unsupported generic application")
    code = spec.get("application_code")
    if not isinstance(code, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,40}", code):
        raise ValueError("invalid generic application code")
    positive_int(spec.get("id"), "workload_id")
    user_id = positive_int(spec.get("user_id"), "user_id")
    connector_id = positive_int(spec.get("connector_id"), "connector_id")
    uid = positive_int(spec.get("uid"), "uid", 20000, 59999)
    gid = positive_int(spec.get("gid"), "gid", 20000, 59999)
    username = spec.get("username")
    if not isinstance(username, str) or not USERNAME_RE.fullmatch(username):
        raise ValueError("invalid username")
    if spec.get("host_name") != load_config()["node"]["name"]:
        raise ValueError("workload assigned to another host")
    if type(spec.get("cpu_limit")) not in (int, float) or not 0 < spec["cpu_limit"] <= 256:
        raise ValueError("invalid CPU limit")
    positive_int(spec.get("memory_limit_bytes"), "memory_limit_bytes", 256 * 1024**2)
    if not isinstance(spec.get("image"), str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/@-]{0,255}", spec["image"]):
        raise ValueError("invalid generic Docker image")
    if not isinstance(spec.get("environment"), dict):
        raise ValueError("invalid environment")
    # InvokeAI needs a persistent /invokeai root. Reject configurations that
    # would silently write accounts, generated images or model metadata into
    # an ephemeral Docker layer.
    if code == "invokeai":
        from invokeai_runtime import validate_invokeai_spec
        validate_invokeai_spec(spec)
    command = spec.get("command")
    if command is not None and (not isinstance(command, list) or
            any(not isinstance(item, str) for item in command)):
        raise ValueError("invalid command")
    if spec.get("mode") == "gpu":
        minimum = positive_int(spec.get("gpu_min"), "gpu_min")
        maximum = positive_int(spec.get("gpu_max"), "gpu_max", minimum, 128)
        if spec.get("requires_reservation") is not True:
            raise ValueError("GPU profile requires reservation")
        allocated = spec.get("allocated_gpus") or []
        if minimum != maximum:
            raise ValueError("generic GPU count must be fixed per profile")
        if start:
            reservation = spec.get("reservation")
            if (not isinstance(reservation, dict) or
                    reservation.get("id") != spec.get("reservation_id") or
                    reservation.get("user_id") != spec.get("user_id") or
                    reservation.get("valid_now") is not True or
                    type(reservation.get("gpu_count")) is not int or
                    reservation["gpu_count"] < minimum):
                raise ValueError("invalid GPU reservation")
        if require_allocation and len(allocated) != minimum:
            raise ValueError("incorrect GPU allocation")
    elif spec.get("mode") == "preparation":
        if (spec.get("gpu_min") != 0 or spec.get("gpu_max") != 0 or
                spec.get("requires_reservation") is not False):
            raise ValueError("invalid preparation profile")
        if spec.get("allocated_gpus") or spec.get("reservation_id") is not None:
            raise ValueError("CPU profile has GPU allocation or reservation")
    else:
        raise ValueError("unsupported generic workload mode")
    if start:
        if not all(spec.get(key) is True for key in (
                "user_enabled", "connector_enabled", "application_enabled", "profile_enabled")):
            raise RuntimeError("user, connector or application disabled")
        if spec.get("provisioning_status") != "ready" or spec.get("connector_status") != "running":
            raise RuntimeError("user or connector not ready")
    return user_id, connector_id, uid, gid, username


def generic_gpu_uuids(spec):
    if spec.get("mode") != "gpu":
        return []
    allocated = spec.get("allocated_gpus") or []
    minimum, maximum = spec["gpu_min"], spec["gpu_max"]
    if len(allocated) != minimum or minimum != maximum:
        raise ValueError("wrong GPU allocation count")
    host_id = positive_int(spec.get("host_id"), "host_id")
    uuids = []
    for gpu in allocated:
        if (not isinstance(gpu, dict) or gpu.get("host_id") != host_id or
                gpu.get("enabled") is not True or gpu.get("present") is not True):
            raise ValueError("GPU unavailable")
        uuid = gpu.get("gpu_uuid")
        if not isinstance(uuid, str) or not re.fullmatch(
                r"GPU-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", uuid):
            raise ValueError("invalid GPU UUID")
        uuids.append(uuid)
    if len(set(uuids)) != len(uuids):
        raise ValueError("duplicate GPU UUID")
    return uuids


def generic_container_name(spec):
    return f"ai-generic-{positive_int(spec.get('id'), 'workload_id')}"


def generic_container_validate(info, spec):
    cfg = info.get("Config") or {}
    labels = cfg.get("Labels") or {}
    expected = {
        "ai.platform.component": "generic-workload",
        "ai.platform.user_id": str(spec["user_id"]),
        "ai.platform.connector_id": str(spec["connector_id"]),
        "ai.platform.workload_id": str(spec["id"]),
    }
    if labels.get("ai.platform.application") != spec.get("application_code"):
        raise RuntimeError("generic container application mismatch")
    if any(labels.get(k) != v for k, v in expected.items()):
        raise RuntimeError("refusing to manage a container with different ownership")
    if cfg.get("Image") != spec["image"] or cfg.get("User") != f"{spec['uid']}:{spec['gid']}":
        raise RuntimeError("generic container image or UID/GID mismatch")


def invokeai_validate_tls_container(info, connector_id):
    """Reject pre-HTTPS containers rather than quietly serving plaintext."""
    env = (info.get("Config") or {}).get("Env") or []
    expected = {"INVOKEAI_SSL_CERTFILE": COMFYUI_TLS_MOUNT + "/cert.pem",
                "INVOKEAI_SSL_KEYFILE": COMFYUI_TLS_MOUNT + "/key.pem"}
    # Match exact keys; duplicate env entries would be ambiguous.
    for key, value in expected.items():
        matches = [item for item in env if item.startswith(key + "=")]
        if matches != [key + "=" + value]:
            raise RuntimeError("InvokeAI container lacks required TLS environment; stop/recreate it")
    mount = (info.get("Mounts") or [])
    if not any(item.get("Destination") == COMFYUI_TLS_MOUNT and
               item.get("Source") == str(comfyui_tls_directory(connector_id)) and
               item.get("RW") is False for item in mount):
        raise RuntimeError("InvokeAI container lacks read-only TLS certificate mount")


def generic_container_validate_gpus(info, spec):
    expected = set(generic_gpu_uuids(spec))
    reqs = (info.get("HostConfig") or {}).get("DeviceRequests") or []
    if not expected:
        if reqs:
            raise RuntimeError("CPU workload acquired GPU devices")
        return
    if len(reqs) != 1:
        raise RuntimeError("unexpected GPU device requests")
    req = reqs[0]
    devices = req.get("DeviceIDs") or []
    if (req.get("Driver") not in ("", "nvidia") or req.get("Count", 0) != 0 or
            len(devices) != len(expected) or set(devices) != expected or
            not any("gpu" in group for group in (req.get("Capabilities") or []))):
        raise RuntimeError("container GPU allocation differs from database")


def generic_workload_start(spec):
    from generic_docker_runtime import docker_run_argv
    gpu_mode = spec.get("mode") == "gpu"
    _, connector_id, uid, gid, _ = generic_validate(
        spec, start=True, require_allocation=False)
    roots = workload_storage_preflight(
        spec, validator=lambda s, **kw: generic_validate(s, require_allocation=False, **kw))
    ts_info = inspect_container(f"ai-ts-{connector_id}")
    if ts_info is None or not ts_info["State"]["Running"]:
        raise RuntimeError("Tailscale connector is not running")
    ts_state = tailscale_status(f"ai-ts-{connector_id}")
    if not ts_state or ts_state.get("BackendState") != "Running":
        raise RuntimeError("Tailscale connector is not ready")
    name = generic_container_name(spec)
    run(["docker", "image", "inspect", spec["image"]])
    current = inspect_container(name)
    if current is not None:
        generic_container_validate(current, spec)
        if current["State"]["Running"]:
            generic_validate(spec, start=True)
            generic_container_validate_gpus(current, spec)
            if current["HostConfig"]["NetworkMode"] != "container:" + ts_info["Id"]:
                raise RuntimeError("unexpected generic container network")
            if spec.get("application_code") == "invokeai":
                # Never report a legacy HTTP-only instance as HTTPS-ready.
                invokeai_validate_tls_container(current, connector_id)
            helper_workload_command("workload-set-running", spec["id"])
            if spec.get("application_code") == "invokeai":
                from invokeai_runtime import schedule_invokeai_model_sync
                schedule_invokeai_model_sync(name)
            return {"ok": True, "status": "running", "container": name, "existing": True}
        run(["docker", "rm", name])
    if spec.get("application_code") == "invokeai":
        # Same connector certificate as ComfyUI; issue before reserving GPUs.
        comfyui_prepare_tls(connector_id, gid, ts_state, spec.get("connector_dns_name"))
    if gpu_mode:
        helper_workload_command("workload-allocate-gpus", spec["id"])
    else:
        helper_workload_command("workload-set-starting", spec["id"])
    try:
        if gpu_mode:
            spec = load_workload(spec["id"])
            generic_validate(spec, start=True)
        common = Path(load_config()["paths"]["models_root"]) / "common"
        if common.is_symlink() or not common.is_dir() or common.resolve() != common:
            raise RuntimeError("invalid common models root")
        # Fail closed for encrypted trees. Generic runtime mounts DATA and MODELS.
        for tree in ("data", "models"):
            if roots[tree].is_symlink():
                raise RuntimeError("symlink storage root")
        mounts = [(str(roots["data"]), "/data", False),
                  (str(roots["models"]), "/models/user", False),
                  (str(common), "/models/common", True)]
        if spec.get("application_code") == "invokeai":
            from invokeai_runtime import prepare_invokeai_workspace, ensure_invokeai_single_user
            workspace = prepare_invokeai_workspace(roots["data"], uid, gid)
            ensure_invokeai_single_user(workspace, uid, gid)
            mounts.append((str(workspace), "/invokeai", False))
            mounts.append((str(comfyui_tls_directory(connector_id)), COMFYUI_TLS_MOUNT, True))
        args = docker_run_argv(
            container_name=name, image=spec["image"], connector_id=connector_id,
            user_id=spec["user_id"], workload_id=spec["id"], uid=uid, gid=gid,
            cpu_limit=spec["cpu_limit"], memory_limit_bytes=spec["memory_limit_bytes"],
            gpu_uuids=generic_gpu_uuids(spec),
            mounts=mounts,
            environment=spec["environment"], command=spec.get("command") or ())
        image_index = len(args) - 1 - len(spec.get("command") or [])
        extra_args = (["--label", "ai.platform.application=" + spec["application_code"]]
                      + docker_cpuset_args(spec))
        if spec.get("application_code") == "invokeai":
            # The upstream entrypoint calls usermod/chown/gosu and expects root.
            # Keep Docker --user UID:GID; invoke the executable directly instead.
            # This override is fixed by the agent, never supplied by a user.
            from invokeai_runtime import invokeai_docker_overrides
            extra_args += invokeai_docker_overrides()
            extra_args += ["--env", "INVOKEAI_SSL_CERTFILE=" + COMFYUI_TLS_MOUNT + "/cert.pem",
                           "--env", "INVOKEAI_SSL_KEYFILE=" + COMFYUI_TLS_MOUNT + "/key.pem"]
        args[image_index:image_index] = extra_args
        run(args, timeout=90)
        if not container_running(name):
            raise RuntimeError("generic workload exited immediately")
        info = inspect_container(name)
        generic_container_validate(info, spec)
        generic_container_validate_gpus(info, spec)
        if info["HostConfig"]["NetworkMode"] != "container:" + ts_info["Id"]:
            raise RuntimeError("generic workload network mismatch")
        helper_workload_command("workload-set-running", spec["id"])
        if spec.get("application_code") == "invokeai":
            from invokeai_runtime import schedule_invokeai_model_sync
            schedule_invokeai_model_sync(name)
    except Exception:
        info = inspect_container(name)
        if info is not None:
            generic_container_validate(info, spec)
            run(["docker", "rm", "-f", name], check=False)
        if inspect_container(name) is not None:
            raise RuntimeError("generic cleanup failed; GPU reservation retained")
        helper_workload_command("workload-set-failed", spec["id"])
        if gpu_mode:
            helper_workload_command("workload-release-gpus", spec["id"])
        raise
    return {"ok": True, "status": "running", "container": name, "existing": False}



def workload_http_ready(spec):
    """Probe the primary published HTTP(S) service through its connector DNS.

    This is a direct client request, not an HTTP reverse proxy. TLS peer and
    hostname validation remain enabled. Failure means not ready.
    """
    import http.client
    import re
    import ssl

    dns = spec.get("connector_dns_name")
    if not isinstance(dns, str):
        return False
    dns = dns.lower().rstrip(".")
    if len(dns) > 253 or not re.fullmatch(
            r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.){2,}ts\.net", dns):
        return False
    cfg = spec.get("application_config")
    if not isinstance(cfg, dict):
        return False
    services = cfg.get("services")
    if not isinstance(services, list):
        return False
    visible = [s for s in services if isinstance(s, dict) and s.get("public") is True]
    if not visible:
        return False
    primary = next((s for s in visible if s.get("primary") is True), visible[0])
    scheme = primary.get("scheme")
    port = primary.get("port")
    path = primary.get("health_path", "/")
    if (scheme not in ("http", "https") or type(port) is not int or
            not 1 <= port <= 65535 or not isinstance(path, str) or
            not path.startswith("/") or len(path) > 256 or
            any(c in path for c in "\r\n\x00")):
        return False
    try:
        if scheme == "https":
            client = http.client.HTTPSConnection(
                dns, port, timeout=2, context=ssl.create_default_context())
        else:
            client = http.client.HTTPConnection(dns, port, timeout=2)
        try:
            client.request("GET", path, headers={"Connection": "close"})
            response = client.getresponse()
            return 200 <= response.status < 400
        finally:
            client.close()
    except (OSError, ssl.SSLError, http.client.HTTPException, ValueError):
        return False


def generic_workload_status(spec):
    generic_validate(spec, require_allocation=False)
    name = generic_container_name(spec)
    info = inspect_container(name)
    if info is None:
        return {"ok": True, "status": "stopped", "container": name,
                "database_status": spec["status"]}
    generic_container_validate(info, spec)
    generic_container_validate_gpus(info, spec)
    running = bool(info["State"]["Running"])
    return {"ok": True, "status": "running" if running else "stopped",
            "ready": running and workload_http_ready(spec),
            "container": name, "database_status": spec["status"]}


def generic_workload_stop(spec):
    generic_validate(spec, require_allocation=False)
    name = generic_container_name(spec)
    info = inspect_container(name)
    if info is not None:
        generic_container_validate(info, spec)
    if info is not None:
        helper_workload_command("workload-set-stopping", spec["id"])
        try:
            if info["State"]["Running"]:
                run(["docker", "stop", "--time", "20", name], timeout=40)
            run(["docker", "rm", name])
        except Exception:
            helper_workload_command("workload-set-failed", spec["id"])
            raise
    if inspect_container(name) is not None:
        raise RuntimeError("generic container still exists; GPU reservation retained")
    helper_workload_command("workload-set-stopped", spec["id"])
    if spec.get("allocated_gpus"):
        helper_workload_command("workload-release-gpus", spec["id"])
    return {"ok": True, "status": "stopped", "existing": info is not None}


def reconcile_generic_gpu(spec, info):
    workload_id = spec["id"]
    allocated = spec.get("allocated_gpus") or []
    running = info is not None and info["State"]["Running"]
    if running:
        try:
            generic_validate(spec, start=True)
            generic_container_validate_gpus(info, spec)
        except (ValueError, RuntimeError):
            generic_workload_stop(spec)
            return 1
        if spec["status"] != "running":
            helper_workload_command("workload-set-running", workload_id)
            return 1
        return 0
    if allocated or spec["status"] in ("running", "starting", "stopping"):
        if info is not None:
            run(["docker", "rm", generic_container_name(spec)])
        if inspect_container(generic_container_name(spec)) is not None:
            raise RuntimeError("generic container still exists; GPU reservation retained")
        if spec["status"] not in ("stopped", "failed"):
            helper_workload_command("workload-set-stopped", workload_id)
        if allocated:
            helper_workload_command("workload-release-gpus", workload_id)
        return 1
    return 0


def workload_start(request):
    workload_id = positive_int(request.get("workload_id"), "workload_id")
    with WORKLOAD_LOCK:
        spec = load_workload(workload_id)
        if spec.get("application_code") == "comfyui":
            return comfyui_workload_start(spec)
        if is_generic_workload(spec):
            return generic_workload_start(spec)
        user_id, connector_id, uid, gid, username = validated_salamander_spec(
            spec, start=True
        )
        roots = workload_storage_preflight(spec)
        ts_info = inspect_container(f"ai-ts-{connector_id}")
        if ts_info is None or not ts_info["State"]["Running"]:
            raise RuntimeError("Tailscale connector is not running")
        ts_state = tailscale_status(f"ai-ts-{connector_id}")
        if not ts_state or ts_state.get("BackendState") != "Running":
            raise RuntimeError("Tailscale connector is not ready")

        name = salamander_container_name(spec)
        # Check availability before retiring any old, stopped instance.
        run(["docker", "image", "inspect", spec["image"]])
        current = inspect_container(name)
        if current is not None:
            validate_salamander_container(current, spec)
            if current["State"]["Running"]:
                expected_mode = "container:" + ts_info["Id"]
                if current["HostConfig"]["NetworkMode"] != expected_mode:
                    raise RuntimeError("existing container is in a different network")
                if (current["Config"].get("Image") != spec["image"]
                    or current["Config"].get("User") != f"{uid}:{gid}"):
                    raise RuntimeError("existing container has unexpected image or UID/GID")
                helper_workload_command("workload-set-running", workload_id)
                return {"ok": True, "status": "running", "container": name,
                        "existing": True}
            run(["docker", "rm", name])

        args = salamander_docker_args(spec, roots, connector_id, uid, gid)
        helper_workload_command("workload-set-starting", workload_id)
        try:
            run(args, timeout=90)
            if not container_running(name):
                raise RuntimeError("SalamanderRS exited immediately after start")
            helper_workload_command("workload-set-running", workload_id)
        except Exception:
            info = inspect_container(name)
            if info is not None:
                validate_salamander_container(info, spec)
                run(["docker", "rm", "-f", name], check=False)
            helper_workload_command("workload-set-failed", workload_id)
            raise
        return {"ok": True, "status": "running", "container": name,
                "existing": False}


def workload_status(request):
    workload_id = positive_int(request.get("workload_id"), "workload_id")
    spec = load_workload(workload_id)
    if spec.get("application_code") == "comfyui":
        return comfyui_workload_status(spec)
    if is_generic_workload(spec):
        return generic_workload_status(spec)
    validated_salamander_spec(spec)
    name = salamander_container_name(spec)
    info = inspect_container(name)
    if info is None:
        return {"ok": True, "status": "stopped", "container": name,
                "database_status": spec["status"]}
    validate_salamander_container(info, spec)
    running = bool(info["State"]["Running"])
    return {"ok": True,
            "status": "running" if running else "stopped",
            "ready": running and workload_http_ready(spec),
            "container": name, "database_status": spec["status"]}


def workload_stop(request):
    workload_id = positive_int(request.get("workload_id"), "workload_id")
    with WORKLOAD_LOCK:
        spec = load_workload(workload_id)
        if spec.get("application_code") == "comfyui":
            return comfyui_workload_stop(spec)
        if is_generic_workload(spec):
            return generic_workload_stop(spec)
        validated_salamander_spec(spec)
        name = salamander_container_name(spec)
        info = inspect_container(name)
        if info is None:
            helper_workload_command("workload-set-stopped", workload_id)
            return {"ok": True, "status": "stopped", "existing": False}
        validate_salamander_container(info, spec)
        helper_workload_command("workload-set-stopping", workload_id)
        try:
            if info["State"]["Running"]:
                run(["docker", "stop", "--time", "20", name], timeout=40)
            run(["docker", "rm", name])
            helper_workload_command("workload-set-stopped", workload_id)
        except Exception:
            helper_workload_command("workload-set-failed", workload_id)
            raise
        return {"ok": True, "status": "stopped", "existing": True}


# WORKLOAD_STATE_SYNC_V1
# Actual Docker state is authoritative; never restart workloads automatically.
WORKLOAD_SYNC_INTERVAL_SECONDS = 30


def workload_list_local():
    """IDs for managed workloads on this host, provided by the trusted helper."""
    output = run([WORKLOAD_HELPER, "workload-list-local"], timeout=30).stdout
    ids = json.loads(output)
    if not isinstance(ids, list) or len(ids) > 10000:
        raise RuntimeError("invalid local workload list")
    for workload_id in ids:
        positive_int(workload_id, "workload_id")
    if len(ids) != len(set(ids)):
        raise RuntimeError("duplicate IDs in local workload list")
    return ids


def reconcile_comfyui_gpu(spec, info):
    """Reconcile GPU allocation and reservation under WORKLOAD_LOCK."""

    workload_id = spec["id"]
    name = comfyui_container_name(spec)
    db_status = spec["status"]
    allocated = spec.get("allocated_gpus") or []

    running = (
        info is not None
        and info["State"]["Running"]
    )

    if running:
        try:
            validated_comfyui_spec(spec, start=True)
            comfyui_validate_container_gpus(info, spec)
        except (ValueError, RuntimeError) as exc:
            print(
                f"GPU workload {workload_id}: stopping: {exc}",
                flush=True,
            )
            comfyui_workload_stop(spec)
            return 1

        if db_status != "running":
            helper_workload_command(
                "workload-set-running", workload_id
            )
            return 1

        return 0

    if allocated or db_status in (
        "running", "starting", "stopping"
    ):
        if info is not None:
            run(["docker", "rm", name])

        if inspect_container(name) is not None:
            raise RuntimeError(
                "ComfyUI container still exists; GPUs retained"
            )

        if db_status not in ("stopped", "failed"):
            helper_workload_command(
                "workload-set-stopped", workload_id
            )

        if allocated:
            helper_workload_command(
                "workload-release-gpus", workload_id
            )

        print(
            f"GPU workload {workload_id}: allocation reconciled",
            flush=True,
        )
        return 1

    return 0


def workload_reconcile_once():
    """Reconcile one host without changing other hosts or starting containers.

    Pending/failed workloads stay pending/failed unless their *validated*
    container is really running.  If Docker or PostgreSQL is unavailable, do
    not guess: keep existing DB state and retry on the next pass.
    """
    changed = 0
    for workload_id in workload_list_local():
        try:
            # Serialize each check+DB update with local start/stop operations.
            with WORKLOAD_LOCK:
                spec = load_workload(workload_id)
                app = spec.get("application_code")
                if app == "salamander":
                    validated_salamander_spec(spec)
                    name = salamander_container_name(spec)
                    validate = validate_salamander_container
                elif app == "comfyui":
                    validated_comfyui_spec(spec)
                    name = comfyui_container_name(spec)
                    validate = comfyui_container_validate
                elif is_generic_workload(spec):
                    generic_validate(spec)
                    name = generic_container_name(spec)
                    validate = generic_container_validate
                else:
                    raise RuntimeError("unmanaged application")

                info = inspect_container(name)
                if info is not None:
                    validate(info, spec)
                    if info["State"]["Running"]:
                        # Do not adopt a running container with a wrong image,
                        # user or unexpected identity, even if labels match.
                        config = info.get("Config") or {}
                        if config.get("Image") != spec.get("image"):
                            raise RuntimeError("unexpected running workload image")
                        if config.get("User") != f"{spec['uid']}:{spec['gid']}":
                            raise RuntimeError("unexpected running workload UID/GID")
                        actual = "running"
                    else:
                        actual = "stopped"
                else:
                    actual = "stopped"

                if app == "comfyui" and spec.get("mode") == "gpu":
                    changed += reconcile_comfyui_gpu(spec, info)
                    continue
                if is_generic_workload(spec) and spec.get("mode") == "gpu":
                    changed += reconcile_generic_gpu(spec, info)
                    continue

                db_status = spec.get("status")
                if actual == "running" and db_status != "running":
                    helper_workload_command("workload-set-running", workload_id)
                    changed += 1
                    print(f"workload sync: {workload_id}: {db_status} -> running", flush=True)
                elif actual == "stopped" and db_status in ("running", "starting", "stopping"):
                    helper_workload_command("workload-set-stopped", workload_id)
                    changed += 1
                    print(f"workload sync: {workload_id}: {db_status} -> stopped", flush=True)
        except Exception as exc:
            # One bad workload must not block reconciliation for other users.
            print(f"workload sync: {workload_id}: skipped: {exc}", flush=True)
    return changed


def workload_reconcile_loop(stop_event):
    while not stop_event.is_set():
        try:
            workload_reconcile_once()
        except Exception as exc:
            # For example, PostgreSQL may not be ready just after power-on.
            print(f"workload sync: pass failed: {exc}", flush=True)
        if stop_event.wait(WORKLOAD_SYNC_INTERVAL_SECONDS):
            return


def cpu_inventory_scan():
    env = dict(os.environ, LC_ALL="C")

    def lscpu(*args):
        result = subprocess.run(
            ["lscpu", *args],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
            env=env,
        )
        return json.loads(result.stdout)

    summary = lscpu("--json")
    topology = lscpu(
        "--extended=CPU,SOCKET,CORE,NODE,ONLINE",
        "--json",
    )

    memory = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        key, _, value = line.partition(":")
        if key in ("MemTotal", "MemAvailable"):
            memory[key] = int(value.split()[0]) * 1024

    return {
        "ok": True,
        "result": {
            "schema_version": 1,
            "summary": summary["lscpu"],
            "cpus": topology["cpus"],
            "online_cpus": Path(
                "/sys/devices/system/cpu/online"
            ).read_text().strip(),
            "memory_total_bytes": memory["MemTotal"],
            "memory_available_bytes": memory["MemAvailable"],
        },
    }


class AgentHandler(socketserver.StreamRequestHandler):

    def send(self, data):
        self.wfile.write(
            json.dumps(
                data,
                separators=(",", ":"),
            ).encode("utf-8")
            + b"\n"
        )

    def handle(self):
        try:
            raw = self.rfile.readline(
                MAX_REQUEST + 1
            )

            if len(raw) > MAX_REQUEST:
                self.send({
                    "ok": False,
                    "error": "request too large",
                })
                return

            request = json.loads(
                raw.decode("utf-8")
            )

            operation = request.get("op")

            if operation in ("gpu_inventory_scan", "gpu_diagnostics"):
                from gpu_agent_bridge import gpu_agent_operation
                self.send(gpu_agent_operation(request))
                return

            if operation == "cpu_inventory_scan":
                self.send(cpu_inventory_scan())
                return

            if operation == "admin_invokeai_test":
                from admin_invokeai_runtime import perform
                action = request.get("action")
                if action not in ("start", "stop", "status"):
                    raise ValueError("unsupported admin InvokeAI action")
                self.send(perform(action))
                return

            if operation == "workload_start":
                self.send(workload_start(request))
                return

            if operation == "workload_status":
                self.send(workload_status(request))
                return

            if operation == "workload_stop":
                self.send(workload_stop(request))
                return

            if operation == "linux_identity_available":
                self.send(linux_identity_available(request))
                return

            if operation == "ping":
                self.send({
                    "ok": True,
                    "service": "ai-platform-agent",
                    "version": 14,
                })
                return

            if operation == "user_mount_remove":
                result = user_mount_remove(
                    request
                )

                self.send(result)
                return

            if operation == "user_mount_apply":
                result = user_mount_apply(
                    request
                )

                self.send(result)
                return

            if operation == "user_mount_status":
                result = user_mount_status(
                    request
                )

                self.send(result)
                return

            if operation == "user_encryption_status":
                result = user_encryption_status(
                    request
                )

                self.send(result)
                return

            if operation == "user_encryption_enable":
                result = user_encryption_enable(
                    request
                )

                self.send(result)
                return

            if operation == "user_encryption_change_passphrase":
                result = user_encryption_change_passphrase(
                    request
                )

                self.send(result)
                return

            if operation == "user_encryption_lock":
                result = user_encryption_lock(
                    request
                )

                self.send(result)
                return

            if operation == "user_encryption_unlock":
                result = user_encryption_unlock(
                    request
                )

                self.send(result)
                return

            if operation == "user_quota_apply":
                user_id = request.get("user_id")
                if type(user_id) is not int or user_id <= 0:
                    raise ValueError("invalid user_id")
                with QUOTA_LOCK:
                    result = run(
                        [WORKLOAD_HELPER, "quota-apply", str(user_id)],
                        timeout=180,
                    )
                self.send({"ok": True, "output": result.stdout.strip()})
                return

            if operation == "user_storage_provision":
                user_id = request.get("user_id")

                if type(user_id) is not int or user_id <= 0:
                    raise ValueError("invalid user_id")

                result = run(
                    [WORKLOAD_HELPER, "provision-user-full", str(user_id)],
                    timeout=180,
                )

                self.send({
                    "ok": True,
                    "storage_ready": True,
                    "output": result.stdout.strip(),
                })
                return

            if operation == "tailscale_connector_provision":
                result = provision_tailscale_connector(
                    request
                )

                # Ensure the user's lightweight launcher.
                manager = Path(__file__).with_name(
                    "ai-platform-launcher-manager.py"
                )

                try:
                    launcher = run(
                        [
                            "python3",
                            str(manager),
                            str(request["connector_id"]),
                        ],
                        timeout=15,
                    )

                    result["launcher"] = (
                        launcher.stdout.strip()
                    )

                except Exception as exc:
                    # Connector provisioning succeeded.
                    # Do not destroy it if launcher setup fails.
                    result["launcher_warning"] = str(exc)

                    print(
                        "Launcher warning for connector "
                        f'{request["connector_id"]}: {exc}',
                        flush=True,
                    )

                self.send(result)
                return

            self.send({
                "ok": False,
                "error": "unsupported operation",
            })

        except Exception as exc:
            self.send({
                "ok": False,
                "error": str(exc),
            })


class AgentServer(
    socketserver.ThreadingMixIn,
    socketserver.UnixStreamServer,
):
    daemon_threads = True


def main():
    if os.geteuid() != 0:
        raise SystemExit(
            "ai-platform-agent must run as root"
        )

    path = Path(SOCKET_PATH)

    path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    if path.exists():
        path.unlink()

    try:
        with AgentServer(
            SOCKET_PATH,
            AgentHandler,
        ) as server:
            os.chmod(
                SOCKET_PATH,
                0o660,
            )

            stop_workload_sync = threading.Event()
            workload_sync_thread = threading.Thread(
                target=workload_reconcile_loop,
                args=(stop_workload_sync,),
                name="ai-platform-workload-sync",
                daemon=True,
            )
            workload_sync_thread.start()
            try:
                server.serve_forever()
            finally:
                stop_workload_sync.set()

    finally:
        if path.exists():
            path.unlink()


if __name__ == "__main__":
    main()
