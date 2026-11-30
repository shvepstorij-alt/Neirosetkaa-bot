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
