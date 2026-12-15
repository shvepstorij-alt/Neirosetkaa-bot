"""«Приветствую! Оплатил заказ #10502 / Сервис / Тариф / Номер FreeKassa / ID» —
the message the shop bot prepares for the client after payment (owner 13.11.2026).

The assistant answers with the next step for that service and tariff: send e-mail and
password, send the payment link, press the activation button, or wait for the account.
It never says the payment is confirmed on the client's word: the order is looked up in
the shop for this Telegram user, and an order that is not paid goes to Alexander.
"""
import html
import re

_HEAD = re.compile(r'(?i)оплатил\w*\s+заказ\s*(#?\s*[\w-]{1,40})')
_PAID_BOT = re.compile(r'(?i)оплата\s+прошла')
_BOT_ORDER = re.compile(r'(?i)номер\s+заказа:?\s*#?\s*(\d{3,12})')
_FIELD = {
    'service': re.compile(r'(?im)^\s*Сервис:\s*(.{1,80})$'),
    'plan': re.compile(r'(?im)^\s*Тариф:\s*(.{0,80})$'),
    'fk': re.compile(r'(?im)^\s*Номер\s+(?:FreeKassa|заказа):\s*(\d{3,18})\s*$'),
}


def parse(text):
    """The fields of the shop's paid-order message, or None for any other text."""
    value = str(text or '')
    head = _HEAD.search(value)
    service = _FIELD['service'].search(value)
    if (not head or not service) and _PAID_BOT.search(value):
        # Owner 24.11.2026: the bot's own «Оплата прошла! / ChatGPT - Pro 5× / Номер заказа: #11633», forwarded.
        number = _BOT_ORDER.search(value)
        line = next((ln for ln in value.splitlines() if re.search(r'\s[-–—]\s', ln)), '')
        line = re.sub(r'^[^A-Za-zА-Яа-яЁё]+', '', line).strip()
        if number and line:
            parts = re.split(r'\s+[-–—]\s+', line, maxsplit=1)
            return {'order': number.group(1), 'service': parts[0], 'plan': parts[1] if len(parts) == 2 else '', 'fk': ''}
    if not head or not service:
        return None
    number = re.sub(r'\D', '', head.group(1)) if '#' in head.group(1) or head.group(1).strip().isdigit() else ''
    plan = _FIELD['plan'].search(value)
    fk = _FIELD['fk'].search(value)
    service_text = ' '.join(service.group(1).split())
    plan_text = ' '.join(plan.group(1).split()) if plan else ''
    if not plan_text:
        # «Сервис: ✨ ChatGPT - Pro 5×» has no «Тариф:» line: the plan sits after the dash.
        parts = re.split(r'\s+[-–—]\s+', service_text, maxsplit=1)
        if len(parts) == 2:
            service_text, plan_text = parts[0], parts[1]
    return {'order': number, 'service': service_text, 'plan': plan_text,
            'fk': fk.group(1) if fk else ''}


def _flat(value):
    return re.sub(r'[^a-zа-яё0-9]+', '', str(value or '').casefold())


def match_row(found, tariffs):
    """The catalog row for the service and tariff named in the message."""
    name, plan = _flat(found.get('service')), _flat(found.get('plan'))
    rows = [row for row in tariffs or [] if _flat(row.get('service')) == name]
    if not rows:
        rows = [row for row in tariffs or [] if name and (name in _flat(row.get('service')) or _flat(row.get('service')) in name)]
    exact = [row for row in rows if _flat(row.get('plan')) == plan]
    return (exact or rows or [None])[0], bool(exact)


def next_step(found, tariffs):
    """What the client does now, in the owner's wording from the payment guide."""
    from .payment_guide import _after, kind_for, load_guide
    row, _exact = match_row(found, tariffs)
    service_id = str((row or {}).get('service_id') or '')
    service_name = str((row or {}).get('service') or found.get('service') or '')
    kind = kind_for(service_id, found.get('plan') or '', tariffs or [], service_name)
    # The shop names it «ChatGPT - Новый аккаунт с подпиской Plus»: we create the account (owner 17.11.2026).
    if re.search(r'(?i)chat\s*gpt|чат\s*гпт', str(found.get('service') or '')) and re.search(
            r'(?i)нов\w*\s+аккаунт', str(found.get('service') or '') + ' ' + str(found.get('plan') or '')):
        kind = 'chatgpt_new_account'
    if kind == 'other_service' or re.search(r'(?i)друг\w*\s+сервис', str(found.get('service') or '')):
        # Owner 26.11.2026: «Другой сервис» is paid by the client's payment link (the formula price was agreed here).
        return 'other_service', ('Теперь пришлите, пожалуйста, ссылку на оплату тарифа, о котором договорились.\n'
                                 + LINK_STEPS.format(site='сервиса', plan='').split('\n', 1)[1].replace(' Почта и пароль не нужны.', '')
                                 + '\nЕсли этот сервис оформляется по почте и паролю, а не по ссылке, напишите — Александр подскажет.')
    detailed = steps_for(kind, service_name, str(found.get('plan') or ''))
    if detailed:
        return kind, detailed
    text = _after(load_guide(), kind, '', None, service_name)
    text = re.sub(r'^После оплаты в магазине\s+', '', text)
    text = re.sub(r'^После оплаты:?\s+', '', text)
    text = re.sub(r'(?m)^Дальше активация идёт в боте магазина\.$',
                  'Александр оформит подписку и напишет здесь, если понадобятся данные.', text)
    return kind, text[:1].upper() + text[1:]


# Owner 13.11.2026: step by step, so the client does not have to guess.
LINK_STEPS = (
    'Как получить ссылку на оплату:\n'
    '1. Включите VPN, откройте сайт {site} в браузере и войдите в свой аккаунт.\n'
    '2. Откройте раздел с тарифами: обычно это кнопка Upgrade, Pricing или Subscription.\n'
    '3. Выберите тариф{plan} и нажмите кнопку оплаты.\n'
    '4. Откроется страница оплаты с полем для карты. Ничего не вводите и не оплачивайте.\n'
    '5. Скопируйте ссылку из адресной строки браузера целиком и пришлите её сюда.\n'
    'Цена на странице оплаты должна быть в долларах. Если там другая валюта, поставьте в VPN другую страну и откройте страницу заново. '
    'Почта и пароль не нужны.')

_TOKEN_COPY = (
    '1. Откройте chatgpt.com в браузере и войдите в аккаунт, на который нужна подписка.\n'
    '2. В том же браузере откройте новую вкладку с адресом chatgpt.com/api/auth/session\n'
    '3. Появится страница с текстом в фигурных скобках. Выделите весь текст: на компьютере Ctrl+A, на телефоне долгое нажатие и «Выбрать всё».\n'
    '4. Скопируйте его: на компьютере Ctrl+C, на телефоне «Копировать».\n')
TOKEN_STEPS_SHORT = ('Откройте в боте @neirosetkaa_bot сообщение после оплаты и нажмите «Активировать подписку» — инструкция появится там. '
                     'Кнопка действует 2 часа. Если кнопки не видно или активация не получится, напишите сюда — подскажу по шагам.')
TOKEN_STEPS_AUTO = (
    'Попробуйте активировать через бота: кнопка «Активировать подписку» приходит в сообщении после оплаты. '
    'Если не получается, вот шаги:\n' + _TOKEN_COPY +
    '5. В боте нажмите «Активировать подписку» и вставьте текст целиком в окно активации. В эту переписку токен вставлять не нужно.\n'
    'Если на странице пустые скобки {{}}, вы не вошли в аккаунт в этом браузере: вернитесь к шагу 1. '
    'Кнопка активации действует 2 часа.')
TOKEN_STEPS_MANUAL = (
    'Этот тариф активирует Александр, кнопки самостоятельной активации у него нет. Нужен токен аккаунта:\n' + _TOKEN_COPY +
    '5. Сохраните текст в текстовый файл и пришлите его сюда одним файлом, не несколькими сообщениями.\n'
    'Если на странице пустые скобки {{}}, вы не вошли в аккаунт в этом браузере: вернитесь к шагу 1. '
    'Пароль от аккаунта не нужен.')


def steps_for(kind, service_name, plan):
    """The detailed steps for the kinds where clients get stuck; '' keeps the short rule."""
    if kind == 'link_pay':
        site = re.sub(r'(?i)\s+(?:pro|ai|gen-\d+|premium)$', '', str(service_name)).strip() or service_name
        return LINK_STEPS.format(site=site, plan=(' ' + plan) if plan else '')
    if kind == 'chatgpt_auto':
        return TOKEN_STEPS_AUTO.format()
    if kind == 'chatgpt_manual':
        return TOKEN_STEPS_MANUAL.format()
    if kind in ('claude_manual', 'claude_login'):
        # Owner 21.11.2026: after a Claude payment the assistant starts with the risks and asks for consent.
        kyc = bool(re.search(r'(?i)kyc|верификац', str(plan) + ' ' + str(service_name)))
        lines = ['Прежде чем начать, важно знать:',
                 '• гарантии на Claude нет — Claude может заблокировать аккаунт, и при блокировке деньги за подписку не возвращаются;']
        if kyc:
            # Owner 29.11.2026: passing is NOT guaranteed; if Claude blocks, we refund the verification, not the subscription.
            lines[1] = ('• верификацию личности по этому тарифу проходим мы, не по российским документам; гарантировать прохождение не можем;')
            lines.append('• гарантии на Claude нет: Claude может заблокировать аккаунт. При блокировке сразу после успешной верификации возвращаем плату за верификацию. Решение и сумму подтверждает Александр. '
                         'Оплата подписки не возвращается.')
        else:
            lines.append('• потребуется пройти верификацию личности: лучше иностранные документы — например, казахстанские документы (у них вероятность пройти верификацию выше, но гарантий всё равно нет); из российских — только '
                         'загранпаспорт РФ, проходит примерно в половине случаев. Гарантировать не можем.')
            lines.append('• если не хотите проходить верификацию сами, в каталоге @neirosetkaa_bot есть услуга «Прохождение '
                         'верификации Claude»: проходим её за вас.')
        lines.append('')
        lines.append('Напишите, пожалуйста, что согласны с этими рисками — после этого Александр продолжит оформление.')
        if kind == 'claude_login':
            lines.append('Пришлите почту аккаунта Claude. Пароль не нужен. Код с почты Александр запросит при входе.')
        elif not kyc:
            lines.append('После согласия пришлите sessionKey вашего аккаунта Claude для ручной активации.')
        return '\n'.join(lines)
    if kind == 'capcut':
        # Live 6: the ready account comes from the bot; Alexander asked «пришёл аккаунт от бота?».
        return ('Готовый аккаунт CapCut с подпиской придёт в чат бота @neirosetkaa_bot — почта и пароль. Пришёл? '
                'Если нет, напишите здесь — Александр пришлёт данные при первой возможности.')
    if kind == 'chatgpt_new_account':
        return ('Для этого тарифа мы создаём новый аккаунт. Пришлите, пожалуйста, сюда:\n'
                '1. Какой адрес дать новой почте outlook.com.\n'
                '2. Какой пароль поставить на неё.\n'
                '3. Вашу почту, которую привязать как резервную.\n'
                'Когда всё будет, Александр оформит аккаунт и пришлёт данные.')
    return ''


_SELF = {'chatgpt_auto', 'claude_auto', 'perplexity', 'appstore'}


def compose(found, tariffs):
    kind, step = next_step(found, tariffs)
    label = found['service'] + (', тариф ' + found['plan'] if found.get('plan') else '')
    # live 6 (22.11.2026): «Заказ вижу» claimed a shop check that did not happen — the client's own data is repeated.
    head = ('Здравствуйте! Спасибо за оплату 🙂 ' + ('Заказ #' + found['order'] + ': ' if found.get('order') else '') + label + '.')
    return kind, head + '\n\n' + step


def service_emoji(name, tariffs):
    """The catalogue emoji of the service (owner 25.11.2026), or a neutral one."""
    key = _flat(name)
    for row in tariffs or []:
        if key and (key == _flat(row.get('service')) or key == _flat(row.get('service_id'))) and row.get('emoji'):
            return str(row['emoji'])
    for row in tariffs or []:
        if key and row.get('emoji') and (key in _flat(row.get('service')) or _flat(row.get('service')) in key):
            return str(row['emoji'])
    return '🛍'


_STATUS = {'paid': '✅ оплачен', 'available': '✅ найден', 'not_found': '❓ не найден у этого клиента',
           'read_error': '⚠️ база магазина не прочиталась', 'не проверен': '— номер не указан',
           'not_connected': '⚠️ база магазина не подключена'}


def owner_note(found, kind, status, diagnostic=''):
    """Owner 25.11.2026: a card that stands out — service emoji, bold fields, what is needed from him."""
    wait = ('клиент активирует сам по кнопке в боте' if kind in _SELF
            else 'ждём токен файлом — потом активируйте вручную' if kind == 'chatgpt_manual'
            else 'нужны ваши действия после ответа клиента')
    emoji = found.get('emoji') or '🛍'
    if str(found.get('service') or '').strip().startswith(emoji.strip()):
        emoji = ''  # the shop's own «✨ ChatGPT» already carries it
    esc = lambda v: html.escape(str(v or ''), quote=False)
    lines = ['🧾 <b>ОПЛАТА · ' + (esc(emoji) + ' ' if emoji else '') + esc(found['service']) + (' · ' + esc(found['plan']) if found.get('plan') else '') + '</b>',
             '━━━━━━━━━━━━',
             '📦 Заказ: <b>' + ('#' + found['order'] if found.get('order') else 'номер не указан') + '</b>']
    if found.get('fk'):
        lines.append('💳 FreeKassa: ' + esc(found['fk']))
    lines.append('🗂 Статус в магазине: ' + _STATUS.get(str(status).casefold(), str(status)))
    if diagnostic:
        lines.append('<i>' + esc(str(diagnostic)[:200]) + '</i>')
    lines.append('👉 Дальше: ' + wait + '.')
    return '\n'.join(lines)


def step_for_order(row, tariffs):
    """Resolve the product from the shop row, never from an untrusted caption."""
    key = str(row.get('service_key') or '')
    match = next((r for r in tariffs if r.get('service_id') == key), {})
    name = match.get('service') or row.get('service_name') or row.get('service') or key.split('_')[0]
    plan = row.get('plan_name') or row.get('plan') or ''
    if not match:
        tariffs = [dict(service_id=key, service=name, plan=plan)]
    return next_step({'service': name, 'plan': plan}, tariffs)
