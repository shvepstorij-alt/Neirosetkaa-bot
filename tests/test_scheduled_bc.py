import json
import os
import unittest
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock, patch

import aiogram.exceptions  # noqa: F401  до patch.dict: иначе классы ошибок импортируются дважды
import aiohttp  # noqa: F401

os.environ.setdefault("BOT_TOKEN", "123:test")
with patch.dict("sys.modules", asyncpg=Mock(), anthropic=Mock()):
    import config
    import scheduled as sb
    import bc_tracking as bt
    import sbc_api
    import handlers_admin  # noqa: F401  BC_AUDIENCES для audience_sql
import sys
sys.modules.setdefault("handlers_admin", handlers_admin)  # ленивый импорт в audience_sql

UTC = timezone.utc


def post(**kw):
    d = dict(content=dict(text="<b>Привет</b>", media=[], follow=""), buttons=[], options={}, audience={"segment": "all"})
    d.update(kw)
    return d


class ValidateTests(unittest.TestCase):
    def test_album_with_buttons_and_tme_link(self):
        d = post(content=dict(text="Альбом", follow="Жми", media=[dict(type="photo", file_id="A1"), dict(type="video", file_id="B2")]),
                 buttons=[[dict(type="url", text="Канал", value="t.me/neiro")]])
        sb.validate_post(d)
        self.assertEqual(d["buttons"][0][0]["value"], "https://t.me/neiro")

    def test_rejects_bad_input(self):
        bad = [
            post(content=dict(text="<script>x</script>", media=[])),
            post(content=dict(text="<b>не закрыт", media=[])),
            post(buttons=[[dict(type="url", text="x", value="javascript:alert(1)")]]),
            post(buttons=[[dict(type="section", text="x", value="adm_secret")]]),
            post(buttons=[[dict(type="url", text="x", value="https://a.ru")]] * 9),
            post(buttons=[[dict(type="copy", text="x", value="1")] * 4]),
            post(content=dict(text="x", media=[dict(type="document", file_id="A"), dict(type="photo", file_id="B")])),
        ]
        for d in bad:
            with self.assertRaises(ValueError):
                sb.validate_post(d)

    def test_caption_limit_depends_on_media(self):
        long = "я" * 2000
        sb.validate_post(post(content=dict(text=long, media=[])))
        with self.assertRaises(ValueError):
            sb.validate_post(post(content=dict(text=long, media=[dict(type="photo", file_id="A")])))


class KeyboardTests(unittest.TestCase):
    rows = [[dict(type="url", text="Сайт", value="https://example.com"), dict(type="section", text="Магазин", value="menu_shop")],
            [dict(type="app", text="Stars", value="svc:tgstars"), dict(type="copy", text="Код", value="NY2027")],
            [dict(type="promo", text="Скидка", value="NY10")]]

    def test_tracked_buttons(self):
        with patch.object(sb, "webapp_url", side_effect=lambda p, **q: p + "?" + "&".join(f"{k}={v}" for k, v in q.items() if v not in (None, ""))):
            kb = sb.keyboard(self.rows, sid=42, token="tok")
        b = [x for row in kb.inline_keyboard for x in row]
        self.assertEqual(b[0].url, "/r/42/0?t=tok")
        self.assertEqual(b[1].callback_data, "bcc:42:1")
        self.assertIn("svc=tgstars", b[2].web_app.url)
        self.assertIn("bc=42", b[2].web_app.url)
        self.assertIn("bi=2", b[2].web_app.url)
        self.assertEqual(b[3].copy_text.text, "NY2027")
        self.assertEqual(b[4].callback_data, "bcc:42:4")
        self.assertTrue(all(len((x.callback_data or "").encode()) <= 64 for x in b))

    def test_preview_buttons_are_not_tracked(self):
        with patch.object(sb, "webapp_url", side_effect=lambda p, **q: p):
            b = [x for row in sb.keyboard(self.rows).inline_keyboard for x in row]
        self.assertEqual(b[0].url, "https://example.com")
        self.assertEqual(b[1].callback_data, "menu_shop")
        self.assertEqual(b[4].callback_data, "bcc:0:0")


class RepeatTests(unittest.TestCase):
    def test_weekly_picks_next_allowed_day(self):
        t = datetime(2026, 12, 21, 9, 0, tzinfo=UTC)  # понедельник 12:00 МСК
        nxt, r = sb.next_run(t, dict(freq="weekly", days=[3]), t)
        self.assertEqual(nxt.astimezone(sb.MSK).weekday(), 3)
        self.assertEqual(nxt.astimezone(sb.MSK).hour, 12)

    def test_count_and_until_stop(self):
        t = datetime(2026, 12, 21, 9, 0, tzinfo=UTC)
        self.assertIsNone(sb.next_run(t, dict(freq="daily", count=1), t))
        nxt, r = sb.next_run(t, dict(freq="daily", count=3), t)
        self.assertEqual(r["count"], 2)
        self.assertIsNone(sb.next_run(t, dict(freq="daily", until="2026-12-21"), t))

    def test_monthly_clamps_to_month_end(self):
        t = datetime(2027, 1, 31, 9, 0, tzinfo=UTC)
        nxt, _ = sb.next_run(t, dict(freq="monthly"), t)
        self.assertEqual(nxt.astimezone(sb.MSK).date().isoformat(), "2027-02-28")


class AudienceTests(unittest.TestCase):
    def test_values_go_to_parameters(self):
        sql, args = sb.audience_sql(dict(segment="all", language="ru'; drop", bought="yes", service="chatgpt", inactive="7"))
        self.assertNotIn("drop", sql)
        self.assertIn("ru'; drop", args)
        self.assertIn("chatgpt", args)

    def test_contradictions_and_partner(self):
        with self.assertRaises(ValueError):
            sb.audience_sql(dict(segment="all", bought="no", service="chatgpt"))
        with self.assertRaises(ValueError):
            sb.audience_sql(dict(segment="partner_clients"))
        with self.assertRaises(ValueError):
            sb.audience_sql(dict(segment="everyone"))
        sql, args = sb.audience_sql(dict(segment="partner_clients", partner="77"), count=True)
        self.assertEqual(args, [77])
        self.assertIn("count(*)", sql)


class SummaryTests(unittest.TestCase):
    def test_sources_funnel_and_revenue(self):
        t0 = datetime(2026, 12, 21, 10, tzinfo=UTC)
        ev = lambda uid, m, kind, target="", meta=None: dict(user_id=uid, at=t0 + timedelta(minutes=m), kind=kind,
                                                               target=target, meta=json.dumps(meta or {}), full_name=None, username=None)
        events = [ev(1, 0, "delivered"), ev(2, 0, "delivered"), ev(3, 0, "delivered"),
                  ev(1, 5, "click", "svc:tgstars", {"btn": 0}), ev(1, 7, "action", "checkout:tgstars"),
                  ev(1, 9, "purchase", "tgstars", {"amount": 500}),
                  ev(2, 60, "action", "/start"), ev(2, 61, "action", "menu_shop"),
                  ev(3, 90, "unsubscribe")]
        stats, people = bt.summarize(events, [[dict(type="app", text="Stars", value="svc:tgstars")]])
        self.assertEqual((stats["button"], stats["self"], stats["none"]), (1, 1, 1))
        self.assertEqual((stats["ok"], stats["clicked"], stats["checkout"], stats["paid"]), (3, 1, 1, 1))
        self.assertEqual((stats["revenue"], stats["after_click"], stats["organic"]), (500, 1, 0))
        self.assertEqual(stats["unsubscribe"], 1)
        self.assertEqual(stats["buttons"][0]["unique"], 1)
        self.assertEqual(stats["median"], 300.0)


class Req:
    def __init__(self, body):
        self.body = body

    async def json(self):
        return self.body


class ApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_admin_only(self):
        with patch.object(sbc_api, "_uid", return_value=12345):
            r = await sbc_api.api_list(Req({"initData": "x"}))
        self.assertEqual(r.status, 403)

    async def test_list_shows_live_totals_without_opening_report(self):
        base = dict(title="Т", status="sent", run_at=None, audience={}, content={}, buttons=[], options={}, repeat=None,
                    started_at=None, finished_at=None, bc_id="x", summarized_at=None)
        rows = [dict(base, id=1, stats={"ok": 10, "total": 12}), dict(base, id=2, stats={"ok": 5, "clicked": 9}),
                dict(base, id=3, stats={"clicked": 7}, summarized_at=datetime.now(UTC)),
                dict(base, id=4, stats={}, status="draft", bc_id=None)]
        live = {1: dict(clicks=4, clicked=3, opened=2, paid=1, revenue=500.0, after_click=1, after_revenue=500.0)}
        pool = Mock(fetch=AsyncMock(return_value=rows))
        with patch.object(sbc_api, "_uid", return_value=config.ADMIN_ID), \
             patch.object(sbc_api, "get_pool", AsyncMock(return_value=pool)):
            with patch.object(bt, "totals", AsyncMock(return_value=live)):
                for call in (sbc_api.api_list, sbc_api.api_compare):
                    got = json.loads((await call(Req({}))).text)["items"]
                    self.assertEqual([x["clicked"] for x in got], [3, 0, 7, None])
                    self.assertEqual((got[0]["ok"], got[0]["clicks"], got[0]["after_revenue"]), (10, 4, 500.0))
            with patch.object(bt, "totals", AsyncMock(side_effect=RuntimeError)):
                got = json.loads((await sbc_api.api_list(Req({}))).text)["items"]
                self.assertEqual([x["clicked"] for x in got], [None, 9, 7, None])

    async def test_save_requires_time_for_schedule(self):
        with patch.object(sbc_api, "_uid", return_value=config.ADMIN_ID), \
             patch.object(sbc_api, "get_pool", AsyncMock(return_value=Mock())):
            r = await sbc_api.api_save(Req(dict(title="Тест", status="scheduled", content=dict(text="Привет"),
                                                buttons=[], audience={"segment": "all"})))
        body = json.loads(r.text)
        self.assertFalse(body["ok"])
        self.assertIn("время", body["msg"])

    async def test_save_rejects_past_time(self):
        with patch.object(sbc_api, "_uid", return_value=config.ADMIN_ID), \
             patch.object(sbc_api, "get_pool", AsyncMock(return_value=Mock())):
            r = await sbc_api.api_save(Req(dict(title="Тест", status="scheduled", run_at="2020-01-01T10:00",
                                                content=dict(text="Привет"), buttons=[], audience={"segment": "all"})))
        self.assertIn("прошло", json.loads(r.text)["msg"])


class MiddlewareTests(unittest.IsolatedAsyncioTestCase):
    async def test_preview_button_is_inert(self):
        cb = Mock(spec=bt.CallbackQuery)
        cb.from_user = Mock(id=5, is_bot=False, language_code="ru")
        cb.data = "bcc:0:0"
        cb.answer = AsyncMock()
        handler = AsyncMock()
        await bt.middleware(handler, cb, {})
        handler.assert_not_called()
        cb.answer.assert_awaited()

    async def test_tracking_failure_never_breaks_handler(self):
        msg = Mock()
        msg.from_user = Mock(id=5, is_bot=False, language_code="ru")
        msg.text = "/start"
        handler = AsyncMock(return_value="done")
        with patch.object(bt, "track", AsyncMock(side_effect=RuntimeError("db down"))):
            self.assertEqual(await bt.middleware(handler, msg, {}), "done")
            for t in list(bt._tasks):
                await t
        handler.assert_awaited()


class NetworkDropTests(unittest.IsolatedAsyncioTestCase):
    """23.12.2026: один обрыв связи остановил рассылку на 2844-м получателе."""

    @staticmethod
    def connect_error():
        from aiohttp import ClientConnectorError
        e = sb.TelegramNetworkError(method=Mock(), message="reset")
        e.__cause__ = ClientConnectorError(Mock(), OSError(104, "reset"))
        return e

    async def run_bc(self, users, receipts, send):
        class Ctx:
            async def __aenter__(self): return conn
            async def __aexit__(self, *a): return False
        conn = Mock(fetch=AsyncMock(side_effect=[[{"user_id": u} for u in users], receipts]))
        pool = Mock(acquire=lambda: Ctx())
        d = dict(id=4, title="t", bc_id="x", audience={"segment": "all"}, options={}, content={}, buttons=[])
        self.receipt = AsyncMock()
        with patch.object(handlers_admin, "get_pool", AsyncMock(return_value=pool)), \
                patch.dict("sys.modules", scheduled=sb), \
                patch.object(sb, "send_post", send), patch.object(sb, "intent", AsyncMock()), \
                patch.object(sb, "receipt", self.receipt), \
                patch.object(sb, "start_notice", AsyncMock(return_value=AsyncMock())), \
                patch.object(sb.asyncio, "sleep", AsyncMock()):
            return await handlers_admin._do_broadcast_inner(0, 0, None, None, bc_id="x", scheduled=d)

    async def test_connect_error_is_retried_for_same_user(self):
        send = AsyncMock(side_effect=[self.connect_error(), self.connect_error(), [1], [2]])
        st = await self.run_bc([1, 2], [], send)
        self.assertEqual((st["ok"], st["failed"]), (2, 0))
        self.assertEqual([c.args[1] for c in send.call_args_list], [1, 1, 1, 2])

    async def test_lost_answer_skips_one_without_resend(self):
        send = AsyncMock(side_effect=[sb.TelegramNetworkError(method=Mock(), message="timeout"), [2]])
        st = await self.run_bc([1, 2], [], send)
        self.assertEqual((st["ok"], st["failed"]), (1, 1))
        self.assertEqual([c.args[1] for c in send.call_args_list], [1, 2])

    async def test_five_lost_answers_in_a_row_stop(self):
        send = AsyncMock(side_effect=sb.TelegramNetworkError(method=Mock(), message="timeout"))
        with self.assertRaises(RuntimeError):
            await self.run_bc(list(range(1, 9)), [], send)
        self.assertEqual(send.await_count, 5)

    async def test_resume_sends_only_to_the_rest(self):
        receipts = [dict(user_id=1, ok=True, reason=""), dict(user_id=2, ok=False, reason="delivery_uncertain")]
        send = AsyncMock(return_value=[9])
        st = await self.run_bc([1, 2, 3], receipts, send)
        self.assertEqual([c.args[1] for c in send.call_args_list], [3])
        self.assertEqual((st["total"], st["ok"]), (3, 2))


if __name__ == "__main__":
    unittest.main()


class PremiumEmojiCaptureTest(unittest.IsolatedAsyncioTestCase):
    """Премиум-эмодзи нельзя вставить в поле Mini App: пост берётся из сообщения боту."""

    def setUp(self):
        with patch.dict("sys.modules", asyncpg=Mock(), anthropic=Mock()):
            import sbc_api
            import scheduled
        sys.modules.setdefault("sbc_api", sbc_api)
        sys.modules.setdefault("scheduled", scheduled)
        self.api, self.sb = sbc_api, scheduled

    def test_markup_keeps_tg_emoji(self):
        text = '<b>Hi</b> <tg-emoji emoji-id="5330122687136158530">⭐</tg-emoji>'
        self.sb.markup(text, 100)
        with self.assertRaises(ValueError):
            self.sb.markup("<tg-emoji>⭐</tg-emoji>", 100)

    async def test_capture_only_admin_and_only_when_armed(self):
        api = self.api
        handler = AsyncMock(return_value="handled")

        def msg(uid, text):
            m = Mock(text=text, caption=None, media_group_id=None, photo=None, video=None,
                     animation=None, document=None, html_text=text)
            m.from_user = Mock(id=uid)
            m.answer = AsyncMock()
            return m

        api._cap.update(until=0)
        self.assertEqual(await api.capture_mw(handler, msg(api.ADMIN_ID, "x"), {}), "handled")
        api._cap.update(until=time.time() + 60, seq=0, text="", items=[], group=None, acked=None)
        self.assertEqual(await api.capture_mw(handler, msg(api.ADMIN_ID + 1, "x"), {}), "handled")
        self.assertEqual(await api.capture_mw(handler, msg(api.ADMIN_ID, "/start"), {}), "handled")
        post = '<tg-emoji emoji-id="1">⭐</tg-emoji> привет'
        m = msg(api.ADMIN_ID, post)
        self.assertIsNone(await api.capture_mw(handler, m, {}))
        m.answer.assert_awaited_once()
        self.assertEqual(api._cap["text"], post)
        api._cap["until"] = 0
