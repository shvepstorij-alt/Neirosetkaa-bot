"""Short continuations of a support conversation, before general sales rules."""
import re


def order_for_turn(context, reply=''):
    """A single matching shop record, never the status from the model or a photo."""
    shop = context.get('client_orders') or {}
    if shop.get('status', 'available') != 'available':
        return {}
    numbers = set(re.findall(r'(?i)(?:[#№]|заказ\w*\s+)\s*(\d+)', context.get('burst', '') + ' ' + reply))
    if not numbers:
        known = (context.get('dialog_state') or {}).get('collected') or {}
        if known.get('order_number'):
            numbers.add(str(known['order_number']).lstrip('#№'))
    rows = [o for o in shop.get('orders', []) if not numbers or str(o.get('order') or '').lstrip('#№') in numbers]
    if len(numbers) > 1 or len(rows) != 1:
        return {}
    order = rows[0]
    if not numbers and order.get('service'):
        from .fit_answer import _asked, _services
        services = _services()
        asked = _asked(context.get('burst', ''), services)
        if asked and not asked.intersection(_asked(order['service'], services)):
            return {}
    return order


_NEWS = re.compile(r'(?i)(?:ну\s+|а\s+|здравствуйте[,! ]+|(?:жду|жд[её]м|ожидаю)[^?!]{0,36}[, ]+)?'
                   r'(?:есть (?:ли )?(?:какие[- ]нибудь )?(?:новости|обновления)|'
                   r'какие новости|что (?:там |у нас )(?:по заказу|с заказом)|как (?:там )?дела с заказом)'
                   r'(?:\s*[#№]\s*\d+)?[?.! ]*')
_CONFIRM = re.compile(r'(?i)\b(?:код(?:а|ы|ов|ом)?|2fa|push|пуш\w*|подтверждени\w*)\b')
_EXPIRED = re.compile(r'(?i)устар|просроч|ист[её]к|истекл|вышло время|недействител')
_RETRY = re.compile(r'(?i)готов|повтор|снова|заново|ещ[её] раз|продолж|законч|подтвер|отправ')
_REVIEW = re.compile(r'(?i)ручн\w+ провер|на проверк|заказ проверяют|проверя[ею]тся')
_WAIT = re.compile(r'(?i)жду|жд[её]м|ожидаю|тишина|завис|до сих пор|несколько дней|долго|час\w* назад')
_FAILURE = re.compile(r'(?i)ошиб|не (?:сработ|действ|открыва|уда[её]тся|работа)|недоступ|перекидыва|возвраща\w* в (?:меню|каталог)')
_ACTIVATE = re.compile(r'(?i)активац|самостоятельн\w+ запуск|кнопк\w* активир')


def priority(context):
    """Do not reissue activation, claim a result or restart checkout on these turns."""
    from .hard_routes import _refund_detect, _refund_act, _claude_block_detect
    from .turn_rules import fixed
    text = context.get('burst', '').strip()
    if _refund_detect(text, context, {}) and not _claude_block_detect(text, context, {}):
        return _refund_act(fixed('', 'Запрос на возврат.'), text, context)
    if _NEWS.fullmatch(text):
        return fixed('Извините за ожидание. Напомнил Александру.', 'Клиент ждёт ответа.',
                     owner_alert=True, reminder=True)
    previous = ' '.join(m.get('text') or '' for m in context.get('history', [])[-6:])
    if _CONFIRM.search(text + ' ' + previous) and _RETRY.search(text) and not re.search(
            r'(?i)подписк|тариф|промокод|оплат|активац', text) and (
            _EXPIRED.search(text + ' ' + previous) or re.search(r'(?i)готов\w* (?:снова )?подтверд', text)):
        return fixed('Передаю Александру, что вы на связи. Он согласует с вами новый запрос подтверждения.',
                     'Согласовать повторное подтверждение входа.', owner_alert=True)
    if _CONFIRM.search(text) and re.search(r'(?i)не приход|не приш', text) and (
            _RETRY.search(text) or re.search(r'(?i)нескольк|так и не|спам', text)):
        return fixed('Передаю Александру, что код не приходит. Он проверит, можно ли подтвердить вход на телефоне.',
                     'Проверить другой способ подтверждения.', owner_alert=True)
    if _REVIEW.search(text) and not re.search(r'(?i)как (?:отправ|подать)|что такое', text):
        return fixed('Точного срока ручной проверки у меня нет. Передаю вопрос Александру, он проверит заказ.',
                     'Уточнить результат проверки.', owner_alert=True)
    if re.search(r'(?i)(?:плат[её]ж|оплат[ауы]).{0,25}(?:прош|был|внес)', text) and re.search(
            r'(?i)перенес|перевести|вместо|замен|за .+[,;].{0,12}нуж', text):
        return fixed('Повторно платить не нужно. Передаю Александру вопрос о переносе платежа на другой сервис.',
                     'Проверить возможность переноса оплаты.', owner_alert=True)


def account_question(context):
    """Resolve the requested operation before choosing a tariff or an activation method."""
    from .faq import usable_answer
    from .turn_rules import fixed
    text = context.get('burst', '')
    if re.fullmatch(r'\s*[.…!?]+\s*', text) and not context.get('has_screenshot'):
        return fixed('Уточните, пожалуйста, что хотели спросить?', 'Сообщение без вопроса.')
    if re.search(r'(?i)иностранн\w+ карт|зарубежн\w+ карт', text) and not re.search(r'(?i)в боте|через вас|у вас', text):
        from .hard_routes import _asked_rows
        if re.search(r'(?i)\b[a-z]{4,}\b', text) and not _asked_rows(text, context):
            return fixed('Уточните, пожалуйста, на каком сайте или в каком приложении хотите оплатить. '
                         'В нашем боте доступны СБП и карта «Мир».', 'Уточнить площадку оплаты.')
    if re.search(r'(?i)нет России|России нет|не могу выбрать Росси', text) and re.search(r'(?i)plus|чатгпт|chatgpt', text):
        return fixed('Для покупки из России откройте @neirosetkaa_bot, выберите ChatGPT в каталоге и нужный тариф. '
                     'Оплатить можно по СБП или картой «Мир».', 'Оплата из России.')
    if re.search(r'(?i)codex|кодекс', text) and re.search(
            r'(?i)привяз|связать|авториз|войти|подключ\w* .{0,25}(?:к |с )|вход\b', text) and not re.search(
            r'(?i)входит|тариф|ошиб|403|не (?:могу|получ)|установить|платить|сколько', text):
        return fixed('В Codex выберите «Sign in with ChatGPT». В открывшемся окне браузера выполните вход '
                     'в нужный аккаунт ChatGPT, подтвердите доступ и вернитесь в Codex.', 'Вход в Codex.')
    if re.search(r'(?i)\bopen\s*ai\b', text) and re.search(r'(?i)платить|купить|оформить|оплата\b', text) and not re.search(
            r'(?i)api|апи|баланс|подписк|пополн|gpt|plus|pro\b|организац', text):
        return fixed('Вам нужна подписка ChatGPT или пополнение баланса OpenAI API?', 'Уточнить продукт OpenAI.')
    if re.search(r'(?i)gpt|гпт', text) and re.search(r'(?i)зарегистрир|созда\w* (?:нов\w+ )?(?:профил|аккаунт)', text) and not re.search(
            r'(?i)создайте|за меня|новый аккаунт с подпиской|ошиб', text):
        return fixed('Для регистрации откройте chatgpt.com в браузере, выберите «Зарегистрироваться» и укажите '
                     'доступную почту или войдите через Google. Если выбрали почту, подтвердите её по письму. '
                     'Перед активацией проверьте, что вошли именно в этот профиль.', 'Регистрация ChatGPT.')
    if re.search(r'(?i)business|бизнес', text) and not re.search(r'(?i)claude|canva|zoom|telegram', text):
        if re.search(r'(?i)главн\w+ (?:профил|аккаунт)|смен\w+ (?:роль )?владел', text):
            return fixed(usable_answer('chatgpt_business_existing').split('. ')[0] + '.', 'Владелец Business.')
        if re.search(r'(?i)личн\w+ (?:профил|аккаунт|подписк)', text) and re.search(r'(?i)добав|перей|переход|перен', text):
            return fixed(usable_answer('paid_renewal_wait'), 'Переход на Business.')
    if re.search(r'(?i)на сайте|плат[её]жн\w+ адрес|billing address', text) and re.search(r'(?i)карт|адрес', text) and re.search(
            r'(?i)plus|chatgpt|гпт|плюс', text):
        return fixed('Для оплаты через @neirosetkaa_bot адрес карты на сайте не нужен. В каталоге выберите '
                     'ChatGPT и нужный тариф, затем оплату по СБП. Если уже было списание, повторно не платите.',
                     'Оплата ChatGPT через магазин.')
    if re.search(r'(?i)стран\w* .{0,22}карт|карт\w* .{0,22}(?:стран|регион)', text) and re.search(
            r'(?i)оформлен|ваш|вы платите', text):
        return fixed('Страну карты для оформления уточнит Александр. Передаю ему вопрос.',
                     'Уточнить страну карты исполнителя.', owner_alert=True)
    if re.search(r'(?i)приглаш[её]нн|реферальн', text) and re.search(r'(?i)цен[ауы]|стоимость', text) and 'ссылк' in text.lower():
        return fixed('Ссылку можно взять в боте в разделе «Мой профиль» → «Пригласить друга». '
                     'Передаю Александру вопрос о цене для приглашённого.', 'Уточнить условия приглашения.', owner_alert=True)
    if re.search(r'(?i)app\s*store|apple\s*id', text) and re.search(r'(?i)уч[её]тк|уч[её]тн\w+ запис|аккаунт', text) and re.search(
            r'(?i)от вас|ваш|выдайте|предоставьте', text):
        return fixed('Передаю Александру запрос на учётную запись для App Store.', 'Запрошена учётная запись.', owner_alert=True)


def manual_step(context, order):
    """Only request missing inputs for the identified, paid manual order."""
    from .hard_routes import _paid_service_step
    from .paid_notice import next_step
    from .turn_rules import fixed
    text = context.get('burst', '')
    if not order.get('paid') or order.get('state_code') != 'manual_pending':
        return
    if not re.search(r'(?i)оплатил|после оплаты|оплачен|заплат|внес|чек|инструкц|кнопк|подключите|вручную|что дальше', text):
        return
    if re.search(r'(?i)уже (?:присла|отправ|переда)|выше|возврат|передумал|не тот|ошиб|проблем|замен|вместо|когда|сообщите|уведом', text):
        return
    if re.search(r'(?i)claude|клод', text) and re.search(r'(?i)\bfree\b|бесплатн', text):
        return fixed('До ручного оформления Claude нужно согласие с рисками. Если уже подтвердили согласие, '
                     'повторять его не нужно. Александр проверит заказ.', 'Проверить шаг ручного оформления.', owner_alert=True)
    if order.get('service'):
        kind, step = next_step(order, context.get('tariffs', []))
        if kind in ('shop', 'chatgpt_auto', 'appstore', 'perplexity'):
            return
    else:
        step = _paid_service_step(text, context)
    if step:
        return fixed(step, 'Данные для ручного оформления.', owner_alert=True)
    if re.search(r'(?i)вручную|ручн\w+ оформлен', text):
        return fixed('Уточните, какой сервис оформляем вручную. От него зависит, нужны ли почта, ссылка или файл сессии.',
                     'Уточнить сервис для ручного оформления.')


def problem(context, order, reply):
    from .turn_rules import fixed
    text = context.get('burst', '')
    if re.search(r'(?i)файл|сесси|токен', text) and re.search(r'(?i)выше|уже (?:отправ|присла|переда)', text):
        if _WAIT.search(text):
            return fixed('Извините за ожидание. Передаю Александру просьбу проверить данные из переписки.',
                         'Проверить ранее присланные данные.', owner_alert=True)
        return
    if order.get('paid') and order.get('state_code') == 'manual_pending' and (
            _WAIT.search(text) or _FAILURE.search(text) or re.search(r'(?i)срочно', text)):
        return fixed('Извините за ожидание. Передаю Александру, он проверит заказ и ответит здесь.',
                     'Проверить задержку ручного заказа.', owner_alert=True)
    if _ACTIVATE.search(text) and _FAILURE.search(text):
        if context.get('has_screenshot') or context.get('previous_screens'):
            if re.search(r'(?i)вручную|переда|текстов\w+ файл', reply) and not re.search(r'(?i)выберите тариф|оплатите', reply):
                return
            return fixed('Передаю Александру снимок с ошибкой активации. Он проверит, как продолжить вручную.',
                         'Проверить ошибку активации на снимке.', owner_alert=True)
        ask = '' if order or ((context.get('dialog_state') or {}).get('collected') or {}).get('order_number') else 'номер заказа и '
        return fixed(f'Пришлите {ask}текст ошибки или скриншот без личных данных. Александр проверит активацию.',
                     'Разобрать сбой активации.', owner_alert=True)
    if re.search(r'(?i)реферал|приглаш[её]нн|по (?:моей )?ссылке', text) and re.search(
            r'(?i)не начисл|нет начисл|не приход\w* монет', text):
        return fixed('Передаю Александру вопрос о начислениях. Укажите, пожалуйста, идентификатор профиля '
                     'из раздела «Мой профиль», чтобы он мог проверить приглашения.',
                     'Проверить реферальные начисления.', owner_alert=True)
    if re.search(r'(?i)снова free|раньше срока|законч\w* раньше|слетел\w* подписк', text) and not re.search(
            r'(?i)проверьте.{0,55}(?:почт|срок|дат|аккаунт)', reply):
        return fixed('Проверьте почту аккаунта и дату окончания подписки в настройках. Если аккаунт верный, '
                     'а срок ещё не истёк, Александр проверит, почему пропал доступ.',
                     'Проверить срок и аккаунт подписки.', owner_alert=True)


def continuation(context, reply):
    """History informs the next step, without proving any shop action."""
    from .turn_rules import fixed
    from .course_sheets import bonus_requested
    text = context.get('burst', '')
    history = ' '.join(m.get('text') or '' for m in context.get('history', [])[-5:])
    if re.search(r'(?i)ноч[ьи]|ночью', history) and re.search(r'(?i)реквизиты скрыты|данные (?:переда|отправ)', text):
        return fixed('Данные получил. Ночью ручное оформление может занять больше времени. '
                     'Александр ответит здесь.', 'Проверить данные для ручного оформления.', owner_alert=True)
    if re.search(r'(?i)сесси|auth/session', history) and re.search(r'(?i)вход|авториз|войти|продолж', text):
        if re.search(r'(?i)gpt|гпт|ссылк\w+ сесси', history) and not re.search(r'(?i)оплат|купить|claude|клод', text):
            if re.search(r'(?i)кончил|ист[её]к|устар', history) or 'браузер' not in reply.lower():
                return fixed('Для входа откройте chatgpt.com в браузере и войдите в нужный аккаунт. '
                             'Затем вернитесь к нужной странице в этом же браузере.', 'Вход перед продолжением сессии.')
    if re.search(r'(?i)заново|повторн|бесплатн|\bfree\b', text) and re.search(
            r'(?i)вводить данные|повторн\w+ (?:запуск|активац)|продлен|продлён', text + ' ' + history):
        if re.search(r'(?i)активац|продлен|токен', reply + ' ' + history) and not re.search(r'(?i)claude|клод', text + ' ' + history):
            return fixed('Если это продление или повторная активация ChatGPT, нужен новый токен сессии. '
                         'Войдите в нужный аккаунт на chatgpt.com и откройте страницу сессии в том же браузере.',
                         'Свежая сессия при продлении.')
    if re.search(r'(?i)gmail|почт|адрес', text):
        if re.search(r'(?i)нет доступа|потерял\w* доступ|нет входа', text) and re.search(r'(?i)плат|подключ|актив', text):
            return fixed('Для оформления нужен доступ к аккаунту. Сначала попробуйте восстановить вход в почту. '
                         'Если не получится, обсудим новый аккаунт до оплаты.', 'Восстановление доступа.')
        if re.search(r'(?i)отказ адрес|не (?:принима|подход|проход)\w* (?:адрес|почт|gmail)', text + ' ' + history):
            return fixed('Если при регистрации не принимают адрес Gmail, попробуйте другой ящик, например Outlook. '
                         'Если ошибка сохранится, Александр посмотрит, что можно сделать.', 'Ошибка почты при регистрации.',
                         owner_alert=True)
    if bonus_requested(context):
        if re.search(r'(?i)взамен|вместо|замен', text) and re.search(r'(?i)gpt|гпт', text) and re.search(
                r'(?i)согласова\w* замен|замен\w* согласова', history):
            return fixed('Для оформления ChatGPT нужен свежий токен сессии. Сохраните его в один текстовый файл '
                         'и отправьте сюда.', 'Продолжить согласованную замену.', owner_alert=True)
        if re.search(r'(?i)обучени|курс(?!ор)', text) and re.search(r'(?i)почт\w*.{0,30}получ|email скрыт', history):
            return fixed('Спасибо за уточнение. Передаю Александру информацию для проверки по курсу.',
                         'Проверить курс по данным из переписки.', owner_alert=True)


def focus_reply(text, reply):
    """Keep the diagnosis ahead of any unrelated sales section."""
    if re.search(r'(?i)(?:вы|ты) (?:человек|бот|ии)\b', text):
        reply = re.sub(r'(?i)Александр ответит (?:здесь )?при первой возможности[.!]?\s*', '', reply)
    if re.search(r'(?i)лимит|ограничени|ошиб|не работа|авториз|привяз|войти|слетел|пропал', text) and not re.search(
            r'(?i)купить|оформить|оплатить|пополн|выбрать|стоит|цен[ауы]|какой тариф|сравни', text):
        sales = re.search(r'(?im)^(?:если (?:у вас нет|вы хотите).{0,130}(?:купить|приобрести|оформить)|'
                          r'(?:советую|рекомендую|предлагаю) (?:купить|оформить|приобрести)|'
                          r'(?:для (?:покупки|оформления подписки)|оформить подписку можно в нашем боте))', reply)
        if sales and reply[:sales.start()].strip():
            reply = reply[:sales.start()].rstrip()
    if re.search(r'(?i)лимит', text) and re.search(r'(?i)gpt|гпт', text) and not re.search(
            r'(?i)кредит|пополн|выбрать|сравни|сколько|купить|тариф', text) and re.search(
            r'(?i)бесплатн\w+ тариф|без ограничений|оформ\w+ подписк', reply):
        return ('У ChatGPT есть лимиты использования. Проверьте в уведомлении, какая функция ограничена '
                'и когда доступ восстановится. По сообщению о лимите нельзя определить ваш тариф.')
    return reply
