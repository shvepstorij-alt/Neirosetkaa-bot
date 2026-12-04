# -*- coding: utf-8 -*-
"""VPN-подборка: раздел в главном меню + управление в админ-панели
(Александр 04.12.2026).

Клиент: «Главное меню → VPN-подборка» → список включённых VPN с описанием,
промокодом и кнопкой-ссылкой.

Владелец: «/admin → 🛡 VPN-подборка» — всё кнопками, без деплоя:
  • добавить VPN (название → реф-ссылка → описание → промокод);
  • поменять любое поле, скрыть/показать, двигать выше/ниже, удалить;
  • поменять вступительный текст подборки;
  • видеть переходы по каждой ссылке: всего, уникальных людей, за 7 дней.

Как считаются переходы. Кнопка у клиента ведёт не прямо на реф-ссылку, а на
наш адрес WEBAPP_BASE_URL/vpn/<id>/<user>/<подпись>: сервер записывает переход
и сразу перекидывает (302) на реф-ссылку. Подпись (HMAC от BOT_TOKEN) не даёт
накрутить чужие переходы. Если WEBAPP_BASE_URL не задан — кнопка ведёт прямо
на реф-ссылку, просто без счётчика.

Хранение: список — settings[vpn_list] (JSON), вступление — settings[vpn_intro],
переходы — таблица vpn_clicks (создаётся сама).
"""
import hashlib
import hmac
import html
import json
import logging
import os

from aiogram import F
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from aiohttp import web

from config import WEBAPP_BASE_URL, dp, is_admin
from db import get_pool, get_setting, set_setting
from keyboards import _eib

_KEY = "vpn_list"
_KEY_INTRO = "vpn_intro"

_DEFAULT_INTRO = (
    "VPN, которыми пользуюсь сам и которые стабильно работают с ChatGPT, "
    "Claude, Gemini и другими нейросетями."
)

_FIELDS = {
    # поле: (подпись, вопрос при вводе, можно очистить «-»)
    "name":  ("Название",    "Как называется VPN? (до 40 символов)", False),
    "url":   ("Реф-ссылка",  "Пришли реф-ссылку (начинается с https://).", False),
    "desc":  ("Описание",    "Короткое описание для клиента: чем хорош, цена, пробный период.\n"
                             "Отправь «-», чтобы убрать.", True),
    "promo": ("Промокод",    "Промокод для клиентов (покажу его с кнопкой «скопировать»).\n"
                             "Отправь «-», чтобы убрать.", True),
}


class VpnAdm(StatesGroup):
    add_name = State()
    add_url = State()
    add_desc = State()
    add_promo = State()
    edit_field = State()
    edit_intro = State()


# ── Хранилище ─────────────────────────────────────────────────────────────

async def _load() -> list[dict]:
    try:
        raw = await get_setting(_KEY, "")
        data = json.loads(raw) if raw else []
    except Exception as e:
        logging.warning(f"vpn_list не прочитался: {e}")
        return []
    items = [v for v in data if isinstance(v, dict) and v.get("name") and v.get("url")]
    for v in items:
        v.setdefault("on", True)
    return items


async def _save(items: list[dict]) -> None:
    await set_setting(_KEY, json.dumps(items, ensure_ascii=False))


def _find(items: list[dict], vid: int) -> int:
    for i, v in enumerate(items):
        if int(v.get("id", 0)) == vid:
            return i
    return -1


def _valid_url(url: str) -> bool:
    return url.startswith("https://") or url.startswith("http://") or url.startswith("tg://")


# ── Счётчик переходов ─────────────────────────────────────────────────────

_DDL = """
CREATE TABLE IF NOT EXISTS vpn_clicks (
    id         SERIAL PRIMARY KEY,
    vpn_id     INTEGER NOT NULL,
    user_id    BIGINT,
    clicked_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_vpn_clicks_vpn ON vpn_clicks(vpn_id, clicked_at);
"""
_ddl_ready = False


async def _ensure_table(conn) -> None:
    global _ddl_ready
    if not _ddl_ready:
        await conn.execute(_DDL)
        _ddl_ready = True


def _sig(vid: int, uid: int) -> str:
    secret = (os.getenv("BOT_TOKEN") or "vpn").encode()
    return hmac.new(secret, f"vpn:{vid}:{uid}".encode(), hashlib.sha256).hexdigest()[:12]


def _client_link(v: dict, uid: int) -> str:
    base = (WEBAPP_BASE_URL or "").rstrip("/")
    if not base:
        return v["url"]
    vid = int(v["id"])
    return f"{base}/vpn/{vid}/{uid}/{_sig(vid, uid)}"


async def _stats() -> dict[int, dict]:
    """{vpn_id: {"all":…, "uniq":…, "week":…}}"""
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
    """GET /vpn/{vid}/{uid}/{sig} → записать переход → 302 на реф-ссылку."""
    try:
        vid = int(request.match_info["vid"])
        uid = int(request.match_info["uid"])
    except (KeyError, ValueError):
        raise web.HTTPNotFound()
    items = await _load()
    i = _find(items, vid)
    if i < 0:
        raise web.HTTPNotFound()
    if hmac.compare_digest(request.match_info.get("sig", ""), _sig(vid, uid)):
        try:
            pool = await get_pool()
            async with pool.acquire() as conn:
                await _ensure_table(conn)
                await conn.execute("INSERT INTO vpn_clicks (vpn_id, user_id) VALUES ($1, $2)", vid, uid)
        except Exception as e:
            logging.warning(f"vpn click не записан: {e}")
    # Даже с неверной подписью человека не бросаем — просто не считаем переход.
    raise web.HTTPFound(items[i]["url"])


def register_routes(app) -> None:
    app.router.add_get("/vpn/{vid}/{uid}/{sig}", vpn_redirect_handler)


# ── Экран клиента ─────────────────────────────────────────────────────────

async def _client_view(uid: int) -> tuple[str, InlineKeyboardMarkup]:
    items = [v for v in await _load() if v.get("on")]
    if not items:
        text = ("🛡 <b>VPN-подборка</b>\n\n"
                "Подборка скоро появится. Если VPN нужен прямо сейчас — напиши Александру, подскажу.")
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [_eib("Вопрос Александру", "menu_chat")],
            [_eib("Главное меню", "back_main")],
        ])
        return text, kb
    intro = await get_setting(_KEY_INTRO, "") or _DEFAULT_INTRO
    parts = [f"🛡 <b>VPN-подборка</b>\n\n{html.escape(intro)}"]
    for v in items:
        line = f"🔹 <b>{html.escape(v['name'])}</b>"
        if v.get("desc"):
            line += f"\n{html.escape(v['desc'])}"
        if v.get("promo"):
            line += f"\n🎁 Промокод: <code>{html.escape(v['promo'])}</code>"
        parts.append(line)
    parts.append("Нажми на VPN ниже, чтобы перейти 👇")
    rows = [[InlineKeyboardButton(text=f"🛡 {v['name']}", url=_client_link(v, uid))] for v in items]
    rows.append([_eib("Главное меню", "back_main")])
    return "\n\n".join(parts), InlineKeyboardMarkup(inline_keyboard=rows)


@dp.callback_query(F.data == "menu_vpn")
async def menu_vpn(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    text, kb = await _client_view(cb.from_user.id)
    try:
        await cb.message.edit_text(text, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)
    except Exception:
        await cb.message.answer(text, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)
    await cb.answer()


# ── Админ-панель ──────────────────────────────────────────────────────────

async def _adm_list_view() -> tuple[str, InlineKeyboardMarkup]:
    items = await _load()
    st = await _stats()
    lines = ["🛡 <b>VPN-подборка</b>\n"]
    if not items:
        lines.append("Пока пусто. Нажми «➕ Добавить VPN».")
    for n, v in enumerate(items, 1):
        s = st.get(int(v["id"]), {})
        mark = "✅" if v.get("on") else "⏸"
        lines.append(f"{n}. {mark} <b>{html.escape(v['name'])}</b> — переходов: "
                     f"{s.get('all', 0)} (людей {s.get('uniq', 0)}, за 7 дн. {s.get('week', 0)})")
    if items:
        lines.append("\n✅ — видно клиентам, ⏸ — скрыт. Нажми на VPN, чтобы изменить.")
    rows = [[InlineKeyboardButton(text=f"{'✅' if v.get('on') else '⏸'} {v['name']}",
                                  callback_data=f"adm_vpn_it:{v['id']}")] for v in items]
    rows.append([InlineKeyboardButton(text="➕ Добавить VPN", callback_data="adm_vpn_add")])
    rows.append([InlineKeyboardButton(text="📝 Текст подборки", callback_data="adm_vpn_intro"),
                 InlineKeyboardButton(text="👁 Как видит клиент", callback_data="adm_vpn_preview")])
    rows.append([InlineKeyboardButton(text="⬅️ Админ-панель", callback_data="adm_back")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


async def _adm_item_view(vid: int) -> tuple[str, InlineKeyboardMarkup] | None:
    items = await _load()
    i = _find(items, vid)
    if i < 0:
        return None
    v = items[i]
    s = (await _stats()).get(vid, {})
    text = (
        f"🛡 <b>{html.escape(v['name'])}</b> — {'✅ видно клиентам' if v.get('on') else '⏸ скрыт'}\n\n"
        f"🔗 Реф-ссылка: {html.escape(v['url'])}\n"
        f"📝 Описание: {html.escape(v.get('desc') or '—')}\n"
        f"🎁 Промокод: {html.escape(v.get('promo') or '—')}\n\n"
        f"📊 Переходов: <b>{s.get('all', 0)}</b> · людей: <b>{s.get('uniq', 0)}</b> · "
        f"за 7 дней: <b>{s.get('week', 0)}</b>\n"
        f"<i>Регистрации и оплаты смотри в кабинете партнёра самого VPN.</i>"
    )
    rows = [
        [InlineKeyboardButton(text="✏️ Название", callback_data=f"adm_vpn_ed:{vid}:name"),
         InlineKeyboardButton(text="🔗 Реф-ссылка", callback_data=f"adm_vpn_ed:{vid}:url")],
        [InlineKeyboardButton(text="📝 Описание", callback_data=f"adm_vpn_ed:{vid}:desc"),
         InlineKeyboardButton(text="🎁 Промокод", callback_data=f"adm_vpn_ed:{vid}:promo")],
        [InlineKeyboardButton(text="⏸ Скрыть" if v.get("on") else "▶️ Показать клиентам",
                              callback_data=f"adm_vpn_tg:{vid}")],
        [InlineKeyboardButton(text="⬆️ Выше", callback_data=f"adm_vpn_mv:{vid}:up"),
         InlineKeyboardButton(text="⬇️ Ниже", callback_data=f"adm_vpn_mv:{vid}:down")],
        [InlineKeyboardButton(text="🗑 Удалить", callback_data=f"adm_vpn_dl:{vid}")],
        [InlineKeyboardButton(text="⬅️ К списку", callback_data="adm_vpn")],
    ]
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


async def _show(target, text: str, kb: InlineKeyboardMarkup, edit: bool = True) -> None:
    """Показать экран: в callback — редактируем сообщение, в message — шлём новое."""
    if isinstance(target, CallbackQuery):
        try:
            await target.message.edit_text(text, reply_markup=kb, parse_mode="HTML",
                                           disable_web_page_preview=True)
        except Exception:
            await target.message.answer(text, reply_markup=kb, parse_mode="HTML",
                                        disable_web_page_preview=True)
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
    items = await _load()
    i = _find(items, vid)
    if i < 0:
        await cb.answer("VPN не найден", show_alert=True)
        return
    items[i]["on"] = not items[i].get("on")
    await _save(items)
    await _show(cb, *await _adm_item_view(vid))


@dp.callback_query(F.data.startswith("adm_vpn_mv:"))
async def adm_vpn_move(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        await cb.answer()
        return
    _, vid_s, direction = cb.data.split(":")
    vid = int(vid_s)
    items = await _load()
    i = _find(items, vid)
    j = i - 1 if direction == "up" else i + 1
    if i < 0 or not 0 <= j < len(items):
        await cb.answer("Дальше двигать некуда")
        return
    items[i], items[j] = items[j], items[i]
    await _save(items)
    await cb.answer(f"Теперь на {j + 1}-м месте")
    await _show(cb, *await _adm_item_view(vid))


@dp.callback_query(F.data.startswith("adm_vpn_dl:"))
async def adm_vpn_delete_ask(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        await cb.answer()
        return
    vid = int(cb.data.split(":")[1])
    items = await _load()
    i = _find(items, vid)
    if i < 0:
        await cb.answer("VPN не найден", show_alert=True)
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🗑 Да, удалить", callback_data=f"adm_vpn_dlok:{vid}")],
        [InlineKeyboardButton(text="⬅️ Нет, назад", callback_data=f"adm_vpn_it:{vid}")],
    ])
    await _show(cb, f"Удалить <b>{html.escape(items[i]['name'])}</b> из подборки?\n"
                    f"<i>Если хочешь убрать на время — лучше «⏸ Скрыть», статистика сохранится.</i>", kb)


@dp.callback_query(F.data.startswith("adm_vpn_dlok:"))
async def adm_vpn_delete_do(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        await cb.answer()
        return
    vid = int(cb.data.split(":")[1])
    items = await _load()
    i = _find(items, vid)
    if i >= 0:
        items.pop(i)
        await _save(items)
    await _show(cb, *await _adm_list_view())


# ── Добавление: название → ссылка → описание → промокод ──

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
    await state.update_data(url=url)
    await state.set_state(VpnAdm.add_desc)
    await message.answer("Шаг 3 из 4\n\n" + _FIELDS["desc"][1], reply_markup=_cancel_kb())


@dp.message(StateFilter(VpnAdm.add_desc), F.text)
async def adm_vpn_add_desc(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    desc = message.text.strip()
    await state.update_data(desc="" if desc == "-" else desc[:300])
    await state.set_state(VpnAdm.add_promo)
    await message.answer("Шаг 4 из 4\n\n" + _FIELDS["promo"][1], reply_markup=_cancel_kb())


@dp.message(StateFilter(VpnAdm.add_promo), F.text)
async def adm_vpn_add_promo(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    promo = message.text.strip()
    data = await state.get_data()
    await state.clear()
    items = await _load()
    vid = max([int(v.get("id", 0)) for v in items] + [0]) + 1
    items.append({"id": vid, "name": data.get("name", "VPN"), "url": data.get("url", ""),
                  "desc": data.get("desc", ""), "promo": "" if promo == "-" else promo[:40], "on": True})
    await _save(items)
    await message.answer("✅ VPN добавлен и уже виден клиентам.")
    await _show(message, *await _adm_item_view(vid))


# ── Правка одного поля ──

@dp.callback_query(F.data.startswith("adm_vpn_ed:"))
async def adm_vpn_edit(cb: CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        await cb.answer()
        return
    _, vid_s, field = cb.data.split(":")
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
    limit = {"name": 40, "desc": 300, "promo": 40}.get(field)
    if limit:
        value = value[:limit]
    items = await _load()
    i = _find(items, vid)
    await state.clear()
    if i < 0:
        await message.answer("VPN не найден — возможно, уже удалён.")
        return
    items[i][field] = value
    await _save(items)
    await message.answer(f"✅ {_label} обновлено.")
    await _show(message, *await _adm_item_view(vid))


# ── Вступительный текст подборки ──

@dp.callback_query(F.data == "adm_vpn_intro")
async def adm_vpn_intro(cb: CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        await cb.answer()
        return
    current = await get_setting(_KEY_INTRO, "") or _DEFAULT_INTRO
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
    await message.answer("✅ Текст подборки обновлён.")
    await _show(message, *await _adm_list_view())
