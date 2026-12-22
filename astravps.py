"""AstraVPS reseller v1. Never include supplier bodies or headers in errors."""
import asyncio
import hashlib
import hmac
import logging
import os
import time
from math import ceil
from urllib.parse import urlencode

from aiohttp import ClientError, ClientSession, ClientTimeout

BASE = "https://astravps.co/api/reseller/v1"
OUR_ERROR = "Это ошибка на нашей стороне, мы уже разбираемся."
BEFORE_PAYMENT = OUR_ERROR + " Деньги не списаны. Попробуй другой тариф или зайди чуть позже."
UNAVAILABLE = "Сервис серверов временно не отвечает. Попробуй чуть позже."
MESSAGES = {
    "not_found": "Сервер не найден. Обнови список серверов.",
    "operation_in_progress": "Сервер выполняет прошлую операцию, попробуй через минуту.",
    "network_reconciliation_required": "Поддержке нужно проверить сеть сервера. Повторно платить не нужно.",
    "refund_requires_reconciliation": "Сервер не удалён. Обратись в поддержку для проверки оплаты.",
    "backup_schedule_unavailable": UNAVAILABLE,
    "temporarily_unavailable": UNAVAILABLE,
    "unsupported_guest": "Для этой ОС нужна ручная настройка. Напиши в поддержку.",
    "ipv6_unavailable": "Здесь IPv6 недоступен. Выбери другую страну.",
    "ipv6_already_assigned": "IPv6 уже подключён. Для нового адреса выбери смену подсети.",
    "ipv6_not_assigned": "Сначала подключи IPv6.",
    "ipv6_disabled_in_guest": "Включи IPv6 в настройках сервера и попробуй ещё раз.",
    "invalid_os": "Эта ОС недоступна. Выбери другую систему.",
    "os_unavailable": "Эта ОС недоступна. Выбери другую систему.",
    "idempotency_conflict": "Заказ требует сверки. Не плати повторно.",
    "no capacity in location": "В этой стране закончились места, выбери другую.",
    "windows_requires_2cpu_4gb_30gb": "Для Windows выбери тариф от 2 CPU, 4 ГБ RAM и 30 ГБ диска.",
}


class AstraError(ValueError):
    def __init__(self, status=0, code="", *, retry=0, unknown=False, refunded=False, operation=None):
        self.status, self.code, self.retry, self.unknown = status, code, retry, unknown
        self.refunded = refunded
        self.operation = operation or {}
        self.before_payment = False
        if status >= 500 or status in (408, 429) or (not status and code == "unavailable"):
            message = UNAVAILABLE
        elif status in (401, 402, 403):
            message = OUR_ERROR
        else:
            message = MESSAGES.get(code, OUR_ERROR)
        super().__init__(message)

    def __str__(self):
        message = super().__str__()
        return BEFORE_PAYMENT if self.before_payment and message == OUR_ERROR else message


def _log_field(value, api_key, key):
    if not isinstance(value, str):
        return None
    for secret in (api_key, key):
        if secret:
            value = value.replace(secret, "[redacted]")
    return value[:120]


def signature(timestamp, raw, supplied, now=None):
    secret = os.getenv("ASTRAVPS_WEBHOOK_SECRET", "").strip()
    if not secret or not timestamp or not timestamp.isascii() or not timestamp.isdigit() or len(timestamp) > 12:
        return False
    if abs((time.time() if now is None else now) - int(timestamp)) > 300:
        return False
    digest = hmac.new(secret.encode(), timestamp.encode() + b"." + raw, hashlib.sha256)
    return hmac.compare_digest(("sha256=" + digest.hexdigest()).encode(), (supplied or "").encode())


class AstraVPS:
    def __init__(self):
        self._retry_at = {}

    @property
    def ready(self):
        return bool(os.getenv("ASTRAVPS_API_KEY", "").strip())

    async def _request(self, method, path, body=None, key=None):
        if not self.ready:
            raise AstraError(401)
        # Interactive requests must respect the same cooldown as the paid worker.
        if path in self._retry_at:
            wait = ceil(self._retry_at[path] - time.monotonic())
            if wait > 0:
                raise AstraError(503, retry=wait)
            self._retry_at.pop(path, None)
        api_key = os.environ["ASTRAVPS_API_KEY"].strip()
        headers = {"Authorization": "Bearer " + api_key}
        if key:
            headers["Idempotency-Key"] = key
        try:
            async with ClientSession(timeout=ClientTimeout(total=20, connect=6)) as session:
                async with session.request(method, BASE + path, headers=headers, json=body,
                                           allow_redirects=False) as response:
                    retry = response.headers.get("Retry-After", "")
                    retry = int(retry) if retry.isascii() and retry.isdigit() and len(retry) <= 9 else 0
                    if retry and response.status in (429, 503) and path.startswith("/servers/"):
                        self._retry_at[path] = time.monotonic() + retry
                    try:
                        data = await response.json(content_type=None)
                    except ValueError:
                        data = None
                    valid = isinstance(data, dict)
                    if not valid:
                        data = {}
                    if not 200 <= response.status < 300:
                        logging.warning("Astra VPS %s %s status=%s error=%r hint=%r",
                                        method, path.partition("?")[0], response.status,
                                        _log_field(data.get("error"), api_key, key),
                                        _log_field(data.get("hint"), api_key, key))
                    nested = data.get("operation") or {}
                    op = data.get("operation_status") or nested.get("status") or data.get("status")
                    # A status GET can return ok:false for an existing operation.
                    # Keep its identity and flags for correlation before any refund.
                    tracking = (path.startswith("/servers/") and
                                op in ("cancelled", "paused", "requires_review", "queued", "running", "retry"))
                    if (not 200 <= response.status < 300 or data.get("outcome_unknown")
                            or (data.get("ok") is False and not tracking)):
                        correlated = data.get("request_correlated") is not False and not (
                            response.status == 409 and data.get("error") == "operation_in_progress"
                            and data.get("charged_rub") == 0 and not data.get("accepted"))
                        operation = {k: data[k] for k in ("operation_id", "service_id", "id", "request_correlated")
                                     if k in data}
                        operation["operation"] = {k: nested[k] for k in ("id", "service_id") if k in nested}
                        raise AstraError(response.status, str(data.get("error", "")), retry=retry,
                                         operation=operation,
                                         unknown=bool(data.get("outcome_unknown") or correlated and (
                                             data.get("support_required") or op == "needs_reconciliation"
                                             or data.get("accepted") or tracking)),
                                         refunded=bool(correlated and not data.get("outcome_unknown") and (
                                             data.get("refunded") is True or op == "refunded"
                                             or (op == "cancelled" and nested.get("refunded") is True))))
                    if not valid and response.status != 204:
                        raise AstraError()
                    if retry:
                        data["retry_after"] = retry
                    if response.status == 202:
                        data["pending"] = True
                        if response.headers.get("Location"):
                            data.setdefault("status_url", response.headers["Location"])
                    return data
        except AstraError:
            raise
        except (asyncio.TimeoutError, ClientError):
            raise AstraError(code="unavailable") from None
        except ValueError:
            raise AstraError() from None

    async def catalog(self):
        return await self._request("GET", "/catalog")

    async def os(self):
        return await self._request("GET", "/os")

    async def balance(self):
        return await self._request("GET", "/balance")

    async def quote(self, spec):
        return await self._request("POST", "/quote", spec)

    async def create(self, fields, oid):
        return await self._request("POST", "/servers", fields, oid)

    async def operation(self, url, *, sid=None):
        # Follow only reseller API paths. Never forward Bearer to an arbitrary URL.
        if not isinstance(url, str):
            raise AstraError(unknown=True)
        if url.startswith(BASE + "/"):
            path = url[len(BASE):]
        elif url.startswith("/api/reseller/v1/"):
            path = url[len("/api/reseller/v1"):]
        else:
            raise AstraError(unknown=True)
        resource = path.partition("?")[0]
        if ".." in path or "\\" in path or "%" in resource or "#" in path:
            raise AstraError(unknown=True)
        if (sid is not None and resource.startswith("/servers/")
                and resource.split("/")[2] != str(sid)):
            raise AstraError(unknown=True)
        return await self._request("GET", path)

    async def servers(self):
        return (await self._request("GET", "/servers"))["servers"]

    async def server(self, sid):
        result = await self._request("GET", f"/servers/{int(sid)}")
        server = result.get("server") or {}
        if server.get("id") != sid:
            raise AstraError()
        if result.get("retry_after"):
            server["retry_after"] = result["retry_after"]
        return server

    async def action(self, sid, action, body=None, *, key=None):
        if action not in ("start", "stop", "reboot", "reinstall", "password", "rename", "renew", "vnc"):
            raise ValueError("Неизвестное действие.")
        if action == "renew" and not key:
            raise ValueError("Нужен номер заказа.")
        return await self._request("POST", f"/servers/{int(sid)}/{action}", body, key)

    async def option(self, sid, action):
        if action not in ("extra-ipv4", "backups", "backups/copies", "ipv6"):
            raise ValueError("Неизвестная опция.")
        return await self._request("GET", f"/servers/{int(sid)}/{action}")

    async def change(self, sid, action, key, body=None):
        if not key or action not in ("upgrade", "change-ip", "add-ip", "backups", "ipv6/add",
                                     "ipv6/change", "backups/restore-requests", "ipv6/delete", "backups/off"):
            raise ValueError("Проверь действие и номер операции.")
        if action in ("ipv6/delete", "backups/off"):
            return await self._request("DELETE", f"/servers/{int(sid)}/{action.split('/')[0]}", key=key)
        return await self._request("POST", f"/servers/{int(sid)}/{action}", body, key)

    async def option_status(self, sid, action, *, operation_id=None, request_key=None):
        if action not in ("change-ip", "add-ip", "ipv6") or not (operation_id or request_key):
            raise ValueError("Неизвестная операция.")
        query = dict(operation_id=operation_id) if operation_id else dict(request_key=request_key)
        return await self._request("GET", f"/servers/{int(sid)}/{action}/status?" + urlencode(query))

    async def delete(self, sid):
        return await self._request("DELETE", f"/servers/{int(sid)}")


client = AstraVPS()
