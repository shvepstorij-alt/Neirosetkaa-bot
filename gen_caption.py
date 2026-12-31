"""Подпись к готовой генерации: что сделано, чем, с какими настройками и за сколько."""
import datetime as dt
import io
import json
import logging
from html import escape

from PIL import Image

import config
import db

MSK = dt.timezone(dt.timedelta(hours=3))
PROMPT_MAX = 400      # подпись Telegram не длиннее 1024 знаков


def _size(raw):
    try:
        with Image.open(io.BytesIO(raw)) as image:
            return f"{image.width}×{image.height}"
    except Exception:
        return ""


def _weight(size):
    return f"{size / 1048576:.1f} МБ" if size >= 104858 else f"{max(1, round(size / 1024))} КБ"


def build(name, cost, *, left=None, what="", label="Модель", prompt="", aspect="", res="", seconds=0,
          raw=None, video=False, extra=(), number=None, now=None):
    """HTML-подпись. name приходит из наших настроек, prompt — от клиента."""
    lines = ["🎉 <b>Готово!</b>" + (f" {what}" if what else ""),
             f"🤖 {label}: <b>{config.model_title_n(name)}</b>"]
    first = raw[0] if isinstance(raw, list) and raw else raw
    is_bytes = isinstance(first, (bytes, bytearray))
    settings = [aspect if aspect and aspect != "auto" else "",
                res or ("" if video or not is_bytes else _size(first)),
                f"{round(seconds)} сек" if seconds else "",
                _weight(len(first)) if is_bytes and not isinstance(raw, list) else "", *extra]
    if any(settings):
        lines.append("⚙️ " + escape(" · ".join(s for s in settings if s), quote=False))
    prompt = " ".join(str(prompt or "").split())
    if prompt:
        short = prompt[:PROMPT_MAX].rstrip() + ("…" if len(prompt) > PROMPT_MAX else "")
        lines.append(f"<blockquote expandable>{escape(short, quote=False)}</blockquote>")
    lines.append(f"💸 Списано {cost} кр" + (f" | Остаток: {left} кр" if left is not None else ""))
    when = (now or dt.datetime.now(MSK)).strftime("%d.%m.%Y %H:%M МСК")
    lines.append(f"🧾 Генерация №{number} · {when}" if type(number) is int else f"🧾 {when}")
    return "\n".join(lines)


async def balance(uid):
    """Остаток для подписи. Сбой базы не должен помешать отдать готовую работу."""
    try:
        return await db.get_credits(int(uid))
    except Exception as exc:
        logging.warning("подпись генерации: баланс uid=%s: %s", uid, type(exc).__name__)
        return None


def tool_info(data):
    """Настройки тренда или инструмента (Фотобудка и чат) для build()."""
    import gen_tools
    extra = []
    if data.get("style") in gen_tools.PHOTOSHOOT_STYLES:
        extra += [gen_tools.PHOTOSHOOT_STYLES[data["style"]][0], "4 кадра"]
    return dict(label="Тренд" if data.get("trend") else "Инструмент", prompt=data.get("prompt", ""),
                aspect=data.get("aspect", ""), seconds=data.get("seconds") or 0, extra=extra)


def album(row):
    """Подпись к работе, которую клиент ещё раз прислал себе из альбома."""
    try:
        saved = json.loads(row["repeat"] or "{}")
    except (KeyError, TypeError, ValueError):
        saved = {}
    lines = ["🖼 <b>Из альбома</b>"]
    models = {**config.IMAGE_MODELS, **config.VIDEO_MODELS, **config.EDIT_MODELS, **config.ANIM_MODELS}
    model = models.get(saved.get("model"))
    if model:
        lines.append(f"🤖 Модель: <b>{config.model_title_n(model['name'])}</b>")
    seconds = saved.get("dur") or saved.get("seconds")
    settings = [saved.get("asp") or saved.get("aspect") or "", f"{round(seconds)} сек" if seconds else ""]
    if any(s and s != "auto" for s in settings):
        lines.append("⚙️ " + escape(" · ".join(s for s in settings if s and s != "auto"), quote=False))
    text = " ".join(str(row["prompt"] or "").split())[:PROMPT_MAX]
    if text:
        lines.append(f"<blockquote expandable>{escape(text, quote=False)}</blockquote>")
    if row["created_at"]:
        lines.append(f"🧾 Сделано {row['created_at'].astimezone(MSK):%d.%m.%Y %H:%M} МСК")
    return "\n".join(lines)
