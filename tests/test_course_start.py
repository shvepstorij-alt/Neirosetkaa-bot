"""30.11.2026: клиенты курса без слов «курс»/«бонус» получали «Александр ответит» или общий ответ."""
import unittest

from support_agent.course_sheets import course_email_turn, course_start_text, course_start_turn
from support_agent import hard_routes

POSITIVE = [
    'Александр здравствуйте.  В рамках обучения мне доступна бонусная подписка на ChatGPT и что бы ее сделать меня перенаправили к Вам',
    'Здравствуйте мне сказали вам написать, что бы подписку на кодекс оформить в рамках обучения на 1 месяц. Что мне нужно делать?',
    'Добрый день, куратор сказал написать вам насчёт подписки',
    'мне положен бесплатный месяц chatgpt',
    'здравствуйте, у меня вип тариф, мне доступна подписка',
    'Здравствуйте, я с курса, как получить подписку?',
    'На обучении сказали что вы оформите chatgpt',
    'я участник курса по нейросетям, мне нужна подписка',
    'нам на курсе сказали писать сюда за доступом к claude',
    'Здравствуйте! Мне доступна бонусная подписка',
]
NEGATIVE = [
    'сколько стоит cursor?', 'какой курс доллара у вас', 'хочу купить chatgpt plus', 'где мои бонусные монетки',
    'я не с курса, просто хочу подписку', 'хочу подписку в подарок другу', 'есть бесплатная подписка?',
    'нужен chatgpt для обучения детей', 'хочу пройти курс по нейросетям, какую подписку взять?',
]


class CourseStartTests(unittest.TestCase):
    def test_course_clients_are_recognised(self):
        for text in POSITIVE:
            self.assertEqual(course_start_turn(text, []), 'new', text)

    def test_other_clients_are_not(self):
        for text in NEGATIVE:
            self.assertEqual(course_start_turn(text, []), '', text)

    def test_email_goes_to_sheet_check_not_here(self):
        self.assertEqual(course_start_turn('в рамках обучения, почта a@b.ru', []), '')
        self.assertTrue(course_email_turn('в рамках обучения, почта a@b.ru', []))
        self.assertFalse(course_email_turn('нужен chatgpt для обучения, почта a@b.ru', []))

    def test_history_states(self):
        asked = [{'role': 'assistant', 'text': 'Пришлите, пожалуйста, почту, с которой вы зарегистрированы на курсе'}]
        self.assertEqual(course_start_turn(POSITIVE[0], asked), 'repeat')
        checked = [{'role': 'assistant', 'text': 'Проверил — по этой почте бонусная подписка на месяц положена 🎉'}]
        self.assertEqual(course_start_turn(POSITIVE[0], checked), '')
        owner = [{'role': 'owner', 'text': 'Здравствуйте, сейчас посмотрю'}]
        self.assertEqual(course_start_turn(POSITIVE[0], owner), '')

    def test_text(self):
        text = course_start_text(POSITIVE[1], 'new')
        self.assertIn('почту', text)
        self.assertIn('Codex', text)
        self.assertNotIn('Александр ответит', text)
        self.assertNotIn('Codex', course_start_text(POSITIVE[0], 'new'))

    def test_one_month_is_not_yearly(self):
        self.assertFalse(hard_routes._YEARLY.search('оформить в рамках обучения на 1 месяц'))
        self.assertTrue(hard_routes._YEARLY.search('можно сразу на 3 месяца?'))


if __name__ == '__main__':
    unittest.main()
