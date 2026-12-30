"""«Вопросы и ответы» VPS и eSIM: чат, Mini App и помощник говорят одно и то же (30.12.2026)."""
import os
import unittest
from html import escape
from unittest.mock import AsyncMock, Mock, patch

os.environ.setdefault("BOT_TOKEN", "123:test")
with patch.dict("sys.modules", asyncpg=Mock(), anthropic=Mock()):
    import common  # noqa: F401
    import handlers_esim as esim_chat
    import handlers_vps as vps_chat
    import service_faq

from support_agent.faq import load_faq, usable_answer
from support_agent.turn_understanding import relevant_faq


class FaqTexts(unittest.TestCase):
    def test_every_answer_fits_a_photo_caption(self):
        for q, a in service_faq.VPS + service_faq.ESIM:
            self.assertLess(len(escape(q)) + len(escape(a)) + 20, 1024, q)
            self.assertLessEqual(len(q), 48, q)

    def test_bot_and_assistant_state_the_same_facts(self):
        vps = " ".join(a for _, a in service_faq.VPS)
        esim = " ".join(a for _, a in service_faq.ESIM)
        for topic, text, facts in (
                ("vps_backups", vps, ("7", "основном диске", "Копии и восстановление", "не сообщает")),
                ("vps_locations", vps, ("Швейцария, Швеция и Чехия", "Нидерландах")),
                ("vps_limits", vps, ("25, 465", "торренты", "DDoS нет")),
                ("vps_software", vps, ("2 vCPU, 4 ГБ RAM и 30 ГБ", "SNI")),
                ("vps_expiry", vps, ("за 3 дня и за сутки",)),
                ("esim_calls", esim, ("+33", "до 31 дня")),
                ("esim_when", esim, ("с первого подключения",)),
                ("esim_share", esim, ("обещать её не можем",))):
            for fact in facts:
                self.assertIn(fact, text, topic)
                self.assertIn(fact, usable_answer(topic), topic)

    def test_password_change_is_never_advised_without_the_warning(self):
        for row in load_faq()["topics"]:
            if row["id"].startswith("vps_") and "мен" in row["answer"] and "парол" in row["answer"].lower():
                self.assertRegex(row["answer"], r"(?i)стира|сотр", row["id"])

    def test_client_words_bring_the_right_topic_to_the_model(self):
        faq = load_faq()["topics"]
        for burst, topic in (
                ("Сколько дней хранятся копии?", "vps_backups"),
                ("Можно ли самостоятельно восстановить сервер", "vps_backups"),
                ("Платное ли восстановление сервера", "vps_backups"),
                ("Хранятся ли копии отдельно от основного сервера", "vps_backups"),
                ("забыл пароль от сервера vps", "vps_password"),
                ("есть ли защита от ddos на vps", "vps_limits"),
                ("сервер в швейцарии реально там стоит?", "vps_locations"),
                ("что будет с данными, если срок сервера закончится", "vps_expiry"),
                ("можно раздавать интернет с esim на ноутбук", "esim_share"),
                ("можно купить esim заранее, срок не сгорит?", "esim_when"),
                ("безлимитная esim скорость снижается?", "esim_unlimited"),
                ("как докупить трафик esim", "esim_topup")):
            self.assertIn(topic, [r["id"] for r in relevant_faq(faq, {"burst": burst})], burst)


class BenchFindings(unittest.TestCase):
    """Первый /bench по новым темам, 30.12.2026."""
    VPS = {"shop_services": {"vps": {"status": "available", "locations": [
        {"name": "Швейцария", "plans": [{"cpu": 1, "ram_gb": 1, "disk_gb": 10, "price_rub": 308}]}]}}}

    def test_where_the_server_stands_is_not_a_price_question(self):
        from support_agent.shop_services import vps_price
        fact = usable_answer("vps_locations")
        for burst in ("сервер в швейцарии реально стоит в швейцарии?", "vps в швейцарии где стоит?"):
            self.assertEqual(vps_price(fact, dict(self.VPS, burst=burst)), fact, burst)
        for burst in ("vps в швейцарии сколько стоит?", "сколько стоит в швейцарии vps", "vps швейцария цена"):
            self.assertIn("308 ₽", vps_price("Есть.", dict(self.VPS, burst=burst)), burst)

    def test_copies_question_always_names_the_deletion(self):
        from support_agent.completeness import complete
        ask = {"burst": "хранятся ли копии отдельно от основного сервера?"}
        reply = complete({"reply": "Где лежат копии сервера, поставщик не сообщает.", "handoff": False}, ask)["reply"]
        self.assertIn("удаляются и его копии", reply)
        self.assertNotIn("удаляются", complete({"reply": "До 7 копий.", "handoff": False}, {"burst": "сколько копий сервера?"})["reply"])


class EsimChatFaq(unittest.IsolatedAsyncioTestCase):
    async def test_list_and_answer(self):
        text, rows = await esim_chat.screen(1, {}, "faq")
        self.assertEqual(rows[0][0], (service_faq.ESIM[0][0], "faq:0"))
        self.assertEqual(rows[-1][0][1], "home")
        text, rows = await esim_chat.screen(1, {}, "faq:3")
        self.assertIn(escape(service_faq.ESIM[3][1]), text)
        self.assertEqual(rows[0][0][1], "faq")


class VpsChatFaq(unittest.IsolatedAsyncioTestCase):
    async def test_open_list_then_answer(self):
        data = {}
        state = Mock(get_data=AsyncMock(side_effect=lambda: dict(data)), set_state=AsyncMock(),
                     set_data=AsyncMock(side_effect=lambda d: (data.clear(), data.update(d))))
        cb = Mock(data="vp:home")
        cb.from_user.id, cb.message.message_id = 7, 5
        shown = []

        async def section(message, name, text, markup, edit):
            shown.append((text, markup))
            return Mock(message_id=5)

        def press(title):
            cb.data = next(b.callback_data for row in shown[-1][1].inline_keyboard for b in row if b.text == title)

        with patch.object(vps_chat, "show_section", section), patch.object(vps_chat, "bind", AsyncMock()):
            await vps_chat.screen(cb, state)
            press("❓ Вопросы и ответы")
            await vps_chat.screen(cb, state)
            question, answer = service_faq.VPS[2]
            press(question)
            await vps_chat.screen(cb, state)
            self.assertIn(escape(answer), shown[-1][0])
            press("‹ Все вопросы")
            await vps_chat.screen(cb, state)
            self.assertIn("Выбери вопрос", shown[-1][0])


if __name__ == "__main__":
    unittest.main()
