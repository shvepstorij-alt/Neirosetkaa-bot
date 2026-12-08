"""VPN-подборка (08.12.2026): каталог, правки владельца, ссылки в тексте, счётчик."""
import asyncio
import json
import os
import re
import unittest
from unittest import mock

os.environ.setdefault("BOT_TOKEN", "123:test")
os.environ.setdefault("WEBAPP_BASE_URL", "https://bot.example")

import vpn_menu as vm  # noqa: E402


class _Conn:
    def __init__(self, log):
        self.log = log

    async def execute(self, sql, *args):
        self.log.append((sql.strip().split()[0], sql, args))

    async def fetch(self, sql, *args):
        return []


class _Acq:
    def __init__(self, log):
        self.c = _Conn(log)

    async def __aenter__(self):
        return self.c

    async def __aexit__(self, *a):
        return False


class _Pool:
    def __init__(self):
        self.log = []

    def acquire(self):
        return _Acq(self.log)


class _Req:
    def __init__(self, body=None, match=None, query=None):
        self._body = body or {}
        self.match_info = match or {}
        self.query = query or {}

    async def json(self):
        return self._body


_LOOP = asyncio.new_event_loop()


def run(coro):
    return _LOOP.run_until_complete(coro)


class VpnTests(unittest.TestCase):
    def setUp(self):
        self.settings = {}
        self.pool = _Pool()

        async def get_setting(k, d=""):
            return self.settings.get(k, d)

        async def set_setting(k, v):
            self.settings[k] = v

        async def get_pool():
            return self.pool

        self.patches = [
            mock.patch.object(vm, "get_setting", get_setting),
            mock.patch.object(vm, "set_setting", set_setting),
            mock.patch.object(vm, "get_pool", get_pool),
            mock.patch.object(vm, "WEBAPP_BASE_URL", "https://bot.example"),
            mock.patch.object(vm, "_verify_tg_init_data", lambda s: int(s) if s.isdigit() else None),
        ]
        for p in self.patches:
            p.start()
        vm._ddl_ready = False

    def tearDown(self):
        for p in self.patches:
            p.stop()

    # ── каталог ──
    def test_catalog_files_and_links(self):
        cat = vm.catalog()
        self.assertEqual(len(cat["services"]), 5)
        for s in cat["services"]:
            for lid in re.findall(r"\{link:([^|}]+)\|", s["card_html"]):
                self.assertIn(lid, cat["links"], f"{s['slug']}: нет ссылки {lid}")
            for p in s["platforms"].values():
                for ph in p.get("photos") or []:
                    self.assertTrue(os.path.isfile(os.path.join(vm._DIR, ph["image"])), ph["image"])
        self.assertIn("{uid}", cat["links"]["trustzone_main"])
        self.assertTrue(cat["links"]["adguardvpn_main"].startswith("https://adguard-vpn.com"))

    def test_seed_from_catalog(self):
        items = run(vm.services())
        self.assertEqual([s["slug"] for s in items],
                         ["blancvpn", "durevvpn", "trustzone", "adguardvpn", "amneziavpn"])
        self.assertTrue(all(s["on"] for s in items))
        saved = json.loads(self.settings["vpn_list"])
        self.assertEqual(len({v["id"] for v in saved}), 5)

    def test_legacy_entries_migrate(self):
        self.settings["vpn_list"] = json.dumps([
            {"id": 7, "name": "Blanc VPN", "url": "https://old", "desc": "старое", "on": False},
            {"id": 9, "name": "Мой VPN", "url": "https://mine", "desc": "свой", "promo": "X", "on": True},
        ])
        items = run(vm.services())
        blanc = next(s for s in items if s["slug"] == "blancvpn")
        self.assertEqual(blanc["id"], 7)                 # счётчик старых переходов сохранён
        self.assertFalse(blanc["on"])
        self.assertIn("getblancvpn", blanc["url"])       # ссылка из каталога
        mine = next(s for s in items if s["id"] == 9)
        self.assertTrue(mine["custom"])
        self.assertEqual(mine["short"], "свой")
        self.assertIn("{link:id9_main|", mine["card_html"])
        self.assertEqual(len(items), 6)

    # ── бот ──
    def test_card_links_tracked(self):
        s = run(vm.service("adguardvpn"))
        txt = vm.render_card(s, 555)
        self.assertNotIn("{link:", txt)
        self.assertIn(f'href="https://bot.example/vpn/{s["id"]}/555/', txt)
        self.assertIn("?l=adguardvpn_alt1", txt)

    def test_client_menu_and_card_kb(self):
        text, kb = run(vm._client_view(1))
        self.assertEqual(len(kb.inline_keyboard), 6)
        self.assertIn("BlancVPN", text)
        s = run(vm.service("blancvpn"))
        ckb = vm._card_kb(s, 1)
        self.assertTrue(ckb.inline_keyboard[0][0].url.startswith("https://bot.example/vpn/"))
        self.assertEqual(ckb.inline_keyboard[1][0].callback_data, "vpn:g:blancvpn")

    def test_redirect_logs_and_substitutes_uid(self):
        s = run(vm.service("trustzone"))
        req = _Req(match={"vid": str(s["id"]), "uid": "42", "sig": vm._sig(s["id"], 42)})
        with self.assertRaises(vm.web.HTTPFound) as cm:
            run(vm.vpn_redirect_handler(req))
        self.assertIn("subId=42", cm.exception.location)
        inserts = [a for (op, sql, a) in self.pool.log if op == "INSERT"]
        self.assertIn((s["id"], 42), inserts)
        self.assertIn((42, "trustzone", "ref_click", "bot"), inserts)

    def test_redirect_bad_sig_not_counted(self):
        s = run(vm.service("blancvpn"))
        req = _Req(match={"vid": str(s["id"]), "uid": "42", "sig": "bad"})
        with self.assertRaises(vm.web.HTTPFound):
            run(vm.vpn_redirect_handler(req))
        self.assertFalse([1 for (op, *_r) in self.pool.log if op == "INSERT"])

    # ── мини-приложения ──
    def test_webapp_payload(self):
        d = run(vm.webapp_payload())
        self.assertTrue(d["on"])
        am = next(i for i in d["items"] if i["key"] == "amneziavpn")
        self.assertEqual(set(am["platforms"]), {"ios", "android", "windows", "macos"})
        self.assertTrue(am["platforms"]["ios"]["photos"][0]["img"].startswith("/vpn-img/"))
        self.settings["vpn_shop_on"] = "0"
        self.assertFalse(run(vm.webapp_payload())["on"])

    def test_admin_save_stores_only_changes(self):
        with mock.patch("config.ADMIN_ID", 1):
            d = json.loads(run(vm.api_admin_vpn_list_handler(_Req({"initData": "1"}))).text)
            items = d["items"]
            items[0]["promo"] = "NEW15"
            items[1]["on"] = False
            items.reverse()
            items.append({"id": 0, "name": "Свой", "url": "https://x.example/?r={uid}", "on": True})
            r = run(vm.api_admin_vpn_save_handler(_Req({"initData": "1", "items": items,
                                                        "intro": "Привет", "shop_on": False})))
            self.assertTrue(json.loads(r.text)["ok"])
        saved = json.loads(self.settings["vpn_list"])
        self.assertEqual(saved[0]["slug"], "amneziavpn")
        blanc = next(v for v in saved if v.get("slug") == "blancvpn")
        self.assertEqual(blanc["promo"], "NEW15")
        self.assertNotIn("card_html", blanc)        # не трогали — берётся из каталога
        self.assertFalse(next(v for v in saved if v.get("slug") == "durevvpn")["on"])
        own = saved[-1]
        self.assertTrue(own["custom"])
        self.assertEqual(self.settings["vpn_intro"], "Привет")
        self.assertEqual(self.settings["vpn_shop_on"], "0")

    def test_admin_requires_owner(self):
        with mock.patch("config.ADMIN_ID", 1):
            r = run(vm.api_admin_vpn_save_handler(_Req({"initData": "2", "items": []})))
        self.assertEqual(r.status, 403)

    def test_webapp_go(self):
        r = run(vm.api_vpn_go_handler(_Req({"initData": "77", "service": "trustzone", "link": "nope"})))
        d = json.loads(r.text)
        self.assertIn("subId=77", d["url"])


if __name__ == "__main__":
    unittest.main()
