"""Synthetic support conversations. No external services or client data."""
import asyncio
import datetime as dt
import time
import json
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch

from support_agent import course_sheets, paid_notice, privacy, receipts, turn_rules
from support_agent.auto_policy import owner_gate
from support_agent.clients import OpenAI
from support_agent.conversation_style import INTRO_PLAIN, decorate_reply
from support_agent.faq import usable_answer
from support_agent.owner_ui import settings_menu, draft_rows
from support_agent.payment_guide import kind_for, load_guide
from support_agent.service import Service, present_outgoing
from support_agent.storage import Store
from support_agent.stress_suite import _Shop, StressModel, shop_catalog_from_config
from support_agent.turn_understanding import catalog_index


class Telegram:
    def __init__(self):
        self.calls = []
        self.files = {}

    async def call(self, method, **params):
        self.calls.append((method,params))
        if method == 'getBusinessConnection':
            return {'id': 'biz', 'user': {'id': 1}, 'is_enabled': True, 'rights': {'can_reply': True}}
        return {'message_id': 10 * len(self.calls) + 2}

    async def download(self, file_id):
        return self.files[file_id]

    def messages(self, uid):
        return [v['text'] for k,v in self.calls if k=='sendMessage' and v.get('chat_id')==uid]


class SupportPhaseOne(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = Store(':memory:',batch_seconds=0)
        self.addCleanup(self.store.db.close)
        self.tg = Telegram()
        self.ai = StressModel()
        self.ai.understand_turn = AsyncMock(wraps=self.ai.understand_turn)
        self.shop = _Shop(shop_catalog_from_config())
        self.service = Service(self.store,self.tg,self.ai,self.shop,owner=1,allowed={1,50,51},
                               daily_limit=500,auto_for_all=True)
        self.service.owner_interval = 0
        self.store.switch('auto')
        self.store.connection('biz',True,True)
        self.mid = 0
        course_sheets._MEMORY.clear()

    async def ingest(self,text,uid=50,owner=False,**extra):
        self.mid += 100
        msg = {'chat': {'type':'private','id':uid},'business_connection_id':'biz',
               'from':{'id':1 if owner else uid},'date':time.time(),'message_id':self.mid,
               'text':text,**extra}
        await self.service.ingest({'business_message':msg})
        return self.store.db.execute("SELECT id FROM chats WHERE uid=?",(uid,)).fetchone()[0]

    async def ask(self,text,uid=50,**extra):
        await self.ingest(text,uid,**extra)
        job = self.store.claim(time.time()+1)
        self.assertIsNotNone(job)
        return await self.service.generate(job)

    async def test_01_final_sale(self):
        for text in ('Подписка уже активирована, можно вернуть деньги?', 'Claude прислал ссылку для верификации, возможен возврат?'):
            self.assertIn('возврата нет',(await self.ask(text))['reply'])

    async def test_02_immediate_block(self):
        reply = await self.ask('Меня заблокировали сразу после верификации Claude, что с деньгами?')
        self.assertIn('сумму подтверждает Александр',reply['reply'])
        self.assertNotIn('₽',reply['reply'])
        self.assertTrue(self.tg.messages(1))

    async def test_03_grok(self):
        self.assertIn('Cursor',(await self.ask('Есть ли у вас SuperGrok?'))['reply'])

    async def test_04_go_and_credits(self):
        self.assertIn('только в ChatGPT Plus',(await self.ask('В Go входит Codex?'))['reply'])
        answer = await self.ask('Кредиты ChatGPT и монетки — это одно и то же?',51)
        self.assertIn('лимит',answer['reply'])
        self.assertIn('Монетки',answer['reply'])

    async def test_05_pause(self):
        cid = await self.ingest('Добрый вечер, проверяю',owner=True)
        self.assertAlmostEqual(self.store.chat(cid)['manual_pause_until']-time.time(),600,delta=2)
        await self.ingest('Спасибо, жду')
        self.assertIsNone(self.store.claim(time.time()+599))

    async def test_06_disable(self):
        cid = await self.ingest('Сколько стоит Plus?')
        self.assertIn('chat:off:1',str(draft_rows({'id':3},cid,True,False)))
        await self.service.command('/offchat '+str(cid))
        await self.ingest('Мне ещё нужен Cursor')
        await self.service.work_once()
        self.assertFalse(self.tg.messages(50))

    async def test_07_only_one_answer(self):
        cid = await self.ingest('Не спамь ботом, дай оператора!')
        await self.service.work_once()
        self.assertEqual(self.tg.messages(50),[turn_rules.HUMAN])
        self.assertTrue(self.tg.messages(1))
        await self.ingest('Эй, вы здесь?')
        self.assertIsNone(self.store.claim(time.time()+900))
        await self.ingest('Я здесь, слушаю',owner=True)
        self.assertFalse(self.store.chat(cid)['waiting_owner'])
        self.assertTrue(self.store.manual_pause_blocks(cid,time.time()))
        self.assertTrue(turn_rules.human_requested('Да сколько можно издеваться!'))

    async def test_08_outage(self):
        self.assertIn('outage:on',str(settings_menu(self.service)))
        await self.service.command('outage:on')
        self.shop.order_facts = AsyncMock()
        answer = await self.ask('Где активация заказа #4850? Дайте скидку')
        self.assertIn('в течение часа',answer['reply'])
        self.assertNotIn('NAVSEX',answer['reply'])
        self.shop.order_facts.assert_not_called()
        self.ai.understand_turn.assert_not_called()
        await self.service.command('outage:off')
        self.assertEqual(self.store.get('activation_outage'),'0')

    async def test_09_manual_catalog(self):
        for row in catalog_index(self.shop.catalog and {'catalog':self.shop.catalog}):
            kind = kind_for(row['service_id'],row['plan'],[],row['service'])
            self.assertIn(kind,load_guide()['modes'])
            self.assertNotEqual(kind,'shop',row)
            if kind!='chatgpt_auto':
                step = paid_notice.next_step(row,[row])[1]
                self.assertTrue(step,row)
                self.assertNotIn('нажмите «Активировать',step)
        self.assertIn('почту и пароль',(await self.ask('Уже оплатил Suno, как теперь оформить?'))['reply'])
        self.shop.order_facts = AsyncMock(return_value={'orders_status':'available','orders':[
            {'status':'paid','num':810,'service_key':'heygen','plan_name':'Creator','activation_status':'manual_pending'}]})
        self.assertIn('ссылку',(await self.ask('Оплатил заказ #810',51))['reply'])

    async def test_10_no_plaintext_in_storage_or_model(self):
        value = 'DemoOnly42!'
        await self.ingest('demo@example.org пароль: '+value)
        await self.service.work_once()
        self.assertTrue(any(value in msg for msg in self.tg.messages(1)))
        self.assertIn(turn_rules.RECEIVED,self.tg.messages(50)[0])
        self.ai.understand_turn.assert_not_called()
        backup = '\n'.join(self.store.db.iterdump())
        self.assertIn('[клиент прислал пароль/код/токен]',backup)
        self.assertNotIn(value,backup)
        self.assertNotIn('demo@example.org',backup)

    async def test_11_existing_verification_offer(self):
        text = usable_answer('claude_kyc_service')
        self.assertIn('проходим мы за вас',text)
        self.assertNotIn('гарантируем',text.lower())
        self.assertNotIn('верификац',(await self.ask('Хочу посмотреть Cursor вместо Grok'))['reply'])

    async def test_12_voice(self):
        api = OpenAI(None,'fake','fake','gpt-4o-transcribe')
        api.request = AsyncMock(return_value={'text':'Grok','logprobs':[{'logprob':-4}]})
        self.service.ai = api
        self.tg.files['voice'] = b'OggSdata'
        out = await self.ask('',voice={'file_id':'voice','duration':5})
        self.assertEqual(out['reply'],turn_rules.UNCLEAR)
        form = api.request.call_args.kwargs['data']
        fields = {part[0]['name']:part[2] for part in form._fields}
        self.assertEqual(fields['language'],'ru')
        self.assertIn('FreeKassa',fields['prompt'])

    def order(self):
        return {'num':888,'status':'paid','amount_rub':1490,'paid_at':'2026-12-10T20:10:00+03:00',
                'service_key':'suno','plan_name':'Pro','activation_status':'manual_pending'}

    async def test_13_real_pdf_and_photo_mismatch(self):
        import pymupdf
        with pymupdf.open() as doc:
            doc.new_page().insert_text((50,60),'Date 10.12.2026\nTotal 1 490.00\nPurpose: Order #888')
            self.tg.files['pdf'] = doc.tobytes()
        self.shop.order_facts = AsyncMock(return_value={'orders_status':'available','orders':[self.order()]})
        answer = await self.ask('Вот банковский чек',document={'mime_type':'application/pdf','file_id':'pdf'})
        self.assertIn('Вижу оплату 1490',answer['reply'])
        self.assertIn('почту и пароль',answer['reply'])
        self.shop.order_facts.assert_awaited_once_with(50,{'untyped':'888'})
        self.ai.understand_turn.assert_not_called()
        answer = await receipts.check_photo(self.service,{'chat':1,'uid':50},[{'kind':'photo','file_id':'abc'}],
            {'image_text':'Чек 10.12.2026\nСумма 1491 ₽\nНазначение: заказ #888'},{'burst':'Мой чек'})
        self.assertNotIn('Вижу оплату',answer['reply'])
        self.assertTrue(any(m=='sendPhoto' for m,_ in self.tg.calls))

    def test_unpaid_order_keeps_receipt_request(self):
        ctx = {'burst': 'Не проходит оплата'}
        for reply in ('Заказ #123 не оплачен. Если деньги списались, пришлите чек.',
                      'Оплату пока не вижу. Пришлите, пожалуйста, чек.'):
            self.assertIn('чек', turn_rules.clean({'reply': reply}, ctx)['reply'])
        paid = turn_rules.clean({'reply': 'Вижу оплату по заказу #123. Пришлите чек.'}, ctx)['reply']
        self.assertNotIn('чек', paid)

    def test_14_list_only_on_request(self):
        answer = {'reply':'Помогу.\n\n• Plus 1490 ₽\n• Go 990 ₽'}
        for text in ('Оплатил, где заказ?', 'Хочу бонус с курса', 'Нужен ChatGPT', 'WOW сколько стоит?'):
            self.assertNotIn('₽',turn_rules.clean(answer,{'burst':text})['reply'])
        self.assertIn('₽',turn_rules.clean(answer,{'burst':'Какие цены у ChatGPT?'})['reply'])
        cards = {'reply':'Есть номиналы:\n5 USD: 450 ₽\n10 USD: 900 ₽'}
        self.assertEqual(turn_rules.clean(cards,{'burst':'Пополнить iCloud США'})['reply'].count('₽'),1)
        self.assertEqual(turn_rules.clean(cards,{'burst':'Какие номиналы?'})['reply'].count('₽'),2)

    async def test_15_promo(self):
        answer = await self.ask('Можно скидку на оплату?')
        self.assertIn('NAVSEX',answer['reply'])
        self.assertIn('10%',answer['reply'])
        self.assertNotIn('CHATIK10',answer['reply'])
        self.assertNotIn('NAVSEX',turn_rules.clean(answer,{'burst':'Спасибо!'})['reply'])

    async def test_16_daily(self):
        cid = await self.ingest('Доброе утро')
        now = dt.datetime(2026,12,11,8,tzinfo=dt.timezone.utc).timestamp()
        self.store.mark_introduced(cid,now)
        self.assertTrue(self.store.introduced(cid,now+900))
        self.assertFalse(self.store.introduced(cid,now+86400))
        body = INTRO_PLAIN+'\n\nЯ ИИ-помощник Александра. Помогу!'
        self.assertEqual(decorate_reply(body).count('ИИ-помощник'),1)
        self.assertNotIn('ИИ-помощник',decorate_reply(body,introduced=True))

    async def test_17_off_catalog(self):
        out = await self.ask('Можно оплатить WOW через Battle.net?')
        for word in ('Александру','ссылку','данные аккаунта'):
            self.assertIn(word,out['reply'])
        self.assertTrue(self.tg.messages(1))

    async def test_18_another_course(self):
        with patch.object(course_sheets,'check',new=AsyncMock(side_effect=[
                {'status':'eligible','sheet_name':name} for name in ('first','second','second')])):
            await self.ask('Бонус с курса, моя почта demo@example.org')
            reply = await self.ask('А положен второй бонус с другого курса?')
            self.assertIn('доступен второй бонус',reply['reply'])
            self.assertIn('прежнюю запись',(await self.ask('Ещё один бонус с курса?'))['reply'])
        self.assertIn('замены и возврата нет',(await self.ask('Бонус Claude, верификация не прошла. Дадите замену?',51))['reply'])

    async def test_19_apple(self):
        self.shop.appstore = {'status':'available','regions':[{'name':'США','denoms':[
            {'nominal':str(n)+' USD','price_rub':n*110} for n in (10,20,25)]}]}
        answer = await self.ask('Пополнить iCloud США на 17 USD')
        self.assertIn('20 USD за 2200',answer['reply'])
        self.assertIn('Погасить',answer['reply'])
        info = await self.ask('Как сменить регион Apple ID?',51)
        for term in ('баланса','подписок','Семейный доступ'):
            self.assertIn(term,info['reply'])

    async def test_20_large_qr(self):
        self.shop.extra = [{'service_key':'other','service':'Другой сервис','plan':'100 USD','catalog_price_rub':9990}]
        answer = await self.ask('QR на 45 000 ₽ не проходит')
        for term in ('СБП','9 990','Другой сервис','Александра'):
            self.assertIn(term,answer['reply'])

    async def test_b1_parallel_facts(self):
        await self.ingest('Какие сейчас модели?',50)
        await self.ingest('И у меня какие модели?',51)
        async def attach(context):
            context['official_research']={'status':'checked','model':'GPT-5' if 'сейчас' in context['burst'] else 'GPT-6'}
            await asyncio.sleep(0)
        self.service._attach_official_research = attach
        jobs=[self.store.claim(time.time()+1) for _ in range(2)]
        await asyncio.gather(*(self.service.generate(job) for job in jobs))
        for job,label in zip(jobs,['GPT-5','GPT-6']):
            text=present_outgoing({'reply':'GPT-5 доступна. GPT-6 доступна.'},introduced=True,facts=job['_facts'])[0]['reply']
            self.assertEqual(text,label+' доступна.')

    def test_b2_price_and_otp(self):
        for amount in (1490,5990):
            self.assertFalse(privacy.sensitive(f'Нужен пароль для тарифа за {amount} ₽?'))
            self.assertTrue(privacy.sensitive(f'код {amount}'))
            self.assertIsNone(owner_gate({'reply':f'Plus стоит {amount} ₽. Понадобится токен.'}))
        self.assertIsNotNone(owner_gate({'reply':'Пароль: DemoOnly42!'}))

    async def test_b3_superseded_job(self):
        await self.ingest('Помогите с оплатой')
        job = self.store.claim(time.time()+1)
        await self.ingest('Уже разобрался')
        self.service._generate_legacy = AsyncMock()
        self.assertIsNone(await self.service.generate(job))
        self.service._generate_legacy.assert_not_called()

    def test_b4_mutually_exclusive(self):
        reply = 'Вижу оплату. Пришлите чек.\n\nПовторять не нужно. Нажмите «Активировать».\n\nСпасибо!\n\nСпасибо!'
        out = turn_rules.clean({'reply':reply,'evidence':{'verified_payment':True}},{'burst':'Оплатил, как быть?'})['reply']
        self.assertNotIn('Пришлите',out)
        self.assertNotIn('Нажмите',out)
        self.assertEqual(out.count('Спасибо'),1)

    def test_b5_collected(self):
        ctx = {'burst':'Ну как?', 'history':[{'role':'client','text':'заказ №5231'}],
               'dialog_state':{'collected':{'email':True}}}
        out = turn_rules.clean({'reply':'Пришлите номер заказа. Напишите почту. Нужен скриншот.'},ctx)['reply']
        self.assertEqual(out,'Нужен скриншот.')

    def test_b6_public_wording(self):
        text = 'В переданном мне списке есть chatgpt_12a32.\n«Каталог» → сервис → тариф'
        out = turn_rules.clean({'reply':text},{'burst':'Где найти Plus?'})['reply']
        for term in ('переданном мне','_12a32','→ сервис'):
            self.assertNotIn(term,out)

    def test_catalog_descriptions_have_modes(self):
        path = Path(__file__).resolve().parents[1] / 'catalog_descriptions.json'
        names = json.loads(path.read_text(encoding='utf-8'))['services']
        for key in names:
            with self.subTest(service=key):
                kind, step = paid_notice.step_for_order({'service_key': key, 'plan_name': 'Pro'}, [])
                self.assertNotEqual(kind, 'shop')
                self.assertIn(kind, load_guide()['modes'])
                self.assertTrue(step.strip())
                self.assertNotIn('Активировать подписку', step)

    async def test_second_bonus_from_two_distinct_spreadsheets(self):
        sheets = [{'sheet_url': 'https://docs.google.com/spreadsheets/d/'+key+'/edit', 'eligible': True}
                  for key in ('demo_a','demo_b')]
        body = json.dumps({'matches': sheets})
        with patch.object(course_sheets, 'configured', return_value=True), \
                patch.object(course_sheets, '_fetch', AsyncMock(return_value=(200, body))):
            reply = await self.ask('Учусь на двух курсах. Можно второй бонус? demo@example.org')
        self.assertIn('доступен второй бонус',reply['reply'])
        self.assertEqual(len(course_sheets.checked_sheets(self.store,1)),2)

    async def test_private_file_and_code(self):
        await self.ingest('', document={'mime_type':'text/plain','file_id':'sample','file_name':'private-token.txt'})
        await self.ingest('Код: 650237')
        await self.service.work_once()
        self.assertIn(turn_rules.RECEIVED,self.tg.messages(50)[0])
        self.assertTrue(any(m=='sendDocument' and v.get('protect_content') for m,v in self.tg.calls))
        self.assertTrue(any('650237' in msg for msg in self.tg.messages(1)))
        self.ai.understand_turn.assert_not_called()
        backup = '\n'.join(self.store.db.iterdump())
        self.assertNotIn('650237',backup)
        self.assertNotIn('private-token',backup)

    def test_receipt_requires_unambiguous_fields(self):
        for purpose in ('', 'заказ #887', 'Заказ #888, заказ #887', 'Другая подписка'):
            fields = receipts.extract('Сумма 1490 ₽\n10.12.2026\nНазначение: '+purpose)
            self.assertFalse(receipts.matches(self.order(),fields))
        self.assertFalse(receipts.matches(self.order(),receipts.extract('Сумма 1490 ₽\n11.12.2026\nЗаказ #888')))

    def test_payment_alone_does_not_imply_activation(self):
        reply = turn_rules.clean({'reply':'Активация уже началась.',
                                  'evidence':{'payment_case':True,'verified_payment':True}},
                                 {'burst':'Статус заказа?'})
        self.assertNotIn('началась',reply['reply'])
        self.assertTrue(reply['evidence']['owner_alert'])
