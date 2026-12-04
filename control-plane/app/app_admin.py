"""Application inventory, readiness checks and explicitly approved publishing.

Publishing enables DB migration 021 workload provisioning; Docker containers remain
on-demand. A successful static preflight is not a substitute for an admin test.
"""

import re
from urllib.parse import parse_qs, urlsplit
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse


def format_memory(value):
    if value is None:
        return '–'
    value = int(value)
    for unit, size in (('TiB', 1024**4), ('GiB', 1024**3), ('MiB', 1024**2)):
        if value >= size:
            number = value / size
            return f'{number:g} {unit}'
    return f'{value} B'


def application_preflight(app):
    """Return warnings for an application definition; NEVER change its state."""
    problems = []
    if (not isinstance(app.get('image'), str) or
            app['image'].endswith(':latest') or
            not (re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._/-]*:[A-Za-z0-9][A-Za-z0-9._-]*', app['image']) or
                 re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._/-]*@sha256:[0-9a-f]{64}', app['image']))):
        problems.append('Docker image musí mít pevně určenou verzi (ne latest).')
    if not isinstance(app['ports'], list) or not app['ports'] or any(
        type(port) is not int or not 1 <= port <= 65535 for port in app['ports']
    ):
        problems.append('Porty musí být neprázdný seznam platných TCP portů.')
    profiles = [p for p in app['profiles'] if p['enabled']]
    if sum(bool(p['default']) for p in profiles) != 1:
        problems.append('Aplikace musí mít právě jeden aktivní výchozí profil.')
    for p in profiles:
        if p['gpu_min'] != p['gpu_max'] or p['gpu_min'] < 0:
            problems.append(f"Profil {p['name']}: nesprávný rozsah GPU.")
        if p['gpu_max'] and not p['reservation']:
            problems.append(f"Profil {p['name']}: GPU vyžaduje rezervaci.")
        if p['cpu'] is None or p['cpu'] <= 0 or p['memory'] is None or p['memory'] <= 0:
            problems.append(f"Profil {p['name']}: chybí CPU/RAM limit.")
    if not profiles:
        problems.append('Chybí aktivní provozní profil.')
    if app['code'] == 'invokeai':
        if app['config'].get('runtime') != 'generic-docker-v1':
            problems.append('InvokeAI vyžaduje runtime generic-docker-v1.')
        if 9090 not in app['ports']:
            problems.append('InvokeAI vyžaduje port 9090.')
    return problems



def validate_publish_request(app, confirmation):
    """Reject unsafe or accidental publications before touching the database."""
    if app is None:
        raise HTTPException(status_code=404, detail='Application not found')
    if app['enabled']:
        raise HTTPException(status_code=409, detail='Application already published')
    problems = application_preflight(app)
    if problems:
        raise HTTPException(status_code=409, detail={'preflight_errors': problems})
    # Deliberate typed approval of the manually completed isolated admin test.
    if confirmation != 'PUBLISH ' + app['code']:
        raise HTTPException(status_code=400, detail='Expected PUBLISH <application code>')


def require_same_origin(request):
    """CSRF protection for the Tailscale HTTPS administration."""
    allowed_origin = "https://ailab1.tail05a1b5.ts.net"

    origin = request.headers.get("origin")
    referer = request.headers.get("referer")
    source = origin or referer

    if not source:
        raise HTTPException(status_code=403, detail="Missing request origin")

    if request.headers.get("sec-fetch-site") == "cross-site":
        raise HTTPException(status_code=403, detail="Cross-site request denied")

    parsed = urlsplit(source)
    actual_origin = f"{parsed.scheme}://{parsed.netloc}"

    if actual_origin != allowed_origin:
        raise HTTPException(
            status_code=403,
            detail=f"Origin denied: {actual_origin}",
        )


def make_app_admin_router(db_connect, require_admin, templates, host_agent_request=None):
    router = APIRouter()

    def test_agent(action):
        if host_agent_request is None:
            raise HTTPException(status_code=503, detail='Host agent integration unavailable')
        try:
            result = host_agent_request({'op': 'admin_invokeai_test', 'action': action}, timeout=120)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f'Host agent unavailable: {exc}')
        if not isinstance(result, dict) or result.get('ok') is not True:
            raise HTTPException(status_code=502, detail=(result or {}).get('error', 'Host agent error') if isinstance(result, dict) else 'Invalid agent result')
        return result

    def load_apps(conn):
        with conn.cursor() as cur:
            cur.execute('''
                SELECT a.id, a.code, a.name, a.image, a.enabled,
                       a.ports, a.config, count(DISTINCT w.id)
                FROM applications a
                LEFT JOIN application_profiles p ON p.application_id = a.id
                LEFT JOIN workloads w ON w.application_profile_id = p.id
                GROUP BY a.id, a.code, a.name, a.image, a.enabled, a.ports, a.config
                ORDER BY a.name, a.id
            ''')
            apps = [dict(zip(('id','code','name','image','enabled','ports',
                              'config','workload_count'), row)) for row in cur.fetchall()]
            cur.execute('''
                SELECT a.id, p.name, p.enabled, p.is_default_for_user,
                       p.cpu_limit, p.memory_limit_bytes, p.gpu_min,
                       p.gpu_max, p.requires_reservation
                FROM application_profiles p
                JOIN applications a ON a.id = p.application_id
                ORDER BY a.id, p.gpu_min, p.name
            ''')
            profiles = [dict(zip(('application_id','name','enabled','default',
                                  'cpu','memory','gpu_min','gpu_max','reservation'), row))
                        for row in cur.fetchall()]
        for app in apps:
            app['profiles'] = [p for p in profiles if p['application_id'] == app['id']]
            app['preflight_errors'] = application_preflight(app)
            for profile in app['profiles']:
                profile['memory_human'] = format_memory(profile['memory'])
        return apps

    @router.get('/admin/apps', response_class=HTMLResponse)
    def admin_apps(request: Request):
        with db_connect() as conn:
            identity = require_admin(request, conn)
            apps = load_apps(conn)
        test_status = None
        if any(a['code'] == 'invokeai' for a in apps):
            try:
                test_status = test_agent('status')
            except HTTPException as exc:
                test_status = {'status': 'unavailable', 'error': str(exc.detail)}
        response = templates.TemplateResponse(
            request=request, name='admin-apps.html',
            context={'identity': identity, 'apps': apps, 'test_status': test_status},
        )
        response.headers['Cache-Control'] = 'no-store'
        return response

    @router.get('/admin/apps/{app_id}/preflight')
    def preflight(request: Request, app_id: int):
        with db_connect() as conn:
            require_admin(request, conn)
            app = next((a for a in load_apps(conn) if a['id'] == app_id), None)
        if app is None:
            raise HTTPException(status_code=404, detail='Application not found')
        return {
            'application': app['code'], 'passed': not app['preflight_errors'],
            'problems': app['preflight_errors'],
            'runtime_verified': False, 'first_run_verified': False,
            'safe_to_publish': False,
        }

    @router.post('/admin/apps/{app_id}/test/{action}')
    def admin_test(request: Request, app_id: int, action: str):
        if action not in ('start', 'stop'):
            raise HTTPException(status_code=404, detail='Unknown action')
        require_same_origin(request)
        with db_connect() as conn:
            require_admin(request, conn)
            app = next((a for a in load_apps(conn) if a['id'] == app_id), None)
        if app is None:
            raise HTTPException(status_code=404, detail='Application not found')
        if app['code'] != 'invokeai' or (app['enabled'] and action == 'start'):
            raise HTTPException(status_code=409, detail='Cannot start a published application test')
        if app['image'] != ('ghcr.io/invoke-ai/invokeai@sha256:'
                            'b89ffd9a955115dee528ef1511f21d5ba4ac3dd34c402c53db2437373310c3ab'):
            raise HTTPException(status_code=409, detail='InvokeAI admin test image does not match pinned image')
        if action == 'start' and app['preflight_errors']:
            raise HTTPException(status_code=409, detail={'preflight_errors': app['preflight_errors']})
        test_agent(action)
        return RedirectResponse(url='/admin/apps', status_code=303)

    @router.post('/admin/apps/{app_id}/publish')
    async def publish(request: Request, app_id: int):
        # Authentication is checked before reading the form or changing state.
        require_same_origin(request)
        content_type = request.headers.get('content-type', '').split(';', 1)[0].strip().lower()
        if content_type != 'application/x-www-form-urlencoded':
            raise HTTPException(status_code=415, detail='Unsupported content type')
        body = await request.body()
        if len(body) > 1024:
            raise HTTPException(status_code=413, detail='Form too large')
        try:
            fields = parse_qs(body.decode('utf-8'), strict_parsing=True)
        except (UnicodeError, ValueError):
            raise HTTPException(status_code=400, detail='Invalid confirmation form')
        values = fields.get('confirmation', [])
        confirmation = values[0] if len(values) == 1 else ''

        with db_connect() as conn:
            require_admin(request, conn)
            with conn.cursor() as cur:
                # Serialize concurrent publication attempts. Migration 021's
                # trigger provisions stopped workloads on the enabled flip.
                cur.execute('SELECT id FROM applications WHERE id = %s FOR UPDATE', (app_id,))
                if cur.fetchone() is None:
                    raise HTTPException(status_code=404, detail='Application not found')
                app = next((a for a in load_apps(conn) if a['id'] == app_id), None)
                validate_publish_request(app, confirmation)
                cur.execute("UPDATE applications SET enabled = true WHERE id = %s AND enabled = false RETURNING id", (app_id,))
                if cur.fetchone() is None:
                    raise HTTPException(status_code=409, detail='Publication conflict')
        return RedirectResponse(url='/admin/apps', status_code=303)

    return router
