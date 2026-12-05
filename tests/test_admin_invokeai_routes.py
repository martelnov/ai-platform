"""Admin-only test endpoint; no Docker, HTTP client, or live database."""
import importlib.util
from pathlib import Path
import unittest
from fastapi import HTTPException
from starlette.requests import Request

P = Path(__file__).resolve().parents[1] / 'control-plane/app/app_admin.py'
spec = importlib.util.spec_from_file_location('admin_app_test_routes', P)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

IMAGE = ('ghcr.io/invoke-ai/invokeai@sha256:'
         'b89ffd9a955115dee528ef1511f21d5ba4ac3dd34c402c53db2437373310c3ab')


def request(origin='https://ailab1.tail05a1b5.ts.net'):
    headers = [] if origin is None else [(b'origin', origin.encode('ascii'))]
    return Request({'type': 'http', 'http_version': '1.1', 'method': 'POST',
                    'scheme': 'http', 'root_path': '', 'path': '/admin/apps/4/test/start',
                    'query_string': b'', 'headers': headers,
                    'server': ('testserver', 80), 'client': ('127.0.0.1', 12345)})


class Conn:
    def __init__(self):
        self.enabled = False
        self.image = IMAGE
    def __enter__(self):
        return self
    def __exit__(self, *exc):
        return False
    def cursor(self):
        return self
    def __enter_cursor__(self):
        return self
    def execute(self, query, params=()):
        self.query = query
    def fetchall(self):
        if 'FROM applications a' in self.query:
            return [(4, 'invokeai', 'InvokeAI', self.image, self.enabled,
                     [9090], {'runtime': 'generic-docker-v1', 'kind': 'invokeai'}, 0)]
        if 'FROM application_profiles p' in self.query:
            return [(4, 'cpu-prep', True, True, 2, 4*1024**3, 0, 0, False)]
        raise AssertionError(self.query)
    def __exit_cursor__(self, *exc):
        return False

# A DB connection's cursor is a context manager.
Conn.cursor = lambda self: self


class RoutesTests(unittest.TestCase):
    def setUp(self):
        self.db = Conn()
        self.commands = []
        self.auths = []
        def auth(req, db):
            self.auths.append(req)
            return {'name': 'admin'}
        def agent(payload, timeout=120):
            self.commands.append(payload)
            return {'ok': True, 'status': 'running'}
        router = module.make_app_admin_router(lambda: self.db, auth, None, agent)
        self.endpoint = next(r.endpoint for r in router.routes
                             if r.path == '/admin/apps/{app_id}/test/{action}')

    def test_start_dispatches_to_agent(self):
        response = self.endpoint(request(), 4, 'start')
        self.assertEqual(response.status_code, 303)
        self.assertEqual(self.commands, [{'op': 'admin_invokeai_test', 'action': 'start'}])

    def test_stop_dispatches_to_agent(self):
        self.endpoint(request(), 4, 'stop')
        self.assertEqual(self.commands[0]['action'], 'stop')

    def test_reject_cross_site(self):
        with self.assertRaises(HTTPException) as error:
            self.endpoint(request('http://evil'), 4, 'start')
        self.assertEqual(error.exception.status_code, 403)
        self.assertEqual(self.commands, [])

    def test_reject_unknown_app(self):
        with self.assertRaises(HTTPException) as error:
            self.endpoint(request(), 9, 'start')
        self.assertEqual(error.exception.status_code, 404)
        self.assertEqual(self.commands, [])

    def test_reject_published_app(self):
        self.db.enabled = True
        with self.assertRaises(HTTPException) as error:
            self.endpoint(request(), 4, 'start')
        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual(self.commands, [])

    def test_can_stop_after_publish(self):
        self.db.enabled = True
        response = self.endpoint(request(), 4, 'stop')
        self.assertEqual(response.status_code, 303)
        self.assertEqual(self.commands[0]['action'], 'stop')

    def test_reject_different_image(self):
        self.db.image = 'ghcr.io/invoke-ai/invokeai@sha256:'+'a'*64
        with self.assertRaises(HTTPException) as error:
            self.endpoint(request(), 4, 'start')
        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual(self.commands, [])


if __name__ == '__main__':
    unittest.main()
