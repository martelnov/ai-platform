"""Validated Docker argument construction for a single-container AI workload.

This module does not perform allocation, storage provisioning or Docker actions.
The host agent must authenticate the database-derived workload specification,
verify mounts and GPU reservations, and own the container lifecycle.
"""

import re


_IMAGE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:/@-]{0,255}$")
_NAME = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,127}$")
_GPU_UUID = re.compile(r"^GPU-[0-9a-fA-F-]{36}$")
_ENV_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _positive_int(value, name):
    if type(value) is not int or value <= 0:
        raise ValueError(f"invalid {name}")
    return value


def docker_run_argv(*, container_name, image, connector_id, user_id,
                    workload_id, uid, gid, cpu_limit=None,
                    memory_limit_bytes=None, gpu_uuids=(),
                    mounts=(), environment=None, command=()):
    """Return a shell-free argv for `docker run` using trusted inputs.

    `mounts` contains (host_path, container_path, readonly) tuples. Paths
    must have been authorized and checked by the calling host agent.
    `gpu_uuids` must already have been validated against the allocation.
    """
    if not isinstance(container_name, str) or not _NAME.fullmatch(container_name):
        raise ValueError("invalid container_name")
    if not isinstance(image, str) or not _IMAGE.fullmatch(image):
        raise ValueError("invalid image")
    for key, value in (("connector_id", connector_id), ("user_id", user_id),
                       ("workload_id", workload_id), ("uid", uid), ("gid", gid)):
        _positive_int(value, key)
    if not 20000 <= uid <= 59999 or not 20000 <= gid <= 59999:
        raise ValueError("UID/GID outside platform range")

    args = ["docker", "run", "-d", "--name", container_name,
            "--restart", "no", "--network", f"container:ai-ts-{connector_id}",
            "--user", f"{uid}:{gid}",
            "--security-opt", "no-new-privileges:true", "--cap-drop", "ALL",
            "--label", "ai.platform.component=generic-workload",
            "--label", f"ai.platform.user_id={user_id}",
            "--label", f"ai.platform.connector_id={connector_id}",
            "--label", f"ai.platform.workload_id={workload_id}"]
    if cpu_limit is not None:
        if isinstance(cpu_limit, bool) or not isinstance(cpu_limit, (int, float)) or not 0 < cpu_limit <= 256:
            raise ValueError("invalid cpu_limit")
        args += ["--cpus", str(cpu_limit)]
    if memory_limit_bytes is not None:
        _positive_int(memory_limit_bytes, "memory_limit_bytes")
        args += ["--memory", str(memory_limit_bytes)]

    if not isinstance(gpu_uuids, (tuple, list)) or len(gpu_uuids) != len(set(gpu_uuids)):
        raise ValueError("invalid GPU allocation")
    if any(not isinstance(uuid, str) or not _GPU_UUID.fullmatch(uuid) for uuid in gpu_uuids):
        raise ValueError("invalid GPU UUID")
    if gpu_uuids:
        args += ["--gpus", 'device=' + ','.join(gpu_uuids)]

    if not isinstance(mounts, (tuple, list)):
        raise ValueError("invalid mounts")
    for mount in mounts:
        if not isinstance(mount, (tuple, list)) or len(mount) != 3:
            raise ValueError("invalid mount")
        source, target, readonly = mount
        if (not isinstance(source, str) or not isinstance(target, str)
                or not source.startswith('/') or not target.startswith('/')
                or any(c in source + target for c in ':,\\n\\r')
                or any(segment in ('', '.', '..') for segment in source[1:].split('/'))
                or any(segment in ('', '.', '..') for segment in target[1:].split('/'))
                or type(readonly) is not bool):
            raise ValueError("invalid mount")
        args += ["--mount", f"type=bind,src={source},dst={target}" + (",readonly" if readonly else "")]

    if environment is None:
        environment = {}
    if not isinstance(environment, dict):
        raise ValueError("invalid environment")
    for key, value in sorted(environment.items()):
        if (not isinstance(key, str) or not _ENV_KEY.fullmatch(key)
                or not isinstance(value, str) or '\x00' in value):
            raise ValueError("invalid environment")
        args += ["--env", f"{key}={value}"]

    if not isinstance(command, (list, tuple)) or any(
            not isinstance(item, str) or '\x00' in item for item in command):
        raise ValueError("invalid command")
    return args + [image, *command]
