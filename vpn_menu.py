# -*- coding: utf-8 -*-
"""VPN-подборка: раздел в главном меню, в мини-приложении каталога и в админке.

Первая версия — 04.12.2026 (один экран со списком). Переделано 08.12.2026
по схеме Александра:

  Главное меню → «VPN-подборка» → коротко про 5 сервисов и чем они
  отличаются + 5 кнопок с названиями → карточка сервиса (заголовок,
  подробное описание, условия, промокод) → реф-ссылка ВШИТА В СЛОВА текста
  (плюс кнопка) → «📸 Инструкция с фото» → устройство → фото по шагам.

Откуда данные.
  • vpn/catalog.json + vpn/images/ — каталог в репозитории: тексты
    (описания Antigravity + условия Кодекса), реф-ссылки, промокоды, фото
    по устройствам (Кодекс, где нет — общие картинки Antigravity).
    Еженедельное обновление = правка этого файла.
  • settings[vpn_list] — то, что владелец поменял в админке поверх каталога:
    порядок, вкл/выкл, правки текстов/ссылки/промокода, свои VPN без
    каталога. Каждая запись: {id, slug, on, …правки}. id числовой и не
    меняется (по нему старая таблица vpn_clicks), slug — ключ из каталога.
  • settings[vpn_intro] — вступление над списком (пусто = из каталога).
  • settings[vpn_shop_on] — показывать ли вывеску в мини-приложении каталога.

Ссылки в тексте. В card_html, подписях к фото и шагах стоят метки
{link:ID|слова}. Бот превращает их в <a href="прямая реф-ссылка">слова</a>
(09.12.2026: раньше шли через WEBAPP_BASE_URL/vpn/…, Александру не
понравился адрес railway в окне «Открыть ссылку?»). Кнопка «Оформить» тоже
прямая, если в админке не включён счётчик на кнопке (settings[vpn_count_clicks]).
Мини-приложение каталога считает переходы всегда: перед открытием ссылки
оно сообщает серверу. В ссылке можно писать {uid} — подставится ID клиента
(у Trust.Zone это subId, по нему сверяются покупки).

События для статистики (мини-приложение админки) — таблица vpn_events:
  action = menu | card | guide | ref_click; service = slug (у menu — NULL);
  platform = ios/android/windows/macos для guide, у остальных — откуда
  пришёл клиент: bot или webapp (мини-приложение каталога).
"""
import asyncio
import copy
import hashlib
import hmac
import html
import json
import logging
import os
import re

from section_cover import show_section, show_text
from aiogram import F
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup,
    InputMediaPhoto, Message,
)
from aiohttp import web

from config import WEBAPP_BASE_URL, _verify_tg_init_data, bot, dp, is_admin
from db import get_pool, get_setting, set_setting
from keyboards import _eib

_KEY = "vpn_list"
_KEY_INTRO = "vpn_intro"
_KEY_SHOP = "vpn_shop_on"
_KEY_COUNT = "vpn_count_clicks"

_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vpn")
_CATALOG_PATH = os.path.join(_DIR, "catalog.json")
_IMG_DIR = os.path.join(_DIR, "images")

PLATFORMS = ("ios", "android", "windows", "macos")
_PLATFORM_NAMES = {"ios": "🍏 iPhone / iPad", "android": "🤖 Android",
                   "windows": "🪟 Windows", "macos": "💻 macOS"}

# Поля, которые владелец может поменять поверх каталога (и их лимиты).
EDITABLE = {
    "name": 40,          # название (заголовок кнопки и строки в списке)
    "menu_button": 40,   # текст кнопки в списке, с эмодзи
    "short": 200,        # одна строка в общем списке: чем отличается
    "promo": 40,         # промокод
    "url": 500,          # главная реф-ссылка
    "card_html": 3500,   # полная карточка (Telegram HTML, метки {link:ID|слова})
    "link_text": 80,     # слова на кнопке перехода
}

_LINK_RE = re.compile(r"\{link:([A-Za-z0-9_\-]+)\|([^}]+)\}")


# ── Каталог из файла ──────────────────────────────────────────────────────

_cat_cache: dict = {"mtime": None, "data": None}


def catalog() -> dict:
    """vpn/catalog.json; перечитывается сам, если файл поменяли."""
    try:
        mt = os.path.getmtime(_CATALOG_PATH)
    except OSError:
        return {"services": [], "links": {}, "intro": {}}
    if _cat_cache["mtime"] != mt:
        try:
            with open(_CATALOG_PATH, "r", encoding="utf-8") as f:
                _cat_cache["data"] = json.load(f)
            _cat_cache["mtime"] = mt
        except Exception as e:
            logging.error(f"vpn catalog.json не прочитался: {e}")
            if _cat_cache["data"] is None:
                return {"services": [], "links": {}, "intro": {}}
    return _cat_cache["data"]


def _cat_services() -> dict:
    """{slug: сервис из каталога} в порядке order."""
    svcs = sorted(catalog().get("services", []), key=lambda s: s.get("order", 99))
    return {s["slug"]: s for s in svcs if s.get("slug")}


def _cat_links(slug: str) -> dict:
    """Ссылки сервиса из общего словаря links: {ID: url}, ID начинается со slug_."""
    return {k: v for k, v in (catalog().get("links") or {}).items() if k.startswith(slug + "_")}


def _norm_name(s: str) -> str:
    return re.sub(r"[^a-zа-я0-9]", "", (s or "").lower()).replace("vpn", "")


# ── Записи владельца (settings[vpn_list]) ─────────────────────────────────

async def _load_raw() -> list[dict]:
    try:
        raw = await get_setting(_KEY, "")
        data = json.loads(raw) if raw else []
    except Exception as e:
        logging.warning(f"vpn_list не прочитался: {e}")
        return []
    return [v for v in data if isinstance(v, dict) and v.get("id")]


async def _save_raw(items: list[dict]) -> None:
    await set_setting(_KEY, json.dumps(items, ensure_ascii=False))


_sync_lock = asyncio.Lock()


async def _entries() -> list[dict]:
    """Записи владельца, дополненные сервисами каталога.

    Новый сервис из каталога добавляется в конец (с его enabled). Записи
    первой версии (без slug) привязываются к каталогу по названию —
    тогда их id и счётчик переходов сохраняются, а тексты берутся из
    каталога (в старой записи было только одно короткое описание)."""
    async with _sync_lock:
        items = await _load_raw()
        cat = _cat_services()
        changed = False
        have = {v.get("slug") for v in items if v.get("slug")}
        by_name = {_norm_name(s.get("name") or s.get("title")): slug for slug, s in cat.items()}
        for v in items:
            if v.get("slug") or v.get("custom"):
                continue
            slug = by_name.get(_norm_name(v.get("name", "")))
            if slug and slug not in have:
                # старая запись → сервис каталога; её url/desc остаются в
                # старых полях и больше не используются (ссылки свежее в каталоге)
                v["slug"] = slug
                for k in ("name", "url", "desc", "promo"):
                    if k in v:
                        v["legacy_" + k] = v.pop(k)
                have.add(slug)
            else:
                # свой VPN владельца, которого нет в каталоге
                v["custom"] = True
                if "desc" in v and "short" not in v:
                    v["short"] = v.pop("desc")
            changed = True
        next_id = max([int(v.get("id", 0)) for v in items] + [0]) + 1
        for slug, s in cat.items():
            if slug not in have:
                items.append({"id": next_id, "slug": slug, "on": bool(s.get("enabled", True))})
                next_id += 1
                changed = True
        if changed:
            await _save_raw(items)
        return items


def _base(slug: str) -> dict:
    """Значения полей из каталога — то, к чему возвращает «Сбросить»."""
    s = _cat_services().get(slug) or {}
    links = _cat_links(slug)
    return {
        "name": s.get("name") or s.get("title") or slug,
        "menu_button": s.get("menu_button") or s.get("name") or slug,
        "short": s.get("short") or "",
        "promo": s.get("promo_code") or s.get("promo") or "",
        "url": links.get(f"{slug}_main") or s.get("ref_url") or "",
        "card_html": s.get("card_html") or "",
        "link_text": s.get("ref_link_text") or "Перейти на сайт",
    }


def _key(v: dict) -> str:
    return v.get("slug") or f"id{int(v['id'])}"


def _view(v: dict) -> dict:
    """Готовый сервис: каталог + правки владельца."""
    slug = v.get("slug")
    if slug and not v.get("custom"):
        base = _base(slug)
        s = _cat_services().get(slug) or {}
        links = _cat_links(slug)
        platforms = s.get("platforms") or {}
        guide_button = s.get("guide_button") or "📸 Инструкция с фото"
    else:
        name = v.get("name") or "VPN"
        base = {"name": name, "menu_button": f"🛡 {name}", "short": "", "promo": "",
                "url": "", "card_html": "", "link_text": f"Перейти на сайт {name}"}
        links, platforms, guide_button = {}, {}, ""
    out = {k: (v[k] if k in v else base[k]) for k in EDITABLE}
    out["menu_button"] = out["menu_button"] or out["name"]
    main_id = f"{_key(v)}_main"
    links = dict(links)
    if out["url"]:
        links[main_id] = out["url"]
    if not out["card_html"]:
        out["card_html"] = _custom_card(out, main_id)
    out.update({
        "id": int(v["id"]), "slug": slug, "key": _key(v), "on": bool(v.get("on", True)),
        "custom": bool(v.get("custom")) or not slug, "links": links, "main_link": main_id,
        "platforms": {p: platforms[p] for p in PLATFORMS if p in platforms and (platforms[p].get("photos") or platforms[p].get("steps"))},
        "guide_button": guide_button, "base": base,
    })
    return out


def _custom_card(s: dict, main_id: str) -> str:
    parts = [f"<b>{html.escape(s['menu_button'] or s['name'])}</b>"]
    if s.get("short"):
        parts.append(html.escape(s["short"]))
    if s.get("promo"):
        parts.append(f"🎁 Промокод: <code>{html.escape(s['promo'])}</code>")
    if s.get("url"):
        lt = html.escape(s["link_text"] or "Перейти на сайт").replace("}", ")")
        parts.append(f"👉 {{link:{main_id}|{lt}}}")
    return "\n\n".join(parts)


async def services(only_on: bool = False) -> list[dict]:
    out = [_view(v) for v in await _entries()]
    return [s for s in out if s["on"]] if only_on else out


async def service(key: str) -> dict | None:
    for s in await services():
        if s["key"] == key:
            return s
    return None


async def intro_lead() -> str:
    custom = await get_setting(_KEY_INTRO, "")
    return custom or default_intro_lead()


def default_intro_lead() -> str:
    """Первый абзац вступления каталога («Волшебного VPN нет… Коротко:»)."""
    t = (catalog().get("intro") or {}).get("text_html", "")
    parts = [p for p in t.split("\n\n") if p.strip()]
    if len(parts) >= 2:
        return re.sub(r"<[^>]+>", "", parts[1]).strip()
    return ("Проверенные VPN с оплатой из России, которые стабильно работают "
            "с ChatGPT, Claude, Gemini и другими нейросетями.")


async def shop_on() -> bool:
    return (await get_setting(_KEY_SHOP, "1")) != "0"


def _emoji_of(s: dict) -> str:
    mb = s.get("menu_button") or ""
    first = mb.split(" ", 1)[0] if " " in mb else ""
    return first if first and not re.search(r"[A-Za-zА-Яа-я0-9]", first) else "🔹"


# ── Ссылки и счётчик ──────────────────────────────────────────────────────

def _sig(vid: int, uid: int) -> str:
    secret = (os.getenv("BOT_TOKEN") or "vpn").encode()
    return hmac.new(secret, f"vpn:{vid}:{uid}".encode(), hashlib.sha256).hexdigest()[:12]


def _final_url(url: str, uid: int | None) -> str:
    return url.replace("{uid}", str(uid) if uid else "tg")


def tracked_link(s: dict, uid: int, link_id: str | None = None, src: str = "bot") -> str:
    """Ссылка для клиента: через наш редирект (считается переход) или прямая."""
    link_id = link_id if link_id in s["links"] else s["main_link"]
    url = s["links"].get(link_id, "")
    base = (WEBAPP_BASE_URL or "").rstrip("/")
    if not base or not url:
        return _final_url(url, uid)
    q = "" if link_id == s["main_link"] else f"?l={link_id}"
    if src != "bot":
        q += ("&" if q else "?") + f"src={src}"
    return f"{base}/vpn/{s['id']}/{uid}/{_sig(s['id'], uid)}{q}"


def _is_tg(url: str) -> bool:
    return bool(re.match(r"^(https?://)?(t\.me|telegram\.me)/", url or ""))


def direct_link(s: dict, uid: int | None, link_id: str | None = None) -> str:
    """Прямая реф-ссылка (с ID клиента вместо {uid})."""
    link_id = link_id if link_id in s["links"] else s["main_link"]
    return _final_url(s["links"].get(link_id, ""), uid)


def button_link(s: dict, uid: int, counted: bool) -> str:
    """Адрес для кнопки «Оформить».

    09.12.2026 Александр: ссылки должны быть прямые, без адреса railway.
    Поэтому по умолчанию кнопка ведёт прямо на реф-ссылку, и переход по ней
    бот не видит (Telegram о нажатии на ссылку не сообщает). Если в админке
    включён «счётчик на кнопке», сайты открываются через наш редирект
    /vpn/… — у кнопки окна «Открыть ссылку?» нет, но в браузере на миг
    мелькает адрес бота. Ссылки на Telegram (бот Durev) всегда прямые:
    через браузер они открываются плохо."""
    url = s["links"].get(s["main_link"], "")
    if counted and url and not _is_tg(url):
        return tracked_link(s, uid)
    return _final_url(url, uid)


def render_html(s: dict, text: str, uid: int | None) -> str:
    """{link:ID|слова} → <a href="прямая реф-ссылка">слова</a>."""
    def _sub(m):
        return f'<a href="{html.escape(direct_link(s, uid, m.group(1)), quote=True)}">{m.group(2)}</a>'
    return _LINK_RE.sub(_sub, text or "")


def render_card(s: dict, uid: int, src: str = "bot") -> str:
    card = s["card_html"]
    # Сокращаем только стандартную карточку. Авторские тексты остаются целиком.
    if src == "bot" and card == (s.get("base") or {}).get("card_html"):
        parts = card.split("\n\n")
        if len(parts) > 3 and parts[2].startswith("<b>Что внутри"):
            parts = [parts[0], *parts[3:]]
        # Основная ссылка уже есть в инструкции и на кнопке под карточкой.
        main = "{link:" + s["main_link"] + "|"
        if parts[-1].startswith("👉 " + main) and any(main in p for p in parts[:-1]):
            parts.pop()
        if len(parts) > 2 and parts[1].startswith("<b>Оплата") and parts[2].startswith("<b>Что учесть</b>"):
            notes = parts.pop(2).removeprefix("<b>Что учесть</b>").strip()
            parts[1] = f"<blockquote>{parts[1]}\n{notes}</blockquote>"
        card = "\n\n".join(parts)
    return render_html(s, card, uid)


async def count_on() -> bool:
    return (await get_setting(_KEY_COUNT, "0")) == "1"


_DDL = """
CREATE TABLE IF NOT EXISTS vpn_clicks (
    id         SERIAL PRIMARY KEY,
    vpn_id     INTEGER NOT NULL,
    user_id    BIGINT,
    clicked_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_vpn_clicks_vpn ON vpn_clicks(vpn_id, clicked_at);
CREATE TABLE IF NOT EXISTS vpn_events (
    id         BIGSERIAL PRIMARY KEY,
    user_id    BIGINT,
    service    TEXT,
    action     TEXT NOT NULL,
    platform   TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_vpn_events_svc ON vpn_events(service, action, created_at);
CREATE INDEX IF NOT EXISTS idx_vpn_events_user ON vpn_events(user_id);
"""
_ddl_ready = False


async def _ensure_table(conn) -> None:
    global _ddl_ready
    if not _ddl_ready:
        await conn.execute(_DDL)
        _ddl_ready = True


async def log_event(uid: int | None, action: str, service: str | None = None,
                    platform: str | None = None) -> None:
    """Записать действие клиента. Ошибка базы не должна ломать меню."""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await _ensure_table(conn)
            await conn.execute(
                "INSERT INTO vpn_events (user_id, service, action, platform) VALUES ($1, $2, $3, $4)",
                uid, service, action, platform)
    except Exception as e:
        logging.warning(f"vpn event {action} не записан: {e}")


async def _stats() -> dict[int, dict]:
    """{vpn_id: {"all":…, "uniq":…, "week":…}} — переходы по ссылкам."""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await _ensure_table(conn)
            rows = await conn.fetch(
                "SELECT vpn_id, COUNT(*) AS all_c, COUNT(DISTINCT user_id) AS uniq_c, "
                "COUNT(*) FILTER (WHERE clicked_at > NOW() - INTERVAL '7 days') AS week_c "
                "FROM vpn_clicks GROUP BY vpn_id")
        return {r["vpn_id"]: {"all": r["all_c"], "uniq": r["uniq_c"], "week": r["week_c"]} for r in rows}
    except Exception as e:
        logging.warning(f"vpn stats: {e}")
        return {}


async def vpn_redirect_handler(request: web.Request):
    """GET /vpn/{vid}/{uid}/{sig}[?l=ID&src=webapp] → записать переход → 302 на реф-ссылку."""
    try:
        vid = int(request.match_info["vid"])
        uid = int(request.match_info["uid"])
    except (KeyError, ValueError):
        raise web.HTTPNotFound()
    s = next((x for x in await services() if x["id"] == vid), None)
    if not s:
        raise web.HTTPNotFound()
    link_id = request.query.get("l") or s["main_link"]
    url = s["links"].get(link_id) or s["links"].get(s["main_link"])
    if not url:
        raise web.HTTPNotFound()
    if hmac.compare_digest(request.match_info.get("sig", ""), _sig(vid, uid)):
        src = request.query.get("src") if request.query.get("src") in ("bot", "webapp") else "bot"
        try:
            pool = await get_pool()
            async with pool.acquire() as conn:
                await _ensure_table(conn)
                await conn.execute("INSERT INTO vpn_clicks (vpn_id, user_id) VALUES ($1, $2)", vid, uid)
        except Exception as e:
            logging.warning(f"vpn click не записан: {e}")
        await log_event(uid, "ref_click", s["key"], src)
    # Даже с неверной подписью человека не бросаем — просто не считаем переход.
    raise web.HTTPFound(_final_url(url, uid))


# ── Мини-приложение каталога ──────────────────────────────────────────────

def _img_url(path: str) -> str:
    return "/vpn-img/" + os.path.basename(path or "")


async def webapp_payload() -> dict:
    """Данные для window.__VPN__ в мини-приложении каталога (одинаковые для всех)."""
    try:
        if not await shop_on():
            return {"on": False}
        items = []
        for s in await services(only_on=True):
            plats = {}
            for p, d in s["platforms"].items():
                plats[p] = {
                    "title": _PLATFORM_NAMES.get(p, p),
                    "steps": d.get("steps") or [],
                    "guide": d.get("official_guide") or "",
                    "guide_link": d.get("guide_link") if d.get("guide_link") in s["links"] else "",
                    "guide_text": d.get("guide_text") or "",
                    "photos": [{"img": _img_url(ph.get("image")), "cap": ph.get("caption") or ""}
                               for ph in (d.get("photos") or []) if ph.get("image")],
                }
            items.append({"key": s["key"], "name": s["name"], "btn": s["menu_button"],
                          "emoji": _emoji_of(s), "short": s["short"], "promo": s["promo"],
                          "card": s["card_html"], "main": s["main_link"], "links": s["links"],
                          "link_text": s["link_text"], "platforms": plats})
        if not items:
            return {"on": False}
        return {"on": True, "lead": await intro_lead(), "items": items}
    except Exception as e:
        logging.error(f"vpn webapp_payload: {e}")
        return {"on": False}


async def api_vpn_event_handler(request: web.Request) -> web.Response:
    """POST /api/vpn/ev {initData, ev: menu|card|guide, service, platform}."""
    try:
        body = await request.json()
    except Exception:
        body = {}
    uid = _verify_tg_init_data(body.get("initData") or "")
    ev = body.get("ev")
    if uid and ev in ("menu", "card", "guide"):
        svc = str(body.get("service") or "")[:40] or None
        plat = body.get("platform") if body.get("platform") in PLATFORMS else None
        await log_event(uid, ev, None if ev == "menu" else svc, plat if ev == "guide" else "webapp")
    return web.json_response({"ok": True})


async def api_vpn_go_handler(request: web.Request) -> web.Response:
    """POST /api/vpn/go {initData, service, link} → записать переход, вернуть адрес."""
    try:
        body = await request.json()
    except Exception:
        body = {}
    uid = _verify_tg_init_data(body.get("initData") or "")
    s = await service(str(body.get("service") or ""))
    if not s or not s["on"]:
        return web.json_response({"ok": False}, status=404)
    link_id = body.get("link") if body.get("link") in s["links"] else s["main_link"]
    url = s["links"].get(link_id, "")
    if uid:
        try:
            pool = await get_pool()
            async with pool.acquire() as conn:
                await _ensure_table(conn)
                await conn.execute("INSERT INTO vpn_clicks (vpn_id, user_id) VALUES ($1, $2)", s["id"], uid)
        except Exception as e:
            logging.warning(f"vpn click (webapp) не записан: {e}")
        await log_event(uid, "ref_click", s["key"], "webapp")
    return web.json_response({"ok": True, "url": _final_url(url, uid)})


_IMG_NAME_RE = re.compile(r"^[A-Za-z0-9_\-]+\.(jpg|jpeg|png|webp)$")


async def vpn_img_handler(request: web.Request):
    name = request.match_info.get("name", "")
    if not _IMG_NAME_RE.match(name):
        raise web.HTTPNotFound()
    path = os.path.join(_IMG_DIR, name)
    if not os.path.isfile(path):
        raise web.HTTPNotFound()
    return web.FileResponse(path, headers={"Cache-Control": "public, max-age=86400"})


# ── Админ-панель (мини-приложение) ────────────────────────────────────────

async def api_admin_vpn_list_handler(request: web.Request) -> web.Response:
    """POST /api/admin/vpn-list — сервисы с текущими и исходными значениями."""
    from config import ADMIN_ID
    try:
        body = await request.json()
    except Exception:
        body = {}
    if _verify_tg_init_data(body.get("initData") or "") != ADMIN_ID:
        return web.json_response({"ok": False}, status=403)
    st = await _stats()
    items = []
    for s in await services():
        items.append({
            "id": s["id"], "key": s["key"], "slug": s["slug"], "custom": s["custom"], "on": s["on"],
            **{k: s[k] for k in EDITABLE},
            "base": s["base"] if not s["custom"] else None,
            "link_ids": sorted(s["links"].keys()),
            "platforms": sorted(s["platforms"].keys()),
            "clicks": st.get(s["id"], {}),
        })
    return web.json_response({
        "ok": True, "items": items, "intro": await get_setting(_KEY_INTRO, ""),
        "intro_default": default_intro_lead(), "shop_on": await shop_on(),
        "count_on": await count_on(),
        "catalog_updated": catalog().get("updated_at", ""),
    })


async def api_admin_vpn_save_handler(request: web.Request) -> web.Response:
    """POST /api/admin/vpn-save {initData, items:[…в нужном порядке], intro, shop_on}.

    Храним только то, что отличается от каталога: обновили каталог — новые
    тексты сразу видны везде, где владелец их не правил."""
    from config import ADMIN_ID
    try:
        body = await request.json()
    except Exception:
        body = {}
    if _verify_tg_init_data(body.get("initData") or "") != ADMIN_ID:
        return web.json_response({"ok": False}, status=403)
    incoming = body.get("items")
    if not isinstance(incoming, list):
        return web.json_response({"ok": False, "error": "items"})
    async with _sync_lock:
        old = {int(v["id"]): v for v in await _load_raw()}
        cat = _cat_services()
        next_id = max(list(old.keys()) + [0]) + 1
        out, seen = [], set()
        for it in incoming:
            if not isinstance(it, dict):
                continue
            try:
                vid = int(it.get("id") or 0)
            except (TypeError, ValueError):
                vid = 0
            prev = copy.deepcopy(old.get(vid)) if vid in old else None
            if prev is None:   # новый свой VPN
                vid, next_id = next_id, next_id + 1
                prev = {"id": vid, "custom": True}
            if vid in seen:
                continue
            seen.add(vid)
            rec = {k: prev[k] for k in prev if k not in EDITABLE}
            rec["on"] = bool(it.get("on", True))
            base = _base(prev["slug"]) if prev.get("slug") in cat and not prev.get("custom") else None
            for k, lim in EDITABLE.items():
                if k not in it:
                    if k in prev:
                        rec[k] = prev[k]
                    continue
                val = str(it.get(k) or "").strip()[:lim]
                if k == "url" and val and not _valid_url(val):
                    return web.json_response({"ok": False, "error": f"Ссылка должна начинаться с https:// ({val[:40]})"})
                if base is not None:
                    if val != base[k]:
                        rec[k] = val
                elif val:
                    rec[k] = val
            if rec.get("custom") and not rec.get("name"):
                continue
            out.append(rec)
        # то, чего нет в запросе (каталожное), не теряем — оставляем в конце
        for vid, v in old.items():
            if vid not in seen and v.get("slug") and not v.get("custom"):
                out.append(v)
        await _save_raw(out)
    if "intro" in body:
        await set_setting(_KEY_INTRO, str(body.get("intro") or "").strip()[:600])
    if "shop_on" in body:
        await set_setting(_KEY_SHOP, "1" if body.get("shop_on") else "0")
    if "count_on" in body:
        await set_setting(_KEY_COUNT, "1" if body.get("count_on") else "0")
    _invalidate_shop_cache()
    return web.json_response({"ok": True})


def _invalidate_shop_cache() -> None:
    """Сбросить кэш HTML каталога (90 с), чтобы правка была видна сразу."""
    try:
        import common
        common._INJECT_CACHE.clear()
    except Exception:
        pass


def register_routes(app) -> None:
    app.router.add_get("/vpn/{vid}/{uid}/{sig}", vpn_redirect_handler)
    app.router.add_get("/vpn-img/{name}", vpn_img_handler)
    app.router.add_post("/api/vpn/ev", api_vpn_event_handler)
    app.router.add_post("/api/vpn/go", api_vpn_go_handler)
    app.router.add_post("/api/admin/vpn-list", api_admin_vpn_list_handler)
    app.router.add_post("/api/admin/vpn-save", api_admin_vpn_save_handler)


# ── Бот: экраны клиента ───────────────────────────────────────────────────

def _back_main_kb() -> list:
    return [_eib("Главное меню", "back_main")]


async def _client_view(uid: int) -> tuple[str, InlineKeyboardMarkup]:
    items = await services(only_on=True)
    if not items:
        text = ("🛡 <b>VPN-подборка</b>\n\n"
                "Подборка скоро появится. Если VPN нужен прямо сейчас — напиши Александру, подскажу.")
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [_eib("Вопрос Александру", "menu_chat")],
            _back_main_kb(),
        ])
        return text, kb
    lead = await intro_lead()
    if lead == default_intro_lead():
        lead = "Выбери VPN с оплатой из России. У каждого сервиса есть инструкция."
    options = []
    buttons = []
    for s in items:
        line = f"<b>{html.escape(s['name'])}</b>"
        if s["short"]:
            line += f" · {html.escape(s['short'])}"
        options.append(line)
        buttons.append(InlineKeyboardButton(text=s["menu_button"][:24], callback_data=f"vpn:c:{s['key']}"))
    text = (f"<b>VPN-подборка</b>\n<i>{html.escape(lead)}</i>\n\n"
            "<blockquote>" + "\n".join(options) + "</blockquote>")
    rows = [buttons[i:i+2] for i in range(0, len(buttons), 2)]
    rows.append(_back_main_kb())
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def _card_kb(s: dict, uid: int, counted: bool = False) -> InlineKeyboardMarkup:
    rows = []
    if s["links"].get(s["main_link"]):
        rows.append([InlineKeyboardButton(text=f"🔗 {s['link_text']}"[:24], url=button_link(s, uid, counted))])
    if s["platforms"]:
        guide = InlineKeyboardButton(text=(s["guide_button"] or "📸 Инструкция с фото")[:24],
                                     callback_data=f"vpn:g:{s['key']}")
        if rows:
            rows[0].append(guide)
        else:
            rows.append([guide])
    rows.append([InlineKeyboardButton(text="⬅️ Назад к подборке", callback_data="menu_vpn")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _edit_or_send(cb: CallbackQuery, text: str, kb: InlineKeyboardMarkup) -> None:
    try:
        await show_text(cb.message, text, reply_markup=kb, disable_web_page_preview=True)
    except Exception as e:
        # Карточку правят руками в админке: битый HTML не должен оставлять
        # клиента без ответа — шлём тем же текстом без разметки.
        logging.warning(f"vpn: HTML не принят Telegram ({e}), шлю без разметки")
        plain = html.unescape(re.sub(r"<[^>]+>", "", text))
        await cb.message.answer(plain[:4096], reply_markup=kb, disable_web_page_preview=True)


@dp.callback_query(F.data == "menu_vpn")
async def menu_vpn(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    text, kb = await _client_view(cb.from_user.id)
    await show_section(cb.message, "vpn", text, kb, edit=True)
    await cb.answer()
    await log_event(cb.from_user.id, "menu", None, "bot")


@dp.callback_query(F.data.startswith("vpn:c:"))
async def vpn_card(cb: CallbackQuery):
    s = await service(cb.data.split(":", 2)[2])
    if not s or (not s["on"] and not is_admin(cb.from_user.id)):
        await cb.answer("Этого VPN сейчас нет в подборке", show_alert=True)
        return
    await _edit_or_send(cb, render_card(s, cb.from_user.id), _card_kb(s, cb.from_user.id, await count_on()))
    await cb.answer()
    await log_event(cb.from_user.id, "card", s["key"], "bot")


@dp.callback_query(F.data.startswith("vpn:g:"))
async def vpn_guide_pick(cb: CallbackQuery):
    s = await service(cb.data.split(":", 2)[2])
    if not s or not s["platforms"]:
        await cb.answer("Инструкции пока нет", show_alert=True)
        return
    names = catalog().get("platform_buttons") or _PLATFORM_NAMES
    rows, pair = [], []
    for p in PLATFORMS:
        if p in s["platforms"]:
            pair.append(InlineKeyboardButton(text=names.get(p, p), callback_data=f"vpn:p:{s['key']}:{p}"))
            if len(pair) == 2:
                rows.append(pair)
                pair = []
    if pair:
        rows.append(pair)
    rows.append([InlineKeyboardButton(text="‹ К описанию VPN", callback_data=f"vpn:c:{s['key']}")])
    await _edit_or_send(cb, f"📸 <b>Инструкция: {html.escape(s['name'])}</b>\n\nНа каком устройстве подключаете?",
                        InlineKeyboardMarkup(inline_keyboard=rows))
    await cb.answer()


# file_id уже загруженных фото: второй раз Telegram не качает файл заново.
_file_ids: dict[str, str] = {}


@dp.callback_query(F.data.startswith("vpn:p:"))
async def vpn_guide_show(cb: CallbackQuery):
    try:
        _, _, key, plat = cb.data.split(":", 3)
    except ValueError:
        await cb.answer()
        return
    s = await service(key)
    d = (s or {}).get("platforms", {}).get(plat)
    if not s or not d:
        await cb.answer("Инструкции пока нет", show_alert=True)
        return
    await cb.answer("Отправляю фото…")
    uid = cb.from_user.id
    chat_id = cb.message.chat.id
    photos = [ph for ph in (d.get("photos") or []) if ph.get("image")][:10]
    title = f"{s['name']} · {_PLATFORM_NAMES.get(plat, plat)}"
    try:
        await cb.message.delete()
    except Exception:
        pass
    if photos:
        media, paths = [], []
        for n, ph in enumerate(photos, 1):
            path = os.path.join(_DIR, ph["image"])
            src = _file_ids.get(path) or FSInputFile(path)
            cap = render_html(s, ph.get("caption") or "", uid)
            if len(photos) > 1:
                cap = f"<b>Шаг {n}/{len(photos)}.</b> {cap}"
            media.append(InputMediaPhoto(media=src, caption=cap[:1024], parse_mode="HTML"))
            paths.append(path)
        try:
            if len(media) == 1:
                msgs = [await bot.send_photo(chat_id, media[0].media, caption=media[0].caption, parse_mode="HTML")]
            else:
                msgs = await bot.send_media_group(chat_id, media)
            for path, m in zip(paths, msgs):
                if m.photo:
                    _file_ids[path] = m.photo[-1].file_id
        except Exception as e:
            logging.error(f"vpn guide фото {key}/{plat}: {e}")
    lines = [f"📸 <b>{html.escape(title)}</b>"]
    steps = d.get("steps") or []
    if steps:
        lines.append("\n".join(f"<b>{i}.</b> {render_html(s, t, uid)}" for i, t in enumerate(steps, 1)))
    if s["promo"]:
        lines.append(f"🎁 Промокод: <code>{html.escape(s['promo'])}</code>")
    if s["links"].get(s["main_link"]):
        lines.append(f'👉 <a href="{html.escape(direct_link(s, uid), quote=True)}">{html.escape(s["link_text"])}</a>')
    if d.get("guide_link") in s["links"]:
        # у Durev подробная инструкция живёт в его боте — ведём туда по реф-ссылке
        lines.append(f'📖 <a href="{html.escape(direct_link(s, uid, d["guide_link"]), quote=True)}">'
                     f'{html.escape(d.get("guide_text") or "Подробная инструкция")}</a>')
    elif d.get("official_guide"):
        lines.append(f'📖 <a href="{html.escape(d["official_guide"], quote=True)}">Официальная инструкция</a>')
    rows = []
    if s["links"].get(s["main_link"]):
        rows.append([InlineKeyboardButton(text=f"🔗 {s['link_text']}", url=button_link(s, uid, await count_on()))])
    rows.append([InlineKeyboardButton(text="📱 Другое устройство", callback_data=f"vpn:g:{s['key']}"),
                 InlineKeyboardButton(text=f"⬅️ {s['name']}", callback_data=f"vpn:c:{s['key']}")])
    rows.append([InlineKeyboardButton(text="🛡 Вся подборка", callback_data="menu_vpn")])
    await bot.send_message(chat_id, "\n\n".join(lines), parse_mode="HTML", disable_web_page_preview=True,
                           reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await log_event(uid, "guide", s["key"], plat)


# ── Админ-панель в чате (/admin → 🛡 VPN-подборка, /vpn) ──────────────────
# Быстрые правки прямо в чате. Полная карточка, порядок, вывеска в каталоге —
# в мини-приложении админки (экран «VPN-подборка»).

_FIELDS = {
    # поле: (подпись, вопрос при вводе, можно очистить «-»)
    "name":  ("Название",    "Как называется VPN? (до 40 символов)", False),
    "url":   ("Реф-ссылка",  "Пришли реф-ссылку (начинается с https://). "
                             "Можно вставить {uid} — туда подставится ID клиента.", False),
    "short": ("Коротко",     "Одна строка для общего списка: чем этот VPN отличается от остальных.\n"
                             "Отправь «-», чтобы убрать.", True),
    "promo": ("Промокод",    "Промокод для клиентов.\nОтправь «-», чтобы убрать.", True),
}


class VpnAdm(StatesGroup):
    add_name = State()
    add_url = State()
    add_desc = State()
    add_promo = State()
    edit_field = State()
    edit_intro = State()


def _valid_url(url: str) -> bool:
    return url.startswith("https://") or url.startswith("http://") or url.startswith("tg://")


async def _set_field(vid: int, field: str, value: str) -> bool:
    async with _sync_lock:
        items = await _load_raw()
        for v in items:
            if int(v.get("id", 0)) == vid:
                base = _base(v["slug"]) if v.get("slug") and not v.get("custom") else None
                if base is not None and value == base.get(field):
                    v.pop(field, None)
                else:
                    v[field] = value
                await _save_raw(items)
                _invalidate_shop_cache()
                return True
    return False


async def _adm_list_view() -> tuple[str, InlineKeyboardMarkup]:
    items = await services()
    st = await _stats()
    lines = ["🛡 <b>VPN-подборка</b>\n"]
    if not items:
        lines.append("Пока пусто. Нажми «➕ Добавить VPN».")
    for n, s in enumerate(items, 1):
        c = st.get(s["id"], {})
        mark = "✅" if s["on"] else "⏸"
        lines.append(f"{n}. {mark} <b>{html.escape(s['name'])}</b> — переходов: "
                     f"{c.get('all', 0)} (людей {c.get('uniq', 0)}, за 7 дн. {c.get('week', 0)})")
    shop = "✅ показана" if await shop_on() else "⏸ скрыта"
    lines.append(f"\nВывеска в мини-приложении каталога: {shop}")
    cnt = await count_on()
    lines.append("Кнопка «Оформить» в боте: " + ("через счётчик (переходы считаются, в браузере мелькает адрес бота)"
                                              if cnt else "прямая реф-ссылка (переходы из бота не считаются)"))
    if items:
        lines.append("✅ — видно клиентам, ⏸ — скрыт. Нажми на VPN, чтобы изменить.\n"
                     "<i>Полный текст карточки, порядок и статистика — в мини-приложении админки.</i>")
    rows = [[InlineKeyboardButton(text=f"{'✅' if s['on'] else '⏸'} {s['name']}",
                                  callback_data=f"adm_vpn_it:{s['id']}")] for s in items]
    rows.append([InlineKeyboardButton(text="➕ Добавить VPN", callback_data="adm_vpn_add"),
                 InlineKeyboardButton(text="🛍 Вывеска вкл/выкл", callback_data="adm_vpn_shop")])
    rows.append([InlineKeyboardButton(text="📊 Счётчик на кнопке вкл/выкл", callback_data="adm_vpn_count")])
    rows.append([InlineKeyboardButton(text="📝 Текст подборки", callback_data="adm_vpn_intro"),
                 InlineKeyboardButton(text="👁 Как видит клиент", callback_data="adm_vpn_preview")])
    rows.append([InlineKeyboardButton(text="⬅️ Админ-панель", callback_data="adm_back")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


async def _adm_item_view(vid: int) -> tuple[str, InlineKeyboardMarkup] | None:
    s = next((x for x in await services() if x["id"] == vid), None)
    if not s:
        return None
    c = (await _stats()).get(vid, {})
    src = "свой, не из каталога" if s["custom"] else f"из каталога ({s['slug']})"
    text = (
        f"🛡 <b>{html.escape(s['name'])}</b> — {'✅ видно клиентам' if s['on'] else '⏸ скрыт'}\n"
        f"<i>{src}</i>\n\n"
        f"🔗 Реф-ссылка: {html.escape(s['url'] or '—')}\n"
        f"📝 Коротко: {html.escape(s['short'] or '—')}\n"
        f"🎁 Промокод: {html.escape(s['promo'] or '—')}\n"
        f"📸 Инструкции: {', '.join(s['platforms']) or '—'}\n\n"
        f"📊 Переходов: <b>{c.get('all', 0)}</b> · людей: <b>{c.get('uniq', 0)}</b> · "
        f"за 7 дней: <b>{c.get('week', 0)}</b>"
    )
    rows = [
        [InlineKeyboardButton(text="✏️ Название", callback_data=f"adm_vpn_ed:{vid}:name"),
         InlineKeyboardButton(text="🔗 Реф-ссылка", callback_data=f"adm_vpn_ed:{vid}:url")],
        [InlineKeyboardButton(text="📝 Коротко", callback_data=f"adm_vpn_ed:{vid}:short"),
         InlineKeyboardButton(text="🎁 Промокод", callback_data=f"adm_vpn_ed:{vid}:promo")],
        [InlineKeyboardButton(text="⏸ Скрыть" if s["on"] else "▶️ Показать клиентам",
                              callback_data=f"adm_vpn_tg:{vid}")],
        [InlineKeyboardButton(text="⬆️ Выше", callback_data=f"adm_vpn_mv:{vid}:up"),
         InlineKeyboardButton(text="⬇️ Ниже", callback_data=f"adm_vpn_mv:{vid}:down")],
        [InlineKeyboardButton(text="👁 Карточка как у клиента", callback_data=f"vpn:c:{s['key']}")],
    ]
    if s["custom"]:
        rows.append([InlineKeyboardButton(text="🗑 Удалить", callback_data=f"adm_vpn_dl:{vid}")])
    rows.append([InlineKeyboardButton(text="⬅️ К списку", callback_data="adm_vpn")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


async def _show(target, text: str, kb: InlineKeyboardMarkup) -> None:
    """Показать экран: в callback — редактируем сообщение, в message — шлём новое."""
    if isinstance(target, CallbackQuery):
        await _edit_or_send(target, text, kb)
        await target.answer()
    else:
        await target.answer(text, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)


def _cancel_kb(back: str = "adm_vpn") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="✖️ Отмена", callback_data=back)]])


@dp.callback_query(F.data == "adm_vpn")
async def adm_vpn(cb: CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        await cb.answer()
        return
    await state.clear()
    await _show(cb, *await _adm_list_view())


@dp.message(F.text.regexp(r"^/vpn(@\w+)?$"), StateFilter("*"))
async def cmd_vpn(message: Message, state: FSMContext):
    """Быстрый вход в раздел: /vpn."""
    if not is_admin(message.from_user.id):
        return
    await state.clear()
    await _show(message, *await _adm_list_view())


@dp.callback_query(F.data == "adm_vpn_preview")
async def adm_vpn_preview(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        await cb.answer()
        return
    text, kb = await _client_view(cb.from_user.id)
    await cb.message.answer("👁 <b>Так это видит клиент:</b>", parse_mode="HTML")
    await cb.message.answer(text, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)
    await cb.answer()


@dp.callback_query(F.data == "adm_vpn_shop")
async def adm_vpn_shop(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        await cb.answer()
        return
    on = not await shop_on()
    await set_setting(_KEY_SHOP, "1" if on else "0")
    _invalidate_shop_cache()
    await cb.answer("Вывеска в каталоге показана" if on else "Вывеска в каталоге скрыта")
    await _show(cb, *await _adm_list_view())


@dp.callback_query(F.data == "adm_vpn_count")
async def adm_vpn_count(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        await cb.answer()
        return
    on = not await count_on()
    await set_setting(_KEY_COUNT, "1" if on else "0")
    await cb.answer("Кнопка идёт через счётчик" if on else "Кнопка ведёт прямо на реф-ссылку")
    await _show(cb, *await _adm_list_view())


@dp.callback_query(F.data.startswith("adm_vpn_it:"))
async def adm_vpn_item(cb: CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        await cb.answer()
        return
    await state.clear()
    view = await _adm_item_view(int(cb.data.split(":")[1]))
    if not view:
        await cb.answer("VPN не найден — возможно, уже удалён", show_alert=True)
        return
    await _show(cb, *view)


@dp.callback_query(F.data.startswith("adm_vpn_tg:"))
async def adm_vpn_toggle(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        await cb.answer()
        return
    vid = int(cb.data.split(":")[1])
    await _entries()
    async with _sync_lock:
        items = await _load_raw()
        hit = next((v for v in items if int(v["id"]) == vid), None)
        if hit is None:
            await cb.answer("VPN не найден", show_alert=True)
            return
        hit["on"] = not hit.get("on", True)
        await _save_raw(items)
    _invalidate_shop_cache()
    await _show(cb, *await _adm_item_view(vid))


@dp.callback_query(F.data.startswith("adm_vpn_mv:"))
async def adm_vpn_move(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        await cb.answer()
        return
    _, vid_s, direction = cb.data.split(":")
    vid = int(vid_s)
    await _entries()
    async with _sync_lock:
        items = await _load_raw()
        i = next((n for n, v in enumerate(items) if int(v["id"]) == vid), -1)
        j = i - 1 if direction == "up" else i + 1
        if i < 0 or not 0 <= j < len(items):
            await cb.answer("Дальше двигать некуда")
            return
        items[i], items[j] = items[j], items[i]
        await _save_raw(items)
    _invalidate_shop_cache()
    await cb.answer(f"Теперь на {j + 1}-м месте")
    await _show(cb, *await _adm_item_view(vid))


@dp.callback_query(F.data.startswith("adm_vpn_dl:"))
async def adm_vpn_delete_ask(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        await cb.answer()
        return
    vid = int(cb.data.split(":")[1])
    s = next((x for x in await services() if x["id"] == vid), None)
    if not s or not s["custom"]:
        await cb.answer("Сервисы из каталога не удаляются — их можно скрыть", show_alert=True)
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🗑 Да, удалить", callback_data=f"adm_vpn_dlok:{vid}")],
        [InlineKeyboardButton(text="⬅️ Нет, назад", callback_data=f"adm_vpn_it:{vid}")],
    ])
    await _show(cb, f"Удалить <b>{html.escape(s['name'])}</b> из подборки?\n"
                    f"<i>Если хочешь убрать на время — лучше «⏸ Скрыть», статистика сохранится.</i>", kb)


@dp.callback_query(F.data.startswith("adm_vpn_dlok:"))
async def adm_vpn_delete_do(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        await cb.answer()
        return
    vid = int(cb.data.split(":")[1])
    async with _sync_lock:
        items = await _load_raw()
        keep = [v for v in items if not (int(v["id"]) == vid and v.get("custom"))]
        if len(keep) != len(items):
            await _save_raw(keep)
    _invalidate_shop_cache()
    await _show(cb, *await _adm_list_view())


# ── Добавление своего VPN: название → ссылка → коротко → промокод ──

@dp.callback_query(F.data == "adm_vpn_add")
async def adm_vpn_add(cb: CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        await cb.answer()
        return
    await state.set_state(VpnAdm.add_name)
    await _show(cb, "➕ <b>Новый VPN</b> · шаг 1 из 4\n\n" + _FIELDS["name"][1], _cancel_kb())


@dp.message(StateFilter(VpnAdm.add_name), F.text)
async def adm_vpn_add_name(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.update_data(name=message.text.strip()[:40])
    await state.set_state(VpnAdm.add_url)
    await message.answer("Шаг 2 из 4\n\n" + _FIELDS["url"][1], reply_markup=_cancel_kb())


@dp.message(StateFilter(VpnAdm.add_url), F.text)
async def adm_vpn_add_url(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    url = message.text.strip()
    if not _valid_url(url):
        await message.answer("Ссылка должна начинаться с https:// — пришли ещё раз.", reply_markup=_cancel_kb())
        return
    await state.update_data(url=url[:500])
    await state.set_state(VpnAdm.add_desc)
    await message.answer("Шаг 3 из 4\n\n" + _FIELDS["short"][1], reply_markup=_cancel_kb())


@dp.message(StateFilter(VpnAdm.add_desc), F.text)
async def adm_vpn_add_desc(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    desc = message.text.strip()
    await state.update_data(short="" if desc == "-" else desc[:200])
    await state.set_state(VpnAdm.add_promo)
    await message.answer("Шаг 4 из 4\n\n" + _FIELDS["promo"][1], reply_markup=_cancel_kb())


@dp.message(StateFilter(VpnAdm.add_promo), F.text)
async def adm_vpn_add_promo(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    promo = message.text.strip()
    data = await state.get_data()
    await state.clear()
    await _entries()
    async with _sync_lock:
        items = await _load_raw()
        vid = max([int(v.get("id", 0)) for v in items] + [0]) + 1
        rec = {"id": vid, "custom": True, "on": True, "name": data.get("name", "VPN"),
               "url": data.get("url", "")}
        if data.get("short"):
            rec["short"] = data["short"]
        if promo != "-":
            rec["promo"] = promo[:40]
        items.append(rec)
        await _save_raw(items)
    _invalidate_shop_cache()
    await message.answer("✅ VPN добавлен и уже виден клиентам.")
    await _show(message, *await _adm_item_view(vid))


# ── Правка одного поля ──

@dp.callback_query(F.data.startswith("adm_vpn_ed:"))
async def adm_vpn_edit(cb: CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        await cb.answer()
        return
    _, vid_s, field = cb.data.split(":")
    if field == "desc":   # кнопки из старых сообщений
        field = "short"
    if field not in _FIELDS:
        await cb.answer()
        return
    await state.set_state(VpnAdm.edit_field)
    await state.update_data(vid=int(vid_s), field=field)
    await _show(cb, f"✏️ <b>{_FIELDS[field][0]}</b>\n\n{_FIELDS[field][1]}", _cancel_kb(f"adm_vpn_it:{vid_s}"))


@dp.message(StateFilter(VpnAdm.edit_field), F.text)
async def adm_vpn_edit_value(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    data = await state.get_data()
    vid, field = int(data.get("vid", 0)), data.get("field", "")
    value = message.text.strip()
    _label, _ask, clearable = _FIELDS.get(field, ("", "", False))
    if field == "url" and not _valid_url(value):
        await message.answer("Ссылка должна начинаться с https:// — пришли ещё раз.",
                             reply_markup=_cancel_kb(f"adm_vpn_it:{vid}"))
        return
    if value == "-":
        if not clearable:
            await message.answer("Это поле нельзя оставить пустым — пришли значение.",
                                 reply_markup=_cancel_kb(f"adm_vpn_it:{vid}"))
            return
        value = ""
    value = value[:EDITABLE.get(field, 200)]
    await state.clear()
    if not await _set_field(vid, field, value):
        await message.answer("VPN не найден — возможно, уже удалён.")
        return
    await message.answer(f"✅ {_label} обновлено.")
    await _show(message, *await _adm_item_view(vid))


# ── Вступительный текст подборки ──

@dp.callback_query(F.data == "adm_vpn_intro")
async def adm_vpn_intro(cb: CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        await cb.answer()
        return
    current = await intro_lead()
    await state.set_state(VpnAdm.edit_intro)
    await _show(cb, f"📝 <b>Текст над списком VPN</b>\n\nСейчас:\n<i>{html.escape(current)}</i>\n\n"
                    f"Пришли новый текст или «-», чтобы вернуть стандартный.", _cancel_kb())


@dp.message(StateFilter(VpnAdm.edit_intro), F.text)
async def adm_vpn_intro_value(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    value = message.text.strip()
    await set_setting(_KEY_INTRO, "" if value == "-" else value[:600])
    await state.clear()
    _invalidate_shop_cache()
    await message.answer("✅ Текст подборки обновлён.")
    await _show(message, *await _adm_list_view())
