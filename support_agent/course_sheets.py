"""Owner 25.11.2026: course bonus — check the client's course e-mail in the owner's Google Sheets.

The sheets are read by the owner's Google Apps Script web app (see course_sheets_apps_script.gs):
the bot sends the e-mail and a secret token, the script answers with the row it found.
A tick in the «Подписка» / «Подписка Codex» column = the bonus month is due.
Nothing is stored: the e-mail lives only in memory for the time of the check.
"""
import json
import logging
import os
import re
import time

EMAIL = re.compile(r'[\w.+-]+@[\w-]+(?:\.[\w-]+)+')
_MEMORY = {}  # chat id → (e-mail, time); never written to the database
_TTL = 3600


def remember(chat, raw):
    match = EMAIL.search(str(raw or ''))
    if match:
        _MEMORY[chat] = (match.group(0).strip('.').casefold(), time.time())


def recall(chat):
    value = _MEMORY.get(chat)
    if value and time.time() - value[1] < _TTL:
        return value[0]
    return ''


def _clean(value):
    """Railway values pasted with spaces, quotes or «Имя = значение» still work."""
    value = str(value or '').strip().strip('\'"«»').strip()
    if '=' in value and not value.startswith('http'):
        value = value.split('=', 1)[1].strip().strip('\'"').strip()
    return value


def configured():
    return bool(os.getenv('COURSE_SHEETS_URL') and os.getenv('COURSE_SHEETS_TOKEN'))


def _why(status, body):
    """Человеческая причина, почему ответ скрипта — не JSON (05.12.2026: в карточке
    стояло голое «JSONDecodeError», и было непонятно, что чинить)."""
    low = (body or '')[:4000].lower()
    if 'accounts.google.com' in low or 'servicelogin' in low or 'sign in' in low or 'войдите' in low:
        return ('Google просит вход: в Apps Script → Развернуть → Управление развертываниями '
                'поставьте «Кто имеет доступ: Все» и обновите ссылку COURSE_SHEETS_URL')
    if 'exceeded maximum execution time' in low or 'превышено максимальное время' in low:
        return 'скрипт не уложился в лимит времени Google — таблиц стало слишком много или они тяжёлые'
    if 'script function not found' in low or 'функция скрипта не найдена' in low:
        return 'в скрипте нет функции doGet — проверьте, что развернута нужная версия'
    if status == 404 or 'unable to open the file' in low or 'не удалось открыть файл' in low:
        return 'адрес скрипта не найден — развертывание удалено или ссылка устарела'
    if status in (429, 500, 502, 503, 504) or 'service unavailable' in low or 'try again later' in low:
        return f'Google временно не отвечает (HTTP {status}) — повторите позже'
    if 'typeerror' in low or 'referenceerror' in low or 'exception' in low or 'ошибка' in low:
        snippet = re.sub(r'<[^>]+>', ' ', body or '')
        snippet = re.sub(r'\s+', ' ', snippet).strip()[:160]
        return 'скрипт упал с ошибкой: ' + snippet
    snippet = re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', body or '')).strip()[:120]
    return f'скрипт ответил не JSON (HTTP {status})' + (': ' + snippet if snippet else ', пустой ответ')


async def _fetch(email):
    import aiohttp
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=90)) as session:
        async with session.get(_clean(os.environ['COURSE_SHEETS_URL']),
                               params={'email': email, 'token': _clean(os.environ['COURSE_SHEETS_TOKEN'])},
                               allow_redirects=True) as response:
            return response.status, await response.text()


def _parse(body):
    text = (body or '').lstrip('\ufeff').strip()
    try:
        return json.loads(text)
    except ValueError:
        # иногда Apps Script отдаёт JSON, обёрнутый в HTML или callback(...)
        match = re.search(r'\{.*\}', text, re.S)
        if match:
            try:
                return json.loads(match.group(0))
            except ValueError:
                pass
    return None


async def check(email, *, exclude=()):
    """{'status': eligible|not_eligible|not_found|error|off, 'sheet_url', 'sheet_name', 'tab', 'row', 'tariff', 'curator', 'name'}"""
    if not configured():
        return {'status': 'off'}
    if not EMAIL.fullmatch(str(email or '')):
        return {'status': 'error', 'reason': 'нет почты'}
    data, why = None, ''
    for attempt in range(2):  # Google Apps Script после простоя иногда отвечает страницей ошибки — пробуем ещё раз
        try:
            status, body = await _fetch(email)
        except Exception as exc:
            logging.warning('Course sheet check failed: %s', type(exc).__name__)
            why = 'нет связи со скриптом таблиц' + (' (таймаут)' if 'Timeout' in type(exc).__name__ else '')
        else:
            data = _parse(body)
            if isinstance(data, dict):
                break
            why = _why(status, body)
            logging.warning('Course sheet: not JSON, HTTP %s', status)
        if attempt == 0:
            import asyncio
            await asyncio.sleep(3)
    if not isinstance(data, dict):
        return {'status': 'error', 'reason': why or 'непонятный ответ скрипта'}
    if data.get('error'):
        return {'status': 'error', 'reason': 'скрипт: ' + str(data.get('error'))[:150]}
    # The original deployment returns one row. Also accept a list of course matches.
    distinct = set()
    matches = data.get('matches')
    if isinstance(matches, list):
        valid = [r for r in matches if isinstance(r, dict) and r.get('eligible') is True]
        if valid:
            distinct = {sheet_key(r) for r in valid} - {''}
            candidate = next((r for r in valid if sheet_key(r) and sheet_key(r) not in exclude), valid[0])
            data = dict(candidate, found=True)
    if not data.get('found'):
        return {'status': 'not_found'}
    keep = {key: str(data.get(key) or '')[:200] for key in ('sheet_url', 'sheet_name', 'tab', 'row', 'tariff', 'curator', 'name')}
    if len(distinct) >= 2:
        keep['confirmed_sheets'] = sorted(distinct)
    return dict(keep, status='eligible' if data.get('eligible') is True else 'not_eligible')


def sheet_key(result):
    """Keep only a fingerprint of the spreadsheet, never an address or a student row."""
    import hashlib
    url = str(result.get('sheet_url') or '')
    match = re.search(r'/spreadsheets/d/([\w-]+)', url)
    name = match[1] if match else url.split('#')[0].split('?')[0] or result.get('sheet_name')
    return hashlib.sha256(name.encode()).hexdigest() if name else ''


def checked_sheets(store, chat):
    rows = store.db.execute("SELECT key FROM settings WHERE key LIKE ?", (f'course:{chat}:%',))
    return {row[0].split(':')[-1] for row in rows}


ELIGIBLE = (
    'Проверил — по этой почте бонусная подписка на месяц положена 🎉\n\n'
    'Можно выбрать один сервис:\n\n'
    '• **ChatGPT Plus** — подписка на ваш аккаунт ChatGPT. Без входа в аккаунт оформить нельзя: пришлите почту и пароль '
    'от ChatGPT или токен аккаунта:\n'
    '1. Войдите на chatgpt.com в браузере.\n'
    '2. В том же браузере откройте chatgpt.com/api/auth/session\n'
    '3. Выделите весь текст (Ctrl+A) и скопируйте (Ctrl+C).\n'
    '4. Вставьте его в Блокнот, сохраните как .txt и пришлите сюда одним файлом.\n'
    'Если на аккаунте ещё действует подписка, бонус оформим, когда аккаунт перейдёт на бесплатный тариф — напишите тогда.\n\n'
    '• **Claude Pro** — *важно знать заранее:* нужна верификация личности (подходят иностранные документы — например, казахстанские, по ним шансы выше; из российских — '
    'только загранпаспорт РФ, проходит примерно в половине случаев); Claude может заблокировать аккаунт, '
    'гарантии прохождения нет. Если оформление уже начали, при блокировке или неудачной верификации замены и возврата нет. Если выбираете Claude, напишите '
    '«Claude, согласен(на) с рисками» — Александр продолжит оформление.\n\n'
    'Напишите, что выбираете 🙂')

NOT_ELIGIBLE = (
    'Проверил: по этой почте бонусная подписка в списке курса пока не отмечена, поэтому оформить бонусный месяц '
    'сейчас не получится.\n\n'
    'Пожалуйста, уточните этот момент у поддержки курса. Если подписку вам одобрят, напишите сюда ещё раз — '
    'проверю снова.')

NOT_FOUND = (
    'Эту почту не нашёл в списках курса. Проверьте, пожалуйста, что это именно почта, на которую вы регистрировались '
    'на курсе, и пришлите её ещё раз. Если почта верная, уточните у поддержки курса, внесли ли вас в список.')


def owner_card(identity, email, result):
    import html
    esc = lambda v: html.escape(str(v or ''), quote=False)
    status = result.get('status')
    head = {'eligible': '✅ бонус ПОЛОЖЕН — клиенту отправлен выбор ChatGPT / Claude',
            'not_eligible': '❌ бонус НЕ положен — клиенту отказано, отправлен к поддержке курса',
            'not_found': '❓ почта не найдена в таблицах — клиента попросили проверить почту',
            'error': '⚠️ таблицы не прочитались — проверьте вручную',
            'review': '⚠️ второй курс пока не подтверждён — проверьте вручную',
            'repeat': '⚠️ повторное обращение за бонусом — проверьте таблицы',
            'off': '⚠️ проверка по таблицам не подключена — проверьте вручную'}.get(status, '⚠️ проверьте вручную')
    lines = [esc(identity), '🎓 <b>КЛИЕНТ С КУРСА</b>', '━━━━━━━━━━━━', head,
             '📧 Почта: <code>' + esc(email or 'не распознана, см. переписку') + '</code>']
    if result.get('name'):
        lines.append('👤 Участник: ' + esc(result['name']))
    if result.get('tariff'):
        lines.append('🏷 Тариф курса: <b>' + esc(result['tariff']) + '</b>')
    if result.get('curator'):
        lines.append('🧑‍🏫 Куратор: ' + esc(result['curator']))
    if result.get('sheet_url'):
        lines.append('📊 Таблица: <a href="' + esc(result['sheet_url']) + '">' + esc(result.get('sheet_name') or 'открыть') + '</a>'
                     + (' · лист «' + esc(result['tab']) + '»' if result.get('tab') else '')
                     + (' · строка ' + esc(result['row']) if result.get('row') else ''))
    if result.get('reason'):
        lines.append('<i>' + esc(result['reason']) + '</i>')
    return '\n'.join(lines)


_ASKED = re.compile(r'(?i)почт\w*[^.\n]{0,60}(?:курс|регистрир)|бонус')
_COURSE = re.compile(r'(?i)курс(?!ор)|куратор|бонус(?!\w*\s+монет)|\bвип\b|\bvip\b|положен\w*[^.\n]{0,30}(?:подписк|месяц|тариф)|подарочн|бесплатн\w*\s+(?:месяц|подписк)')


def course_email_turn(burst, history):
    """The current message carries an e-mail and the chat is about the course bonus (recent turns)."""
    if not EMAIL.search(str(burst or '')) and '[email скрыт]' not in str(burst or ''):
        return False
    if ordinary_purchase(burst):
        return False
    if _COURSE.search(str(burst or '')) or _START_COURSE.search(str(burst or '')):
        return True
    for message in reversed(list(history or [])[-8:]):
        text = str((message or {}).get('text') or '')
        role = (message or {}).get('role')
        if role == 'client' and ordinary_purchase(text):
            return False
        if role in ('assistant', 'owner') and _ASKED.search(text):
            return True
        if role == 'client' and (_COURSE.search(text) or _START_COURSE.search(text)):
            return True
    return False


# 30.11.2026: клиенты курса пишут «в рамках обучения мне доступна бонусная подписка», «мне сказали вам написать,
# чтобы оформить кодекс в рамках обучения» — без слов «курс» и «бонус». Помощник отвечал «Александр ответит» или
# общим текстом. Первое такое сообщение теперь всегда получает просьбу прислать почту с курса (её проверяем сами).
_START_COURSE = re.compile(r'(?i)(?:в\s+рамках|на|с|со|от|по|после|из|в)\s+(?:\w+\s+){0,2}?(?:обучени\w*|курс(?!ор)\w*)|'
                           r'куратор|(?:ученик|студент|участни\w*|выпускни\w*)\s+(?:\w+\s+)?курс|'
                           r'(?:\bвип\b|\bvip\b)[^.\n]{0,30}(?:подписк|тариф|доступ)|(?:подписк|тариф|доступ)\w*[^.\n]{0,30}(?:\bвип\b|\bvip\b)|'
                           r'бонусн\w*\s+(?:подписк|месяц|тариф|доступ)|'
                           r'положен\w*[^.\n]{0,30}(?:подписк|месяц|тариф)')
_START_WANT = re.compile(r'(?i)подписк|бонус|доступ|оформ|chat\s*gpt|чат\s*гпт|\bгпт|кодекс|codex|claude|клод|нейросет|'
                         r'месяц|напис|направ|сказал|положен|получ|активир|подар')
_START_NOT = re.compile(r'(?i)не\s+(?:с|из|по)\s+(?:курса|обучения)|бонусн\w*\s+монет|монетк|реферал|'
                        r'курс\s+(?:доллар|валют|рубл|обмен)|по\s+курсу|курсов\w*\s+(?:работ|проект)')
_CHECKED = re.compile(r'(?i)Проверил[ :—-]|Эту почту не нашёл|бонусная подписка на месяц положена')


def ordinary_purchase(text):
    return bool(re.search(r'(?i)\b(?:купить|покупк\w*|купил\w*|опла[тч]\w*|платить|заплат\w*|стоимость|цен[аыу])\b|сколько стоит', text)
                and not re.search(r'(?i)бонус|положен|бесплатн|подарочн|в рамках обучения|по программе курса', text))


def bonus_requested(context):
    """An earlier suggestion by the assistant cannot establish a client's goal."""
    text = context.get('burst') or ''
    from .shop_services import bot_learning
    if ordinary_purchase(text) or bot_learning(text):
        return False
    if context.get('course_bonus'):
        return True
    clients = [m.get('text') or '' for m in context.get('history', []) if m.get('role') == 'client']
    for message in [text, *reversed(clients[-6:])]:
        if ordinary_purchase(message):
            return False
        if not _START_NOT.search(message) and (_COURSE.search(message) or _START_COURSE.search(message)):
            return True
    return False


def course_start_turn(burst, history):
    """First message about the course bonus without an e-mail: 'new' | 'repeat' | ''."""
    text = str(burst or '')
    if EMAIL.search(text) or '[email скрыт]' in text:
        return ''
    from .shop_services import bot_learning
    if ordinary_purchase(text) or bot_learning(text) or _START_NOT.search(text) or not _START_COURSE.search(text) or not _START_WANT.search(text):
        return ''
    asked = False
    for message in list(history or [])[-10:]:
        role = (message or {}).get('role')
        said = str((message or {}).get('text') or '')
        if role == 'client' and (EMAIL.search(said) or '[email скрыт]' in said):
            return ''  # 04.12.2026 (3655, 4167): the course e-mail is already in the chat — do not ask for it again
        if role in ('assistant', 'owner') and _CHECKED.search(said):
            return ''  # the e-mail was already checked — the model continues from the result
        if role == 'owner':
            return ''  # Alexander is already talking to the client about it
        if role == 'assistant' and _ASKED.search(said):
            asked = True
    return 'repeat' if asked else 'new'


def course_start_text(burst, kind):
    codex = bool(re.search(r'(?i)кодекс|codex', str(burst or '')))
    if kind == 'repeat':
        text = ('Пришлите, пожалуйста, почту, с которой вы регистрировались на курсе, — сразу посмотрю по спискам курса, '
                'доступна ли вам бонусная подписка 🙂')
    else:
        text = ('Здравствуйте! Да, вы по адресу 🙂 Бонусную подписку с курса оформляем здесь.\n\n'
                'Пришлите, пожалуйста, почту, с которой вы зарегистрированы на курсе, — сразу посмотрю по спискам '
                'курса, доступен ли вам бонус, и подскажу следующий шаг.')
    if codex:
        text += '\n\nCodex входит только в подписку ChatGPT Plus — бонусный ChatGPT подойдёт и для работы в Codex.'
    return text
