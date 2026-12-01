"""30.11.2026: «Хочу скачать чат джипити» получил каталог и шаги оплаты вместо ответа, как скачать приложение."""
import unittest

from support_agent import hard_routes
from support_agent.turn_understanding import install_only, validate, wants_catalog

BASE = {'intent': 'other', 'service_id': 'chatgpt', 'tariff_id': '', 'confidence': 'high', 'clarify_ids': [],
        'topic_changed': False, 'known_facts': [], 'missing_facts': [], 'questions': ['q'], 'vpn_advice': False,
        'payment_asked': True, 'owner_topic': 'none', 'conflict': 'none', 'owner_alignment': 'follows',
        'risk': 'instruct', 'reply': 'x', 'summary': 'x'}


class AppDownloadTests(unittest.TestCase):
    def test_install_only(self):
        for text in ('Хочу скачать чат джипити', 'как установить клод', 'где скачать приложение chatgpt'):
            self.assertTrue(install_only(text), text)
        for text in ('хочу купить chatgpt plus', 'сколько стоит подписка и как скачать приложение', 'хочу чат гпт'):
            self.assertFalse(install_only(text), text)

    def test_no_catalog_for_app_question(self):
        self.assertFalse(wants_catalog({'intent': 'other'}, {'burst': 'Хочу скачать чат джипити'}))
        self.assertTrue(wants_catalog({'intent': 'other'}, {'burst': 'хочу купить chatgpt'}))
        answer = {'reply': 'Подскажите, на какое устройство нужно приложение?', 'handoff': False, 'evidence': {}}
        self.assertFalse(hard_routes._price_detect('Хочу скачать чат джипити', {'tariffs': []}, answer))

    def test_topic_forced_to_app_download(self):
        context = {'burst': 'Здравствуйте\nХочу скачать чат джипити', 'tariffs': [], 'history': []}
        validated = validate(dict(BASE), context)
        self.assertEqual(validated['owner_topic'], 'app_download')
        self.assertFalse(validated['payment_asked'])

    def test_device_answer_continues(self):
        context = {'burst': 'андроид', 'tariffs': [], 'history': [],
                   'answers_to': 'Подскажите, пожалуйста, на какое устройство нужно приложение: iPhone, Android или компьютер (Windows, Mac)?'}
        self.assertEqual(validate(dict(BASE), context)['owner_topic'], 'app_download')


if __name__ == '__main__':
    unittest.main()


class AppDialogMemoryTests(unittest.TestCase):
    """01.12.2026: «Да» на «На айфон?» и «Нету» на вопрос о подписках App Store снова получали «на какое устройство?»."""

    def _ctx(self, history, burst):
        return {'burst': burst, 'tariffs': [], 'history': history + [{'role': 'client', 'text': burst}]}

    def test_device_remembered(self):
        from support_agent.turn_understanding import known_device
        self.assertEqual(known_device(self._ctx([{'role': 'client', 'text': 'Хочу скачать чат джипити'},
                                                 {'role': 'owner', 'text': 'Здравствуйте! На айфон?'}], 'Да')), 'iphone')
        self.assertEqual(known_device(self._ctx([{'role': 'client', 'text': 'Айфон'},
                                                 {'role': 'assistant', 'text': 'Есть ли активные подписки в App Store?'}], 'Нету')), 'iphone')
        self.assertEqual(known_device(self._ctx([{'role': 'client', 'text': 'скачать гпт'}], 'ок')), '')

    def test_no_subscriptions_gets_steps(self):
        from support_agent.faq import usable_answer
        from support_agent.turn_understanding import iphone_reply
        ctx = self._ctx([{'role': 'client', 'text': 'Айфон'}, {'role': 'assistant', 'text': usable_answer('app_download')}], 'Нету')
        self.assertEqual(validate(dict(BASE, payment_asked=False), ctx)['owner_topic'], 'app_download')
        text = iphone_reply(ctx, 'Нету')
        self.assertIn('Изменить страну или регион', text)
        self.assertNotIn('есть ли у вас сейчас активные подписки', text)
        self.assertNotIn('Android', text)
        self.assertIn('отмените', iphone_reply(ctx, 'да есть'))
