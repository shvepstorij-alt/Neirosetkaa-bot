"""01.12.2026: помощник склеивал темы («слетела» + «перезайдите») и уходил в «Александр ответит» на простой вопрос."""
import unittest

from support_agent.handoff import handoff_text
from support_agent.rescue import answer_instead_of_stop
from support_agent.turn_understanding import conversation_focus, validate

BASE = {'intent': 'other', 'service_id': 'chatgpt', 'tariff_id': '', 'confidence': 'high', 'clarify_ids': [],
        'topic_changed': False, 'known_facts': [], 'missing_facts': [], 'questions': ['q'], 'vpn_advice': False,
        'payment_asked': False, 'owner_topic': 'none', 'conflict': 'none', 'owner_alignment': 'follows',
        'risk': 'instruct', 'reply': 'x', 'summary': 'x'}
TARIFFS = [{'id': 'chatgpt|Go', 'service_id': 'chatgpt', 'service': 'ChatGPT', 'plan': 'Go', 'price': 990},
           {'id': 'chatgpt|Plus', 'service_id': 'chatgpt', 'service': 'ChatGPT', 'plan': 'Plus', 'price': 1990}]


def topic(burst, picked):
    return validate(dict(BASE, owner_topic=picked), {'burst': burst, 'tariffs': [], 'history': []})['owner_topic']


class MergeTopicsTests(unittest.TestCase):
    def test_relogged_is_not_early_drop(self):
        for picked in ('subscription_ended_early', 'still_free_after_activation', 'none'):
            self.assertEqual(topic('Вышла из аккаунта зашла все равно подписки нет', picked), 'not_showing_after_relogin')

    def test_real_early_drop_stays(self):
        self.assertEqual(topic('подписка слетела, была плюс а теперь free', 'subscription_ended_early'), 'subscription_ended_early')
        self.assertEqual(topic('подписка слетела, была плюс а теперь free', 'still_free_after_activation'), 'subscription_ended_early')
        self.assertEqual(topic('активировала а подписки нет', 'subscription_ended_early'), 'still_free_after_activation')

    def test_playbook_skips_relogin_advice_when_done(self):
        from support_agent.playbook import finalize
        reply = 'Понял. Пришлите, пожалуйста, скриншот раздела оплаты и номер заказа.'
        ctx = {'burst': 'Вышла из аккаунта зашла все равно подписки нет', 'history': [], 'tariffs': []}
        out = finalize({'reply': reply, 'handoff': False, 'evidence': {}}, {'situation': 'has_sub_not_showing'}, ctx)
        self.assertNotIn('10–15 минут', out['reply'])
        ctx2 = {'burst': 'активировала а подписки нет', 'history': [], 'tariffs': []}
        out2 = finalize({'reply': 'Сейчас посмотрим.', 'handoff': False, 'evidence': {}}, {'situation': 'has_sub_not_showing'}, ctx2)
        self.assertIn('10–15 минут', out2['reply'])

    def test_old_owner_message_is_not_current_step(self):
        window = [{'role': 'owner', 'text': 'Пришлите почту и пароль', 'at': 1000.0},
                  {'role': 'client', 'text': 'сколько стоит gpt плюс', 'at': 1000.0 + 3 * 86400}]
        self.assertEqual(conversation_focus(window, '', {})['who'], '')
        window[1]['at'] = 1000.0 + 600
        self.assertEqual(conversation_focus(window, '', {})['who'], 'Александр')

    def test_rescue_answers_price_and_how(self):
        burst = 'Здравствуйте, подскажите сколько стоит gpt плюс, и как у вас проходит его подключение'
        held = {'reply': handoff_text(), 'handoff': True, 'evidence': {}}
        out = answer_instead_of_stop(held, {}, {'burst': burst, 'tariffs': TARIFFS, 'history': [], 'hints': [{'service_id': 'chatgpt'}]})
        self.assertFalse(out['handoff'])
        self.assertIn('1990', out['reply'])
        self.assertIn('Активировать подписку', out['reply'])


if __name__ == '__main__':
    unittest.main()
