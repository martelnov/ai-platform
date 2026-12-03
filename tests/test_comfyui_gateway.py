"""ComfyUI profile selection and reservation tests."""
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'control-plane'))
http_stub = types.ModuleType('fastapi')
class HTTPException(Exception):
    def __init__(self, status_code, detail):
        self.status_code = status_code
        self.detail = detail
        super().__init__(detail)
class FastAPI:
    def __init__(self, **kwargs): pass
    def get(self, *args, **kwargs): return lambda f: f
    def post(self, *args, **kwargs): return lambda f: f
    def include_router(self, router): pass
http_stub.HTTPException = HTTPException
http_stub.Request = type('Request', (), {})
http_stub.FastAPI = FastAPI
fake_db = types.ModuleType('app.db')
fake_db.db_connect = lambda: None
fake_reservations = types.ModuleType('app.reservations')
fake_reservations.make_reservations_router = lambda resolve_identity: None
with patch.dict(sys.modules, {'fastapi': http_stub, 'app.db': fake_db,
                              'app.reservations': fake_reservations}):
    from app import gateway_api as api
IDENTITY = {'user': {'id':7}, 'connector': {'id':8}}

class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.conn = MagicMock()
        self.cur = self.conn.cursor.return_value.__enter__.return_value
    def prepare(self, rows=(), reservation=None, gpu=False, count=1):
        self.cur.fetchall.side_effect = [[(1,)], list(rows)]
        self.cur.fetchone.side_effect = [(reservation,count) if gpu and reservation else None, (3,), (99,)]
    def test_cpu_create(self):
        self.prepare()
        self.assertEqual(api.ensure_comfyui_workload(self.conn, IDENTITY),(99,'cpu-prep'))
        self.assertEqual(self.cur.execute.call_args.args[1], (7,1,3,8,None,'preparation'))
    def test_gpu_create(self):
        self.prepare(gpu=True,reservation=12,count=2)
        self.assertEqual(api.ensure_comfyui_workload(self.conn, IDENTITY),(99,'gpu-2'))
        self.assertEqual(self.cur.execute.call_args.args[1], (7,1,3,8,12,'gpu'))
    def test_unsupported_reservation(self):
        self.prepare(gpu=True,reservation=12,count=3)
        with self.assertRaises(HTTPException): api.ensure_comfyui_workload(self.conn, IDENTITY)
    def test_gpu_one_create(self):
        self.prepare(gpu=True,reservation=12)
        self.assertEqual(api.ensure_comfyui_workload(self.conn, IDENTITY),(99,'gpu-1'))
        self.assertEqual(self.cur.execute.call_args.args[1], (7,1,3,8,12,'gpu'))
    @patch.object(api,'salamander_agent_call')
    def test_switch_stopped(self, agent):
        self.prepare([(99,4,1,8,None,'stopped')], gpu=True,reservation=12)
        agent.return_value={'status':'stopped'}
        self.assertEqual(api.ensure_comfyui_workload(self.conn, IDENTITY),(99,'gpu-1'))
        self.assertEqual(self.cur.execute.call_args.args[1],(3,12,'gpu',99,99))
        agent.assert_any_call('workload_stop',99)
    @patch.object(api,'salamander_agent_call',return_value={'status':'running'})
    def test_running_switch_rejected(self, agent):
        self.prepare([(99,4,1,8,None,'running')])
        with self.assertRaises(HTTPException): api.ensure_comfyui_workload(self.conn, IDENTITY)
        agent.assert_called_once_with('workload_status',99)
    def test_other_connector(self):
        self.prepare([(99,3,1,9,None,'stopped')])
        with self.assertRaises(HTTPException): api.ensure_comfyui_workload(self.conn, IDENTITY)
    def test_duplicate(self):
        self.prepare([(99,3,1,8,None,'stopped')]*2)
        with self.assertRaises(HTTPException): api.ensure_comfyui_workload(self.conn, IDENTITY)
    def test_multiple_hosts(self):
        self.cur.fetchone.return_value=None
        self.cur.fetchall.return_value=[(1,),(2,)]
        with self.assertRaises(HTTPException): api.ensure_comfyui_workload(self.conn, IDENTITY)
    def test_url(self):
        self.assertEqual(api.comfyui_url({'connector':{'dns_name':'AI-Test.example.ts.net.', 'address':'100.77.188.73'}}),'https://ai-test.example.ts.net:8188/')
    def test_url_no_http_or_ip_fallback(self):
        for name in (None, '', '100.77.188.73', 'evil.net', 'x.ts.net:8444', 'x.example.ts.net/path', '-x.example.ts.net'):
            with self.subTest(name=name):
                self.assertIsNone(api.comfyui_url({'connector':{'dns_name':name, 'address':'100.77.188.73'}}))
    @patch.object(api,'require_connector_auth')
    def test_unauthorized(self,auth):
        auth.side_effect=HTTPException(403,'Forbidden')
        with self.assertRaises(HTTPException): api.gateway_comfyui_start(MagicMock())
    @patch.object(api,'salamander_agent_call',return_value={'status':'running'})
    @patch.object(api,'ensure_comfyui_workload',return_value=(99,'gpu-1'))
    @patch.object(api,'resolve_connector_identity',return_value=IDENTITY)
    @patch.object(api,'require_connector_auth')
    @patch.object(api,'db_connect')
    def test_start(self,db,auth,identity,ensure,agent):
        db.return_value.__enter__.return_value=self.conn
        request=types.SimpleNamespace(headers={'X-AI-ComfyUI-Profile':'cpu-prep'})
        result=api.gateway_comfyui_start(request)
        ensure.assert_called_once_with(self.conn,IDENTITY)
        self.conn.commit.assert_called_once()
        agent.assert_called_once_with('workload_start',99)
        self.assertEqual(result['profile'],'gpu-1')
        self.assertFalse(result['ready'])

    @patch.object(api,'salamander_agent_call')
    def test_running_same_profile_reused(self, agent):
        self.prepare([(99,3,1,8,12,'running')],gpu=True,reservation=12)
        agent.return_value={'status':'running'}
        self.assertEqual(api.ensure_comfyui_workload(self.conn, IDENTITY),(99,'gpu-1'))
        agent.assert_called_once_with('workload_status',99)

    @patch.object(api,'salamander_agent_call',return_value={'status':'stopped'})
    def test_switch_back_to_cpu(self, agent):
        self.prepare([(99,4,1,8,12,'stopped')])
        self.assertEqual(api.ensure_comfyui_workload(self.conn, IDENTITY),(99,'cpu-prep'))
        self.assertEqual(self.cur.execute.call_args.args[1],(3,None,'preparation',99,99))

    @patch.object(api,'salamander_agent_call',return_value={'status':'running','ready':True})
    @patch.object(api,'comfyui_workload_for',return_value=(99,'cpu-prep'))
    @patch.object(api,'resolve_connector_identity',return_value=IDENTITY)
    @patch.object(api,'require_connector_auth')
    @patch.object(api,'db_connect')
    def test_status(self,db,auth,identity,workload,agent):
        db.return_value.__enter__.return_value=self.conn
        result=api.gateway_comfyui_status(MagicMock())
        self.assertTrue(result['ready'])
        self.assertEqual(result['profile'],'cpu-prep')

    @patch.object(api,'salamander_agent_call',return_value={'status':'stopped'})
    @patch.object(api,'comfyui_workload_for',return_value=(99,'gpu-1'))
    @patch.object(api,'resolve_connector_identity',return_value=IDENTITY)
    @patch.object(api,'require_connector_auth')
    @patch.object(api,'db_connect')
    def test_stop(self,db,auth,identity,workload,agent):
        db.return_value.__enter__.return_value=self.conn
        result=api.gateway_comfyui_stop(MagicMock())
        agent.assert_called_once_with('workload_stop',99)
        self.assertEqual(result['status'],'stopped')
