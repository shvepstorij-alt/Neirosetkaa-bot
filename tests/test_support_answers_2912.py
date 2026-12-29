"""29.12.2026: ошибки помощника, найденные замером из 97 вопросов по каждому сервису и тарифу."""
import unittest

from support_agent import shop_services as services
from support_agent.catalog_prices import guard
from support_agent.hard_routes import _asked_rows, _unknown_names, apply
from support_agent.service_guide import for_context

ROWS = [dict(service_id=s, service=n, plan=p, price=c) for s, n, p, c in (
    ('chatgpt', 'ChatGPT', 'Plus', 1990), ('chatgpt', 'ChatGPT', 'Pro 5x', 10990),
    ('suno', 'Suno', 'Pro', 1290), ('suno', 'Suno', 'Premier', 3290), ('suno', 'Suno', 'Pro на 1 год', 10690),
    ('suno', 'Suno', 'Pro на год', 10690), ('suno', 'Suno', 'Premier на год', 26990),
    ('gta_6', 'GTA 6', 'Standard Турция', 7000), ('gta_6', 'GTA 6', 'Ultimate Турция', 9000), ('gta_6', 'GTA 6', 'Ultimate США', 11000),
    ('teora', 'TEORA', '19 EUR', 2500), ('teora', 'TEORA', '49 EUR', 6000))]


def run(burst, reply='Черновик модели с ответом по существу вопроса клиента.', history=()):
    return apply({'reply': reply, 'evidence': {}}, {'burst': burst, 'tariffs': ROWS, 'history': list(history)})


class FeatureQuestions(unittest.TestCase):
    def test_amount_question_is_not_a_price_question(self):
        for text in ('сколько кредитов в suno pro', 'сколько песен в suno pro?', 'чем suno pro отличается от premier'):
            self.assertNotIn('₽', run(text)['reply'], text)

    def test_price_question_still_gets_prices(self):
        for text in ('сколько стоит suno pro', 'сколько стоят тарифы suno'):
            self.assertIn('1290 ₽', run(text)['reply'], text)


class Yearly(unittest.TestCase):
    def test_named_plan_once(self):
        reply = run('сколько стоит suno pro на год')['reply']
        self.assertEqual(reply.count('10690'), 1)
        self.assertNotIn('26990', reply)

    def test_services_with_yearly_plans(self):
        reply = run('на какие сервисы есть годовая подписка?')['reply']
        self.assertIn('Suno', reply)
        self.assertNotIn('ChatGPT', reply)

    def test_other_sections_and_features_are_left_alone(self):
        for text in ('vps на год сколько', 'suno на год, кредиты сгорают?'):
            self.assertNotIn('yearly_plan', run(text)['evidence'].get('hard_routes', []), text)


class NewItems(unittest.TestCase):
    def test_games_and_packs(self):
        self.assertEqual([r['price'] for r in _asked_rows('gta 6 турция ultimate цена', {'tariffs': ROWS})], [9000])
        self.assertEqual([r['price'] for r in _asked_rows('teora на 19 евро', {'tariffs': ROWS})], [2500])
        self.assertEqual(len(_asked_rows('гта 6 есть? сколько стоит', {'tariffs': ROWS})), 3)


class Situations(unittest.TestCase):
    def test_not_arrived(self):
        for text, word in (('купил звезды, прошло 20 минут, не пришли', '@username'), ('premium оформляли у вас, не появился', '@username'),
                           ('пополнил стим, деньги не пришли', 'логин')):
            answer = run(text)
            self.assertIn(word, answer['reply'], text)
            self.assertTrue(answer['evidence'].get('owner_alert'), text)

    def test_other_premium_is_not_telegram(self):
        self.assertIsNone(services.trouble('оплатил ютуб премиум, не появился'))
        self.assertIsNone(services.trouble('хочу купить звёзды'))

    def test_wrong_steam_login(self):
        reply = run('ошибся логином стим, деньги ушли не туда, верните')['reply']
        self.assertIn('номер заказа', reply)
        self.assertNotRegex(reply, r'(?i)верн[её]м')

    def test_my_esim(self):
        self.assertIn('«Мои eSIM»', run('где мои есим посмотреть')['reply'])

    def test_doubt_is_not_a_complaint(self):
        self.assertIn('гарантия', run('а это не мошенники?')['reply'])
        self.assertNotIn('Понимаю осторожность', run('вы мошенники, верните деньги')['reply'])

    def test_russian_number_and_regeneration(self):
        self.assertIn('+33', run('есим с российским номером есть?')['reply'])
        reply = run('в боте фото сгенерировалось криво, можно бесплатно переделать?')['reply']
        self.assertIn('списывает кредиты', reply)
        self.assertIsNone(services.trouble('как сгенерировать фото'))

    def test_steam_wallet_country(self):
        self.assertTrue(run('у меня стим казахстан, как пополнить?')['reply'].startswith('Да, такой аккаунт подойдёт'))
        self.assertIsNone(services.trouble('как пополнить стим'))

    def test_model_versions_from_the_guide(self):
        from support_agent.service import Service
        svc = Service.__new__(Service)
        context = {'official_research': {'status': 'unavailable', 'products': ['ChatGPT']},
                   'service_guide': {'services': {'chatgpt': {'plans': {'Plus': 'GPT-7.7 Test и Codex'}}}}}
        self.assertIn('GPT-7.7', svc._models_answer_checked({'reply': 'В Plus есть GPT-7.7 Test.', 'handoff': False}, context)['reply'])
        self.assertNotIn('GPT-9.9', svc._models_answer_checked({'reply': 'В Plus есть GPT-9.9.', 'handoff': False}, context)['reply'])

    def test_cases_from_real_dialogues(self):
        rows = [dict(service_id='claude', service='Claude', plan='Pro', price=2090), dict(service_id='claude', service='Claude', plan='Pro + KYC верификация', price=5990)]
        week = apply({'reply': 'На неделю можно на новый аккаунт.', 'evidence': {}}, {'burst': 'Подписка на клоуд сколько стоит сейчас и есть ли на неделю?', 'tariffs': rows})
        self.assertIn('На неделю тарифа сейчас нет', week['reply'])
        self.assertIn('2090', week['reply'])
        self.assertNotIn('5990', week['reply'])
        gmail = run('да есть, оплатил заказ #7918', 'Какой адрес дать новой почте outlook.com и какой пароль?',
                    [{'role': 'owner', 'text': 'Подскажите, у вас есть почта gmail.com?'}])
        self.assertIn('новая почта не нужна', gmail['reply'])
        other = run('нет, только яндекс', 'Какой адрес дать новой почте outlook.com?', [{'role': 'owner', 'text': 'у вас есть почта gmail.com?'}])
        self.assertIn('outlook.com', other['reply'])
        grok = run('Жду, а то сегодня grok нужен', 'Вместо Grok и SuperGrok рекомендую Cursor.', [{'role': 'client', 'text': 'оплатил продление'}])
        self.assertTrue(grok['evidence'].get('owner_alert'))
        token = 'Откройте chatgpt.com/api/auth/session и пришлите текст.'
        asked = [{'role': 'owner', 'text': 'Можете зарегистрироваться на сайте, и далее оформим тариф'}]
        self.assertIn('Каталог', run('Зарегистрировалась', token, asked)['reply'])
        paid = [{'role': 'client', 'text': 'оплатила заказ'}, *asked]
        self.assertIn('session', run('Зарегистрировалась', token, paid)['reply'])
        self.assertIn('Cursor', run('хочу grok', 'Вместо Grok и SuperGrok рекомендую Cursor.')['reply'])

    def test_short_fact_is_an_answer(self):
        from support_agent.turn_understanding import short_fact
        self.assertTrue(short_fact('сколько слайдов можно в gamma plus', 'В Gamma Plus — до 100 слайдов за один запрос.'))
        self.assertTrue(short_fact('а на годовом фрипике кредиты сгорают?', 'Нет, в течение года кредиты не обнуляются.'))
        self.assertFalse(short_fact('сколько слайдов можно в gamma plus', 'Точное число уточню у Александра.'))
        self.assertTrue(short_fact('какая версия midjourney сейчас', 'Сейчас в Midjourney по умолчанию стоит версия V9.'))
        self.assertTrue(short_fact('сколько кредитов в manus max', '40 000 в месяц.'))
        self.assertTrue(short_fact('есть ли api в gamma pro', 'Да, в Gamma Pro есть доступ к API.'))
        self.assertFalse(short_fact('какая версия midjourney сейчас', 'Какая версия вас интересует: V8 или V9?'))
        self.assertFalse(short_fact('привет', 'Здравствуйте, чем могу помочь вам сегодня'))

    def test_autopay_and_vps_price(self):
        self.assertIn('Автосписаний', run('деньги сами потом не спишутся?', 'Подскажите, пожалуйста, о какой подписке или покупке речь?')['reply'])
        data = {'vps': {'status': 'available', 'locations': [{'name': '🇵🇱 Польша', 'plans': [
            {'cpu': 1, 'ram_gb': 1, 'disk_gb': 10, 'price_rub': 308}, {'cpu': 2, 'ram_gb': 4, 'disk_gb': 60, 'price_rub': 939}]}]}}
        ask = lambda burst, reply: services.vps_price(reply, {'burst': burst, 'shop_services': data})
        one = ask('vps на полгода польша 4 гб сколько будет?', 'Да, серверы VPS есть.')
        self.assertIn('939 ₽', one)
        self.assertNotIn('308', one)
        both = ask('есим для грузии и сервер в польше сколько вместе?', 'eSIM для Грузии от 224 ₽.\n\nЦену VPS уточнит Александр.')
        self.assertTrue(both.startswith('eSIM') and '308 ₽' in both and 'уточнит' not in both)
        self.assertEqual(ask('vps в польше сколько?', 'От 939 ₽.'), 'От 939 ₽.')
        self.assertEqual(ask('vps сколько?', 'Какая страна?'), 'Какая страна?')

    def test_session_key_only_after_payment(self):
        draft = 'Подписку Claude активирует Александр. Нужен sessionKey вашего аккаунта Claude: установите Cookie-Editor.'
        before = run('Мне Клод надо оплатить', draft)['reply']
        self.assertNotIn('sessionKey', before)
        self.assertIn('гарантии на Claude нет', before)
        self.assertIn('sessionKey', run('Клод оплатил, как оформить дальше?', draft)['reply'])
        self.assertIn('sessionKey', run('что дальше, как оформить?', draft, [{'role': 'client', 'text': 'оплатил клод'}])['reply'])

    def test_esim_and_server_together(self):
        plans = [{'gb': 1.0, 'days': 7, 'price_rub': 224, 'minutes': 0}, {'gb': 3.0, 'days': 7, 'price_rub': 356, 'minutes': 0},
                 {'gb': 1.0, 'days': 3, 'price_rub': 150, 'minutes': 0}]
        data = {'esim': {'status': 'available', 'directions': [{'code': 'GE', 'name': 'Грузия', 'plans': plans}]},
                'vps': {'status': 'available', 'locations': [{'name': '🇳🇱 Нидерланды', 'plans': [{'cpu': 1, 'ram_gb': 1, 'disk_gb': 10, 'price_rub': 308}]}]}}
        reply = apply({'reply': 'Уточните сервис?', 'evidence': {}}, {'burst': 'есим для грузии на неделю и сервер в нидерландах сколько вместе?',
                                                                    'shop_services': data, 'tariffs': []})['reply']
        self.assertIn('1 ГБ — 224 ₽', reply)
        self.assertIn('308 ₽', reply)
        self.assertNotIn('150', reply)

    def test_game_region_editions_platform(self):
        rows = [{'service': 'GTA 6', 'service_id': 'gta', 'plan': p, 'price': n} for p, n in (
            ('GTA 6 - Турция, Standard', 8390), ('GTA 6 - Турция, Ultimate', 10390), ('GTA 6 - США, Standard', 7790))]
        def ask(text):
            return apply({'reply': 'Уточните тариф?', 'evidence': {}}, {'burst': text, 'tariffs': rows, 'shop_services': {}})['reply']
        turkey = ask('у меня псн турция, какую гта 6 брать?')
        self.assertIn('Турция, Standard', turkey)
        self.assertNotIn('₽', turkey)
        self.assertIn('Турция, Standard — 8390 ₽', ask('гта 6 турция сколько стоит'))
        self.assertNotIn('США', turkey)
        self.assertIn('регионом вашего аккаунта', turkey)
        self.assertNotIn('Standard — 8390', ask('gta 6 турция ultimate цена'))
        self.assertIn('дополнительные материалы', ask('чем ultimate отличается от standard в гта 6'))
        self.assertIn('На ПК', ask('гта 6 на пк есть?'))

    def test_app_hosting_is_not_a_server(self):
        from support_agent.shop_services import right_way_to_pay
        reply = 'Cursor Premium — 3090 ₽: хостинг приложений.\n\nОплатить можно в боте @neirosetkaa_bot: в «Каталоге» выберите нужную подписку, по СБП.'
        self.assertNotIn('VPS', right_way_to_pay(reply, 'тарифы cursor'))

    def test_number_code_did_not_come(self):
        reply = apply({'reply': 'Российские номера не проходят.', 'evidence': {}},
                      {'burst': 'код из смс не пришел на виртуальный номер', 'tariffs': [], 'shop_services': {}})['reply']
        self.assertIn('Код не пришёл', reply)
        self.assertNotIn('Российские', reply)

    def test_plain_words_are_not_services(self):
        for text in ('зарегался, оплатить хочу', 'я живу в Австралии, как мне оплатить?'):
            self.assertEqual(_unknown_names(text), [], text)
        self.assertEqual(_unknown_names('можно оплатить подписку grammarly'), ['grammarly'])


class Numbers(unittest.TestCase):
    def test_api_credits_are_not_a_price(self):
        for text in ('Claude Max 20x: $200 API-кредитов в месяц.',):
            self.assertIn('$200', str(guard({'reply': text, 'evidence': {}}, {'tariffs': ROWS, 'burst': 'что входит'})['reply']))


    def test_catalogue_euro_and_foreign_sentence(self):
        rows = [dict(service_id='teora', service='TEORA', plan='19€', price=2090)]
        good = guard({'reply': 'TEORA на 19 евро — 2090 ₽.', 'evidence': {}}, {'tariffs': rows, 'burst': 'сколько стоит teora на 19 евро'})
        self.assertIn('2090', good['reply'])
        kept = guard({'reply': 'Мы оформляем подписку через свой сервис. На сайте тариф $20.', 'evidence': {}}, {'tariffs': ROWS, 'burst': 'How is that possible'})
        self.assertEqual(kept['reply'], 'Мы оформляем подписку через свой сервис.')
        bad = guard({'reply': 'Подписка стоит $20.', 'evidence': {}}, {'tariffs': ROWS, 'burst': 'сколько стоит?'})
        self.assertNotIn('$20', bad['reply'])

    def test_dotted_name_finds_its_guide(self):
        from support_agent.turn_understanding import _service_guide
        self.assertIn('zai', _service_guide('сколько кредитов в z.ai lite на 5 часов')['services'])


class LiveGuide(unittest.TestCase):
    def test_live_description_wins(self):
        facts = {'catalog': [dict(service_key='suno', service='Suno', plan='Pro', description='7 777 кредитов в месяц, 20 песен в день')]}
        self.assertIn('7 777', str(for_context(facts)['services']['suno']))


if __name__ == '__main__':
    unittest.main()
