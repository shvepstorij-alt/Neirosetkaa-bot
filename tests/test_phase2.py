"""December regressions. Only synthetic inputs, in-memory storage and stub transports."""
import asyncio
import json
import re
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from support_agent import outage, regression
from support_agent.bench import check
from support_agent.catalog_prices import amounts, guard
from support_agent.clients import ShopReader
from support_agent.external_quote import public_sites
from support_agent.faq import usable_answer
from support_agent.hard_routes import apply
from support_agent.media_batch import MAX_PHOTOS, prepare_media
from support_agent.payment_guide import for_context
from support_agent.service import Service
from support_agent.storage import Store
from support_agent.stress_suite import StressModel, _Shop, _jpeg
from support_agent.turn_rules import clean
from support_agent.turn_understanding import model_input_text


class Prices(unittest.TestCase):
    def setUp(self):
        self.rows = [{'service': 'ChatGPT', 'service_id': 'chatgpt', 'plan': 'Plus', 'price': 1378},
                     {'service': 'Zoom', 'service_id': 'zoom', 'plan': 'Pro', 'price': 2345}]
        self.ctx = {'burst': 'Сколько стоит ChatGPT Plus?', 'tariffs': self.rows,
                    'history': [{'role': 'owner', 'text': 'Plus 9012 ₽'}]}

    def test_catalog_subset(self):
        for reply in ('1 378 ₽', '1\u202f378 рублей', '1\xa0378 р.', 'RUB 1378', '1378,00 руб.'):
            self.assertEqual(amounts(reply), {1378})
            self.assertEqual(guard({'reply': reply}, self.ctx)['reply'], reply)
        for reply in ('9 012 ₽', '1379 рубля', '1378,50 ₽', '₽9012', 'цена 9012', 'Цена $44',
                      'Plus 1378 ₽, второй 2345 ₽', 'Plus 2345 ₽', 'За оба 3723 руб.', '1378 ₽ и 9012 RUB'):
            with self.subTest(reply=reply):
                result = guard({'reply': reply}, self.ctx)
                self.assertTrue(result['evidence']['owner_alert'])
                self.assertFalse(amounts(result['reply']))
                self.assertIn('Александр', result['reply'])

    def test_absent_plan_is_not_another_plan(self):
        self.rows.append(dict(self.rows[0], plan='Pro 20x', price=1378))
        for question in ('Сколько стоит ChatGPT Business?', 'Цена UnknownApp?', 'Сколько стоит Zoom Ultra?',
                         'Сколько стоит ChatGPT Pro 5x?'):
            ctx = dict(self.ctx, burst=question, nominals=[{'nominal': '10 USD', 'price': 1378}])
            for reply in ('1378 ₽', 'Нет цены.'):
                self.assertTrue(guard({'reply': reply}, ctx)['evidence']['owner_alert'])
        self.assertEqual(guard({'reply': 'Проверим вход.'}, {'burst': 'Почему не войти?'})['reply'],
                         'Проверим вход.')

    def test_business_uses_changed_price_and_holds_stale(self):
        self.ctx['burst'] = 'Сколько стоит ChatGPT Business?'
        self.rows[0].update(plan='Business', price=5473)
        result = guard(apply({'reply': 'Нужен другой план.'}, self.ctx), self.ctx)
        self.assertEqual(amounts(result['reply']), {5473})
        held = guard(result, dict(self.ctx, tariffs=[], stale_catalog=True))
        self.assertTrue(held['handoff'])
        self.assertFalse(amounts(held['reply']))

    def test_guides_and_external_sites(self):
        root = Path(regression.__file__).parent
        for path in ('data/faq.yaml', 'data/payment_guide.yaml', 'data/service_guide.yaml',
                     'data/business_profile.md', 'faq.yaml'):
            self.assertFalse(amounts((root/path).read_text(encoding='utf-8')), path)
        self.assertEqual(public_sites('https://example.org/ https://example.org/checkout?id=hidden'),
                         ['example.org'])
        self.assertIn('Chrome', usable_answer('browser_session_empty'))
        self.assertIn('FKwallet', for_context({})['troubleshooting']['bank'])


class Screens(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = Store(':memory:', batch_seconds=0)
        self.addCleanup(self.store.db.close)
        self.store.connection('biz', True, True)
        self.store.switch('draft')
        self.tg = SimpleNamespace(call=AsyncMock(return_value={'message_id': 123}),
                                  download=AsyncMock(return_value=_jpeg()))
        ai = StressModel()
        ai.turn = {'image_text': 'На экране CapCut указана ошибка входа.',
                   'reply': 'В CapCut войдите с выданной почтой.'}
        ai.understand_turn = AsyncMock(wraps=ai.understand_turn)
        self.service = Service(self.store, self.tg, ai, _Shop([]), 1, {1, 55})
        self.service.owner_interval = 0

    async def ingest(self, mid, **values):
        await self.service.ingest({'business_message': {
            'business_connection_id': 'biz', 'chat': {'type': 'private', 'id': 55},
            'from': {'id': 55}, 'date': time.time(), 'message_id': mid, **values}})

    def claim(self):
        job = self.store.claim(time.time()+1)
        self.assertIsNotNone(job)
        return job

    async def test_album_with_document_and_followup(self):
        for n in range(1, 10):
            await self.ingest(n, photo=[{'file_id': str(n)}], media_group_id='group')
        await self.ingest(10, document={'file_id': '10', 'file_name': 'screen.PNG',
                                       'mime_type': 'application/octet-stream'}, media_group_id='group')
        job = self.claim()
        await self.service.generate(job)
        self.assertEqual(self.tg.download.await_count, 10)
        calls = self.service.ai.understand_turn
        self.assertEqual([p['mid'] for p in calls.await_args.kwargs['images']], list(range(1, 11)))
        photos = [json.loads(r[0]) for r in self.store.db.execute('SELECT media FROM messages ORDER BY mid')]
        self.assertEqual(photos[-1]['delivery_kind'], 'document')
        self.assertTrue(all(p['album']=='group' and 'CapCut' in p['seen'] for p in photos))
        self.store.finish(job, 'Проверим.', '', False)
        self.store.ingest('biz', 55, 11, 'assistant', 'Проверим.', {}, time.time())
        await self.ingest(12, text='Всё ли верно на фото?')
        self.service.ai.turn = {'reply': 'Скриншоты у меня не отображаются.'}
        result = await self.service.generate(self.claim())
        self.assertEqual(calls.await_count, 2)
        ctx = calls.await_args.args[0]
        self.assertEqual(len(ctx['previous_screens']), 1)
        self.assertIn('На экране CapCut', model_input_text(ctx))
        self.assertIsNone(calls.await_args.kwargs['images'])
        self.assertEqual(self.tg.download.await_count, 10)
        self.assertNotIn('не отображаются', result['reply'])
        self.assertTrue(result['evidence']['owner_alert'])

    async def test_unread_previous_download_and_explicit_reply(self):
        await self.ingest(1, photo=[{'file_id': 'one'}])
        self.store.finish(self.claim(), 'Проверю.', '', False)
        self.store.ingest('biz', 55, 2, 'assistant', 'Проверю.', {}, time.time())
        await self.ingest(3, text='Что это?', reply_to_message={'message_id': 1})
        job = self.claim()
        images, notice = await prepare_media(self.service, job)
        self.assertIsNone(notice)
        self.assertEqual([image['mid'] for image in images], [1])
        self.assertTrue(job['_previous_photo'])

    async def test_isolation_and_limits(self):
        self.store.ingest('biz', 77, 1, 'client', '', {'kind': 'photo', 'seen': 'Приватное'}, time.time())
        self.store.switch('off', 1)
        await self.ingest(2, text='Где фото?', reply_to_message={'message_id': 1})
        job = self.claim()
        self.assertEqual(await prepare_media(self.service, job), ([], None))
        self.assertNotIn('_screen_text', job)
        self.store.finish(job, 'Ответ', '', False)
        for n in range(MAX_PHOTOS+1):
            await self.ingest(n+3, photo=[{'file_id': str(n)}])
        images, notice = await prepare_media(self.service, self.claim())
        self.assertFalse(images)
        self.assertTrue(notice['handoff'])
        self.tg.download.assert_not_awaited()

    def test_no_denial_without_evidence_and_preserve_reading(self):
        for reply, ctx in [('Пришлите скриншот.', {}), ('На фото не видно кнопки.', {'images': 1})]:
            self.assertEqual(clean({'reply': reply}, ctx)['reply'], reply)


class Outages(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = Store(':memory:')
        self.addCleanup(self.store.db.close)
        self.store.switch('draft')
        self.store.connection('biz', True, True)
        shop = SimpleNamespace(unactivated_count=AsyncMock(return_value=0))
        self.service = Service(self.store, SimpleNamespace(call=AsyncMock()), None, shop, 1, {1})
        self.service.owner_message = AsyncMock()
        self.now = time.time()

    async def test_distinct_clients_window_and_owner_button(self):
        for n, message in enumerate(('Не работает активация', 'Заказ передан на проверку',
                                     'Не могу активировать Plus', 'Активация не проходит'), 2):
            self.store.ingest('biz', n, 1, 'client', message, {}, self.now-1800)
        self.store.ingest('biz', 2, 2, 'client', 'Сбой активации', {}, self.now)
        self.store.ingest('biz', 8, 1, 'client', 'Сбой активации', {}, self.now-1801)
        self.store.ingest('biz', 9, 1, 'owner', 'Сбой активации', {}, self.now)
        self.store.ingest('biz', 10, 1, 'client', 'Пока не активировал', {}, self.now)
        self.assertFalse(await outage.check(self.service, self.now))
        self.store.ingest('biz', 8, 2, 'client', 'Подписка не активируется', {}, self.now)
        self.assertTrue(await outage.check(self.service, self.now))
        alert = self.service.owner_message
        alert.assert_awaited_once()
        data = alert.await_args.kwargs['reply_markup']['inline_keyboard'][0][0]['callback_data']
        self.assertEqual(data, 'outage:on')
        self.assertEqual(self.store.get('activation_outage'), '0')
        self.service.admin_panel = AsyncMock()
        await self.service.ingest({'callback_query': {'id': 'cb', 'data': data, 'from': {'id': 1},
                                                      'message': {'chat': {'id': 1}, 'message_id': 3}}})
        self.assertEqual(self.store.get('activation_outage'), '1')
        self.service.shop.unactivated_count.return_value = 6
        self.assertFalse(await outage.check(self.service, self.now+3601))

    async def test_pending_cooldown_race_and_retry(self):
        self.service.shop.unactivated_count.return_value = 4
        self.assertFalse(await outage.check(self.service, self.now))
        self.service.shop.unactivated_count.return_value = 5
        self.service.owner_message.side_effect = RuntimeError()
        with self.assertRaises(RuntimeError):
            await outage.check(self.service, self.now)
        self.service.owner_message.side_effect = None
        self.assertEqual(sum(await asyncio.gather(*(outage.check(self.service, self.now) for _ in range(3)))), 1)
        self.assertFalse(await outage.check(self.service, self.now+3599))
        self.assertTrue(await outage.check(self.service, self.now+3600))
        self.assertEqual(self.service.owner_message.await_count, 3)
        self.assertIn('15 минут', self.service.owner_message.await_args.args[0])

    async def test_shop_reader_query(self):
        reader = ShopReader()
        self.assertEqual(await reader.unactivated_count(), 0)
        reader.pool = MagicMock()
        conn = MagicMock()
        reader.pool.acquire.return_value.__aenter__.return_value = conn
        conn.fetchval = AsyncMock(return_value=5)
        self.assertEqual(await reader.unactivated_count(), 5)
        conn.transaction.assert_called_once_with(readonly=True)
        query = conn.fetchval.await_args.args[0]
        for token in ("status='paid'", "paid_at < NOW() - INTERVAL '15 minutes'", 'count(*)',
                      'gpt_pending_activations', 'claude_codes', 'perplexity_codes', 'used_at IS NOT NULL'):
            self.assertIn(token, query)
        # Exercise the predicates with SQLite, replacing only PostgreSQL's time expression.
        db = self.store.db
        db.execute('CREATE TABLE fk_orders(order_id, user_id, status, paid_at, pack, fulfilled_at)')
        for prefix in ('gpt', 'claude', 'perplexity'):
            db.execute(f'CREATE TABLE {prefix}_pending_activations(order_id, user_id)')
            db.execute(f'CREATE TABLE {prefix}_codes(order_id, used_by, used_at)')
        db.executemany("INSERT INTO fk_orders VALUES (?,1,?,?,?,?)", [
            (1, 'paid', 899, 'shop:chatgpt:0', None),
            (2, 'paid', 900, 'shop:chatgpt:0', None),
            (3, 'pending', 1, 'shop:chatgpt:0', None),
            (4, 'paid', 1, 'shop:claude:0', 2),
            (5, 'paid', 1, 'shop:perplexity:0', 2),
            (6, 'paid', 1, 'shop:chatgpt:0', None),
            (7, 'paid', 1, 'shop:capcut:0', None)])
        db.execute('INSERT INTO claude_pending_activations VALUES (4,1)')
        db.execute('INSERT INTO gpt_codes VALUES (6,1,10)')
        sql = query.replace("NOW() - INTERVAL '15 minutes'", "900").replace("NOW() - INTERVAL '3 hours'", "0")
        self.assertEqual(db.execute(sql).fetchone()[0], 2)


class Regression(unittest.TestCase):
    def test_all_cases(self):
        cases = regression.load()
        self.assertEqual(len({c['id'] for c in cases}), len(cases))
        self.assertEqual(len(cases), 292)
        self.assertEqual(len({c['type'] for c in cases}), 10)
        for case in cases:
            self.assertTrue(check(case, case['bad_reply'], False), case['id'])
            self.assertFalse(re.search(r'@|#(?!12345)\d+|\d{7}', str(case)), case['id'])
        ai = regression.Replay()
        report = asyncio.run(regression.run(ai, cases))
        self.assertEqual(ai.calls, len(cases))
        self.assertEqual(report['offline_total'], 79)
        self.assertEqual(report['offline_failures'], [])
        self.assertEqual(report['total'], report['passed']+len(report['failures']))
        for case, result in zip(cases, report['results']):
            self.assertNotEqual(result['route'], 'error', result)
            if case.get('offline'):
                self.assertTrue(result['pass'], result)


class ReviewFixes(unittest.TestCase):
    def test_bare_number_not_price(self):
        from support_agent.catalog_prices import _BARE
        for text in ('Если на аккаунте стоит 2FA, отключите её.', 'Стоит 10–15 минут подождать.', 'Стоит 5 минут подождать'):
            self.assertEqual(_BARE.findall(text), [], text)
        self.assertEqual(_BARE.findall('Тариф стоит 1990 ₽'), ['1990'])

    def test_conditional_screenshot_request_kept(self):
        from support_agent import turn_rules
        reply = 'Откройте настройки и включите доступ. Если не поможет, пришлите скрин настроек.'
        out = turn_rules.clean({'reply': reply}, {'burst': 'не работает', 'has_screenshot': True})
        self.assertIn('настроек', out['reply'])
        bad = turn_rules.clean({'reply': 'Пришлите, пожалуйста, скриншот ошибки.'}, {'burst': 'вот', 'has_screenshot': True})
        self.assertIn('Снимок получил', bad['reply'])
