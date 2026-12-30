import hashlib
import hmac
import json
import os
import shutil
import subprocess
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
import unittest
from urllib.parse import urlencode
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from uuid import uuid4

from aiohttp.test_utils import make_mocked_request

os.environ.setdefault("BOT_TOKEN", "123:test")
with patch.dict("sys.modules", asyncpg=Mock(), anthropic=Mock()):
    import astravps
    import gift_vps as vps
    import gift_shop as shop
    import vps_orders as jobs
    import handlers_vps as chat
    import keyboards
    import common

PLAN = dict(idx=0, cpu=1, ram=1, disk=10, price_month_rub={"nl": 280})
DATA = dict(locations=[dict(code=c, name=c, available=c != "de") for c in ("nl", "de", "ru")],
            presets=[PLAN, dict(PLAN, idx=2, cpu=2, ram=4, disk=30, price_month_rub={"nl": 400, "de": 400})],
            periods=list(vps.MONTHS), os=["ubuntu", "win"],
            os_list=[dict(key="ubuntu", label="Ubuntu", minimum_resources=None),
                     dict(key="win", label="Windows", minimum_resources=dict(cpu=2, ram=4, disk=30))])
CFG = dict(vps="10", vpsOn="1", vpsPopular="2,0")
FIELDS = dict(idx=0, os="ubuntu", location="nl", period="3m", card={"msg": None}, cpu=1, ram=1, disk=10)
ROW = dict(user_id=7, product="vps", fields_json=json.dumps(FIELDS), delivery_json=None, quantity=3,
           fk_order_id="gft_test", attempts=0, price_rub=924)
SERVER = dict(FIELDS, server_id=83, uid=7, status="active", password="hidden", ip="192.0.2.1",
              expires_at=None, power_status=None, fup=None, name=None, login="Administrator", protocol="rdp", port=3389)


def database():
    db = MagicMock(fetchrow=AsyncMock(), execute=AsyncMock(), fetchval=AsyncMock())
    db.acquire.return_value.__aenter__ = AsyncMock(return_value=db)
    db.transaction.return_value.__aenter__ = AsyncMock(return_value=db)
    return db


class VpsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, ASTRAVPS_API_KEY="test", ASTRAVPS_WEBHOOK_SECRET="local"))
        self.enterContext(patch.dict("sys.modules", gift_shop=shop, keyboards=keyboards, common=common,
                                     handlers_vps=chat, vps_orders=jobs))
        self.db = database()
        self.enterContext(patch.object(vps, "_quotes", {}))
        self.client = self.enterContext(patch.object(vps.client, "_request", AsyncMock()))
        self.enterContext(patch.object(vps, "get_pool", AsyncMock(return_value=self.db)))
        self.enterContext(patch.object(shop, "settings", AsyncMock(return_value=CFG)))

    def addon(self, name, args=None, **state):
        self.db.fetchrow.return_value = SERVER
        return dict(ROW, product="vps_addon", quantity=1, price_rub=110,
                    fields_json=json.dumps(dict(server_id=83, addon=name, args=args)),
                    delivery_json=json.dumps(state))

    async def pending(self, row):
        self.assertEqual(await jobs.step(self.db, row), (None, None))
        sql, oid, state, delay = self.db.execute.await_args.args
        self.assertIn("next_retry_at", sql)
        self.assertEqual(oid, row["fk_order_id"])
        row["delivery_json"] = state
        return delay

    def supplier_http(self, status, data, **headers):
        response = Mock(status=status, headers=headers, json=AsyncMock(return_value=data))
        session = MagicMock()
        session.request.return_value.__aenter__.return_value = response
        factory = self.enterContext(patch.object(astravps, "ClientSession"))
        factory.return_value.__aenter__.return_value = session
        self.enterContext(patch.object(jobs, "client", astravps.AstraVPS()))
        return response, session.request

    async def test_nested_routes_require_confirm_and_owner(self):
        app = shop.web.Application()
        shop.register_vps_routes(app)
        self.db.fetchrow.return_value = SERVER
        self.db.fetchval.return_value = None
        self.client.return_value = dict(status="disabled")
        with patch.object(common, "_verify_tg_init_data", return_value=7) as verify, patch.object(
                common, "_web_access_denied", AsyncMock(return_value=("", ""))):
            for action in ("backups/off", "ipv6/delete"):
                path = "/api/tg/vps/" + action
                route = await app.router.resolve(make_mocked_request("POST", path))
                self.assertIs(route.handler, shop.tg_api)
                body = dict(server_id=83, request_id=uuid4().hex, uid=7)
                req = Mock(path=path, json=AsyncMock(return_value=body))
                self.assertFalse(json.loads((await route.handler(req)).text)["ok"])
                body["confirm"] = True
                verify.return_value = 8
                self.assertFalse(json.loads((await route.handler(req)).text)["ok"])
                self.client.assert_not_awaited()
                verify.return_value = 7
                self.assertTrue(json.loads((await route.handler(req)).text)["ok"])
                self.client.assert_awaited_once_with("DELETE", "/servers/83/" + action.split("/")[0],
                                                     key="vp-" + body["request_id"])
                self.client.reset_mock()

    async def test_http_202_upgrade_reconciles_without_new_key(self):
        row = self.addon("upgrade", dict(cpu=3, ram=4))
        response, request = self.supplier_http(202, dict(status="requires_review", ok=False,
            support_required=True, pending=False), **{"Retry-After": "47"})
        self.assertEqual(await self.pending(row), 47)
        response.status = 200
        response.json.return_value = dict(status="completed")
        await jobs.step(self.db, row)
        self.assertEqual(request.call_args_list[0], request.call_args_list[1])
        self.assertEqual(request.call_args.kwargs["headers"]["Idempotency-Key"], "gft_test")
        self.assertIn("status='completed'", self.db.fetchrow.await_args.args[0])

    async def test_paused_late_refund_and_wrong_operation_http(self):
        row = dict(self.addon("add-ip", dict(billing="monthly")), attempts=156)
        response, request = self.supplier_http(200, dict(status="paused", support_required=True,
                                                       operation_id="a", id=83))
        with patch.object(jobs, "add_coins", AsyncMock()) as credit:
            self.assertGreaterEqual(await self.pending(row), 60)
            cancelled = dict(ok=False, status="cancelled", refunded=True, operation_id="a", id=83)
            for wrong in (dict(operation_id="b"), dict(id=84), dict(request_correlated=False),
                          dict(outcome_unknown=True), dict(operation=dict(id="b"))):
                response.json.return_value = dict(cancelled, **wrong)
                await jobs.step(self.db, row)
                self.assertIn("needs_review", self.db.fetchrow.await_args.args[0])
                credit.assert_not_awaited()
            response.json.return_value = cancelled
            await jobs.step(self.db, row)
            credit.assert_awaited_once_with(7, 110, reason="Возврат gft_test", conn=self.db)
            self.assertTrue(request.call_args.args[1].endswith("/add-ip/status?request_key=gft_test"))
            self.assertEqual([c.args[0] for c in request.call_args_list].count("POST"), 1)

    async def test_http_rejected_new_key_does_not_follow_previous_operation(self):
        row = self.addon("change-ip")
        _, request = self.supplier_http(409, dict(error="operation_in_progress", charged_rub=0,
            request_correlated=False, accepted=False, operation=dict(id="other", status="running")))
        with patch.object(jobs, "add_coins", AsyncMock()) as credit:
            await jobs.step(self.db, row)
            credit.assert_awaited_once()
            request.assert_called_once()

    async def test_renew_pending_nested_cancellation_only_refunds_remaining_months(self):
        self.db.fetchrow.return_value = SERVER
        row = dict(ROW, product="vps_renew", delivery_json='{"months":1}',
                   fields_json=json.dumps(dict(FIELDS, server_id=83, expected_total_kopecks=28000)))
        response, request = self.supplier_http(202, dict(ok=True, pending=False, operation_id="r"),
            Location="/api/reseller/v1/servers/83/renew/status", **{"Retry-After": "67"})
        self.assertEqual(await self.pending(row), 67)
        self.assertEqual(json.loads(row["delivery_json"])["months"], 1)
        self.assertEqual(request.call_args.kwargs["headers"]["Idempotency-Key"], "gft_test-2")
        self.assertEqual(request.call_args.kwargs["json"], {"expected_total_kopecks": 28000})
        response.status = 200
        response.json.return_value = dict(operation=dict(id="r", status="cancelled", refunded=True))
        with patch.object(jobs, "add_coins", AsyncMock()) as credit:
            await jobs.step(self.db, row)
            credit.assert_awaited_once_with(7, 616, reason="Возврат gft_test", conn=self.db)
            self.assertEqual(request.call_args.args[0], "GET")

    async def test_upgrade_expiry_changed_between_quote_and_debit(self):
        self.enterContext(patch.object(vps, "catalog", AsyncMock(return_value=DATA)))
        expiry = datetime.now(timezone.utc)+timedelta(days=15)
        self.db.fetchrow.side_effect = [dict(SERVER, expires_at=expiry),
                                        dict(SERVER, expires_at=expiry+timedelta(days=30))]
        self.db.fetchval.return_value = None
        self.client.side_effect = [dict(total_kopecks=28000), dict(total_kopecks=48000)]
        with patch.object(shop, "get_pool", AsyncMock(return_value=self.db)), patch.object(
                shop, "get_setting", AsyncMock(return_value="1")), patch.object(
                shop, "_existing_checkout", AsyncMock(return_value=None)), patch.object(
                shop, "deduct_coins", AsyncMock()) as debit:
            with self.assertRaisesRegex(ValueError, "Срок аренды"):
                await vps.api(7, "pay", dict(server_id=83, addon="upgrade", cpu=2, ram=4, expPrice=110,
                                              expCoins=110, method="coins", checkout_id=uuid4().hex))
            debit.assert_not_awaited()

    async def test_options_and_paid_worker_reject_foreign_server(self):
        row = self.addon("ipv6/change", operation_id="a")
        for action in ("backups", "copies", "ipv6", "ipv4", "prices", "check", *vps.WARNINGS):
            with self.assertRaisesRegex(ValueError, "не найден"):
                await vps.api(8, action, dict(server_id=83, addon="upgrade", confirm=True, request_id=uuid4().hex))
        with self.assertRaisesRegex(ValueError, "не найден"):
            await jobs.step(self.db, dict(row, user_id=8))
        with self.assertRaises(astravps.AstraError):
            await vps.client.operation("/api/reseller/v1/servers/84/ipv6/status?operation_id=a", sid=83)
        self.client.assert_not_awaited()

    def test_vnc_never_uses_arbitrary_access_data_as_link(self):
        for key in ("name", "password", "root_password", "status_url"):
            with self.assertRaises(ValueError):
                vps.vnc_link({key: "https://example.org/secret"})
        self.assertEqual(vps.vnc_link(dict(url="https://example.org/console")), "https://example.org/console")

    async def test_nested_vnc_lifetime_and_safety(self):
        self.db.fetchrow.return_value = SERVER
        url = "https://vnc.astravps.co/example"
        for ttl in (600, 90):
            self.client.return_value = dict(ok=True, vnc=dict(url=url, type="novnc-web", expires_in=ttl))
            result = await vps.api(7, "vnc", dict(server_id=83))
            self.client.assert_awaited_with("POST", "/servers/83/vnc", None, None)
            self.assertEqual(result, dict(ok=True, url=url, expires_in=ttl))
            text, markup = chat.server_card(SERVER, url=url, expires_in=ttl)
            self.assertIn("10 минут, одноразовая" if ttl == 600 else "90 сек.", text)
            self.assertEqual(markup.inline_keyboard[0][0].url, url)
            self.assertNotIn(url, text)
        for invalid in ("http://bad", "https://a:b@test", "https://:b@test", "https://a b", "https://["):
            with self.assertRaises(ValueError):
                vps.vnc_link(dict(vnc=dict(url=invalid)))
        with self.assertRaises(ValueError):
            vps.vnc_link(dict(vnc=dict(url=url), link=url))
        self.client.return_value = dict(vnc=dict(url=url, expires_in=0))
        with self.assertRaises(ValueError):
            await vps.api(7, "vnc", dict(server_id=83))

    async def test_power_duplicate_guard_and_poll_to_observed_target(self):
        row = dict(SERVER)

        async def fetch(sql, *args):
            if sql.startswith("SELECT"):
                self.assertIn("FOR UPDATE", sql)
            elif "SET power_status=$2" in sql:
                row.update(power_status=args[1], refresh_at=args[2])
            else:
                row.update(power_status=args[10], refresh_at=args[14])
            return row.copy()

        self.db.fetchrow.side_effect = fetch
        for action, initial, snapshots in (
            ("stop", "running", ["running", "stopped"]),
            ("start", "stopped", ["stopped", "running"]),
            ("reboot", "running", ["running", "stopped", "running"]),
        ):
            row.update(power_status=initial)
            self.client.reset_mock()
            self.client.return_value = dict(ok=True, id=83, action=action)
            body = dict(server_id=83)
            result = await vps.api(7, action, body)
            self.assertEqual(result["server"]["power_status"], vps.POWER[action])
            self.assertAlmostEqual((row["refresh_at"]-datetime.now(timezone.utc)).total_seconds(), 45, delta=2)
            with self.assertRaisesRegex(ValueError, "прошлую операцию"):
                await vps.api(7, action, body)
            self.client.assert_awaited_once_with("POST", "/servers/83/"+action, None, None)
            for i, power in enumerate(snapshots):
                self.client.return_value = dict(server=dict(id=83, status="active", operation_status="completed",
                                                            power_status=power, power_status_available=True))
                result = await vps.api(7, "status", body)
                self.client.assert_awaited_with("GET", "/servers/83")
                if i < len(snapshots)-1:
                    self.assertIn(result["server"]["power_status"], vps.TRANSITIONS)
            self.assertEqual(result["server"]["power_status"], snapshots[-1])
            self.assertFalse(result["power_timeout"])
            self.assertIsNone(row["refresh_at"])

    async def test_power_unavailable_stale_and_timeout(self):
        now = datetime.now(timezone.utc)
        row = dict(SERVER, power_status="stopping", refresh_at=now+timedelta(seconds=40))
        for data in (dict(power_status_available=False), dict(power_observed_at=(now-timedelta(minutes=1)).isoformat())):
            self.assertEqual(vps.observed_power(dict(data, power_status="stopped"), row)[0], "stopping")
        self.assertEqual(vps.observed_power(dict(power_status="running", power_status_available=False)), (None, None))
        row.update(refresh_at=now-timedelta(seconds=1))
        self.db.fetchrow.side_effect = [row, dict(SERVER, power_status="running")]
        self.client.return_value = dict(server=dict(id=83, power_status="running"))
        result = await vps.api(7, "status", dict(server_id=83))
        self.assertTrue(result["power_timeout"])
        self.assertIsNone(self.db.fetchrow.await_args.args[15])

    async def test_overdue_power_is_unknown_before_background_refresh(self):
        past = datetime.now(timezone.utc) - timedelta(seconds=1)
        body = dict(server_id=83)
        for power in vps.TRANSITIONS:
            row = dict(SERVER, power_status=power, refresh_at=past)
            self.db.fetchrow.side_effect = [row, row, dict(SERVER, power_status="starting")]
            self.assertIsNone((await vps.api(7, "card", body))["server"]["power_status"])
            result = await vps.api(7, "start", body)
            self.assertEqual(result["server"]["power_status"], "starting")
            self.client.assert_awaited_with("POST", "/servers/83/start", None, None)

    async def test_refresh_expires_power_before_failing_sync(self):
        self.db.fetch = AsyncMock(side_effect=[[], [dict(server_id=83)]])
        self.db.fetchrow.return_value = SERVER
        self.client.side_effect = astravps.AstraError(503)
        with self.assertLogs(level="WARNING"):
            await jobs.refresh(self.db)
        sql, transitions = self.db.execute.await_args.args
        self.assertIn("SET power_status=NULL WHERE power_status=ANY($1::text[]) AND refresh_at<=NOW()", sql)
        self.assertCountEqual(transitions, vps.TRANSITIONS)
        self.assertEqual(self.db.mock_calls[0][0], "execute")
        self.client.assert_awaited_once_with("GET", "/servers/83")

    def test_chat_power_controls(self):
        for state in ("running", "stopped", None, *vps.TRANSITIONS):
            text, markup = chat.server_card(dict(SERVER, power_status=state))
            self.assertEqual("vp:start:83" in str(markup), state in ("stopped", None))
            for action in ("stop", "reboot"):
                self.assertEqual(f"vp:{action}:83" in str(markup), state in ("running", None))
            if state in vps.TRANSITIONS:
                self.assertIn(vps.TRANSITIONS[state], text)
            self.assertIn("vp:status:83", str(markup))
        _, markup = chat.server_card(dict(SERVER, status="suspended"))
        for action in vps.POWER:
            self.assertNotIn(f"vp:{action}:83", str(markup))

    async def test_chat_opens_cached_card_during_outage(self):
        cb = Mock(data="vp:my")
        cb.from_user.id = 7
        self.db.fetch = AsyncMock(return_value=[SERVER])
        self.db.fetchrow.return_value = SERVER
        self.client.side_effect = astravps.AstraError(503)
        with patch.object(chat, "bind", AsyncMock()), patch.object(chat, "show_section", AsyncMock()) as show:
            await chat.screen(cb, AsyncMock())
            cb.data = show.await_args.args[3].inline_keyboard[0][0].callback_data
            await chat.screen(cb, AsyncMock())
            text, markup = show.await_args.args[2:4]
            self.assertIn("Не удалось обновить статус, показаны последние данные", text)
            self.assertIn(SERVER["login"], text)
            self.assertNotIn(SERVER["password"], text)
            self.assertIn("vp:reveal:83", str(markup))
            self.assertEqual((await vps.api(7, "reveal", dict(server_id=83)))["password"], SERVER["password"])
            self.client.assert_awaited_once_with("GET", "/servers/83")
            cb.data = "vp:start:83"
            with self.assertRaises(astravps.AstraError):
                await chat.screen(cb, AsyncMock())

    async def test_chat_polls_every_three_seconds_and_stops_on_navigation(self):
        cb, state = Mock(), AsyncMock()
        cb.from_user.id = 7
        state.get_data.return_value = dict(token="pending")
        pending = dict(server=dict(power_status="starting"))
        done = dict(server=dict(power_status="running"))
        with patch.object(chat.asyncio, "sleep", AsyncMock()) as sleep, patch.object(
                chat, "screen", AsyncMock()) as screen, patch.object(vps, "api", AsyncMock()) as api:
            api.side_effect = [pending, pending, done]
            await chat.poll_screen(cb, state, "pending", 83, "status")
            self.assertEqual([c.args for c in sleep.await_args_list], [(3,)]*3)
            self.assertEqual([c.args for c in api.await_args_list], [(7, "status", dict(server_id=83))]*3)
            screen.assert_awaited_once_with(cb, state, update=("status", 83, done))
            await chat.poll_screen(cb, state, "old", 83, "status")
            self.assertEqual(api.await_count, 3)
            api.reset_mock()
            api.side_effect = None
            api.return_value = pending
            await chat.poll_screen(cb, state, "pending", 83, "status")
            self.assertEqual(api.await_count, 15)

    @unittest.skipUnless(shutil.which("node"), "Mini App test requires Node.js")
    def test_mini_app_stop_poll_link_and_backup_navigation(self):
        html = (Path(__file__).resolve().parents[1] / "shop_webapp.html").read_text("utf8")
        source = html[html.index("function openVps("):html.index("function openStars()")]
        source += html[html.index("function _openUrl("):html.index("function _pickImage(")]
        script = source + r"""
        const assert=require("node:assert/strict"),window={},CATALOG={vps:{gift:'vps'}},_h=String,studioIcon=()=>'';
        let view, opened, timers=[],power='running',checks=0;
        const tg={openLink:url=>opened=url},location={href:'https://example.test'};
        const setTimeout=(fn,ms)=>{const t={fn,ms}; timers.push(t);return t};
        const clearTimeout=t=>timers=timers.filter(item=>item!==t);
        function page(){
          const actions={},v={actions,live:()=>view===v,render:s=>v.html=s,tap:()=>'',button:(name,fn)=>{
            actions[name]=fn;return name;
          }};
          view=v;return v;
        }
        const giftPages=()=>({page,flag:()=>'',note:String,toast:()=>{},rub:String});
        async function _api(path){
          if(path.endsWith('/stop'))power='stopping';
          if(path.endsWith('/status')&&power==='stopping'&&++checks===2)power='stopped';
          if(path.endsWith('/vnc'))return {ok:true,url:'https://example.test/vnc',expires_in:600};
          if(path.endsWith('/backups'))return {ok:true,status:'submitting',pending:true,monthly:109,retention:7};
          return {ok:true,server:{server_id:83,status:'active',location:'nl',login:'root',ip:'192.0.2.7',port:22,protocol:'ssh',power_status:power}};
        }
        async function tick(){const t=timers.shift();assert.equal(t.ms,3000);await t.fn()}
        (async()=>{
          power=null;
          await openVps('my',83);
          for(const label of ['Включить','Выключить','Перезагрузить','Обновить статус'])assert(view.actions[label]);
          power='running';
          await openVps('my',83);
          assert(!view.actions['Включить']);
          await view.actions['Выключить']();
          assert(view.html.includes('Выключается…'));
          await tick();
          assert(!view.actions['Выключить']&&!view.actions['Перезагрузить']&&!view.actions['Включить']);
          await tick();
          assert(view.actions['Включить']&&!view.actions['Выключить']);
          await view.actions['Бэкапы']();
          assert(view.html.includes('Настраиваем расписание')&&timers[0].ms===3000);
          await openVps('my',83);
          await tick();
          await view.actions['Консоль VNC']();
          assert(view.html.includes('10 минут, одноразовая')&&timers[0].ms===600000);
          view.actions['Открыть консоль ↗']();
          assert.equal(opened,'https://example.test/vnc');
          assert(view.actions['Получить ссылку']);
          assert(view.html.includes('Консоль не открывается?')&&view.html.includes('ssh root@192.0.2.7'));
        })().catch(e=>{console.error(e);process.exitCode=1});
        """
        result = subprocess.run(["node", "-"], input=script, encoding="utf8", capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    async def test_rename_reset_reinstall_and_reveal(self):
        self.db.fetchrow.return_value = dict(SERVER, power_status="running")
        self.db.fetchval.return_value = None
        self.client.return_value = dict(ok=True)
        await vps.api(7, "rename", dict(server_id=83, name=" test "))
        self.client.assert_awaited_with("POST", "/servers/83/rename", {"name": "test"}, None)
        self.assertNotIn("power_status=NULL", self.db.fetchrow.await_args.args[0])
        with patch.object(vps, "catalog", AsyncMock(return_value=DATA)):
            for action, args in (("password", None), ("reinstall", {"os": "ubuntu"})):
                self.client.return_value = dict(server=dict(root_password="new", access=dict(
                    login="root", protocol="ssh", port=22)))
                result = await vps.api(7, action, dict(server_id=83, os="ubuntu", confirm=True))
                self.client.assert_awaited_with("POST", "/servers/83/"+action, args, None)
                self.assertEqual(self.db.fetchrow.await_args.args[2:6], ("new", "root", "ssh", 22))
                self.assertNotIn("password", result["server"])
        self.db.fetchrow.side_effect = [dict(SERVER, password=None), SERVER, dict(SERVER, password="new")]
        self.client.return_value = dict(server=dict(id=83, password="new"))
        self.assertEqual((await vps.api(7, "reveal", dict(server_id=83)))["password"], "new")
        self.client.assert_awaited_with("GET", "/servers/83")

    async def test_prices_cache_and_fresh_checkout(self):
        self.client.return_value = dict(total_kopecks=10001)
        with patch.object(vps, "catalog", AsyncMock(return_value=DATA)):
            for _ in range(2):
                result = await vps.api(7, "prices", FIELDS)
                self.assertEqual(result["prices"], dict.fromkeys(vps.MONTHS, 111))
            self.assertEqual(self.client.await_count, 4)
            self.client.return_value = dict(total_kopecks=12000)
            self.assertEqual((await vps.offer(self.db, 7, FIELDS, CFG))[1], 132)

    async def test_prices_keep_successful_periods_and_raise_if_none(self):
        with patch.object(vps, "catalog", AsyncMock(return_value=DATA)):
            self.client.side_effect = [astravps.AstraError(503), dict(total_kopecks=10000),
                                       astravps.AstraError(400), dict(total_kopecks=30000)]
            result = await vps.api(7, "prices", FIELDS)
            self.assertEqual(result, dict(ok=True, prices={"3m": 110, "1y": 330}))
            vps._quotes.clear()
            self.client.side_effect = astravps.AstraError(400, "invalid_configuration")
            with self.assertRaisesRegex(astravps.AstraError, "на нашей стороне.*Деньги не списаны"):
                await vps.api(7, "prices", FIELDS)

    async def test_astra_messages_by_group_and_payment_stage(self):
        for status, code, hint in [(400, "invalid_os", "Выбери другую"), (400, "os_unavailable", "Выбери другую"),
                                   (400, "windows_requires_2cpu_4gb_30gb", "2 CPU"),
                                   (409, "ipv6_not_assigned", "подключи IPv6"),
                                   (409, "no capacity in location", "выбери другую"),
                                   (500, "internal", "временно не отвечает"), (503, "", "временно не отвечает")]:
            self.assertIn(hint, str(astravps.AstraError(status, code)))
        with patch.object(vps, "catalog", AsyncMock(return_value=DATA)), patch.object(
                jobs.gifts, "notify", AsyncMock(return_value=True)):
            for status, code in [(400, "unknown"), (400, "invalid_configuration"), (401, "unauthorized"),
                                 (402, "insufficient_balance"), (0, "")]:
                error = astravps.AstraError(status, code)
                self.assertIn("на нашей стороне", str(error))
                self.assertNotIn("не списаны", str(error))
                self.client.side_effect = error
                with self.assertRaisesRegex(astravps.AstraError, "Деньги не списаны.*Попробуй другой тариф"):
                    await vps.api(7, "check", FIELDS)
            jobs.gifts.notify.assert_awaited_once()

    async def test_http_error_log_excludes_query_credentials_and_body(self):
        response, _ = self.supplier_http(400, dict(error="invalid_configuration",
                                                   hint="test private " + "x"*120 + "tail", password="private"))
        with self.assertLogs(level="WARNING") as logs, self.assertRaises(astravps.AstraError):
            await jobs.client._request("POST", "/quote?request_key=private", {"secret": "private"}, "private")
        message, = logs.output
        for fragment in ("POST /quote", "400", "invalid_configuration", "[redacted] [redacted] " + "x"*98):
            self.assertIn(fragment, message)
        for fragment in ("private", "Authorization", "Bearer", "test", "tail", "x"*99):
            self.assertNotIn(fragment, message)
        response.json.side_effect = TimeoutError
        with self.assertRaisesRegex(astravps.AstraError, "временно не отвечает"):
            await jobs.client.quote({})

    async def test_renew_all_months_include_options(self):
        self.db.fetchrow.return_value = SERVER
        self.client.return_value = {"renewal_quotes": {"1m": {"total_kopecks": 47900}}}
        prices = (await vps.api(7, "prices", dict(server_id=83)))["prices"]
        self.assertEqual(prices, {"1m": 527, "3m": 1581, "6m": 3162, "1y": 6323})
        self.client.assert_awaited_once_with("GET", "/servers/83/extra-ipv4")
        self.client.return_value = {}
        with self.assertRaises(ValueError):
            await vps.api(7, "check", dict(server_id=83, period="3m"))

    async def test_backup_new_server_identical_quote_and_create(self):
        data = dict(DATA, checkout_addons=dict(backups=dict(available=True)))
        with patch.object(vps, "catalog", AsyncMock(return_value=data)):
            self.client.return_value = dict(total_kopecks=50000)
            fields, total = await vps.offer(self.db, 7, dict(FIELDS, backups=True), CFG)
            self.assertEqual(total, 550)
            await jobs.submit(ROW, fields, 0)
            quote, create = self.client.await_args_list
            self.assertEqual(quote.args[2], create.args[2])
            self.assertEqual(create.args[2]["addons"], {"backups": True})
            self.assertEqual(create.args[3], "gft_test")

    async def test_upgrade_normalizes_both_quotes_only(self):
        for disk, config, expected in [(10, {}, 20), (75, {}, 80), (10, {"min": 40, "step": 30}, 40),
                                       (75, {"min": 40, "step": 30}, 90)]:
            data = dict(DATA, configurator=dict(disk=config))
            self.db.fetchrow.return_value = dict(SERVER, disk=disk,
                expires_at=datetime.now(timezone.utc)+timedelta(days=15))
            self.client.reset_mock()
            self.client.side_effect = [dict(total_kopecks=28000), dict(total_kopecks=48000)]
            body = dict(server_id=83, addon="upgrade", cpu=2, ram=4)
            with patch.object(vps, "catalog", AsyncMock(return_value=data)):
                fields, _ = await vps.addon_offer(self.db, 7, body, CFG)
            self.assertEqual([c.args[2]["disk"] for c in self.client.await_args_list], [expected, expected])
            self.assertEqual(fields["disk"], disk)
            self.assertEqual(fields["args"], dict(cpu=2, ram=4))

    async def test_upgrade_quote_and_reconcile_same_key(self):
        self.enterContext(patch.object(vps, "catalog", AsyncMock(return_value=DATA)))
        self.db.fetchrow.return_value = dict(SERVER, expires_at=datetime.now(timezone.utc)+timedelta(days=15))
        self.client.side_effect = [dict(total_kopecks=28000), dict(total_kopecks=48000),
                                   dict(status="requires_review", pending=True), dict(status="completed")]
        body = dict(server_id=83, addon="upgrade", cpu=2, ram=4)
        for invalid in (dict(cpu=True), dict(ram=0), dict(disk=20), dict(cpu=1, ram=1)):
            with self.assertRaises(ValueError):
                await vps.api(7, "check", dict(body, **invalid))
        self.assertEqual((await vps.api(7, "check", body))["price"], 110)
        row = self.addon("upgrade", dict(cpu=2, ram=4))
        await self.pending(row)
        await jobs.step(self.db, row)
        a, b = self.client.await_args_list[-2:]
        self.assertEqual(a, b)
        self.assertEqual(b.args, ("POST", "/servers/83/upgrade", dict(cpu=2, ram=4), "gft_test"))
        self.assertIn("status='completed'", self.db.fetchrow.await_args.args[0])

    async def test_addon_checkout_serializes_with_renewal(self):
        self.db.fetchrow.return_value = SERVER
        self.db.fetchval.return_value = uuid4()
        with patch.object(shop, "get_pool", AsyncMock(return_value=self.db)), patch.object(
                shop, "get_setting", AsyncMock(return_value="1")), patch.object(
                shop, "_existing_checkout", AsyncMock(side_effect=[None, dict(ok=True, orderId="first")])), patch.object(
                shop, "deduct_coins", AsyncMock()) as debit:
            result = await vps.api(7, "pay", dict(server_id=83, addon="add-ip", expPrice=110,
                                                  expCoins=110, method="coins", checkout_id=uuid4().hex))
            self.assertEqual(result["orderId"], "first")
            self.assertIn("FOR UPDATE", self.db.fetchrow.await_args.args[0])
            debit.assert_not_called()

    async def test_addon_same_checkout_reserves_coins_once(self):
        self.db.fetchrow.return_value = SERVER
        self.db.fetchval.side_effect = [None, 1, 110]
        body = dict(server_id=83, addon="add-ip", expPrice=110, expCoins=110,
                    method="coins", checkout_id=uuid4().hex, args=dict(billing="other"))
        with patch.object(shop, "get_pool", AsyncMock(return_value=self.db)), patch.object(
                shop, "get_setting", AsyncMock(return_value="1")), patch.object(
                shop, "_existing_checkout", AsyncMock(return_value=None)) as previous, patch.object(
                shop, "deduct_coins", AsyncMock(return_value=True)) as debit, patch.object(
                common, "deliver_coin_order", AsyncMock(return_value=True)):
            previous.return_value = await vps.api(7, "pay", body)
            await vps.api(7, "pay", body)
            debit.assert_awaited_once()
            reservation = self.db.fetchval.await_args_list[1].args
            self.assertEqual(reservation[3:5], ("vps_addon", "add-ip"))
            self.assertEqual(json.loads(reservation[5])["args"], dict(billing="monthly"))

    async def test_change_ip_lost_reply_request_key_then_status_url(self):
        url = "/api/reseller/v1/servers/83/change-ip/status?operation_id=abc"
        self.client.side_effect = [astravps.AstraError(), dict(operation_id="abc", status="queued",
                                   status_url=url, retry_after=55), dict(status="completed", new_ip="192.0.2.8")]
        row = self.addon("change-ip", dict(expected_ip=SERVER["ip"]))
        await self.pending(row)
        self.assertEqual(await self.pending(row), 55)
        await jobs.step(self.db, row)
        calls = self.client.await_args_list
        self.assertEqual(calls[1].args, ("GET", "/servers/83/change-ip/status?request_key=gft_test"))
        self.assertEqual(calls[2].args, ("GET", url.removeprefix("/api/reseller/v1")))

    async def test_cancelled_refund_only_once_and_never_for_paused(self):
        row = self.addon("add-ip", dict(billing="monthly"))
        self.client.side_effect = [dict(status="paused", operation_id="a"),
                                   dict(status="cancelled", refunded=True), dict(status="cancelled", refunded=True)]
        with patch.object(jobs, "add_coins", AsyncMock()) as credit:
            await self.pending(row)
            credit.assert_not_called()
            self.db.fetchrow.side_effect = [SERVER, ROW, SERVER, None]
            await jobs.step(self.db, row)
            await jobs.step(self.db, row)
            credit.assert_awaited_once_with(7, 110, reason="Возврат gft_test", conn=self.db)
            self.assertIn("status='processing'", self.db.fetchrow.await_args.args[0])

    async def test_ipv6_nested_status_and_refund(self):
        row = self.addon("ipv6/change")
        self.client.side_effect = [dict(operation=dict(id="abc", status="queued")),
                                   dict(operation=dict(id="abc", status="cancelled", refunded=True))]
        self.assertEqual(await self.pending(row), 3)
        with patch.object(jobs, "add_coins", AsyncMock()) as credit:
            await jobs.step(self.db, row)
            self.client.assert_awaited_with("GET", "/servers/83/ipv6/status?operation_id=abc")
            credit.assert_awaited_once()

    async def test_refusal_vs_unconfirmed_cancellation(self):
        row = self.addon("ipv6/add")
        self.client.side_effect = [astravps.AstraError(402), dict(status="cancelled", refunded=False)]
        with patch.object(jobs, "add_coins", AsyncMock()) as credit:
            await jobs.step(self.db, row)
            await jobs.step(self.db, row)
            credit.assert_awaited_once()
            self.assertIn("needs_review", self.db.fetchrow.await_args.args[0])

    async def test_backup_price_and_pending_poll(self):
        body = dict(server_id=83, addon="backups", expected_total_kopecks=1)
        args = dict(expected_total_kopecks=9900, period_end=123456)
        row = self.addon("backups", args)
        self.client.side_effect = [dict(args, status="disabled"), dict(status="submitting"),
                                   astravps.AstraError(503, retry=67), dict(status="active")]
        data = dict(DATA, checkout_addons=dict(backups=dict(available=True)))
        with patch.object(vps, "catalog", AsyncMock(return_value=data)):
            fields, total = await vps.addon_offer(self.db, 7, body, CFG)
            self.assertEqual((fields["args"], total), (args, 109))
        await self.pending(row)
        self.assertEqual(await self.pending(row), 67)
        await jobs.step(self.db, row)
        self.assertEqual([c.args[0] for c in self.client.await_args_list], ["GET", "POST", "GET", "GET"])

    async def test_restore_requires_owner_confirmation_ready_copy_and_stable_key(self):
        self.db.fetchrow.return_value = SERVER
        self.db.fetchval.return_value = None
        body = dict(server_id=83, ref=dict(backup_id=42), request_id=uuid4().hex)
        with self.assertRaises(ValueError):
            await vps.api(7, "restore", body)
        body["confirm"] = True
        with self.assertRaises(ValueError):
            await vps.api(8, "restore", body)
        self.client.assert_not_called()
        self.client.side_effect = [dict(copies=[dict(backup_id=42)]),
                                   dict(status_url="/api/reseller/v1/servers/83/backups/restore-requests/1")]*2
        for _ in range(2):
            await vps.api(7, "restore", body)
        self.assertEqual(self.client.await_args_list[1], self.client.await_args_list[3])
        self.assertEqual(self.client.await_args.args[2], dict(backup_id=42, confirm=True))

    async def test_ipv6_only_current_addresses_and_price(self):
        self.db.fetchrow.return_value = SERVER
        self.client.return_value = dict(ipv6=dict(read_status="panel_unavailable", addresses=["stale"]))
        self.assertEqual((await vps.api(7, "ipv6", dict(server_id=83)))["addresses"], [])
        self.client.return_value = dict(ipv6=dict(read_status="current", subnet="::/64", addresses=["::1"]))
        self.assertEqual((await vps.api(7, "check", dict(server_id=83, addon="ipv6/change")))["price"], 11)

    async def test_backup_screen_uses_prorated_quote_and_subscription_status(self):
        self.db.fetchrow.return_value = SERVER
        self.client.return_value = dict(status="disabled", monthly_kopecks=9900, retention_count=7,
                                        expected_total_kopecks=9899, period_end=1800506246, disk="main")
        body = dict(server_id=83)
        with patch.object(vps, "catalog", AsyncMock(return_value=dict(checkout_addons=dict(backups=dict(available=True))))):
            result = await vps.api(7, "backups", body)
            self.assertTrue(result["available"])
            self.assertEqual((result["monthly"], result["first"], result["period_end"]), (109, 109, 1800506246))
            self.client.return_value.update(monthly_kopecks=12000, retention_count=5, expected_total_kopecks=3500)
            result = await vps.api(7, "backups", body)
            self.assertEqual((result["monthly"], result["retention"], result["first"]), (132, 5, 39))
        for status in ("pending", "submitting", "active"):
            self.client.return_value = dict(status=status)
            result = await vps.api(7, "backups", body)
            self.assertEqual(result["pending"], status != "active")
            self.client.assert_awaited_with("GET", "/servers/83/backups")
        self.client.return_value = dict(server_id=83, copies=[])
        cb = Mock(data="vp:copies:83")
        cb.from_user.id = 7
        with patch.object(chat, "bind", AsyncMock()), patch.object(chat, "show_section", AsyncMock()) as show:
            await chat.screen(cb, AsyncMock())
            self.client.assert_awaited_with("GET", "/servers/83/backups/copies")
            self.assertIn("Копий пока нет, первая появится после ночного запуска", show.await_args.args[2])

    async def test_ipv6_delete_202_polls_identity_and_disables_buttons(self):
        self.db.fetchrow.return_value = SERVER
        self.db.fetchval.return_value = None
        body = dict(server_id=83, confirm=True, request_id=uuid4().hex)
        response, request = self.supplier_http(202, dict(operation=dict(id="op", status="queued", service_id=83)))
        with patch.object(vps, "client", jobs.client):
            await vps.api(7, "ipv6/delete", body)
        self.assertEqual(request.call_args.args, ("DELETE", astravps.BASE+"/servers/83/ipv6"))
        self.assertEqual(request.call_args.kwargs["headers"]["Idempotency-Key"], "vp-"+body["request_id"])
        self.assertIsNone(request.call_args.kwargs["json"])
        self.assertEqual(self.db.execute.await_args_list[-2].args[1:], (83, "op"))
        self.db.fetchrow.return_value = dict(SERVER, ipv6_delete_id="op")
        net = dict(subnet="2001:db8::/64", addresses=["2001:db8::1"], read_status="current")
        for status in ("running", "paused", "completed"):
            self.client.side_effect = [dict(operation=dict(id="op", service_id=83, status=status)),
                                       dict(ipv6=net, operation=None)]
            result = await vps.api(7, "ipv6", body)
            call = self.client.await_args_list[-2 if status == "completed" else -1]
            self.assertEqual(call.args, ("GET", "/servers/83/ipv6/status?operation_id=op"))
            self.assertEqual(result["pending"], status == "running")
            self.assertEqual(result["available"], status == "completed")
        self.assertIn("ipv6_delete_id=NULL", self.db.execute.await_args.args[0])
        for status in ("completed", "cancelled"):
            self.client.side_effect = [dict(operation=dict(id="op", service_id=83, status=status)),
                                       dict(ipv6=net, operation=dict(id="new", status="queued"))]
            result = await vps.api(7, "ipv6", body)
            self.assertEqual((result["deletion"], result["operation"]), (status, "queued"))
            self.assertTrue(result["pending"])
            self.assertFalse(result["available"])
        self.db.fetchrow.return_value = SERVER
        self.client.side_effect = None
        self.client.return_value = dict(ipv6=net, operation=dict(id="new", status="retry"))
        self.assertTrue((await vps.api(7, "ipv6", body))["pending"])
        with self.assertRaisesRegex(ValueError, "прошлую операцию"):
            await vps.api(7, "check", dict(body, addon="ipv6/change"))

    async def test_pending_delete_and_error_recovery(self):
        self.db.fetchrow.return_value = SERVER
        self.db.fetchval.return_value = None
        self.client.return_value = dict(cancellation_status="pending_delete")
        await vps.manage(self.db, 7, "delete", dict(server_id=83, confirm=True, no_refund=True))
        self.client.assert_awaited_once_with("DELETE", "/servers/83")
        self.assertEqual(self.db.fetchrow.await_args.args[2], "pending_delete")
        self.assertIn("не удалён", str(astravps.AstraError(409, "refund_requires_reconciliation")))
        self.assertIn("проверить сеть", str(astravps.AstraError(409, "network_reconciliation_required")))

    async def test_expired_restore_request_does_not_hide_subscription(self):
        url = "/api/reseller/v1/servers/83/backups/restore-requests/1"
        self.db.fetchrow.return_value = dict(SERVER, restore_url=url)
        self.client.side_effect = [dict(status="active"), astravps.AstraError(404)]
        result = await vps.api(7, "backups", dict(server_id=83))
        self.client.assert_awaited_with("GET", "/servers/83/backups/restore-requests/1")
        self.assertEqual(result["status"], "active")
        self.assertIn("недоступен", result["restore"])

    async def test_503_backup_cooldown_before_repeat(self):
        api = astravps.AstraVPS()
        response = Mock(status=503, headers={"Retry-After": "60"},
                        json=AsyncMock(return_value=dict(error="backup_schedule_unavailable")))
        session = MagicMock()
        session.request.return_value.__aenter__.return_value = response
        with patch.object(astravps, "ClientSession") as factory:
            factory.return_value.__aenter__.return_value = session
            for _ in range(2):
                with self.assertRaises(astravps.AstraError) as err:
                    await api.option(83, "backups")
                self.assertGreater(err.exception.retry, 0)
            session.request.assert_called_once()

    async def test_free_actions_and_confirmation(self):
        self.db.fetchrow.return_value = SERVER
        self.db.fetchval.return_value = None
        for action, path in (("ipv6/delete", "ipv6"), ("backups/off", "backups")):
            body = dict(server_id=83, request_id=uuid4().hex)
            with self.assertRaises(ValueError):
                await vps.api(7, action, body)
            self.client.return_value = dict(operation=dict(id="del-1", status="queued"))
            await vps.api(7, action, dict(body, confirm=True))
            self.client.assert_awaited_with("DELETE", "/servers/83/" + path, key="vp-" + body["request_id"])

    async def test_post_timeout_then_not_found_reuses_key(self):
        row = self.addon("add-ip", dict(billing="monthly"))
        self.client.side_effect = [astravps.AstraError(), astravps.AstraError(404, "operation_not_found"),
                                   dict(status="completed", new_ip="192.0.2.11")]
        await self.pending(row)
        await self.pending(row)
        await jobs.step(self.db, row)
        first, lookup, replay = self.client.await_args_list
        self.assertEqual(first, replay)
        self.assertEqual(lookup.args, ("GET", "/servers/83/add-ip/status?request_key=gft_test"))

    async def test_stale_change_ip_before_payment(self):
        self.db.fetchrow.return_value = SERVER
        with self.assertRaises(ValueError):
            await vps.api(7, "check", dict(server_id=83, addon="change-ip", expected_ip="192.0.2.3"))
        self.client.assert_not_called()

    def test_chat_card_addons_and_ssh(self):
        text, kb = chat.server_card(dict(SERVER, login="user", protocol="ssh", port=2222))
        self.assertIn("ssh -p 2222 user@192.0.2.1", text)
        for action in ("upgrade", "ipv4", "ipv6", "backups"):
            self.assertIn("vp:" + action + ":83", str(kb))

    async def test_signature_raw_and_replay(self):
        ts = str(int(time.time()))
        raw = b'{"id":"event", "type":"server.ip_changed", "service_id":83}'
        sig = "sha256=" + hmac.new(b"local", ts.encode()+b"."+raw, hashlib.sha256).hexdigest()
        self.assertTrue(astravps.signature(ts, raw, sig))
        self.assertFalse(astravps.signature(ts, raw.strip()+b" ", sig))
        self.assertFalse(astravps.signature(ts, raw, sig, now=int(ts)+301))
        req = Mock(read=AsyncMock(return_value=raw), headers={"X-Astra-Timestamp": ts, "X-Astra-Signature": sig})
        for _ in range(2):
            self.assertEqual((await vps.webhook(req)).status, 200)
        sql, key, sid, event = self.db.execute.await_args.args
        self.assertIn("ON CONFLICT(id) DO NOTHING", sql)
        self.assertEqual((key, sid, event), ("event", 83, "server.ip_changed"))
        self.db.fetchval.return_value = None
        await jobs.sync_server(self.db, sid, dict(id=key))
        self.client.assert_not_called()
        os.environ["ASTRAVPS_WEBHOOK_SECRET"] = ""
        self.assertEqual((await vps.webhook(req)).status, 403)

    def test_round_up_and_top(self):
        self.assertEqual(vps.price(28000), 308)
        self.assertEqual(vps.price(28001), 309)
        self.assertEqual(vps.price(10000, "0.01"), 101)
        result = vps.storefront(DATA, CFG)
        self.assertEqual([l["code"] for l in result["locations"]], ["nl"])
        plans = result["locations"][0]["plans"]
        self.assertEqual([p["idx"] for p in plans], [2, 0])
        self.assertEqual([len(p["images"]) for p in plans], [2, 1])
        self.assertEqual(shop.validate("vpsPopular", "2, 0"), "2,0")
        with self.assertRaises(ValueError):
            shop.validate("vpsPopular", "1,1")

    async def test_quote_uses_catalog_not_client_resources(self):
        with patch.object(vps, "catalog", AsyncMock(return_value=DATA)):
            self.client.return_value = {"total_kopecks": 80001}
            fields, total = await vps.offer(self.db, 7, dict(FIELDS, cpu=9), CFG)
            self.assertEqual(total, 881)
            spec = dict(idx=0, os="ubuntu", location="nl", period="3m")
            self.client.assert_awaited_once_with("POST", "/quote", spec)
            self.assertEqual([fields[k] for k in vps.RESOURCES], [1, 1, 10])
            await jobs.submit(ROW, fields, 0)
            self.client.assert_awaited_with("POST", "/servers", spec, "gft_test")
            with self.assertRaises(astravps.AstraError):
                await vps.offer(self.db, 7, dict(FIELDS, os="win"), CFG)
            self.db.fetchrow.return_value = SERVER
            self.client.return_value = {"renewal_quotes": {"1m": {"total_kopecks": 28000}}}
            fields, total = await vps.offer(self.db, 7, dict(product="vps_renew", server_id=83, period="3m"), CFG)
            self.assertEqual(total, 924)
            self.client.assert_awaited_with("GET", "/servers/83/extra-ipv4")

    async def test_create_and_renew_replay(self):
        for done, key in [(0, "gft_test"), (1, "gft_test-2"), (2, "gft_test-3")]:
            for _ in range(2):
                await jobs.submit(dict(ROW, product="vps_renew"), dict(FIELDS, server_id=83), done)
                self.client.assert_awaited_with("POST", "/servers/83/renew", None, key)
        for _ in range(2):
            await jobs.submit(ROW, FIELDS, 0)
            self.client.assert_awaited_with("POST", "/servers", dict(idx=0, os="ubuntu", location="nl", period="3m"),
                                            "gft_test")

    async def test_lost_reply_replays_then_get_only(self):
        self.client.side_effect = [astravps.AstraError(), dict(id=83), dict(server=dict(id=83, status="provisioning"))]
        row = dict(ROW)
        for _ in range(3):
            self.assertEqual(await jobs.step(self.db, row), (None, None))
            row["delivery_json"] = self.db.execute.await_args.args[2]
        calls = self.client.await_args_list
        self.assertEqual(calls[0], calls[1])
        self.assertEqual(calls[2].args, ("GET", "/servers/83"))

    async def test_checkout_replay_returns_first_invoice(self):
        with patch.object(shop, "get_pool", AsyncMock(return_value=self.db)), patch.object(
                shop, "get_setting", AsyncMock(return_value="1")):
            self.db.fetchrow.return_value = dict(fk_order_id="gft_first", amount_rub=308, status="pending",
                                                checkout_url="https://example.org", price_rub=308)
            result = await shop.checkout(7, dict(product="vps", checkout_id=uuid4().hex, method="sbp"))
            self.assertEqual(result["orderId"], "gft_first")
            self.client.assert_not_called()
            self.db.execute.assert_not_called()

    async def test_owner_only_and_hidden_password(self):
        self.db.fetchrow.return_value = SERVER
        for action in (*vps.ACTIONS, "card", "reveal", "status"):
            with self.assertRaisesRegex(ValueError, "не найден"):
                await vps.api(8, action, dict(server_id=83, confirm=True, no_refund=True))
        self.client.assert_not_called()
        self.assertNotIn("password", (await vps.api(7, "card", dict(server_id=83)))["server"])
        self.assertEqual((await vps.api(7, "reveal", dict(server_id=83)))["password"], "hidden")
        self.db.fetchval.return_value = None
        with self.assertRaisesRegex(ValueError, "без возврата"):
            await vps.api(7, "delete", dict(server_id=83, confirm=True))
        self.client.assert_not_called()

    async def test_402_refund_and_owner_notice(self):
        self.client.side_effect = astravps.AstraError(402, "insufficient_balance")
        refunded = dict(ROW, status="refunded", error_msg="Отказ", refund_json='{"coins":924}')
        self.db.fetchrow.side_effect = [ROW, refunded, None]
        with patch.object(jobs, "add_coins", AsyncMock()) as credit, patch.multiple(
                jobs.gifts, notify=AsyncMock(), client_card=AsyncMock()):
            await jobs.advance(self.db, "gft_test")
            await jobs.advance(self.db, "gft_test")
            credit.assert_awaited_once_with(7, 924, reason="Возврат gft_test", conn=self.db)
            self.assertIn("Пополни баланс Astra VPS", jobs.gifts.notify.await_args.args[1])

    async def test_402_pricing_alert_throttled_refund_alert_always_sent(self):
        self.db.fetchval.side_effect = ["1797000000", None]
        self.client.side_effect = astravps.AstraError(402, "insufficient_balance")
        row = dict(ROW, status="refunded", delivered_at=True, refund_json='{"coins":924,"code":402}')
        with patch.object(vps, "catalog", AsyncMock(return_value=DATA)), patch.object(
                jobs.gifts, "notify", AsyncMock(return_value=True)) as notify:
            with self.assertRaises(astravps.AstraError):
                await vps.offer(self.db, 7, FIELDS, CFG)
            sql = self.db.fetchval.await_args.args[0]
            self.assertIn("- 3600", sql)
            self.assertIn("ELSE TRUE END", sql)  # garbage value counts as expired, never blocks alerts
            await jobs.notify_result(self.db, row)
            # The per-order refund report is never swallowed by the hourly balance throttle.
            self.assertEqual(notify.await_count, 2)
            self.assertIn(row["fk_order_id"], notify.await_args.args[1])
            self.assertIn("Пополни баланс Astra VPS", notify.await_args.args[1])
            self.assertIn("admin_notified_at=NOW()", self.db.execute.await_args.args[0])

    async def test_409_conflict_and_partial_renewal(self):
        self.assertIn("прошлую операцию", str(astravps.AstraError(409, "operation_in_progress")))
        self.client.side_effect = astravps.AstraError(409, "idempotency_conflict")
        with patch.object(jobs, "add_coins", AsyncMock()) as credit:
            await jobs.step(self.db, ROW)
            credit.assert_not_called()
            self.assertIn("needs_review", self.db.fetchrow.await_args.args[0])
            self.db.fetchrow.return_value = SERVER
            self.client.side_effect = astravps.AstraError(409, "operation_in_progress")
            await jobs.step(self.db, dict(ROW, product="vps_renew", fields_json=json.dumps(dict(FIELDS, server_id=83)),
                                          delivery_json='{"months":1}'))
            credit.assert_awaited_once_with(7, 616, reason="Возврат gft_test", conn=self.db)

    async def test_disabled_and_missing_key_hidden(self):
        self.enterContext(patch.dict(keyboards._GIFT_BTNS))
        self.enterContext(patch.object(keyboards, "WEBAPP_BASE_URL", "https://example.org"))
        for key, flag, visible in [("test", "0", False), ("", "1", False), ("test", "1", True)]:
            os.environ["ASTRAVPS_API_KEY"] = key
            with patch.object(shop, "get_setting", AsyncMock(side_effect=lambda k, d: flag if k=="astravps:enabled" else d)):
                await shop.sync_menu()
                self.assertEqual(await shop.enabled("vps"), visible)
                self.assertEqual("svc=vps" in str(keyboards.kb_main()), visible)

    async def test_reminder_is_reserved_per_expiry(self):
        self.db.fetch = AsyncMock(return_value=[dict(SERVER, expires_at=datetime.now(timezone.utc))])
        self.db.fetchval.side_effect = [1, None, None, 1]
        with patch.object(jobs.gifts, "notify", AsyncMock(return_value=True)) as notify:
            await jobs.remind(self.db)
            await jobs.remind(self.db)
            self.assertEqual(notify.await_count, 2)
            self.assertIn("vp:renew:83", str(notify.await_args.kwargs["reply_markup"]))
            self.assertIn("reminded_3", self.db.fetchval.await_args_list[0].args[0])
            self.assertIn("reminded_1", self.db.fetchval.await_args_list[1].args[0])

    async def test_windows_access_and_private_card(self):
        self.db.fetchrow.return_value = SERVER
        data = dict(id=83, password="hidden", access=dict(protocol="rdp", port=3389, login="Administrator"))
        await vps.save_server(self.db, 83, data)
        self.assertEqual(self.db.fetchrow.await_args.args[7:11], ("rdp", 3389, "Administrator", "hidden"))
        text, markup = chat.server_card(SERVER)
        self.assertIn("3389", text)
        self.assertIn("Administrator", text)
        self.assertNotIn("hidden", text + str(markup))
        self.assertIn("vp:reveal:83", str(markup))
        self.assertIn("vp:remove:83", str(markup))
        self.assertIn("vp:images:83", str(markup))

    async def test_status_url_then_server_without_another_post(self):
        self.client.side_effect = [dict(id=83, status_url="/api/reseller/v1/servers/83", retry_after=17),
                                   dict(server=dict(id=83, operation_status="completed")),
                                   dict(server=dict(SERVER, id=83))]
        self.db.fetchrow.side_effect = [SERVER, dict(ROW, status="completed")]
        row = dict(ROW)
        await jobs.step(self.db, row)
        self.assertEqual(self.db.execute.await_args.args[3], 17)
        for _ in range(2):
            row["delivery_json"] = self.db.execute.await_args.args[2]
            result, _ = await jobs.step(self.db, row)
        self.assertEqual(result["status"], "completed")
        self.assertEqual([c.args[0] for c in self.client.await_args_list], ["POST", "GET", "GET"])
        with self.assertRaises(astravps.AstraError):
            await vps.client.operation("https://other.invalid/servers/83")

    async def test_pending_renewal_keeps_existing_invoice(self):
        self.db.fetchrow.return_value = SERVER
        self.db.fetchval.return_value = uuid4()
        self.client.return_value = {"renewal_quotes": {"1m": {"total_kopecks": 28000}}}
        with patch.object(shop, "get_pool", AsyncMock(return_value=self.db)), patch.object(
                shop, "get_setting", AsyncMock(return_value="1")), patch.object(
                shop, "_existing_checkout", AsyncMock(side_effect=[None, dict(ok=True, orderId="gft_previous")])) as lookup:
            result = await shop.checkout(7, dict(server_id=83, period="3m", product="vps_renew",
                                                expPrice=924, method="sbp", checkout_id=uuid4().hex))
        self.assertTrue(result["existing"])
        self.assertEqual(result["orderId"], "gft_previous")
        lookup.assert_awaited_with(self.db, 7, self.db.fetchval.return_value, recover=True)
        self.db.execute.assert_not_called()

    async def test_renew_resume_after_supplier_charge_and_partial_402(self):
        self.db.fetchrow.return_value = SERVER
        self.client.return_value = {"renewal_quotes": {"1m": {"total_kopecks": 28000}}}
        fields, _ = await vps.offer(self.db, 7, dict(product="vps_renew", server_id=83, period="3m"), CFG)
        row = dict(ROW, product="vps_renew", fields_json=json.dumps(fields))
        self.client.reset_mock()
        charged = set()

        async def supplier(method, path, body, key):
            self.assertEqual((method, path, body), ("POST", "/servers/83/renew", {"expected_total_kopecks": 28000}))
            if key == "gft_test-3":
                raise astravps.AstraError(402, "insufficient_balance")
            charged.add(key)
            return {"ok": True}

        self.client.side_effect = supplier
        await jobs.step(self.db, row)
        row["delivery_json"] = self.db.execute.await_args.args[2]
        self.assertEqual(json.loads(row["delivery_json"])["months"], 1)
        with patch.object(vps, "record", AsyncMock(side_effect=RuntimeError("lost transaction"))):
            with self.assertRaises(RuntimeError):
                await jobs.step(self.db, row)
        await jobs.step(self.db, row)
        row["delivery_json"] = self.db.execute.await_args.args[2]
        self.assertEqual(json.loads(row["delivery_json"])["months"], 2)
        with patch.object(jobs, "add_coins", AsyncMock()) as credit:
            _, code = await jobs.step(self.db, row)
            credit.assert_awaited_once_with(7, 308, reason="Возврат gft_test", conn=self.db)
        self.assertEqual(code, 402)
        self.assertEqual(charged, {"gft_test", "gft_test-2"})
        self.assertEqual(self.client.await_args_list[1], self.client.await_args_list[2])

    async def test_unconfirmed_renew_does_not_advance_month(self):
        row = dict(ROW, product="vps_renew", fields_json=json.dumps(dict(FIELDS, server_id=83)),
                   delivery_json='{"months":1}')
        self.db.fetchrow.return_value = SERVER
        for reply in ({}, {"completed": False, "ok": True}, {"status": "failed"},
                      {"ok": True, "accepted": False}, {"outcome_unknown": True}):
            self.client.return_value = reply
            await jobs.step(self.db, row)
            sql, _, _, state = self.db.fetchrow.await_args.args
            self.assertIn("needs_review", sql)
            self.assertEqual(json.loads(state)["months"], 1)
        self.db.execute.assert_not_awaited()

    async def test_renew_probe_and_final_get_do_not_charge_another_month(self):
        row = dict(ROW, product="vps_renew", fields_json=json.dumps(dict(FIELDS, server_id=83)),
                   delivery_json='{"months":2}')
        self.db.fetchrow.return_value = SERVER
        self.client.side_effect = [
            dict(ok=True, status_url="/api/reseller/v1/servers/83/renew/status"),
            dict(status="running"), dict(status="completed"),
            dict(server=dict(id=83, status="active", operation_status="completed"))]
        for months in (2, 2, 3):
            await jobs.step(self.db, row)
            row["delivery_json"] = self.db.execute.await_args.args[2]
            self.assertEqual(json.loads(row["delivery_json"])["months"], months)
        await jobs.step(self.db, row)
        self.assertIn("status='completed'", self.db.fetchrow.await_args.args[0])
        self.assertEqual([c.args[0] for c in self.client.await_args_list], ["POST", "GET", "GET", "GET"])

    async def test_http_refunded_and_unknown_do_not_leak_supplier_body(self):
        row = dict(ROW, delivery_json='{"server_id":83,"status_url":"/api/reseller/v1/servers/83"}')
        self.db.fetchrow.return_value = ROW
        response = Mock(status=200, headers={}, json=AsyncMock())
        session = MagicMock()
        session.request.return_value.__aenter__.return_value = response
        with patch.object(astravps, "ClientSession") as factory, patch.object(
                jobs, "client", astravps.AstraVPS()), patch.object(jobs, "add_coins", AsyncMock()) as credit:
            factory.return_value.__aenter__.return_value = session
            response.json.return_value = dict(ok=False, error="secret", outcome_unknown=True, refunded=True)
            await jobs.step(self.db, row)
            self.assertIn("needs_review", self.db.fetchrow.await_args.args[0])
            credit.assert_not_awaited()
            response.json.return_value = dict(ok=False, operation_status="refunded", error="secret")
            await jobs.step(self.db, row)
            credit.assert_awaited_once_with(7, 924, reason="Возврат gft_test", conn=self.db)
            self.assertNotIn("secret", str(self.db.fetchrow.await_args_list))

    async def test_provisioning_cannot_reveal_or_delete_before_fulfillment(self):
        self.db.fetchrow.return_value = dict(SERVER, status="provisioning")
        self.assertIsNone((await vps.api(7, "reveal", dict(server_id=83)))["password"])
        with self.assertRaises(ValueError):
            await vps.api(7, "delete", dict(server_id=83, confirm=True, no_refund=True))
        self.client.return_value = dict(server=dict(id=83, status="active", operation_status="running"))
        await jobs.step(self.db, dict(ROW, delivery_json='{"server_id":83}'))
        self.assertIn("g.status<>'completed'", self.db.fetchrow.await_args.args[0])
        self.assertNotIn("status='completed'", str(self.db.execute.await_args_list))

    async def test_link_replay_and_expired_claim(self):
        claim = datetime.now(timezone.utc)
        self.db.fetchval.side_effect = [None, "saved", claim, None, "saved"]
        with patch.object(shop, "_create_payment_url", AsyncMock(return_value="stale")) as create:
            for _ in range(2):
                self.assertEqual(await shop._vps_payment_link(self.db, "gft_test", 7, 900, "card", 24), "saved")
            create.assert_awaited_once()
        self.db.fetchval.side_effect = [1, None]
        with patch.object(common, "get_pool", AsyncMock(return_value=self.db)), patch.object(
                common, "add_coins", AsyncMock()) as credit:
            self.assertEqual(await common._web_pay_rollback("gft_test", 7, 24, link_claim=claim), 0)
            credit.assert_not_awaited()
            self.db.fetchrow.assert_not_awaited()

    async def test_recovered_renewal_shows_original_period_and_amount(self):
        self.db.fetchrow.return_value = dict(fk_order_id="gft_first", product="vps_renew", quantity=6,
                                            amount_rub=1500, status="pending", payment_method="sbp",
                                            checkout_url=None, price_rub=1848)
        with patch.object(shop, "_vps_payment_link", AsyncMock(return_value="https://example.org")) as link:
            result = await shop._existing_checkout(self.db, 7, uuid4(), recover=True)
        link.assert_awaited_once_with(self.db, "gft_first", 7, 1500, "sbp", 348)
        self.assertEqual((result["renewMonths"], result["price"], result["rest"]), (6, 1848, 1500))

    async def test_recover_refund_owner_notice_without_new_refund(self):
        row = dict(ROW, status="refunded", delivered_at=True, refund_json='{"coins":308,"code":402}')
        self.db.fetch = AsyncMock(side_effect=[[], [row]])
        with patch.object(jobs, "add_coins", AsyncMock()) as credit, patch.multiple(
                jobs.gifts, notify=AsyncMock(return_value=True), client_card=AsyncMock()):
            await jobs.poll(self.db)
            jobs.gifts.client_card.assert_not_awaited()
            self.assertIn("Пополни баланс Astra VPS", jobs.gifts.notify.await_args.args[1])
            credit.assert_not_awaited()
            self.client.assert_not_awaited()

    async def test_http_auth_uses_signed_owner_and_checks_date(self):
        verify = common._verify_tg_init_data
        secret = hmac.new(b"WebAppData", verify.__globals__["BOT_TOKEN"].encode(), hashlib.sha256).digest()

        def signed(date):
            payload = {"user": '{"id":7}'}
            if date is not None:
                payload["auth_date"] = str(date)
            dc = "\n".join(f"{k}={v}" for k, v in sorted(payload.items()))
            return urlencode(dict(payload, hash=hmac.new(secret, dc.encode(), hashlib.sha256).hexdigest()))

        now = int(time.time())
        req = Mock(path="/api/tg/vps/reveal", json=AsyncMock())
        self.db.fetchrow.return_value = SERVER
        with patch.object(common, "_web_access_denied", AsyncMock(return_value=("", ""))):
            for date in (None, "bad", 0, now + 600, now - 31*86400):
                req.json.return_value = dict(server_id=83, initData=signed(date))
                self.assertEqual((await shop.tg_api(req)).status, 403)
            self.db.fetchrow.assert_not_awaited()
            req.json.return_value = dict(server_id=83, initData=signed(now), uid=8)
            response = await shop.tg_api(req)
            self.assertEqual(json.loads(response.text)["password"], "hidden")
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(self.db.fetchrow.await_args.args[1:], (7, 83))
            with patch.object(shop, "settings", AsyncMock(return_value=dict(CFG, vpsOn="0"))):
                self.assertFalse(json.loads((await shop.tg_api(req)).text)["ok"])

    async def test_no_access_data_in_admin(self):
        self.db.fetch = AsyncMock(return_value=[{k: SERVER[k] for k in (
            "uid", "server_id", "location", "idx", "os", "status", "ip", "expires_at")}])
        self.client.return_value = dict(balance_rub=500)
        with patch.object(vps, "catalog", AsyncMock(return_value=DATA)):
            info = await vps.admin(dict(CFG, vpsThreshold="1000"))
        self.assertTrue(info["low"])
        self.assertNotIn("password", self.db.fetch.await_args.args[0])
        self.assertNotIn("hidden", json.dumps(info))
