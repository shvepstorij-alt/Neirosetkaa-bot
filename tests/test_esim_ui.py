import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import InputMediaPhoto

os.environ.setdefault("BOT_TOKEN", "123:test")
with patch.dict("sys.modules", asyncpg=Mock(), anthropic=Mock()):
    import common
    import config
    import gift_esim as esim
    import gift_orders as orders
    import gift_shop as shop
    import handlers_esim as chat
    import handlers_shop
    import keyboards


@unittest.skipUnless(shutil.which("node"), "JavaScript smoke tests require Node.js")
class WebAppTests(unittest.TestCase):
    def run_js(self, filename, start, end, test):
        html = Path(__file__).resolve().parents[1].joinpath(filename).read_text("utf8")
        source = html[html.index(start):html.index(end, html.index(start))]
        script = 'const assert=require("node:assert/strict");\n(async()=>{\n' + source + '\n' + test + '\n})();'
        result = subprocess.run(["node", "-"], input=script, encoding="utf8", capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_admin_gift_settings_save_skips_unknown_field(self):
        self.run_js("admin_webapp.html", "async function giftSettings()", "/* Управление */", """
            const cfg={stars:'',premium:'',steam:'',esim:'10',esimOn:'0',esimMinMargin:'49',
                       esimVoiceOn:'1',esimNotifyOn:'1',esimPopular:'TR',futureField:'1'};
            let saved;
            const form={},fields={},box={querySelectorAll:()=>[],querySelector:k=>
                k==='form'?form:k==='form button'?{}:fields[k]||null};
            const document={getElementById:()=>box};
            const esc=String,adminPiece=()=>'',toast=()=>{};
            const api=async (path,body)=>{if(path.endsWith('save'))saved=body;return {ok:true,giftapi:cfg}};
            await giftSettings();
            const changes={stars:'3',premium:'5',steam:'7',esim:'12',esimOn:true,esimMinMargin:'60',
                           esimVoiceOn:false,esimNotifyOn:false,esimPopular:'TR,AE'};
            for(const [key,value] of Object.entries(changes)){
                assert.ok(box.innerHTML.includes('id="g-'+key+'"'));
                fields['#g-'+key]=typeof value==='boolean'?{type:'checkbox',checked:value}:{value};
            }
            await form.onsubmit({preventDefault(){}});
            assert.deepEqual(saved,{kind:'giftapi',...changes});
        """)

    def test_uuid_with_and_without_native_support(self):
        self.run_js("shop_webapp.html", "function uuid()", "function _api(", """
            const crypto={getRandomValues:b=>b.fill(255)};
            assert.equal(uuid(),'ffffffff-ffff-4fff-bfff-ffffffffffff');
            crypto.getRandomValues=b=>b.fill(0);
            assert.equal(uuid(),'00000000-0000-4000-8000-000000000000');
            crypto.randomUUID=()=>'native';
            assert.equal(uuid(),'native');
        """)

    def test_motion_fallback_without_has(self):
        html = Path(__file__).resolve().parents[1].joinpath("shop_webapp.html").read_text("utf8")
        css = html.split('<style id="nk-motion">')[1].split('</style>')[0]
        fallback = [rule for rule in css.split('}') if ':has(' not in rule]
        self.assertTrue(any('[data-nk-down]' in r and 'transform:var(--nk-press)' in r for r in fallback))
        self.assertTrue(any('.screen.active' in r and 'animation:nk-rise' in r for r in fallback))

    def test_esim_without_sales_keeps_card_and_installation(self):
        self.run_js("shop_webapp.html", "function openEsim(", "function openVps(", """
            const window={}, CATALOG={}, document={getElementById:()=>({querySelector:()=>({})})};
            const sim={id:3,can_renew:true,dest_name:'Ангола',status:'ended',iccid:'123456',qr:'png',
                       universal_link:'https://example.invalid'};
            const _h=String, _api=async(path,data)=>{
                assert.equal(data.voice,true);
                return {ok:true,esims:[sim],esim:sim};
            };
            let html,actions,code={};
            const giftPages=()=>({flag:()=>'',page:()=>{
                actions=[];
                return {live:()=>true,render:s=>html=s,tap:f=>actions.push(f),button:t=>t,
                        root:{querySelector:()=>code}};
            }});
            await openEsim('my');
            assert.ok(html.includes('Ангола')&&!html.includes('Купить')&&!html.includes('докупить'));
            await actions[0]();
            assert.ok(html.includes('Обновить')&&!html.includes('Докупить'));
            actions[1]();
            assert.ok(html.includes('Установить на этот iPhone'));
            assert.equal(code.src,'png');
        """)

    def test_topup_blocks_second_submission_and_resumes_existing(self):
        self.run_js("shop_webapp.html", "function payment(v,p,sim,reload)", "function invoice(r,reload)", """
            const submittingTopups=new Set();
            const actions=[],sim={id:3},offer={price:120,sku:'test'},box={isConnected:true,prepend(){},classList:{toggle(){}}};
            const giftPromo=()=>null,giftPromoPrice=(_,n)=>n,giftPromoBox=()=>null;
            const v={root:{querySelector:k=>k==='#es-confirm'?null:box},live:()=>true,
                     tap:f=>actions.push(f),render:()=>{}};
            let calls=0,finish,resumed;
            const api=()=>{calls++;return new Promise(resolve=>finish=resolve)};
            const window={_coins:0},uuid=()=> 'id',_loadCoins=f=>f(),rub=String,note=String;
            const invoice=r=>resumed=r;
            payment(v,offer,sim,()=>{});
            const first=actions[0]();
            payment(v,offer,sim,()=>{});
            await actions[2]();
            assert.equal(calls,1);
            finish({ok:true,existing:true,orderId:'first'});
            await first;
            assert.equal(resumed.orderId,'first');
            assert.equal(submittingTopups.size,0);
        """)


    def test_promo_rounds_like_server_and_stays_with_its_service(self):
        prices = list(range(1, 4000, 7))
        expected = [shop.promo_price(n, 10) for n in prices]
        self.run_js("shop_webapp.html", "function giftPromo(product)", "function giftPromoBox(", f"""
            globalThis.window={{_giftPromo:{{product:'stars',code:'NEWYEAR',percent:10}}}};
            assert.deepEqual({prices}.map(n=>giftPromoPrice('stars',n)),{expected});
            assert.equal(giftPromoPrice('steam',500),500);
        """)


class EsimScreens(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict("sys.modules", handlers_esim=chat, common=common, config=config,
                                     keyboards=keyboards, vpn_menu=Mock(webapp_payload=AsyncMock(return_value={}))))
        self.pool = AsyncMock()
        self.bot = AsyncMock()
        self.state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=7, user_id=7))
        self.message = Mock(chat=Mock(id=7), message_id=123, bot=self.bot, answer=AsyncMock(),
                            answer_photo=AsyncMock(return_value=Mock(message_id=123, photo=[Mock(file_id="cached")])))
        self.cb = Mock(bot=self.bot, from_user=Mock(id=7), message=self.message, answer=AsyncMock())
        cfg = {k: pair[1] for k, pair in shop.SETTINGS.items()}
        cfg["esimOn"] = "1"
        data = esim.parse_catalog(**json.loads(Path(__file__).with_name("fixtures").joinpath(
            "esim_catalog.json").read_text("utf8")))
        self.plan = esim.public_plan(esim.filter_days(data["TR"], "8-15")[0], cfg)
        self.enterContext(patch.multiple(shop, get_pool=AsyncMock(return_value=self.pool),
                                         settings=AsyncMock(return_value=cfg), get_setting=AsyncMock(return_value="1"),
                                         _esim_offer=AsyncMock(return_value=(esim.filter_days(data["TR"], "8-15")[0], None))))
        self.enterContext(patch.object(esim, "catalog", AsyncMock(return_value=data)))
        self.enterContext(patch.multiple(chat, _banner_id=None, get_pool=AsyncMock(return_value=self.pool),
                                         get_coins=AsyncMock(return_value=10), is_blocked=AsyncMock(return_value=False),
                                         fk_get_order=AsyncMock(return_value=dict(num=4821, status="pending", payment_method="sbp"))))
        self.enterContext(patch.multiple(orders, bot=self.bot, get_pool=AsyncMock(return_value=self.pool)))
        self.enterContext(patch.object(config, "WEBAPP_BASE_URL", "https://example.invalid"))
        self.card = dict(chat=7, msg=123)
        self.row = dict(user_id=7, fk_order_id="gft_test", product="esim", price_rub=self.plan["price"],
                        fields_json=json.dumps(dict(self.plan, card=self.card)), status="processing")

    def verify(self, args, *parts):
        caption = args["media"].caption if "media" in args else args["caption"]
        self.assertLessEqual(len(caption.encode("utf-16-le"))//2, 1024)
        for part in parts:
            self.assertIn(part, caption)
        self.buttons = [b for row in args["reply_markup"].inline_keyboard for b in row]
        for b in self.buttons:
            self.assertLessEqual(len((b.callback_data or "").encode()), 64)

    async def click(self, label, *parts):
        self.cb.data = next(b.callback_data for b in self.buttons if label in b.text)
        self.bot.edit_message_caption.reset_mock()
        await chat.esim_callback(self.cb, self.state)
        self.bot.edit_message_caption.assert_awaited_once()
        args = self.bot.edit_message_caption.call_args.kwargs
        self.assertEqual((args["chat_id"], args["message_id"]), (7, 123))
        self.verify(args, *parts)
        if any(b.url for b in self.buttons):
            self.assertEqual([b.text for b in self.buttons if b.callback_data], ["✕ Отменить счёт"])
        else:
            self.assertTrue(all(any(t in b.text for b in self.buttons) for t in ("Назад", "Отмена")))

    async def start(self):
        self.cb.data = "es:start"
        await chat.esim_callback(self.cb, self.state)
        self.verify(self.message.answer_photo.call_args.kwargs, "Шаг 1", "Куда едешь")
        self.assertEqual(chat._banner_id, "cached")

    async def confirm(self):
        await self.start()
        await self.click("Турция", "Шаг 2", "Турция", "На сколько дней")
        await self.click("8–15", "Шаг 3", "Турция", "8–15 дней", "Выбери тариф")
        await self.click("ГБ", "Шаг 4", "Турция", "ожидаем оплату", chat.money(self.plan["price"]))

    async def test_single_card_mixed_invoice_and_replay(self):
        await self.confirm()
        await self.click("подходит", "Добавить eSIM")
        await self.click("продолжить", "ожидаем оплату")
        result = dict(ok=True, orderId="gft_test", rest=self.plan["price"]-10, url="https://example.invalid/pay")
        with patch.object(shop, "checkout", AsyncMock(return_value=result)) as checkout:
            await self.click("Монетками", "заказ #4821", "ожидаем оплату")
            self.assertEqual(self.buttons[0].url, result["url"])
            await chat.esim_callback(self.cb, self.state)
            checkout.assert_awaited_once()
            request = checkout.call_args.args[1]
            self.assertEqual((request["method"], request["expCoins"], request["expPrice"]),
                             ("sbp", 10, self.plan["price"]))
            self.assertEqual(checkout.call_args.kwargs["card"], self.card)
        self.message.answer_photo.assert_awaited_once()
        self.message.answer.assert_not_called()
        self.bot.send_photo.assert_not_called()

    async def test_price_change_requires_new_confirmation(self):
        await self.confirm()
        data = await self.state.get_data()
        result = dict(ok=False, error="stale", price=500, msg="Цена обновилась.")
        with patch.object(shop, "checkout", AsyncMock(return_value=result)):
            await self.click("СБП", "500 ₽", "Цена обновилась")
            self.assertNotEqual(data["checkout_id"], (await self.state.get_data())["checkout_id"])

    async def test_paid_by_coins_never_edits_invoice_over_qr(self):
        chat.get_coins.return_value = self.plan["price"]
        await self.confirm()
        self.cb.data = next(b.callback_data for b in self.buttons if "Монетками" in b.text)
        self.bot.edit_message_caption.reset_mock()
        result = dict(ok=True, orderId="gft_test", paidByCoins=True, url=None)
        with patch.object(shop, "checkout", AsyncMock(return_value=result)) as checkout:
            await chat.esim_callback(self.cb, self.state)
            self.assertEqual(checkout.call_args.args[1]["method"], "coins")
        self.bot.edit_message_caption.assert_not_called()
        self.assertFalse(await self.state.get_data())

    async def test_cannot_cancel_paid_invoice(self):
        await self.confirm()
        result = dict(ok=True, orderId="gft_test", rest=self.plan["price"], url="https://example.invalid/pay")
        with patch.object(shop, "checkout", AsyncMock(return_value=result)):
            await self.click("СБП", "ожидаем оплату")
        self.cb.data = next(b.callback_data for b in self.buttons if "Отменить счёт" in b.text)
        chat.fk_get_order.return_value = dict(status="paid", user_id=7)
        self.bot.edit_message_caption.reset_mock()
        with patch.object(common, "_web_pay_rollback", AsyncMock()) as cancel:
            await chat.esim_callback(self.cb, self.state)
            cancel.assert_not_called()
        self.bot.edit_message_caption.assert_not_called()

    async def test_cancel_checks_provider_before_rollback(self):
        await self.confirm()
        result = dict(ok=True, orderId="gft_test", rest=100, url="https://example.invalid/pay")
        with patch.object(shop, "checkout", AsyncMock(return_value=result)):
            await self.click("СБП", "ожидаем оплату")
        self.cb.data = self.buttons[-1].callback_data
        pending = dict(status="pending", user_id=7, amount_rub=100, coins_spent=10)
        chat.fk_get_order.return_value = pending
        paid = dict(status="paid", amount=100)
        with patch.multiple(common, fk_check_order_status=AsyncMock(side_effect=[None, paid, {"status":"new"}]),
                            fk_credit_paid_order=AsyncMock(), _web_pay_rollback=AsyncMock()):
            await chat.esim_callback(self.cb, self.state)
            common.fk_credit_paid_order.assert_not_called()
            common._web_pay_rollback.assert_not_called()
            await chat.esim_callback(self.cb, self.state)
            common.fk_credit_paid_order.assert_awaited_once_with("gft_test", dict(user_id=7, credits=0, amount=100),
                                                                source="manual_check", checked=paid)
            common._web_pay_rollback.assert_not_called()
            chat.fk_get_order.side_effect = [pending, dict(status="cancelled")]
            await chat.esim_callback(self.cb, self.state)
            common._web_pay_rollback.assert_awaited_once_with("gft_test", 7, 10)
            self.assertFalse(await self.state.get_data())

    async def test_text_search_and_fallback_before_checkout(self):
        await self.start()
        query = Mock(bot=self.bot, text="Turkiye", from_user=Mock(id=7), chat=Mock(id=7), delete=AsyncMock())
        await chat.esim_search(query, self.state)
        query.delete.assert_awaited_once()
        self.verify(self.bot.edit_message_caption.call_args.kwargs, "Шаг 1")
        self.bot.edit_message_caption.side_effect = RuntimeError()
        self.bot.send_photo.return_value = Mock(message_id=456, photo=[])
        await self.click("Турция", "Шаг 2")
        self.assertEqual(self.bot.send_photo.call_args.kwargs["photo"], "cached")
        self.assertEqual((await self.state.get_data())["card"]["msg"], 456)

    async def test_destination_uses_first_data_network_before_best_filter(self):
        first = dict(esim.catalog.return_value["TR"][0], gb=1, days=7, networks=[{"network_name": "First"}],
                     connectivity="4G", country_count=1)
        better = dict(first, gb=2, networks=[{"network_name": "Second"}], connectivity="5G")
        esim.catalog.return_value["TR"] = [first, better]
        self.assertEqual(esim.best([first, better]), [better])
        caption, _ = await chat.screen(7, {}, "dest:TR")
        self.assertIn("First · 4G", caption)

    async def test_voice_switch_confirmation_and_delivery(self):
        plans = esim.catalog.return_value["TR"]
        voice = dict(plans[0], kind="voice", days=31, minutes=15, sms=50, sku="voice",
                     can_renew=False, extra_info="+33 without KYC")
        plans.append(voice)
        shop._esim_offer.return_value = (voice, None)
        await self.start()
        await self.click("Турция", "На сколько дней")
        await self.click("Интернет + звонки", "На сколько дней")
        await self.click("больше 30", "Выбери тариф")
        await self.click("15 мин", "15 мин", "50 SMS", "французский +33", "31 день")
        self.pool.fetchrow.return_value = dict(id=3, iccid="123456789", qr_code_text="test",
                                              details='{"kind":"voice","number":"+33123456789"}')
        fields = dict((await self.state.get_data())["plan"], card=self.card)
        with patch.object(esim, "qr_png", return_value=b"png"):
            await orders.complete(dict(self.row, status="completed", fields_json=json.dumps(fields)))
        self.verify(self.bot.edit_message_media.call_args.kwargs, "готова", "15 мин", "50 SMS", "+33123456789")

    async def test_paid_and_qr_edit_with_owner_links(self):
        await orders.paid_card(self.row)
        self.verify(self.bot.edit_message_caption.call_args.kwargs, "Турция", "Оплачено", "готовим eSIM", "СБП")
        sim = dict(id=3, iccid="000000000123456", qr_code_text="test",
                   universal_link="https://example.invalid/apple", android_universal_link="https://example.invalid/android")
        self.pool.fetchrow.return_value = sim
        with patch.object(esim, "qr_png", return_value=b"png") as png:
            await orders.complete(dict(self.row, status="completed"))
            png.assert_called_once_with("test")
        args = self.bot.edit_message_media.call_args.kwargs
        self.assertIsInstance(args["media"], InputMediaPhoto)
        self.assertEqual(args["message_id"], 123)
        self.verify(args, "Турция", "готова", "123456", "Роуминг данных")
        self.assertNotIn(sim["iccid"], args["media"].caption)
        self.assertEqual([b.url for b in self.buttons[:2]], [sim["universal_link"], sim["android_universal_link"]])
        self.assertEqual([b.callback_data for b in self.buttons[2:4]], ["es:manual:3", "es:usage:3"])
        self.assertIn("svc=esim&tab=my", self.buttons[-1].web_app.url)
        self.bot.send_photo.assert_not_called()

    async def test_revocation_replaces_qr_with_banner(self):
        await orders.client_card(dict(self.row, status="supplier_refunded"), "eSIM отменена", "Оформляем возврат")
        args = self.bot.edit_message_media.call_args.kwargs
        self.verify(args, "eSIM отменена")
        self.assertIsInstance(args["media"].media, chat.FSInputFile)
        self.assertFalse(any(b.url or b.callback_data for b in self.buttons))

    async def test_deleted_message_replaced_in_order(self):
        self.bot.edit_message_caption.side_effect = RuntimeError()
        self.bot.send_photo.return_value = Mock(message_id=987, photo=[])
        self.assertTrue(await orders.paid_card(self.row))
        sql, oid, uid, raw = self.pool.execute.call_args.args
        self.assertIn("jsonb_set", sql)
        self.assertEqual((oid, uid, json.loads(raw)), ("gft_test", 7, dict(chat=7, msg=987)))

    async def test_deleted_banner_replaced_with_qr(self):
        self.bot.edit_message_media.side_effect = RuntimeError()
        self.bot.send_photo.return_value = Mock(message_id=789)
        self.pool.fetchrow.return_value = dict(id=3, iccid="0000000123456", qr_code_text="test")
        with patch.object(esim, "qr_png", return_value=b"png"):
            await orders.complete(dict(self.row, status="completed"))
        args = self.bot.send_photo.call_args.kwargs
        self.assertEqual(args["photo"].data, b"png")
        self.verify(args, "готова", "123456")
        self.assertEqual(json.loads(self.pool.execute.call_args_list[0].args[3])["msg"], 789)

    async def test_manual_only_for_owner(self):
        self.cb.data = "es:manual:3"
        self.pool.fetchrow.return_value = dict(uid=8)
        await chat.esim_callback(self.cb, self.state)
        self.message.answer.assert_not_called()
        self.pool.fetchrow.return_value = dict(uid=7, smdp="example.invalid", matching_id="a&b")
        await chat.esim_callback(self.cb, self.state)
        self.assertIn("<code>a&amp;b</code>", self.message.answer.call_args.args[0])

    async def test_menu_and_catalog_feature_gate(self):
        self.enterContext(patch.dict(keyboards._GIFT_BTNS))
        self.enterContext(patch.object(keyboards, "WEBAPP_BASE_URL", "https://example.invalid"))
        self.enterContext(patch.object(handlers_shop, "gift_shop", shop))
        self.enterContext(patch.multiple(common, gift_shop=shop, _build_catalog_payload=Mock(side_effect=dict),
            _build_recs_payload=AsyncMock(return_value=[]), _shop_hidden_set=AsyncMock(return_value=set()),
            _shop_order_list=AsyncMock(return_value=[]), _get_bot_uname=AsyncMock(return_value="example"),
            _build_shop_categories=AsyncMock(return_value=[]), _shop_banners=AsyncMock(return_value=[]),
            get_setting=AsyncMock(return_value=""), _logo_html_for=AsyncMock(return_value="")))
        for on in (False, True):
            shop.get_setting.side_effect = lambda k, default: "1" if on and k.endswith(":esim") else default
            await shop.sync_menu()
            self.assertEqual("svc=esim" in str(keyboards.kb_main()), on)  # main menu opens the Mini App
            self.assertEqual(keyboards.UI_EMOJI_IDS["gift_esim"] in str(keyboards.kb_main()), on)  # owner's eSIM icon
            self.assertEqual(bool(keyboards.esim_profile_row()), on)
            # chat fallback for clients without Mini App
            self.assertEqual("es:start" in str((await handlers_shop._build_shop_menu())[1]), on)
            html = await common._inject_recs_build("<head></head>function openTelegramGift", "")
            self.assertEqual('"gift": "esim"' in html, on)
        with patch.object(keyboards, "WEBAPP_BASE_URL", ""):
            self.assertIn("es:menu", str(keyboards.kb_main()))  # no Mini App configured: chat card
