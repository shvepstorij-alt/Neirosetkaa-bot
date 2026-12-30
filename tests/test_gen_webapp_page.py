"""Страница «Фотобудка»: файлы на месте, вход из бота, чужое наружу не попадает."""
import json
import os
import re

for _key in ("BOT_TOKEN", "TELEGRAM_TOKEN", "TELEGRAM_BOT_TOKEN"):
    os.environ.setdefault(_key, "123456:TEST")
os.environ.setdefault("CLAUDE_API_KEY", "test")
os.environ.setdefault("ANTHROPIC_API_KEY", "test")

import config
import gen_tools
import keyboards

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HTML = open(os.path.join(ROOT, "gen_webapp.html"), encoding="utf-8").read()


def test_assets_exist():
    names = set(re.findall(r"\b[a-f0-9]{12}\.(?:webp|png|woff2|mp4)\b", HTML))
    assert len(names) > 30
    for name in names:
        assert os.path.isfile(os.path.join(ROOT, "webapp_assets", name)), name


def test_every_tool_and_trend_has_example():
    trends = re.search(r"const TIMG=\{(.*?)\}", HTML).group(1)
    for trend in gen_tools.TRENDS:
        assert re.search(rf"\b{trend['id']}:", trends), trend["id"]
    for key in config.GEN_TOOLS:
        assert key in HTML, key


def test_no_build_placeholders_or_trend_prompts():
    assert not re.search(r"%f_\w+%|/\*ASSETS\*/", HTML)
    assert "Preserve the exact identity" not in HTML


def _handler_env(monkeypatch, paid):
    import asyncio
    from types import SimpleNamespace as NS
    from unittest.mock import AsyncMock
    import common
    import db
    monkeypatch.setattr(common, "get_pool", AsyncMock(return_value=NS(fetchval=AsyncMock(return_value=paid))))
    monkeypatch.setattr(common, "_verify_tg_init_data", lambda data: 7)
    monkeypatch.setattr(common, "webgen_job_start", AsyncMock(side_effect=AssertionError("списание")))
    monkeypatch.setattr(db, "get_credits", AsyncMock(return_value=5000))

    def call(name, **body):
        body.setdefault("initData", "x")
        resp = asyncio.run(getattr(common, f"api_gen_{name}_handler")(NS(json=AsyncMock(return_value=body))))
        return json.loads(resp.text)
    return common, call


CALLS = (("image", "IMAGE_MODELS"), ("video", "VIDEO_MODELS"), ("edit", "EDIT_MODELS"), ("anim", "ANIM_MODELS"))
PHOTO = "data:image/jpeg;base64," + "A" * 400


def _model(models):
    return next(k for k in getattr(config, models) if k not in config.DISABLED_MODELS)


def test_repeat_request_is_not_charged_twice(monkeypatch):
    common, call = _handler_env(monkeypatch, paid=1)
    for name, models in CALLS:
        got = call(name, model=_model(models), prompt="кот на крыше", image=PHOTO, rid="a" * 32)
        assert got["ok"] and got["dup"] and got["job"].startswith("r"), name


def test_changed_price_is_not_charged(monkeypatch):
    common, call = _handler_env(monkeypatch, paid=None)
    for name, models in CALLS:
        got = call(name, model=_model(models), prompt="кот на крыше", image=PHOTO, rid="a" * 32, price=1)
        assert got["error"] == "price" and got["need"] > 1, name


def test_video_status_only_for_owner(monkeypatch):
    common, call = _handler_env(monkeypatch, paid=None)
    monkeypatch.setitem(common._GENVID_JOBS, "j1", {"status": "done", "uid": 8})
    assert call("video_status", job="j1")["error"] == "notfound"
    common._GENVID_JOBS["j1"]["uid"] = 7
    assert call("video_status", job="j1")["status"] == "done"


def test_entry_button(monkeypatch):
    monkeypatch.setattr(keyboards, "WEBAPP_BASE_URL", "https://example.org")
    monkeypatch.setattr(config, "WEBAPP_BASE_URL", "https://example.org")
    button = keyboards.kb_generations(5).inline_keyboard[0][0]
    assert "/webapp/gen" in button.web_app.url
    monkeypatch.setattr(keyboards, "WEBAPP_BASE_URL", "")
    assert all(not b.web_app for row in keyboards.kb_generations(5).inline_keyboard for b in row)


def test_every_trend_has_places():
    for trend in gen_tools.TRENDS:
        assert len(trend["scenes"]) >= 3, trend["id"]
        field = "frame" if trend["kind"] == "video" else "prompt"
        prompts = {gen_tools.with_scene(trend, code)[field] for code, *_ in trend["scenes"]}
        assert len(prompts) == len(trend["scenes"]) and not any("{scene}" in p for p in prompts)
        assert gen_tools.with_scene(trend)[field] == trend[field] in prompts
        for code, *_ in trend["scenes"][1:]:
            assert f'"{trend["id"]}_{code}"' in HTML, (trend["id"], code)
