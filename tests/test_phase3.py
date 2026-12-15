"""Synthetic continuations, including the final delivery and owner notification paths."""
import time
import unittest
from unittest.mock import AsyncMock

from support_agent import course_sheets, turn_rules
from support_agent.repeat_guard import repair_lists, without_repeated_steps
from support_agent.service import Service
from support_agent.storage import Store
from support_agent.stress_suite import StressModel, _Shop
from support_agent.turn_understanding import validate


def result(text, draft, **extra):
    context = dict(burst=text, **extra)
    return turn_rules.clean({'reply': draft}, context)


def history(*messages):
    return [{'role': 'assistant', 'text': msg} for msg in messages]


def shop(state='manual_pending', **row):
    return {'orders': [dict(order='#12345', paid=True, state_code=state, **row)]}


class Cleanup(unittest.TestCase):
    def test_price_and_field_removal(self):
        reply = result('Есть проблема', 'Доступны тарифы:\n• A 700 ₽\n• B 900 ₽\n\n'
                       'Для проверки:\n1. Откройте профиль.\n2. Укажите номер заказа.\n\n'
                       '3. Проверьте дату.\n\nЕсть несколько вариантов:',
                       dialog_state={'collected': {'order_number': '#12345'}})['reply']
        self.assertEqual(reply, 'Для проверки:\n1. Откройте профиль.\n\n2. Проверьте дату.')
        self.assertEqual(repair_lists(reply), reply)

    def test_multiple_lists_and_prose(self):
        text = '2) Шаг.\n4) Шаг.\n\nНа телефоне:\n3. Откройте сайт.\n5. Войдите.\nСрок до 12.11.2026.'
        self.assertEqual(repair_lists(text), '1) Шаг.\n2) Шаг.\n\nНа телефоне:\n1. Откройте сайт.\n2. Войдите.\nСрок до 12.11.2026.')

    def test_request_in_first_paragraph_or_numbered_step(self):
        earlier = history('Пришлите скриншот.', '1. Откройте меню.', 'Укажите почту.')
        earlier.insert(2, {'role': 'client', 'text': 'Не помогло.'})
        reply = result('Что дальше?', 'Отправьте скрин. Напишите электронную почту.\n'
                       '1. Откройте меню.\n2. Проверьте дату.', history=earlier)['reply']
        self.assertEqual(reply, '1. Проверьте дату.')
        earlier += history('Проверим другой способ.')
        self.assertEqual(without_repeated_steps('Пришлите скриншот.', earlier), 'Пришлите скриншот.')
        self.assertEqual(without_repeated_steps('Откройте GPT.', history('Откройте VPN.')), 'Откройте GPT.')
        self.assertIn('пароль', without_repeated_steps('Пришлите почту и пароль.', earlier))

    def test_repeat_without_new_content(self):
        out = result('Не помогло', 'Войдите в свой аккаунт.', history=history('Зайдите в аккаунт.'))
        self.assertTrue(out['evidence']['owner_alert'])
        self.assertNotIn('Войдите', out['reply'])

    def test_screen_content_survives(self):
        for good in ('На этом скриншоте не видно даты.', 'Не вижу суммы на фото.',
                     'На фото профиль Free. Проверьте почту.', 'Откройте меню на снимке ещё раз.'):
            with self.subTest(good=good):
                out = result('Что видно?', good + ' Пришлите этот скриншот повторно.', previous_screens=['Профиль'])
                self.assertEqual(out['reply'], good)
        for bad in ('Не вижу ваших снимков.', 'Фото у меня не отображается.', 'Продублируйте скрин.'):
            self.assertIn('Снимок получил', result('Вот', bad, images=1)['reply'])

    def test_conditional_request_for_a_different_screen(self):
        draft = 'На снимке видна ошибка. Если появится другая, пришлите её скриншот.'
        self.assertEqual(result('Почему?', draft, has_screenshot=True)['reply'], draft)


class Routing(unittest.TestCase):
    def test_bonus_requires_client_intent(self):
        text = 'После курса хочу купить подписку ChatGPT.'
        self.assertFalse(course_sheets.course_start_turn(text, []))
        self.assertFalse(course_sheets.course_email_turn(text + ' [email скрыт]', []))
        ctx = dict(burst=text, history=history('У вас есть бонус с курса?'))
        self.assertEqual(validate({'owner_topic': 'course_bonus_start'}, ctx)['owner_topic'], 'none')
        reply = result(text, 'Проверим бонус с курса. Пришлите почту регистрации на курсе. Откройте каталог.')['reply']
        self.assertEqual(reply, 'Откройте каталог.')
        self.assertTrue(course_sheets.course_start_turn('Мне положена бонусная подписка с курса', []))

    def test_login_is_not_a_tariff_question(self):
        for text in ('Как привязать Codex к моему профилю?', 'Как войти в Кодекс через ChatGPT?'):
            reply = result(text, 'Купите Plus и оплатите.')['reply']
            self.assertIn('Sign in with ChatGPT', reply)
            self.assertNotRegex(reply, 'Plus|оплат')
        self.assertIn('Plus', turn_rules.direct({'burst': 'Входит ли Codex в Go?'})['reply'])

    def test_refund(self):
        out = result('Хочу оформить возврат.', 'Вернём деньги.')
        self.assertTrue(out['evidence']['owner_alert'])
        self.assertRegex(out['reply'], '^Передаю.*Александру')
        self.assertIn('номер заказа', out['reply'])
        self.assertIn('не подошло', out['reply'])
        known = result('Прошу возврат', 'Одобрено.', dialog_state={'collected': {'order_number': '#12345'}})
        self.assertNotRegex(known['reply'], 'номер заказа|одобр')
        self.assertIn('причин', known['reply'])
        self.assertIn('поступление', result('Сервис вернул средства на карту.', 'Оплачено.')['reply'])

    def test_status_requires_matching_order_and_state(self):
        for draft in ('Заказ #12345 уже в работе.', 'Запрос на подтверждение 2FA обновлён.',
                      'Проверка началась пять минут назад.', 'Заказ #12346 оплачен.', 'Подписка активирована.'):
            with self.subTest(draft=draft):
                out = result('Что происходит?', draft, client_orders=shop())
                self.assertTrue(out['evidence']['owner_alert'])
                self.assertNotEqual(out['reply'], draft)
        draft = 'Активация уже запущена.'
        self.assertEqual(result('Статус #12345?', draft, client_orders=shop('in_progress'))['reply'], draft)
        self.assertEqual(result('Что с #12345?', draft, outage=True)['reply'], turn_rules.OUTAGE)

    def test_expired_confirmation_needs_a_new_request(self):
        out = result('Могу снова подтвердить.', 'Код отправлен.', history=history('Старый код уже истёк.'))
        self.assertIn('новый запрос', out['reply'])
        self.assertTrue(out['evidence']['owner_alert'])

    def test_manual_steps_by_product(self):
        for service, plan, need in [('ChatGPT', 'Pro 5×', 'одним файлом'), ('HeyGen', 'Creator', 'ссылку'),
                                    ('Higgsfield', 'Pro', 'ссылку'), ('ElevenLabs', 'Starter', 'ссылку')]:
            with self.subTest(service=service):
                out = result('Оплатил, что дальше?', 'Нажмите «Активировать подписку».', has_screenshot=True,
                             client_orders=shop(service=service, plan=plan))
                self.assertIn(need, out['reply'])
                self.assertNotIn('Активировать подписку', out['reply'])


class Notifications(unittest.IsolatedAsyncioTestCase):
    async def test_news_alert_success_and_failure(self):
        store = Store(':memory:', batch_seconds=0)
        self.addCleanup(store.db.close)
        store.switch('auto')
        store.connection('biz', True, True)
        service = Service(store, None, StressModel(), _Shop([]), owner=1, allowed={1, 50, 51}, auto_for_all=True)
        for uid, error in [(50, None), (51, RuntimeError())]:
            service.owner_message = AsyncMock(side_effect=error)
            store.ingest('biz', uid, 1, 'client', 'Есть ли новости?', {}, time.time())
            answer = await service.generate(store.claim(time.time()+1))
            service.owner_message.assert_awaited_once()
            self.assertIn('Извините', answer['reply'])
            self.assertEqual('Напомнил' in answer['reply'], error is None)
            self.assertEqual(answer['handoff'], error is not None)
