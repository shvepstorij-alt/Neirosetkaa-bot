# -*- coding: utf-8 -*-
"""Скачивание готовых работ из мини-приложений (31.12.2026).

Бот может забрать из Telegram файл только до 20 МБ, а ролик на 30 секунд весит 30–45 МБ.
Поэтому рядом с file_id запоминаем адрес файла у fal (хранится там не меньше 7 дней)
и отдаём его клиенту через свой домен: чужую ссылку он не видит.
"""
import logging
from contextvars import ContextVar
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web

from db import get_pool

# Словарь заводит задача генерации, адрес кладёт в него generation_api._fal_download.
SOURCE: ContextVar = ContextVar("gen_source", default=None)
_HOSTS = (".fal.media", ".fal.ai", ".fal.run")
SCHEMA = ("CREATE TABLE IF NOT EXISTS gen_files (fid TEXT PRIMARY KEY, url TEXT NOT NULL, "
          "created_at TIMESTAMPTZ NOT NULL DEFAULT now())")


def _allowed(url) -> bool:
    part = urlsplit(url or "")
    return part.scheme == "https" and ("." + (part.hostname or "")).endswith(_HOSTS)


def track() -> dict:
    box = {}
    SOURCE.set(box)
    return box


def note(url):
    box = SOURCE.get()
    if box is not None and _allowed(url):
        box["url"] = url


async def remember(fid, box):
    """Связать отправленный в чат файл с оригиналом. Сбой не мешает выдаче."""
    if not fid or not (box or {}).get("url"):
        return
    try:
        pool = await get_pool()
        await pool.execute(SCHEMA)
        await pool.execute("INSERT INTO gen_files(fid,url) VALUES ($1,$2) ON CONFLICT (fid) DO UPDATE SET url=$2",
                           fid, box["url"])
        await pool.execute("DELETE FROM gen_files WHERE created_at < now() - interval '60 days'")
    except Exception as exc:
        logging.warning("gen_files: %s", type(exc).__name__)


async def source(fid) -> str:
    try:
        url = await (await get_pool()).fetchval("SELECT url FROM gen_files WHERE fid=$1", fid)
        return url if isinstance(url, str) and _allowed(url) else ""
    except Exception:          # таблицы ещё нет
        return ""


def download_headers(request, filename) -> dict:
    """Обычный просмотр или скачивание (?dl=1). Заголовки для скачивания требует Telegram."""
    if request.query.get("dl"):
        return {"Content-Disposition": f'attachment; filename="{filename}"',
                "Access-Control-Allow-Origin": "https://web.telegram.org"}
    return {"Content-Disposition": f'inline; filename="{filename}"'}


async def alive(url) -> bool:
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as s:
            async with s.head(url, allow_redirects=False) as r:
                return r.status == 200
    except Exception:
        return False


async def stream(url, request, filename="video.mp4"):
    """Отдаём файл по частям, не загружая его в память. Range нужен плееру на iPhone."""
    ask = {"Range": request.headers["Range"]} if request.headers.get("Range") else {}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=900, sock_read=60)) as s:
        async with s.get(url, headers=ask, allow_redirects=False) as r:
            if r.status not in (200, 206):
                return web.Response(status=404, text="not found")
            head = {k: r.headers[k] for k in ("Content-Length", "Content-Range") if k in r.headers}
            out = web.StreamResponse(status=r.status, headers={
                **head, "Content-Type": "video/mp4", "Accept-Ranges": "bytes", **download_headers(request, filename)})
            await out.prepare(request)
            if request.method != "HEAD":
                async for part in r.content.iter_chunked(256 * 1024):
                    await out.write(part)
            await out.write_eof()
            return out
