import json
import socket

from fastapi import FastAPI, HTTPException, Request

from app.db import db_connect
from app.connector_auth import require_connector_auth
from app.reservations import make_reservations_router


app = FastAPI(
    title="AI Platform Gateway API",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


def host_agent_request(payload, timeout=120):
    with socket.socket(
        socket.AF_UNIX,
        socket.SOCK_STREAM,
    ) as sock:
        sock.settimeout(timeout)
        sock.connect("/run/ai-platform/agent.sock")

        sock.sendall(
            json.dumps(
                payload,
                separators=(",", ":"),
            ).encode("utf-8")
            + b"\n"
        )

        data = b""

        while not data.endswith(b"\n"):
            chunk = sock.recv(4096)

            if not chunk:
                raise RuntimeError(
                    "host agent closed connection"
                )

            data += chunk

            if len(data) > 65536:
                raise RuntimeError(
                    "host agent response too large"
                )

    return json.loads(data.decode("utf-8"))


@app.get("/v1/models/lookup")
def gateway_model_lookup(request: Request, hash: str):
    from app.model_lookup import lookup_model

    with db_connect() as conn:
        identity = resolve_connector_identity(conn, request)
        return lookup_model(conn, hash, identity["user"]["username"])


@app.get("/health")
def health():
    return {
        "status": "ok",
        "service": "gateway-api",
    }


def resolve_connector_identity(conn, request: Request):
    require_connector_auth(request)
    provider_id = request.headers.get("x-ai-connector-id")

    if not provider_id:
        raise HTTPException(
            status_code=401,
            detail="Connector identity required",
        )

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT
                uc.id,
                uc.provider_id,
                uc.node_name,
                uc.status,
                uc.address,
                uc.dns_name,
                u.id,
                u.username
            FROM user_connectors uc
            JOIN users u
              ON u.id = uc.user_id
            WHERE uc.provider_id = %s
              AND uc.enabled = true
              AND u.enabled = true
            """,
            (provider_id,),
        )

        row = cur.fetchone()

    if not row:
        raise HTTPException(
            status_code=403,
            detail="Unknown connector",
        )

    return {
        "connector": {
            "id": row[0],
            "provider_id": row[1],
            "node_name": row[2],
            "status": row[3],
            "address": row[4],
            "dns_name": row[5],
        },
        "user": {
            "id": row[6],
            "username": row[7],
        },
    }


app.include_router(make_reservations_router(resolve_connector_identity))


@app.get("/v1/storage")
def gateway_storage(request: Request):
    with db_connect() as conn:
        identity = resolve_connector_identity(
            conn,
            request,
        )

        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    id,
                    tree,
                    root_path,
                    encryption_type
                FROM user_encryption_roots
                WHERE user_id = %s
                  AND enabled = true
                ORDER BY tree, root_path
                """,
                (identity["user"]["id"],),
            )

            roots = [
                {
                    "id": row[0],
                    "tree": row[1],
                    "root_path": row[2],
                    "encryption_type": row[3],
                }
                for row in cur.fetchall()
            ]

    for root in roots:
        root["state"] = "unknown"

        try:
            result = host_agent_request(
                {
                    "op": "user_encryption_status",
                    "username": identity["user"]["username"],
                    "tree": root["tree"],
                    "root_path": root["root_path"],
                },
                timeout=10,
            )

            if not result.get("ok"):
                raise RuntimeError(
                    result.get("error")
                    or "encryption status failed"
                )

            state = result.get("state")

            if state not in (
                "not_initialized",
                "locked",
                "unlocked",
            ):
                raise RuntimeError(
                    f"unexpected encryption state: {state}"
                )

            root["state"] = state

        except Exception:
            root["state"] = "unknown"

    return {
        "user": identity["user"],
        "storage": roots,
    }


def resolve_encryption_root(
    conn,
    user_id: int,
    root_id: int,
    *,
    for_update: bool = False,
):
    sql = """
        SELECT
            id,
            tree,
            root_path,
            encryption_type,
            enabled
        FROM user_encryption_roots
        WHERE id = %s
          AND user_id = %s
    """

    if for_update:
        sql += " FOR UPDATE"

    with conn.cursor() as cur:
        cur.execute(
            sql,
            (
                root_id,
                user_id,
            ),
        )

        row = cur.fetchone()

    if not row or not row[4]:
        raise HTTPException(
            status_code=404,
            detail="Storage encryption configuration not found",
        )

    return {
        "id": row[0],
        "tree": row[1],
        "root_path": row[2],
        "encryption_type": row[3],
        "enabled": row[4],
    }


async def read_passphrase(request: Request):
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(
            status_code=400,
            detail="Invalid JSON request",
        )

    passphrase = body.get("passphrase")

    if not isinstance(passphrase, str) or not passphrase:
        raise HTTPException(
            status_code=400,
            detail="Passphrase is required",
        )

    return passphrase


async def read_passphrase_change(request: Request):
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(
            status_code=400,
            detail="Invalid JSON request",
        )

    old_passphrase = body.get("old_passphrase")
    new_passphrase = body.get("new_passphrase")

    if not isinstance(old_passphrase, str) or not old_passphrase:
        raise HTTPException(
            status_code=400,
            detail="Old passphrase is required",
        )

    if not isinstance(new_passphrase, str) or not new_passphrase:
        raise HTTPException(
            status_code=400,
            detail="New passphrase is required",
        )

    return old_passphrase, new_passphrase


def fscrypt_agent_request(
    identity,
    root,
    operation,
    *,
    passphrase=None,
    old_passphrase=None,
    new_passphrase=None,
):
    if root["encryption_type"] != "fscrypt":
        raise HTTPException(
            status_code=409,
            detail="Unsupported encryption type",
        )

    payload = {
        "op": operation,
        "username": identity["user"]["username"],
        "tree": root["tree"],
        "root_path": root["root_path"],
    }

    if passphrase is not None:
        payload["passphrase"] = passphrase

    if old_passphrase is not None:
        payload["old_passphrase"] = old_passphrase

    if new_passphrase is not None:
        payload["new_passphrase"] = new_passphrase

    try:
        result = host_agent_request(
            payload,
            timeout=120,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail="Host encryption service unavailable",
        ) from exc

    if not result.get("ok"):
        raise HTTPException(
            status_code=400,
            detail=(
                result.get("error")
                or "Encryption operation failed"
            ),
        )

    return result


@app.post("/v1/storage/{root_id}/enable")
async def gateway_storage_enable(
    root_id: int,
    request: Request,
):
    passphrase = await read_passphrase(request)

    with db_connect() as conn:
        identity = resolve_connector_identity(
            conn,
            request,
        )

        root = resolve_encryption_root(
            conn,
            identity["user"]["id"],
            root_id,
            for_update=True,
        )

        result = fscrypt_agent_request(
            identity,
            root,
            "user_encryption_enable",
            passphrase=passphrase,
        )

        conn.commit()

    return result


@app.post("/v1/storage/{root_id}/lock")
def gateway_storage_lock(
    root_id: int,
    request: Request,
):
    with db_connect() as conn:
        identity = resolve_connector_identity(
            conn,
            request,
        )

        root = resolve_encryption_root(
            conn,
            identity["user"]["id"],
            root_id,
            for_update=True,
        )

        result = fscrypt_agent_request(
            identity,
            root,
            "user_encryption_lock",
        )

        conn.commit()

    return result


@app.post("/v1/storage/{root_id}/change-passphrase")
async def gateway_storage_change_passphrase(
    root_id: int,
    request: Request,
):
    old_passphrase, new_passphrase = (
        await read_passphrase_change(request)
    )

    with db_connect() as conn:
        identity = resolve_connector_identity(
            conn,
            request,
        )

        root = resolve_encryption_root(
            conn,
            identity["user"]["id"],
            root_id,
            for_update=True,
        )

        result = fscrypt_agent_request(
            identity,
            root,
            "user_encryption_change_passphrase",
            old_passphrase=old_passphrase,
            new_passphrase=new_passphrase,
        )

        conn.commit()

    return result


@app.post("/v1/storage/{root_id}/unlock")
async def gateway_storage_unlock(
    root_id: int,
    request: Request,
):
    passphrase = await read_passphrase(request)

    with db_connect() as conn:
        identity = resolve_connector_identity(
            conn,
            request,
        )

        root = resolve_encryption_root(
            conn,
            identity["user"]["id"],
            root_id,
            for_update=True,
        )

        result = fscrypt_agent_request(
            identity,
            root,
            "user_encryption_unlock",
            passphrase=passphrase,
        )

        conn.commit()

    return result


@app.get("/v1/me")
def gateway_me(request: Request):
    with db_connect() as conn:
        return resolve_connector_identity(conn, request)

def comfyui_lock(conn, user_id):
    # Session lock survives commit while the host agent starts/stops Docker.
    # Closing the connection releases it, including on exceptions.
    with conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))",
                    (f"comfyui:{user_id}",))

def invokeai_lock(conn, user_id):
    with conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))",
                    (f"invokeai:{user_id}",))


def ensure_comfyui_workload(conn, identity):
    user_id = identity["user"]["id"]
    connector_id = identity["connector"]["id"]
    with conn.cursor() as cur:
        cur.execute("""
            SELECT id, gpu_count FROM reservations WHERE user_id=%s
              AND status IN ('scheduled','active')
              AND starts_at<=clock_timestamp() AND ends_at>clock_timestamp()
            ORDER BY gpu_count DESC, ends_at, id LIMIT 1
        """, (user_id,))
        reservation = cur.fetchone()
        reservation_id, count = reservation if reservation else (None, 0)
        profile_name = {0: "cpu-prep", 1: "gpu-1", 2: "gpu-2"}.get(count)
        if profile_name is None or (reservation and count == 0):
            raise HTTPException(409, detail="Unsupported GPU reservation")
        mode = "gpu" if count else "preparation"
        cur.execute("SELECT id FROM hosts WHERE enabled = true ORDER BY id")
        hosts = cur.fetchall()
        if len(hosts) != 1:
            raise HTTPException(503, detail="ComfyUI requires exactly one enabled compute host")
        host_id = hosts[0][0]
        cur.execute("""
            SELECT ap.id FROM application_profiles ap
            JOIN applications a ON a.id=ap.application_id
            WHERE a.code='comfyui' AND a.enabled AND ap.enabled
              AND ap.name=%s AND ap.requires_reservation=%s
              AND ap.gpu_min=%s AND ap.gpu_max=%s
        """, (profile_name, bool(count), count, count))
        profile = cur.fetchone()
        if not profile:
            raise HTTPException(409, detail="ComfyUI profile is not enabled")
        cur.execute("""
            SELECT w.id, w.application_profile_id, w.host_id, w.connector_id,
                   w.reservation_id, w.status
            FROM workloads w JOIN application_profiles p ON p.id=w.application_profile_id
            JOIN applications a ON a.id=p.application_id
            WHERE w.user_id=%s AND a.code='comfyui'
        """, (user_id,))
        rows = cur.fetchall()
        if len(rows)>1:
            raise HTTPException(409, detail="Multiple ComfyUI workloads configured")
        if rows:
            wid, old_profile, old_host, old_connector, old_reservation, status = rows[0]
            if (old_host, old_connector)!=(host_id, connector_id):
                raise HTTPException(409, detail="ComfyUI assigned to another host or connector")
            actual = salamander_agent_call("workload_status", wid)
            if actual.get("status")=="running":
                if (old_profile, old_reservation)==(profile[0], reservation_id):
                    return wid, profile_name
                raise HTTPException(409, detail="Stop ComfyUI before changing profile")
            if actual.get("status")!="stopped":
                raise HTTPException(409, detail="Unexpected ComfyUI state")
            # Agent removes any old container and releases allocations first.
            salamander_agent_call("workload_stop", wid)
            cur.execute("""
                UPDATE workloads SET application_profile_id=%s, reservation_id=%s,
                    mode=%s, status='stopped', container_name=NULL,
                    last_error=NULL, updated_at=now()
                WHERE id=%s AND status='stopped' AND NOT EXISTS
                    (SELECT 1 FROM workload_gpus WHERE workload_id=%s)
                RETURNING id
            """, (profile[0], reservation_id, mode, wid, wid))
            if not cur.fetchone():
                raise HTTPException(409, detail="ComfyUI is not safely stopped")
            return wid, profile_name
        cur.execute("""
            INSERT INTO workloads (user_id, host_id, application_profile_id,
                connector_id, reservation_id, mode, status)
            VALUES (%s,%s,%s,%s,%s,%s,'pending') RETURNING id
        """, (user_id, host_id, profile[0], connector_id, reservation_id, mode))
        return cur.fetchone()[0], profile_name


def invokeai_profile_for_gpu_count(count):
    if type(count) is not int:
        raise HTTPException(409, detail="Invalid GPU reservation")
    profile_name = {
        0: "cpu-prep",
        1: "gpu-1",
        2: "gpu-2",
        3: "gpu-3",
        4: "gpu-4",
    }.get(count)
    if profile_name is None:
        raise HTTPException(409, detail="Unsupported InvokeAI GPU reservation")
    return profile_name, ("gpu" if count else "preparation")


def ensure_invokeai_workload(conn, identity):
    user_id = identity["user"]["id"]
    connector_id = identity["connector"]["id"]
    with conn.cursor() as cur:
        cur.execute("""
            SELECT id, gpu_count FROM reservations WHERE user_id=%s
              AND status IN ('scheduled','active')
              AND starts_at<=clock_timestamp() AND ends_at>clock_timestamp()
            ORDER BY gpu_count DESC, ends_at, id LIMIT 1
        """, (user_id,))
        reservation = cur.fetchone()
        reservation_id, count = reservation if reservation else (None, 0)
        if reservation and count == 0:
            raise HTTPException(409, detail="Invalid GPU reservation")
        profile_name, mode = invokeai_profile_for_gpu_count(count)

        cur.execute("SELECT id FROM hosts WHERE enabled = true ORDER BY id")
        hosts = cur.fetchall()
        if len(hosts) != 1:
            raise HTTPException(503, detail="InvokeAI requires exactly one enabled compute host")
        host_id = hosts[0][0]

        cur.execute("""
            SELECT ap.id FROM application_profiles ap
            JOIN applications a ON a.id=ap.application_id
            WHERE a.code='invokeai' AND a.enabled AND ap.enabled
              AND ap.name=%s AND ap.requires_reservation=%s
              AND ap.gpu_min=%s AND ap.gpu_max=%s
        """, (profile_name, bool(count), count, count))
        profile = cur.fetchone()
        if not profile:
            raise HTTPException(409, detail="InvokeAI profile is not enabled")

        cur.execute("""
            SELECT w.id, w.application_profile_id, w.host_id, w.connector_id,
                   w.reservation_id, w.status
            FROM workloads w
            JOIN application_profiles p ON p.id=w.application_profile_id
            JOIN applications a ON a.id=p.application_id
            WHERE w.user_id=%s AND a.code='invokeai'
        """, (user_id,))
        rows = cur.fetchall()
        if len(rows) > 1:
            raise HTTPException(409, detail="Multiple InvokeAI workloads configured")

        if rows:
            wid, old_profile, old_host, old_connector, old_reservation, _status = rows[0]
            if (old_host, old_connector) != (host_id, connector_id):
                raise HTTPException(409, detail="InvokeAI assigned to another host or connector")
            actual = gateway_workload_agent_call("workload_status", wid)
            if actual.get("status") == "running":
                if (old_profile, old_reservation) == (profile[0], reservation_id):
                    return wid, profile_name
                raise HTTPException(409, detail="Stop InvokeAI before changing profile")
            if actual.get("status") != "stopped":
                raise HTTPException(409, detail="Unexpected InvokeAI state")

            # Remove any stopped container and release its old allocation
            # before changing the profile on the existing workload.
            gateway_workload_agent_call("workload_stop", wid)
            cur.execute("""
                UPDATE workloads SET application_profile_id=%s, reservation_id=%s,
                    mode=%s, status='stopped', container_name=NULL,
                    last_error=NULL, updated_at=now()
                WHERE id=%s AND status='stopped' AND NOT EXISTS
                    (SELECT 1 FROM workload_gpus WHERE workload_id=%s)
                RETURNING id
            """, (profile[0], reservation_id, mode, wid, wid))
            if not cur.fetchone():
                raise HTTPException(409, detail="InvokeAI is not safely stopped")
            return wid, profile_name

        cur.execute("""
            INSERT INTO workloads (user_id, host_id, application_profile_id,
                connector_id, reservation_id, mode, status)
            VALUES (%s,%s,%s,%s,%s,%s,'pending') RETURNING id
        """, (user_id, host_id, profile[0], connector_id, reservation_id, mode))
        return cur.fetchone()[0], profile_name


# User file manager: the browser never supplies a workload/user ID. The
# connector identity is authenticated, then the associated workload is
# resolved exclusively from PostgreSQL.
def salamander_workload_for(request: Request):
    require_connector_auth(request)
    with db_connect() as conn:
        identity = resolve_connector_identity(conn, request)
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT w.id
                FROM workloads w
                JOIN application_profiles p
                  ON p.id = w.application_profile_id
                JOIN applications a
                  ON a.id = p.application_id
                WHERE w.user_id = %s
                  AND w.connector_id = %s
                  AND w.mode = 'utility'
                  AND a.code = 'salamander'
                  AND a.enabled = true
                  AND p.enabled = true
                """,
                (identity["user"]["id"], identity["connector"]["id"]),
            )
            rows = cur.fetchall()
    if len(rows) > 1:
        raise HTTPException(status_code=409,
                            detail="Multiple Salamander workloads configured")
    return identity, (rows[0][0] if rows else None)


def salamander_url(identity):
    # DNS name comes from the database (Tailscale connector), never the browser.
    import re
    name = (identity["connector"].get("dns_name") or "").lower().rstrip(".")
    if not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)*\.ts\.net", name):
        return None
    return f"https://{name}:8443/"


def salamander_agent_call(operation, workload_id):
    try:
        result = host_agent_request(
            {"op": operation, "workload_id": workload_id},
            timeout=120,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=503,
                            detail="Host workload service unavailable") from exc
    if not isinstance(result, dict) or not result.get("ok"):
        error = result.get("error", "Workload operation failed") if isinstance(result, dict) else "Workload operation failed"
        raise HTTPException(status_code=409, detail=str(error)[:250])
    return result


@app.get("/v1/salamander")
def gateway_salamander_status(request: Request):
    identity, workload_id = salamander_workload_for(request)
    if workload_id is None:
        return {"registered": False, "status": "unavailable", "url": None}
    result = salamander_agent_call("workload_status", workload_id)
    if result.get("status") not in ("running", "stopped"):
        raise HTTPException(status_code=503, detail="Unexpected workload state")
    return {"registered": True, "status": result["status"],
            "url": salamander_url(identity)}


@app.post("/v1/salamander/start")
def gateway_salamander_start(request: Request):
    identity, workload_id = salamander_workload_for(request)
    if workload_id is None:
        raise HTTPException(status_code=404, detail="Salamander not registered")
    result = salamander_agent_call("workload_start", workload_id)
    return {"registered": True, "status": result.get("status"),
            "url": salamander_url(identity)}


@app.post("/v1/salamander/stop")
def gateway_salamander_stop(request: Request):
    identity, workload_id = salamander_workload_for(request)
    if workload_id is None:
        raise HTTPException(status_code=404, detail="Salamander not registered")
    result = salamander_agent_call("workload_stop", workload_id)
    return {"registered": True, "status": result.get("status"),
            "url": salamander_url(identity)}

# One ComfyUI workload per user, with a reservation-derived runtime profile.
def comfyui_workload_for(conn, identity):
    with conn.cursor() as cur:
        cur.execute("""
            SELECT w.id, p.name FROM workloads w
            JOIN application_profiles p ON p.id=w.application_profile_id
            JOIN applications a ON a.id=p.application_id
            WHERE w.user_id=%s AND w.connector_id=%s AND a.code='comfyui'
        """, (identity["user"]["id"], identity["connector"]["id"]))
        rows=cur.fetchall()
    if len(rows)>1:
        raise HTTPException(409, detail="Multiple ComfyUI workloads configured")
    return rows[0] if rows else (None, None)


def comfyui_url(identity):
    # The certificate identifies the connector DNS name, not its Tailscale IP.
    # Port 8188 belongs directly to ComfyUI; no Tailscale Serve routing.
    import re
    value = identity["connector"].get("dns_name")
    name = value.lower().rstrip(".") if isinstance(value, str) else ""
    if len(name) > 253 or not re.fullmatch(
        r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.){2,}ts\.net", name
    ):
        return None
    return f"https://{name}:8188/"


@app.get("/v1/comfyui")
def gateway_comfyui_status(request: Request):
    require_connector_auth(request)
    with db_connect() as conn:
        identity = resolve_connector_identity(conn, request)
        wid, profile = comfyui_workload_for(conn, identity)
        result = salamander_agent_call("workload_status", wid) if wid else {"status":"unavailable"}
    return {"registered": wid is not None, "status": result["status"],
            "ready": result.get("ready") is True, "profile": profile,
            "url": comfyui_url(identity)}


@app.post("/v1/comfyui/start")
def gateway_comfyui_start(request: Request):
    require_connector_auth(request)
    with db_connect() as conn:
        identity = resolve_connector_identity(conn, request)
        comfyui_lock(conn, identity["user"]["id"])
        wid, profile = ensure_comfyui_workload(conn, identity)
        conn.commit()
        result = salamander_agent_call("workload_start", wid)
    return {"registered": True, "status": result["status"], "ready": False,
            "profile": profile, "url": comfyui_url(identity)}


@app.post("/v1/comfyui/stop")
def gateway_comfyui_stop(request: Request):
    require_connector_auth(request)
    with db_connect() as conn:
        identity = resolve_connector_identity(conn, request)
        comfyui_lock(conn, identity["user"]["id"])
        wid, profile = comfyui_workload_for(conn, identity)
        if wid is None:
            raise HTTPException(404, detail="ComfyUI workload not registered")
        result = salamander_agent_call("workload_stop", wid)
    return {"registered": True, "status": result["status"], "profile": profile,
            "url": comfyui_url(identity)}


# Generic user workload API. Identity and ownership always come from the
# authenticated Tailscale connector; the browser never supplies a user ID.
def gateway_workload_row(conn, identity, workload_id):
    with conn.cursor() as cur:
        cur.execute("""
            SELECT w.id, w.status, w.mode, w.reservation_id,
                   a.code, a.name, a.ports, a.config,
                   p.name, p.cpu_limit, p.memory_limit_bytes,
                   uc.dns_name
            FROM workloads w
            JOIN application_profiles p ON p.id = w.application_profile_id
            JOIN applications a ON a.id = p.application_id
            JOIN user_connectors uc ON uc.id = w.connector_id
            WHERE w.id = %s
              AND w.user_id = %s
              AND w.connector_id = %s
              AND a.enabled = true
              AND p.enabled = true
        """, (workload_id, identity["user"]["id"],
              identity["connector"]["id"]))
        row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Workload not found")
    return row


def gateway_workload_services(dns_name, ports, app_config):
    """Build public service links only from the application's DB JSON config."""
    import re

    name = dns_name.lower().rstrip(".") if isinstance(dns_name, str) else ""
    if len(name) > 253 or not re.fullmatch(
        r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.){2,}ts\.net", name
    ):
        return []

    declared = set(ports) if isinstance(ports, list) else set()
    config = app_config if isinstance(app_config, dict) else {}
    services = config.get("services")
    if services is None:
        # Backwards compatibility: expose declared ports without application
        # name exceptions. New applications should define named services in
        # applications.config.services.
        scheme = config.get("service_scheme", "https")
        services = [
            {"id": f"port-{port}", "name": f"Port {port}",
             "port": port, "scheme": scheme, "public": True,
             "exposure": "direct", "primary": index == 0}
            for index, port in enumerate(ports if isinstance(ports, list) else [])
        ]

    if not isinstance(services, list):
        return []

    result = []
    seen = set()
    for service in services:
        if not isinstance(service, dict) or service.get("public") is not True:
            continue
        service_id = service.get("id")
        label = service.get("name")
        port = service.get("port")
        target_port = service.get("target_port", port)
        scheme = service.get("scheme", "https")
        exposure = service.get("exposure", "direct")
        if (not isinstance(service_id, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", service_id)
                or service_id in seen or not isinstance(label, str) or not label.strip()
                or type(port) is not int or not 1 <= port <= 65535
                or type(target_port) is not int or target_port not in declared
                or exposure not in ("direct", "proxy")
                or (exposure == "direct" and port != target_port)
                or scheme not in ("http", "https")):
            continue
        seen.add(service_id)
        result.append({
            "id": service_id,
            "name": label.strip()[:80],
            "port": port,
            "target_port": target_port,
            "exposure": exposure,
            "public": True,
            "scheme": scheme,
            "primary": service.get("primary") is True,
            "url": f"{scheme}://{name}:{port}/",
        })
    if result and not any(item["primary"] for item in result):
        result[0]["primary"] = True
    return result


def gateway_workload_agent_call(operation, workload_id):
    try:
        result = host_agent_request(
            {"op": operation, "workload_id": workload_id}, timeout=120
        )
    except (OSError, RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=503,
                            detail="Host workload service unavailable") from exc
    if not isinstance(result, dict) or result.get("ok") is not True:
        error = result.get("error", "Workload operation failed") if isinstance(result, dict) else "Workload operation failed"
        raise HTTPException(status_code=409, detail=str(error)[:250])
    return result


def gateway_workload_payload(row, state):
    (wid, db_status, mode, reservation_id, code, name, ports, app_config,
     profile, cpu, memory, dns_name) = row
    status = state.get("status", "unknown")
    if status not in ("pending", "starting", "running", "stopping", "stopped", "failed", "unknown"):
        status = "unknown"
    services = gateway_workload_services(dns_name, ports, app_config)
    primary = next((service["url"] for service in services if service["primary"]), None)
    return {
        "id": wid, "application": code, "name": name,
        "profile": profile, "mode": mode, "status": status,
        "ready": state.get("ready") is True,
        "reservation_id": reservation_id, "cpu": float(cpu),
        "memory_bytes": memory, "services": services, "url": primary,
    }


@app.get("/v1/workloads")
def gateway_workloads(request: Request):
    require_connector_auth(request)
    with db_connect() as conn:
        identity = resolve_connector_identity(conn, request)
        with conn.cursor() as cur:
            cur.execute("""
                SELECT w.id, w.status, w.mode, w.reservation_id,
                       a.code, a.name, a.ports, a.config,
                       p.name, p.cpu_limit, p.memory_limit_bytes,
                       uc.dns_name
                FROM workloads w
                JOIN application_profiles p ON p.id = w.application_profile_id
                JOIN applications a ON a.id = p.application_id
                JOIN user_connectors uc ON uc.id = w.connector_id
                WHERE w.user_id = %s AND w.connector_id = %s
                  AND a.enabled = true AND p.enabled = true
                ORDER BY a.name, w.id
            """, (identity["user"]["id"], identity["connector"]["id"]))
            rows = cur.fetchall()
        result = []
        for row in rows:
            try:
                state = gateway_workload_agent_call("workload_status", row[0])
            except HTTPException:
                state = {"status": "unknown", "ready": False}
            result.append(gateway_workload_payload(row, state))
    return {"user": identity["user"], "workloads": result}


@app.get("/v1/workloads/{workload_id}")
def gateway_workload_status(workload_id: int, request: Request):
    require_connector_auth(request)
    with db_connect() as conn:
        identity = resolve_connector_identity(conn, request)
        row = gateway_workload_row(conn, identity, workload_id)
        state = gateway_workload_agent_call("workload_status", workload_id)
        return gateway_workload_payload(row, state)


@app.post("/v1/workloads/{workload_id}/start")
def gateway_workload_start(workload_id: int, request: Request):
    require_connector_auth(request)
    with db_connect() as conn:
        identity = resolve_connector_identity(conn, request)
        row = gateway_workload_row(conn, identity, workload_id)
        if row[4] == "comfyui":
            # Keep the session advisory lock until the agent has completed the
            # start operation; committing does not release a session lock.
            comfyui_lock(conn, identity["user"]["id"])
            actual_id, _profile = ensure_comfyui_workload(conn, identity)
            if actual_id != workload_id:
                raise HTTPException(409, detail="ComfyUI workload changed; reload")
            conn.commit()
            row = gateway_workload_row(conn, identity, workload_id)
        elif row[4] == "invokeai":
            invokeai_lock(conn, identity["user"]["id"])
            actual_id, _profile = ensure_invokeai_workload(conn, identity)
            if actual_id != workload_id:
                raise HTTPException(409, detail="InvokeAI workload changed; reload")
            conn.commit()
            row = gateway_workload_row(conn, identity, workload_id)
        state = gateway_workload_agent_call("workload_start", workload_id)
        return gateway_workload_payload(row, state)


@app.post("/v1/workloads/{workload_id}/stop")
def gateway_workload_stop(workload_id: int, request: Request):
    require_connector_auth(request)
    with db_connect() as conn:
        identity = resolve_connector_identity(conn, request)
        row = gateway_workload_row(conn, identity, workload_id)
        if row[4] == "comfyui":
            comfyui_lock(conn, identity["user"]["id"])
        elif row[4] == "invokeai":
            invokeai_lock(conn, identity["user"]["id"])
        state = gateway_workload_agent_call("workload_stop", workload_id)
        return gateway_workload_payload(row, state)
