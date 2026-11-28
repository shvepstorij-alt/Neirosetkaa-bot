"""29.11.2026: повторная активация ChatGPT не должна слать кнопку с «мёртвым» кодом.

common.py не импортируется без asyncpg/aiogram, поэтому функцию берём из исходника
и запускаем с подменёнными зависимостями.
"""
import ast
import asyncio
import pathlib
import unittest


def _load(ns):
    src = pathlib.Path(__file__).resolve().parents[1].joinpath('common.py').read_text(encoding='utf-8')
    tree = ast.parse(src)
    fn = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == 'gpt_resend_activation')
    code = compile(ast.Module(body=[fn], type_ignores=[]), 'common.py', 'exec')
    exec(code, ns)
    return ns['gpt_resend_activation']


class _Conn:
    def __init__(self, order, status):
        self.order, self.status = order, status

    async def fetchrow(self, *a):
        return self.order

    async def fetchval(self, *a):
        return self.status


class _Acq:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *a):
        return False


class _Pool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        return _Acq(self.conn)


def _ns(mark, status='', new_code='NEW-CODE'):
    calls = {'saved': None, 'flagged': None, 'sent': 0, 'mark_set': None}
    conn = _Conn({'user_id': 5, 'pack': 'shop:chatgpt:1:Plus'}, status)

    async def get_pool():
        return _Pool(conn)

    async def get_pending_activation(uid):
        return {'code': 'OLD-CODE', 'order_id': 'o1', 'provider': 'aichongz'}

    async def activation_cooldown(*a, **k):
        return 0

    async def get_setting(*a):
        return ''

    async def set_setting(*a):
        return None

    async def gpt_activation_already_done(*a):
        return False

    async def _a9_mark_get(code):
        return dict(mark) if code == 'OLD-CODE' else {}

    async def _a9_mark_set(code, d):
        calls['mark_set'] = (code, d)

    async def _a9_flag_code(code, status, reason):
        calls['flagged'] = (code, status)

    async def _gpt_pick_code(plan):
        return new_code, 'aichongz'

    async def save_pending_activation(uid, code, oid, *a):
        calls['saved'] = code

    class _Bot:
        async def send_message(self, *a, **k):
            calls['sent'] += 1

    ns = dict(
        get_pool=get_pool, get_pending_activation=get_pending_activation, activation_cooldown=activation_cooldown,
        get_setting=get_setting, set_setting=set_setting, gpt_activation_already_done=gpt_activation_already_done,
        _a9_mark_get=_a9_mark_get, _a9_mark_set=_a9_mark_set, _a9_flag_code=_a9_flag_code, _gpt_pick_code=_gpt_pick_code,
        save_pending_activation=save_pending_activation, bot=_Bot(), logging=__import__('logging'),
        SHOP_CATALOG={'chatgpt': {'name': 'ChatGPT', 'plans': []}},
        _plan_by_order=lambda *a: (0, {'name': 'Plus'}), _pack_plan_name=lambda p: 'Plus',
        plan_name_to_key=lambda n: 'plus', GPT_AUTO_PLANS={'plus', 'go'},
        _gpt_job_active={}, _activation_jobs={}, gpt_route_for_code=lambda c: 'other',
        webapp_url=lambda *a, **k: 'https://x', InlineKeyboardMarkup=lambda **k: None,
        InlineKeyboardButton=lambda **k: None, GPT_ROUTE_LABELS={},
        claude_resend_activation=None, perplexity_resend_activation=None,
    )
    import sys, types
    if 'aiogram.types' not in sys.modules:
        mod = types.ModuleType('aiogram.types'); mod.WebAppInfo = lambda **k: None
        sys.modules.setdefault('aiogram', types.ModuleType('aiogram')); sys.modules['aiogram.types'] = mod
    return _load(ns), calls


class ResendDeadCodeTests(unittest.TestCase):
    def run_(self, coro):
        return asyncio.run(coro)

    def test_final_mark_gets_new_code_from_admin(self):
        fn, calls = _ns({'oid': 'o1', 'ono': 'X1', 'final': 'failed'})
        ok, msg = self.run_(fn('o1'))
        self.assertTrue(ok, msg)
        self.assertEqual(calls['saved'], 'NEW-CODE')
        self.assertEqual(calls['flagged'], ('OLD-CODE', 'error'))
        self.assertEqual(calls['mark_set'][1]['oid'], 'swapped:o1')
        self.assertEqual(calls['sent'], 1)

    def test_final_mark_from_assistant_goes_to_owner(self):
        fn, calls = _ns({'oid': 'o1', 'ono': 'X1', 'final': 'failed'})
        ok, msg = self.run_(fn('o1', new_code_if_dead=False))
        self.assertFalse(ok)
        self.assertIsNone(calls['saved'])
        self.assertEqual(calls['sent'], 0)

    def test_watching_order_is_not_resent(self):
        fn, calls = _ns({'oid': 'o1', 'ono': 'X1', 'watch': 1})
        ok, msg = self.run_(fn('o1'))
        self.assertFalse(ok)
        self.assertEqual(calls['sent'], 0)

    def test_used_code_status_gets_new_code(self):
        fn, calls = _ns({}, status='used')
        ok, msg = self.run_(fn('o1'))
        self.assertTrue(ok, msg)
        self.assertEqual(calls['saved'], 'NEW-CODE')

    def test_healthy_code_is_reused(self):
        fn, calls = _ns({}, status='ok')
        ok, msg = self.run_(fn('o1'))
        self.assertTrue(ok, msg)
        self.assertEqual(calls['saved'], 'OLD-CODE')
        self.assertIsNone(calls['flagged'])


if __name__ == '__main__':
    unittest.main()
