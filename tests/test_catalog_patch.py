"""Заплатка описаний каталога: только перечисленное и без затирания ручных правок."""
import asyncio
import json
import os
import tempfile
import unittest

import catalog_patch as cp


def _catalog():
    return {"chatgpt": {"name": "ChatGPT", "desc": "Старое описание",
                        "plans": [{"name": "Plus", "desc": "Старый Plus", "_db_plan_idx": 3},
                                  {"name": "Pro", "desc": "Правка владельца", "_db_plan_idx": 4}]}}


ITEMS = [
    {"key": "chatgpt", "plan": None, "old": "Старое  описание", "new": "Новое описание"},
    {"key": "chatgpt", "plan": "plus", "old": "Старый Plus", "new": "Новый Plus"},
    {"key": "chatgpt", "plan": "Pro", "old": "Старый Pro", "new": "Новый Pro"},
    {"key": "chatgpt", "plan": "Team", "old": "x", "new": "y"},
    {"key": "nope", "plan": None, "old": "x", "new": "y"},
]


class PlanTest(unittest.TestCase):
    def test_only_untouched_items_apply(self):
        apply, skipped = cp.plan_patch(_catalog(), ITEMS)
        self.assertEqual([(a[0]["key"], a[0]["plan"]) for a in apply], [("chatgpt", None), ("chatgpt", "plus")])
        why = {(s[0]["key"], s[0]["plan"]): s[1] for s in skipped}
        self.assertIn("вручную", why[("chatgpt", "Pro")])
        self.assertIn("тарифа нет", why[("chatgpt", "Team")])
        self.assertIn("сервиса нет", why[("nope", None)])

    def test_already_applied_is_skipped(self):
        cat = _catalog()
        cat["chatgpt"]["desc"] = "Новое описание"
        apply, skipped = cp.plan_patch(cat, ITEMS[:1])
        self.assertEqual(apply, [])
        self.assertEqual(skipped[0][1], "уже обновлено")


class _Tx:
    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False


class _Conn:
    def __init__(self):
        self.settings, self.sql = {}, []

    def transaction(self): return _Tx()

    async def fetchval(self, sql, *a):
        return self.settings.get(a[0]) if "FROM settings" in sql else None

    async def execute(self, sql, *a):
        self.sql.append((sql, a))
        if sql.startswith("INSERT INTO settings"):
            if "VALUES($1,'1')" in sql:
                self.settings[a[0]] = "1"
            elif "DO NOTHING" not in sql or a[0] not in self.settings:
                self.settings[a[0]] = a[1]


class ApplyTest(unittest.TestCase):
    def test_apply_once_and_update_memory(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "catalog_patch_test.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"version": "t1", "items": ITEMS}, f, ensure_ascii=False)
            cat, conn = _catalog(), _Conn()
            rep = asyncio.run(cp.apply_catalog_patch(conn, cat, path))
            self.assertEqual(rep["applied"], 2)
            self.assertEqual(cat["chatgpt"]["desc"], "Новое описание")
            self.assertEqual(cat["chatgpt"]["plans"][0]["desc"], "Новый Plus")
            self.assertEqual(cat["chatgpt"]["plans"][1]["desc"], "Правка владельца")
            self.assertEqual(conn.settings["admin_plan_desc:chatgpt:3"], "Новый Plus")
            self.assertNotIn("admin_plan_desc:chatgpt:4", conn.settings)
            self.assertIn("• chatgpt · Pro", cp.report_text(rep))
            # второй запуск — ничего не делает
            self.assertIsNone(asyncio.run(cp.apply_catalog_patch(conn, cat, path)))


class ResolveTest(unittest.TestCase):
    def test_live_key_found_by_name(self):
        cat = {"svc_77": {"name": "Perplexity Pro", "desc": "a", "plans": []},
               "x": {"name": "Other", "desc": "b", "plans": []}}
        self.assertEqual(cp.resolve_keys(cat, "perplexity"), ["svc_77"])
        apply, _ = cp.plan_patch(cat, [{"key": "perplexity", "plan": None, "old": "a", "new": "c"}])
        self.assertEqual(apply[0][0]["key"], "svc_77")

    def test_direct_key_wins(self):
        cat = {"perplexity": {"name": "P", "desc": "a"}, "svc": {"name": "Perplexity Pro", "desc": "a"}}
        self.assertEqual(cp.resolve_keys(cat, "perplexity"), ["perplexity"])


class PlanMatchTest(unittest.TestCase):
    def test_pro_and_pro_plus_differ(self):
        cat = {"github": {"name": "GitHub", "desc": "", "plans": [
            {"name": "Pro", "desc": "старый Pro"}, {"name": "Pro+", "desc": "старый Pro+"}]}}
        apply, skipped = cp.plan_patch(cat, [{"key": "github", "plan": "Pro+", "old": "старый Pro+", "new": "новый Pro+"}])
        self.assertEqual(apply[0][2]["name"], "Pro+")

    def test_renamed_plan_found_by_old_text(self):
        cat = {"chatgpt": {"name": "ChatGPT", "desc": "", "plans": [
            {"name": "Plus", "desc": "текст Plus"}, {"name": "Pro 200$", "desc": "текст Pro"}]}}
        apply, _ = cp.plan_patch(cat, [{"key": "chatgpt", "plan": "Pro", "old": "текст  Pro", "new": "новый Pro"}])
        self.assertEqual(apply[0][2]["name"], "Pro 200$")

    def test_unknown_plan_lists_names(self):
        cat = {"chatgpt": {"name": "ChatGPT", "desc": "", "plans": [{"name": "Plus", "desc": "x"}]}}
        _, skipped = cp.plan_patch(cat, [{"key": "chatgpt", "plan": "Pro", "old": "y", "new": "z"}])
        self.assertIn("есть: Plus", skipped[0][1])


class RealPatchFileTest(unittest.TestCase):
    def test_patch_files_are_valid(self):
        import glob
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        files = glob.glob(os.path.join(here, "catalog_patch_*.json"))
        self.assertTrue(files)
        for f in files:
            version, items = cp.load_patch(f)
            self.assertTrue(version)
            for it in items:
                self.assertTrue(it["key"] and it["new"].strip() and it["old"].strip(), it)
                self.assertNotIn("₽", it["new"])


if __name__ == "__main__":
    unittest.main()
