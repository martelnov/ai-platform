"""Offline admin publication tests. No DB, Docker, or user provisioning."""
import asyncio
import importlib.util
from pathlib import Path
import unittest
from decimal import Decimal
from fastapi import HTTPException
from starlette.requests import Request
from urllib.parse import urlencode

P = Path(__file__).resolve().parents[1] / 'control-plane/app/app_admin.py'
spec = importlib.util.spec_from_file_location('app_admin_for_publish_tests', P)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class FakeDb:
    def __init__(self):
        self.enabled = False
        self.updates = 0
        self.queries = []
        self.image = 'ghcr.io/invoke-ai/invokeai@sha256:' + 'b'*64

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return Cursor(self)


class Cursor:
    def __init__(self, db):
        self.db = db
        self.rows = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, query, params=None):
        self.db.queries.append((query, params))
        if 'FROM applications WHERE id = %s FOR UPDATE' in query:
            self.rows = [(4,)] if params == (4,) else []
        elif 'SELECT a.id, a.code, a.name' in query:
            self.rows = [(4, 'invokeai', 'InvokeAI',
                          self.db.image,
                          self.db.enabled, [9090],
                          {'runtime': 'generic-docker-v1', 'kind': 'invokeai'}, 0)]
        elif 'SELECT a.id, p.name' in query:
            self.rows = [(4, 'cpu-prep', True, True, Decimal('2'),
                          4 * 1024**3, 0, 0, False)]
        elif 'UPDATE applications SET enabled = true' in query:
            if self.db.enabled:
                self.rows = []
            else:
                self.db.enabled = True
                self.db.updates += 1
                self.rows = [(4,)]
        else:
            raise AssertionError(f'Unexpected query: {query}')

    def fetchone(self):
        return self.rows.pop(0) if self.rows else None

    def fetchall(self):
        rows = self.rows
        self.rows = []
        return rows


class PublishTests(unittest.TestCase):
    def setUp(self):
        self.db = FakeDb()
        router = module.make_app_admin_router(lambda: self.db,
                                              lambda req, conn: {'name': 'admin'}, None)
        self.endpoint = next(
            route.endpoint for route in router.routes
            if route.path == '/admin/apps/{app_id}/publish'
        )
        self.headers = {'origin': 'https://ailab1.tail05a1b5.ts.net',
                        'content-type': 'application/x-www-form-urlencoded'}

    def publish(self, confirmation, headers=None, app_id=4):
        # Exercise the actual FastAPI endpoint without Starlette TestClient.
        # This avoids the optional httpx2 dependency in the production image.
        body = urlencode({'confirmation': confirmation}).encode('utf-8')
        pairs = [(k.lower().encode('ascii'), v.encode('ascii'))
                 for k, v in (self.headers if headers is None else headers).items()]
        scope = {'type': 'http', 'http_version': '1.1', 'method': 'POST',
                 'scheme': 'http', 'path': f'/admin/apps/{app_id}/publish',
                 'raw_path': f'/admin/apps/{app_id}/publish'.encode('ascii'),
                 'query_string': b'', 'root_path': '',
                 'server': ('testserver', 80), 'client': ('127.0.0.1', 12345),
                 'headers': pairs}

        async def receive():
            return {'type': 'http.request', 'body': body, 'more_body': False}

        async def call():
            return await self.endpoint(Request(scope, receive), app_id)

        try:
            return asyncio.run(call())
        except HTTPException as exc:
            return exc

    def test_publishes_once(self):
        r = self.publish('PUBLISH invokeai')
        self.assertEqual(r.status_code, 303)
        self.assertEqual(self.db.updates, 1)
        self.assertEqual(self.publish('PUBLISH invokeai').status_code, 409)
        self.assertEqual(self.db.updates, 1)

    def test_missing_approval(self):
        self.assertEqual(self.publish('PUBLISH something').status_code, 400)
        self.assertEqual(self.db.updates, 0)

    def test_wrong_origin(self):
        self.assertEqual(self.publish('PUBLISH invokeai',
                                      headers={'origin': 'http://evil.example'}).status_code, 403)
        self.assertEqual(self.db.updates, 0)

    def test_missing_origin(self):
        self.assertEqual(self.publish('PUBLISH invokeai', headers={}).status_code, 403)

    def test_wrong_application(self):
        self.assertEqual(self.publish('PUBLISH invokeai', app_id=999).status_code, 404)
        self.assertEqual(self.db.updates, 0)

    def test_preflight_bad_image_rejects(self):
        self.db.image = 'ghcr.io/invoke-ai/invokeai:latest'
        self.assertEqual(self.publish('PUBLISH invokeai').status_code, 409)
        self.assertEqual(self.db.updates, 0)


if __name__ == '__main__':
    unittest.main()
