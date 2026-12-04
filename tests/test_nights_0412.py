"""04.12.2026: исправления по ночным разборам 26.11–03.12."""
import unittest

from support_agent import hard_routes
from support_agent.course_sheets import ELIGIBLE, course_start_turn
from support_agent.media_batch import SAFE_RECEIPTS, FILE_RECEIVED, DATA_RECEIVED_SHORT
from support_agent.playbook import _FEATURE_Q, _LIST_ASKED
from support_agent.turn_understanding import wants_catalog


class Nights0412Tests(unittest.TestCase):
    def test_receipts_do_not_forbid_resending(self):
        for text in (FILE_RECEIVED, DATA_RECEIVED_SHORT):
            self.assertNotIn('Повторно ничего', text)
            self.assertIn(text, SAFE_RECEIPTS)

    def test_plan_question_is_not_price_list(self):
        for text in ('Сколько фото и видео можно делать на тарифе Plus?', 'Pro5 можно на 5 человек?'):
            self.assertTrue(_FEATURE_Q.search(text) and not _LIST_ASKED.search(text), text)
            self.assertFalse(wants_catalog({'intent': 'other'}, {'burst': text}), text)
        self.assertTrue(wants_catalog({'intent': 'other'}, {'burst': 'хочу купить chatgpt plus'}))

    def test_model_conflict_needs_anger_or_repeat(self):
        held = {'reply': 'x', 'evidence': {'conflict_hold': True}}
        self.assertFalse(hard_routes._conflict_detect('Порекомендуйте VPN', {'history': []}, held))
        self.assertTrue(hard_routes._conflict_detect('сколько можно ждать???', {'history': []}, held))
        hist = {'history': [{'role': 'client', 'text': 'где заказ'}, {'role': 'assistant', 'text': 'Уточните'},
                            {'role': 'client', 'text': 'где заказ'}]}
        self.assertTrue(hard_routes._conflict_detect('где заказ', hist, held))

    def test_refund_with_known_order(self):
        out = hard_routes._refund_act({'reply': '', 'evidence': {}}, 'Нужен возврат средств',
                                      {'history': [{'role': 'client', 'text': 'Заказ #11415'}]})
        self.assertEqual(out['reply'], hard_routes.REFUND_TAKEN)

    def test_existing_business_is_not_a_sale(self):
        self.assertFalse(hard_routes._business_detect('у нас уже подключён бизнес чатгпт, как сменить главный аккаунт',
                                                      {}, {'reply': ''}))

    def test_course(self):
        self.assertIn('почту и пароль', ELIGIBLE)
        self.assertIn('бесплатный тариф', ELIGIBLE)
        self.assertEqual(course_start_turn('в рамках обучения мне доступна подписка',
                                           [{'role': 'client', 'text': 'моя почта [email скрыт]'}]), '')


if __name__ == '__main__':
    unittest.main()


class Owner0412AnswersTests(unittest.TestCase):
    def test_new_owner_answers(self):
        from support_agent.faq import usable_answer
        self.assertIn('каждом продлении', usable_answer('claude_verified_renewal'))
        self.assertIn('Применить', usable_answer('coins_not_applied'))
        self.assertIn('outlook.com', usable_answer('claude_change_email'))
        self.assertIn('не генерирует', usable_answer('chatgpt_video'))
        self.assertIn('криптовалют', usable_answer('payment_stars'))
