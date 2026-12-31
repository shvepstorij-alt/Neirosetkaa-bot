"""Фотобудка — каталог, инструменты, улучшение фото и история генераций."""

import asyncio
import base64
import io
import json
import logging
import re
import subprocess
import tempfile
import time
from functools import wraps
from pathlib import Path
from urllib.parse import quote

from aiohttp import web
from aiogram.types import BufferedInputFile, InputMediaDocument
from PIL import Image, ImageOps

import common
import config
import db
import gen_caption
import gen_files
import gen_tools as tools
import generation_api as api
import handlers_tools as chat
from gen_errors import GenError


_PAGE = Path(__file__).with_name("gen_webapp.html")
_ASPECTS = ("16:9", "9:16", "1:1")
_TASKS = set()


def register_routes(app):
    app.router.add_get("/webapp/gen", page)
    for path, handler in (
        ("boot", boot), ("tool", tool), ("upscale", upscale), ("job", job_status),
        ("hist-del", hist_del), ("hist-src", hist_src), ("file", file_link), ("to-chat", to_chat),
    ):
        app.router.add_post("/api/gen/" + path, handler)


async def page(request):
    try:
        html = _PAGE.read_text(encoding="utf-8")
    except FileNotFoundError:
        return web.Response(status=404, text="Страница не найдена")
    response = web.Response(text=html, content_type="text/html", charset="utf-8",
                            headers=common._NO_CACHE_HEADERS)
    response.enable_compression()
    return response


class Invalid(Exception):
    def __init__(self, code, msg, status=400, **extra):
        self.response = web.json_response(dict(ok=False, error=code, msg=msg, **extra), status=status)


def _post(handler):
    @wraps(handler)
    async def handle(request):
        try:
            body = await request.json()
        except web.HTTPRequestEntityTooLarge:
            return web.json_response(dict(ok=False, error="size", msg="Файлы слишком большие."), status=413)
        except ValueError:
            body = {}
        data = body.get("initData") if isinstance(body, dict) else None
        uid = common._verify_tg_init_data(data) if isinstance(data, str) and data else None
        if not uid:
            return web.json_response({"ok": False, "error": "auth"}, status=403)
        try:
            result = await handler(int(uid), body)
            if isinstance(result, web.Response):
                return result
            return web.json_response(dict(ok=True, **result))
        except Invalid as exc:
            return exc.response
        except Exception as exc:
            logging.error("Фотобудка %s uid=%s: %s", handler.__name__, uid, type(exc).__name__)
            return web.json_response(dict(ok=False, error="server", msg="Не получилось. Попробуй позже."),
                                     status=500)
    return handle


def _card(key, model):
    return dict(key=key, name=re.sub(r"^[^\w]+", "", model["name"]),
                credits=int(model["credits"]), desc=model.get("desc", ""))


def _models(kind, models):
    cards = []
    for key, model in models.items():
        if key in config.DISABLED_MODELS:
            continue
        card = _card(key, model)
        if kind == "image":
            card["speed"] = model.get("speed", "")
        if kind in ("video", "anim"):
            card["aspects"] = model.get("aspects") or _ASPECTS
            duration = model.get("duration") or 8
            prices = model.get("durations") or {duration: (card["credits"],)}
            card["durations"] = [dict(d=d, credits=int(p[0])) for d, p in sorted(prices.items())]
            if kind == "anim":
                card.update(duration=duration, two_frames=bool(model.get("two_frames")),
                            two_max=model.get("two_frames_max") or 0)
        cards.append(card)
    return cards


@_post
async def boot(uid, body):
    return dict(
        credits=await db.get_credits(uid), admin=uid == config.ADMIN_ID,
        image=_models("image", config.IMAGE_MODELS), video=_models("video", config.VIDEO_MODELS),
        edit=_models("edit", config.EDIT_MODELS), anim=_models("anim", config.ANIM_MODELS),
        tools=[dict(_card(k, m), unit=m["unit"], test=k in config.DISABLED_MODELS)
               for k, m in config.GEN_TOOLS.items() if tools.tool_visible(k, uid)],
        trends=[dict({k: t[k] for k in ("id", "title", "kind")},
                     scenes=[dict(id=code, title=title) for code, title, _ in t["scenes"]])
                for t in tools.TRENDS
                if tools.tool_visible("tool_trend_" + t["kind"], uid)],
        trend_seconds=[dict(s=s, credits=tools.tool_cost("tool_trend_video", s)) for s in tools.TREND_SECONDS
                       if tools.tool_visible("tool_trend_video", uid)],
        styles=[dict(id=k, title=v[0]) for k, v in tools.PHOTOSHOOT_STYLES.items()],
        upscale=config.upscale_cost(),
    )


def _text(body, field):
    value = body.get(field, "")
    if not isinstance(value, str):
        raise Invalid(field, "Проверь данные и попробуй ещё раз.")
    return value.strip()


def _validate(text):
    valid, error = config.validate_gen_prompt(text)
    if not valid:
        raise Invalid("prompt", error)


def _decode(uri, limit, code, message):
    if isinstance(uri, str) and uri.startswith("data:"):
        head, _, encoded = uri.partition(",")
        if head.endswith(";base64") and len(encoded) <= 4 * ((limit + 2) // 3):
            try:
                raw = base64.b64decode(encoded, validate=True)
                if raw and len(raw) <= limit:
                    return raw
            except ValueError:
                pass
    raise Invalid(code, message)


def _photo(uri):
    message = "Не удалось открыть фото. Пришли JPG, PNG или WebP до 20 МБ."
    raw = _decode(uri, chat._INPUT_LIMIT, "image", message)
    try:
        _check_image(raw)
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise Invalid("image", message) from exc
    return raw


def _check_image(raw):
    with Image.open(io.BytesIO(raw), formats=("JPEG", "PNG", "WEBP")) as image:
        if image.width * image.height > 40_000_000 or getattr(image, "is_animated", False):
            raise Invalid("image", "Пришли одно фото до 40 Мп без анимации.")
        if image.format == "PNG":
            image.verify()  # Проверяем контрольные суммы до декодирования пикселей.
        else:
            image.load()
            return
    with Image.open(io.BytesIO(raw), formats=("PNG",)) as image:
        image.load()


def _media_type(raw, video):
    """Контейнер MP4 может содержать только звук. Проверяем и дорожки."""
    if raw[4:8] in (b"ftyp", b"moov", b"mdat", b"wide"):
        mime = "video/quicktime" if raw[8:12] == b"qt  " else "video/mp4"
    elif raw.startswith(b"\x1aE\xdf\xa3"):
        mime = "video/webm"
    elif video:
        raise ValueError
    else:
        mime = ""
    # Файл нужен и для MP4 с индексом в конце. Запрещаем плейлисты и сетевые протоколы.
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "input"
        path.write_bytes(raw)
        result = subprocess.run([
            api.ffmpeg_bin(), "-nostdin", "-hide_banner", "-protocol_whitelist", "file",
            "-format_whitelist", "mov,matroska,webm,ogg,mp3,wav,aac,flac,amr",
            "-i", str(path),
        ], capture_output=True, timeout=20)
    streams = [line for line in result.stderr.splitlines() if line.lstrip().startswith(b"Stream #")]
    has_video = any(b"Video:" in line and b"attached pic" not in line for line in streams)
    if video != has_video or (not video and not any(b"Audio:" in line for line in streams)):
        raise ValueError
    return mime


async def _media(key, body):
    if body.get("consent") is not True:
        raise Invalid("consent", "Сначала подтверди согласие человека.")
    video = key == "tool_recast"
    msg = "Пришли видео 5–20 секунд до 16 МБ." if video else "Пришли аудио 2–60 секунд до 20 МБ."
    raw = _decode(body.get("media"), 16 * 1024**2 if video else chat._INPUT_LIMIT, "media", msg)
    try:
        mime = await asyncio.to_thread(_media_type, raw, video)
        if video:
            seconds = await tools.video_seconds(raw)
            if not 4.5 <= seconds <= 20.5:
                raise Invalid("media", msg)
            if not common.WEBAPP_BASE_URL:
                raise Invalid("tool", "Замена человека временно недоступна.")
            return min(seconds, 20), (raw, mime)
        mp3, seconds = await tools.prepare_audio(raw)
        if not 2 <= seconds <= 60:
            raise Invalid("media", msg)
        return seconds, tools.mp3_uri(mp3)
    except (ValueError, OSError, subprocess.SubprocessError, GenError) as exc:
        raise Invalid("media", msg) from exc


def _tool_data(uid, body):
    key = _text(body, "tool")
    if not tools.tool_visible(key, uid):
        raise Invalid("tool", "Инструмент сейчас недоступен.")
    data = {"key": key}
    if key in ("tool_trend_photo", "tool_trend_video"):
        trend = chat._TRENDS.get(_text(body, "trend"))
        if not trend or "tool_trend_" + trend["kind"] != key:
            raise Invalid("trend", "Выбери тренд из списка.")
        data["trend"] = trend["id"]
        data["scene"] = _text(body, "scene")
        if data["scene"] and data["scene"] not in [code for code, *_ in trend["scenes"]]:
            raise Invalid("scene", "Выбери место из списка.")
        if key == "tool_trend_video":
            data["aspect"] = _text(body, "aspect")
            if data["aspect"] not in ("9:16", "16:9"):  # Mischief не снимает квадрат
                raise Invalid("aspect", "Выбери формат видео.")
            data["seconds"] = body.get("seconds", 5)
            if type(data["seconds"]) is not int or data["seconds"] not in tools.TREND_SECONDS:
                raise Invalid("seconds", "Выбери длину ролика.")
    elif key == "tool_photoshoot":
        data["style"] = _text(body, "style")
        if data["style"] not in tools.PHOTOSHOOT_STYLES:
            raise Invalid("style", "Выбери стиль фотосессии.")
    elif key == "tool_multi":
        data["prompt"] = _text(body, "prompt")
        _validate(data["prompt"])
    elif key == "tool_product":
        title = _text(body, "title")
        if len(title) > 60 or len(title.splitlines()) != 1:
            raise Invalid("title", "Напиши заголовок одной строкой до 60 символов.")
        _validate(title)
        benefits = body.get("benefits", [])
        if not isinstance(benefits, list) or len(benefits) > 3 or any(
                not isinstance(b, str) or not b.strip() or len(b.splitlines()) != 1 for b in benefits):
            raise Invalid("benefits", "Укажи до трёх преимуществ, каждое одной строкой.")
        if benefits:
            _validate("\n".join(benefits))
        data.update(title=title, benefits=[b.strip() for b in benefits])
    return data


@_post
async def tool(uid, body):
    data = _tool_data(uid, body)
    key = data["key"]
    low, high = chat._LIMITS.get(key, (1, 1))
    photos = body.get("photos")
    if not isinstance(photos, list) or not low <= len(photos) <= high:
        count = str(low) if low == high else f"от {low} до {high}"
        raise Invalid("photos", f"Пришли {count} фото.")
    seconds, media = data.get("seconds", 0), None
    if key in chat._CONSENT:
        seconds, media = await _media(key, body)
    images = [await asyncio.to_thread(_photo, uri) for uri in photos]
    return await _start(uid, body, data, images, seconds, media)


@_post
async def upscale(uid, body):
    image = await asyncio.to_thread(_photo, body.get("image"))
    return await _start(uid, body, {"key": "clarity_4x"}, [image])


async def run_upscale(image: bytes) -> bytes:
    """Тот же план 2×/4× с ограничением до 4,2 Мп, что и в чате."""
    from handlers_generation import _upscale_plan

    image, scale = await asyncio.to_thread(_upscale_plan, image)
    model, name = "fal-ai/clarity-upscaler", "Улучшение фото"
    result = await api._fal_queue_run(model, {
        "image_url": api._data_uri(image), "scale": scale, "creativity": 0.35, "resemblance": 0.85,
        "prompt": "masterpiece, best quality, highres, detailed",
        "negative_prompt": "(worst quality, low quality, normal quality:2)",
    }, model_name=name, log_tag="upscale")
    url = api._fal_extract_url(result, "image")
    if not url:
        raise api._fal_no_result_error(result, "image", name, model, "", result.get("_request_id", ""))
    return await api._fal_download(url, model_name=name, model_id=model)


def _track(task):
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)


def _check_price(uid, key, price, seconds):
    if key == "clarity_4x":
        cost = config.upscale_cost()
    else:
        if not tools.tool_visible(key, uid):
            raise Invalid("tool", "Инструмент сейчас недоступен.")
        cost = tools.tool_cost(key, seconds)
    if type(price) is not int or price != cost:
        raise Invalid("price", f"Цена изменилась. Теперь нужно {cost} кр.", 200, need=cost)
    return cost


def _credits(cost, have):
    return Invalid("credits", f"Нужно {cost} кр, на балансе {have} кр.", 200, need=cost, have=have)


def _repeat(data):
    """Что запомнить для кнопки «Повторить» в альбоме. Фото и записи клиента сюда не попадают."""
    keep = {k: data[k] for k in ("trend", "scene", "style", "aspect", "seconds", "prompt", "title", "benefits")
            if data.get(k)}
    return json.dumps(dict(keep, tool=data["key"]), ensure_ascii=False)


async def _start(uid, body, data, images, seconds=0, media=None):
    key = data["key"]
    price = body.get("price")
    job, paid = await common._webgen_dup(uid, body)
    if paid is not None:
        return paid
    video = key in chat._VIDEO
    cost = _check_price(uid, key, price, seconds)
    have = await db.get_credits(uid)
    if have < cost:
        raise _credits(cost, have)
    ok, error, click = await common._webgen_guard(uid, "video" if video else "photo")
    if not ok:
        return common._webgen_err_resp(error)
    started = False
    try:
        # За время ожидания БД админ мог изменить цену или выключить инструмент.
        cost = _check_price(uid, key, price, seconds)
        kind = "edit" if key == "clarity_4x" else "tg_tool"
        common._genvid_gc()
        state = dict(uid=uid, ts=time.time(), status="pending", kind="video" if video else "image",
                     items=[], url="", credits=have - cost, msg="",
                     repeat=_repeat(data), info=gen_caption.tool_info(data))
        if not await db.webgen_job_start(job, uid, kind, key, cost, params=data.get("trend", ""),
                                         worker=common._WORKER_ID):
            raise _credits(cost, await db.get_credits(uid))
        # Старый /video-status принимает строковый ключ без проверки владельца.
        common._GENVID_JOBS[("gen", job)] = state

        async def run():
            state["running"] = True
            try:
                await _run_job(job, state, cost, data, images, media)
            finally:
                await common._webgen_done(uid, click)

        async def cancelled_before_start():
            try:
                await _failed(job, state, cost, key, None)
            finally:
                await common._webgen_done(uid, click)

        def done(task):
            # При отмене до первого шага корутины её finally не запускается.
            if task.cancelled() and not state.get("running"):
                _track(asyncio.create_task(cancelled_before_start()))

        coro = run()
        try:
            task = asyncio.create_task(coro)
        except Exception as exc:
            coro.close()
            await _failed(job, state, cost, key, exc)
            raise
        task.add_done_callback(done)
        _track(task)
        started = True
        return dict(job=job, cost=cost, credits=have - cost)
    finally:
        if not started:
            await common._webgen_done(uid, click)


async def _failed(job, state, cost, key, exc):
    uid = state["uid"]
    reason = common._webgen_reason_short(exc) if exc else "остановка"
    refunded = await db.webgen_job_finish_refund(job, reason, uid, cost)
    message = await common._webgen_fail(uid, f"Фотобудка {key}", exc) if exc else "Генерация прервана."
    state.update(status="error", msg=f"{message} {common.generation_refund_text(refunded)}")
    try:
        state["credits"] = await db.get_credits(uid)
    except Exception:
        logging.warning("Фотобудка: не удалось получить баланс uid=%s", uid)


async def _generate(data, images, media):
    key = data["key"]
    if key == "clarity_4x":
        return await run_upscale(images[0])
    if key != "tool_recast":
        return await chat._generate(data, images, media)
    # Ссылка нужна только поставщику, до завершения запроса.
    token = common._genimg_put(*media)
    try:
        url = f"{common.WEBAPP_BASE_URL.rstrip('/')}/genimg?t={token}"
        return await chat._generate(data, images, url)
    finally:
        common._GENIMG_CACHE.pop(token, None)


async def _run_job(job, state, cost, data, images, media):
    key = data["key"]
    video = state["kind"] == "video"
    try:
        box = gen_files.track()
        title = "Улучшить фото 4x" if key == "clarity_4x" else chat._name(data)
        result = await _generate(data, images, media)
        files = result if isinstance(result, list) else [result]
        count = 4 if key == "tool_photoshoot" else 1
        if len(files) != count or not all(isinstance(raw, bytes) and raw for raw in files):
            raise GenError("no_output", "Не удалось получить результат целиком.")
        items = [dict(token=common._genimg_put(raw, "video/mp4" if video else api._mime_of(raw)), fid="")
                 for raw in files]
    except asyncio.CancelledError:
        await _failed(job, state, cost, key, None)
        raise
    except Exception as exc:
        await _failed(job, state, cost, key, exc)
        return

    # Сохраняем оригиналы до отправки. Клиент прекращает опрос при done,
    # поэтому сначала дожидаемся file_id, ссылки и записи в историю.
    state["items"] = items
    try:
        await _complete(job, state, cost, key, files, title)
        if video:
            await gen_files.remember(items[0]["fid"], box)
    finally:
        state["status"] = "done"


async def _complete(job, state, cost, key, files, title):
    uid = state["uid"]
    video = state["kind"] == "video"
    number = None
    try:
        if not await db.webgen_job_finish(job, "done"):
            logging.warning("Фотобудка: закрытие задачи %s не подтверждено", job)
        config._record_generation(uid, config._video_history if video else config._photo_history)
        number = await db.log_gen(uid, "video" if video else "edit", key, cost)
        state["credits"] = await db.get_credits(uid)
        await common.check_expiring_credits(uid)
    except Exception as exc:
        logging.warning("Фотобудка: учёт uid=%s: %s", uid, type(exc).__name__)
    caption = gen_caption.build(title, cost, left=await gen_caption.balance(uid), raw=files if len(files) > 1 else files[0],
                                video=video, number=number, **state.get("info", {}))
    # Оригинал без отправки живёт только в памяти, поэтому при сбое Telegram пробуем ещё.
    for pause in (2, 8, 0):
        try:
            await _send(state, files, caption)
            break
        except Exception as exc:
            logging.warning("Фотобудка: отправка uid=%s: %s", uid, type(exc).__name__)
            if any(item["fid"] for item in state["items"]):
                break  # оригинал уже в чате, второй раз не шлём
            await asyncio.sleep(pause)
    try:
        await _history(state, files, title)
    except Exception as exc:
        logging.warning("Фотобудка: история uid=%s: %s", uid, type(exc).__name__)


async def _send(state, files, caption):
    uid, items, first = state["uid"], state["items"], files[0]
    bot = common.bot
    if state["kind"] == "video":
        if len(first) > chat._VIDEO_LIMIT:
            url = await api.upload_large_file(first, "original.mp4")
            if url:
                state["url"] = url
                await bot.send_message(uid, f"{caption}\nСкачать (ссылка 24ч): {url}",
                                       parse_mode="HTML", disable_web_page_preview=True)
        else:
            sent = await bot.send_video(uid, BufferedInputFile(first, "video.mp4"),
                                        caption=caption, parse_mode="HTML", supports_streaming=True)
            items[0]["fid"] = sent.video.file_id
    elif len(files) == 4:
        album = [InputMediaDocument(media=chat._image_file(raw, i), caption=caption if i == 1 else None,
                                    parse_mode="HTML")
                 for i, raw in enumerate(files, 1)]
        sent = await bot.send_media_group(uid, media=album)
        for item, message in zip(items, sent):
            item["fid"] = message.document.file_id
    else:
        sent = await bot.send_document(uid, chat._image_file(first), caption="📎 Оригинал без сжатия")
        items[0]["fid"] = sent.document.file_id
        await bot.send_photo(uid, chat._image_file(first), caption=caption, parse_mode="HTML")


def _thumbnail(raw, video):
    try:
        if video:
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "video.mp4"
                path.write_bytes(raw)
                raw = subprocess.run([
                    api.ffmpeg_bin(), "-nostdin", "-v", "error", "-protocol_whitelist", "file",
                    "-f", "mov", "-i", str(path), "-frames:v", "1", "-vf",
                    "scale=480:480:force_original_aspect_ratio=decrease",
                    "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1",
                ], timeout=30, capture_output=True, check=True).stdout
        with Image.open(io.BytesIO(raw)) as image:
            image.thumbnail((480, 480))
            thumb = ImageOps.exif_transpose(image).convert("RGB")
            for quality in (82, 60, 40):
                buf = io.BytesIO()
                thumb.save(buf, "JPEG", quality=quality)
                uri = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
                if len(uri) <= 250000:
                    return uri
    except (ValueError, OSError, subprocess.SubprocessError, Image.DecompressionBombError):
        pass
    return ""


async def _history(state, files, title):
    uid, kind = state["uid"], state["kind"]
    thumbs = [await asyncio.to_thread(_thumbnail, raw, kind == "video") for raw in files]
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        # Как в hist-add, таблицы может ещё не быть у новой установки.
        await conn.execute("CREATE TABLE IF NOT EXISTS gen_history ("
                           "id BIGSERIAL PRIMARY KEY, user_id BIGINT, uri TEXT, prompt TEXT, "
                           "created_at TIMESTAMPTZ DEFAULT NOW())")
        await conn.execute("ALTER TABLE gen_history ADD COLUMN IF NOT EXISTS kind TEXT DEFAULT 'image', "
                           "ADD COLUMN IF NOT EXISTS fid TEXT, ADD COLUMN IF NOT EXISTS repeat TEXT")
        for item, uri in zip(state["items"], thumbs):
            await conn.execute("INSERT INTO gen_history (user_id, uri, prompt, kind, fid, repeat) "
                               "VALUES ($1,$2,$3,$4,$5,$6)", uid, uri, title[:200], kind, item["fid"] or None,
                               state.get("repeat"))
        await conn.execute("DELETE FROM gen_history WHERE user_id=$1 AND id NOT IN "
                           "(SELECT id FROM gen_history WHERE user_id=$1 ORDER BY id DESC LIMIT 40)", uid)


@_post
async def job_status(uid, body):
    job = _text(body, "job")
    state = common._GENVID_JOBS.get(("gen", job))
    if state is not None:
        if state["uid"] != uid:
            raise Invalid("notfound", "Задача не найдена.", 404)
        return {k: state[k] for k in ("status", "kind", "items", "url", "credits", "msg")}

    pool = await db.get_pool()
    row = await pool.fetchrow("SELECT status, kind, model_key, refunded FROM webgen_jobs "
                              "WHERE job_id=$1 AND user_id=$2", job, uid)
    if not row:
        raise Invalid("notfound", "Задача не найдена.", 404)
    video = row["kind"] in ("video", "anim") or row["model_key"] in chat._VIDEO
    status = {"running": "pending", "done": "done"}.get(row["status"], "error")
    msg = ""
    if status == "done":
        msg = "Результат в чате с ботом"
    elif status == "error":
        msg = common.generation_refund_text(bool(row["refunded"]))
    return dict(status=status, kind="video" if video else "image", items=[], url="",
                credits=await db.get_credits(uid), msg=msg)


def _history_id(body):
    value = body.get("id")
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,19}", value):
        value = int(value)
    if type(value) is not int or not 0 < value < 2**63:
        raise Invalid("id", "Выбери запись в истории.")
    return value


@_post
async def hist_del(uid, body):
    record = _history_id(body)
    pool = await db.get_pool()
    await pool.execute("DELETE FROM gen_history WHERE id=$1 AND user_id=$2", record, uid)
    return {}


async def _history_row(uid, body):
    """Запись альбома самого клиента: по номеру или по file_id."""
    pool = await db.get_pool()
    fid = body.get("fid")
    if isinstance(fid, str) and 0 < len(fid) <= 400:
        row = await pool.fetchrow("SELECT fid, kind, prompt, repeat, created_at FROM gen_history WHERE fid=$1 AND user_id=$2 LIMIT 1", fid, uid)
    else:
        row = await pool.fetchrow("SELECT fid, kind, prompt, repeat, created_at FROM gen_history WHERE id=$1 AND user_id=$2", _history_id(body), uid)
    if not row or not row["fid"]:
        raise Invalid("nosrc", "Полного файла здесь уже нет. Он остался в чате с ботом.", 200)
    return row


async def _history_file(uid, body):
    row = await _history_row(uid, body)
    return row["fid"], row["kind"] == "video"


@_post
async def file_link(uid, body):
    """Ссылка на скачивание в полном размере."""
    fid, video = await _history_file(uid, body)
    if not video:
        raw = await _original(fid)
        mime = api._mime_of(raw)
        return dict(url="/genimg?t=" + common._genimg_put(raw, mime),
                    name="neirosetka." + ("jpg" if "jpeg" in mime else "png"))
    try:
        await common.bot.get_file(fid)
    except Exception as exc:   # больше 20 МБ: нужен оригинал у поставщика
        url = await gen_files.source(fid)
        if not url or not await gen_files.alive(url):
            raise Invalid("big", "Ролик большой и хранится только в Telegram. Нажми «Прислать в чат» и сохрани его оттуда.",
                          200) from exc
    return dict(url="/genvidf?fid=" + quote(fid, safe=""), name="neirosetka.mp4")


@_post
async def to_chat(uid, body):
    """Ещё раз прислать работу из альбома в чат. Размер не важен: файл уже в Telegram."""
    row = await _history_row(uid, body)
    fid, video = row["fid"], row["kind"] == "video"
    note = dict(caption=gen_caption.album(row), parse_mode="HTML")
    try:
        if video:
            await common.bot.send_video(uid, fid, **note, supports_streaming=True)
        else:
            try:
                await common.bot.send_document(uid, fid, **note)
            except Exception:      # у старых записей сохранено фото, а не файл
                await common.bot.send_photo(uid, fid, **note)
    except Exception as exc:
        logging.warning("Фотобудка: повтор в чат uid=%s: %s", uid, type(exc).__name__)
        raise Invalid("send", "Не получилось прислать. Открой чат с ботом, нажми «Старт» и попробуй ещё раз.", 200) from exc
    return {}


@_post
async def hist_src(uid, body):
    record = _history_id(body)
    pool = await db.get_pool()
    fid = await pool.fetchval("SELECT fid FROM gen_history WHERE id=$1 AND user_id=$2 AND kind='image'",
                              record, uid)
    if not fid:
        raise Invalid("nosrc", "Оригинал фото недоступен.", 200)
    raw = await _original(fid)
    return dict(token=common._genimg_put(raw, api._mime_of(raw)))


async def _original(fid):
    try:
        file = await common.bot.get_file(fid)
        buf = await common.bot.download_file(file.file_path)
        raw = buf.read() if hasattr(buf, "read") else buf
        # Старый hist-add принимал fid от клиента. Не выдаём произвольные файлы как фото.
        await asyncio.to_thread(_check_image, raw)
    except Exception as exc:
        raise Invalid("nosrc", "Не удалось загрузить оригинал фото.", 200) from exc
    return raw

