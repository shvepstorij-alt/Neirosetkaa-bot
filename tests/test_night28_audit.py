import inspect, unittest

import support_agent.service as service_mod
from support_agent import hard_routes
from support_agent.faq import usable_answer


def _ack(burst):
    cls = [c for _, c in inspect.getmembers(service_mod, inspect.isclass) if hasattr(c, '_owner_step_ack')][0]
    return cls._owner_step_ack(None, {'burst': burst})


class Night28AuditTests(unittest.TestCase):
    def test_step_problem_goes_to_model(self):
        for burst in ('на почте ничего нет', 'не приходит код', 'думаю пока', 'не получается'):
            self.assertIsNone(_ack(burst), burst)
        self.assertIsNotNone(_ack('вот код 123456'))
        self.assertIsNotNone(_ack('нет'))

    def test_gift_brand_is_not_other_service(self):
        from support_agent.payment_guide import render
        guide = render('', '', '', {'bot_navigation': {'status': 'available', 'username': 'neirosetkaa_bot', 'catalog_webapp': True}})
        out = hard_routes.apply({'reply': guide, 'handoff': False, 'evidence': {}}, {'burst': 'стим можете пополнить?', 'tariffs': []})
        self.assertIn('«Пополнить Steam»', out['reply'])  # 29.12.2026: отдельный раздел
        card = hard_routes.apply({'reply': guide, 'handoff': False, 'evidence': {}},
                                 {'burst': 'подарочная карта стим, как оплатить?', 'tariffs': []})
        self.assertIn('Гифт-карты', card['reply'])

    def test_new_topics_exist(self):
        for topic in ('course_bonus_other', 'waiting_owner', 'giveaway', 'generation_in_bot', 'codex_free',
                      'chatgpt_other_device', 'openrouter_how', 'renewal_what_to_send', 'claude_verified_check',
                      'claude_alternative', 'chinese_models', 'chatgpt_free_limit', 'chatgpt_block_risk', 'video_by_example'):
            self.assertTrue(usable_answer(topic), topic)

    def test_receipt_only_on_problem(self):
        from support_agent import turn_understanding as tu
        src = inspect.getsource(tu)
        self.assertNotIn('номер заказа из бота или FreeKassa и чек из банка', src)
        self.assertNotIn('Claude', usable_answer('renewal'))
        self.assertIn('одним текстовым файлом', usable_answer('plan_upgrade'))

    def test_promo_and_claude_max(self):
        from support_agent import clients
        src = inspect.getsource(clients)
        self.assertNotIn('только NAVSEX на 10%', src)
        self.assertNotIn('Claude Max и Ultra — со входом в аккаунт (почта и пароль)', src)


if __name__ == '__main__':
    unittest.main()


class Owner29AnswersTests(unittest.TestCase):
    def test_verification_not_guaranteed(self):
        for topic in ('guarantee', 'claude_verification', 'claude_buy', 'claude_kyc_service', 'claude_pro_pick'):
            text = usable_answer(topic) or ''
            self.assertNotIn('гарантируем прохождение', text, topic)
            self.assertNotIn('прохождение гарантируем', text, topic)
        self.assertIn('вернём деньги за верификацию', usable_answer('guarantee'))

    def test_new_owner_topics(self):
        for topic in ('claude_paid_consent', 'claude_kyc_failed', 'claude_appstore_not_ended',
                      'claude_suspended_new_account', 'codex_403', 'session_key_safety', 'payment_stars'):
            self.assertTrue(usable_answer(topic), topic)
        self.assertIn('FreeKassa', usable_answer('claude_appstore_not_ended'))
        self.assertIn('возврат', usable_answer('session_key_safety'))

    def test_facts_29_11(self):
        self.assertIn('Go', usable_answer('codex'))
        self.assertIn('3 месяцев', usable_answer('chatgpt_credits'))
        self.assertIn('почту и пароль', usable_answer('chatgpt_business'))
        self.assertIn('полной стоимости', usable_answer('plan_upgrade'))
        self.assertIn('App Store (регион США)', usable_answer('claude_max_login') or '')
        self.assertIn('вряд ли', usable_answer('claude_account_blocked'))

    def test_paid_notice_kyc_wording(self):
        from support_agent import paid_notice
        src = inspect.getsource(paid_notice)
        self.assertNotIn('прохождение гарантируем', src)
        self.assertNotIn('гарантируем прохождение', src)
