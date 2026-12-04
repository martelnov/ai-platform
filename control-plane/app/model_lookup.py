"""Read-only Civitai hash lookup for the authenticated AI Platform launcher."""
import json
import re
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from fastapi import HTTPException

VALID_HASH = re.compile(r"(?:[0-9a-f]{8}|[0-9a-f]{10}|[0-9a-f]{12}|[0-9a-f]{64})\Z", re.I)
SHA256 = re.compile(r"[0-9a-f]{64}\Z", re.I)
CIVITAI = "https://civitai.com/api/v1/model-versions/by-hash/"


def local_matches(conn, sha256, username):
    """Return only information a connector is permitted to see."""
    with conn.cursor() as cur:
        cur.execute("""
            SELECT f.filename, f.path, f.visibility, f.owner_code
            FROM model_files AS f
            JOIN model_blobs AS b ON b.id = f.blob_id
            WHERE b.sha256 = %s AND f.state = 'verified'
            ORDER BY f.visibility, f.path
        """, (sha256,))
        rows = cur.fetchall()
    visible = []
    other = False
    for filename, path, visibility, owner in rows:
        if visibility == "common":
            visible.append({"filename": filename, "path": path, "scope": "common"})
        elif owner == username:
            visible.append({"filename": filename, "path": path, "scope": "mine"})
        else:
            other = True
    return {"files": visible, "elsewhere": other, "found": bool(rows)}


def civitai_sha256(value):
    """Resolve an arbitrary Civitai file hash to its exact file SHA-256."""
    req = Request(CIVITAI + value, headers={"Accept": "application/json", "User-Agent": "AI-Platform-Model-Lookup/1"})
    try:
        with urlopen(req, timeout=10) as response:
            raw = response.read(262145)
    except HTTPError as exc:
        if exc.code == 404:
            return None
        raise HTTPException(503, "Civitai API unavailable") from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise HTTPException(503, "Civitai API unavailable") from exc
    if len(raw) > 262144:
        raise HTTPException(502, "Civitai response too large")
    try:
        data = json.loads(raw)
        candidates = []
        for item in data.get("files", []):
            hashes = item.get("hashes") or {}
            if any(isinstance(v, str) and v.lower() == value for v in hashes.values()):
                sha = hashes.get("SHA256", "")
                if isinstance(sha, str) and SHA256.fullmatch(sha):
                    candidates.append((sha.lower(), item.get("name", "")))
        if len(candidates) != 1:
            raise HTTPException(422, "Civitai hash does not identify one public file with SHA-256")
        sha256, filename = candidates[0]
        model_id, version_id = int(data["modelId"]), int(data["id"])
        return {
            "sha256": sha256,
            "filename": str(filename)[:255],
            "model": str((data.get("model") or {}).get("name") or "")[:255],
            "version": str(data.get("name") or "")[:255],
            "url": f"https://civitai.com/models/{model_id}?modelVersionId={version_id}",
        }
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise HTTPException(502, "Invalid Civitai response") from exc


def lookup_model(conn, supplied_hash, username):
    value = supplied_hash.strip().lower()
    if not VALID_HASH.fullmatch(value):
        raise HTTPException(400, "Expected a Civitai hexadecimal hash (8, 10, 12 or 64 characters)")
    if len(value) == 64:
        local = local_matches(conn, value, username)
        if local["found"]:
            return {"status": "local", "sha256": value, **local, "civitai": None}
    metadata = civitai_sha256(value)
    if metadata is None:
        return {"status": "not_found", "sha256": None, "files": [], "elsewhere": False, "found": False, "civitai": None}
    local = local_matches(conn, metadata["sha256"], username)
    return {"status": "local" if local["found"] else "civitai_only", "sha256": metadata["sha256"], **local, "civitai": metadata}
