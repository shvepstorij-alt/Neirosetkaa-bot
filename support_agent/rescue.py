"""Answer instead of stopping (owner 16.11.2026: stops are solved systemically, not word by word).

Runs on every held draft. It leaves the stop only for real reasons — refund or money
complaint, the client asking for a person, credentials, a real conflict, the owner
already handling the chat, an action only the owner can do. Otherwise it gives the
client the most useful safe answer: a known topic, the plans and how to buy, or the
model's own draft when it passes the content check. The owner still sees the card.
"""
import re

HARD_CONFLICT = re.compile(r'(?i)возврат|верн[иу]|чарджбек|chargeback|оспор|жалоб|\bсуд|прокурат|роспотреб|полици|'
                           r'угрож|мошенн|обман|развод|кидал|оскорб|\bмат\b|груб|refund|scam')
BUY_INTENT = re.compile(r'(?i)купить|покупк|оформ|приобр|оплат|продл|платн|подписк|тариф|сколько\s+стои|цен[аыу]|хочу\s+\w+|нужн\w*\s+(?:плат|подпис|тариф)')
PAID_CLAIM = re.compile(r'(?i)оплатил|оплатила|оплачен|деньги\s+(?:точно\s+)?(?:дошли|ушли|пришли)|оплата\s+прошла|перев[её]л|включите\s+подписк|активируйте')
PROBLEM = re.compile(r'(?i)не\s+ответ|нет\s+(?:плюса|подписки|про\b|pro\b|plus)|не\s+вижу|не\s+отображ|отклонил|заблокировал|заблокирован|не\s+получа|не\s+работа|не\s+актив|не\s+пришл|не\s+приш[её]л|ошибк|не\s+открыва|не\s+вход|не\s+могу')
HAVE = re.compile(r'(?i)у\s+меня\s+(?:сейчас\s+|уже\s+)?(?:есть\s+)?(?:подписк|тариф|plus|плюс|pro\b|про\b)|уже\s+(?:оплат|купил|оформил|есть\s+подписк)')
ORDER_NO = re.compile(r'(?i)заказ\w*\s*(?:№|#)?\s*\d{4,}|#\s?\d{4,}')
ASK_SCREEN = ('Здравствуйте! Номер заказа вижу. Пришлите, пожалуйста, скриншот того, что не получается: '
              'по нему Александр проверит и поможет.')
ASK_ORDER = ('Здравствуйте! Подскажите, пожалуйста, номер заказа и пришлите скриншот того, что не получается. '
             'По ним Александр проверит заказ и поможет.')
OWNER_ACTION_KEYS = ('refund_hold', 'account_setup_hold', 'manual_secret_intake', 'owner_action_required',
                     'paid_notice', 'outlook_ready', 'account_ready', 'payment_case')
HOLD_KEYS = ('conflict_hold', 'owner_alignment_hold', 'stale_price_hold', 'owner_fact_hold', 'repeat_hold',
             'handoff_reason', 'review_required', 'auto_block_reason')


HOW_IT_WORKS = re.compile(r'(?i)как\s+(?:у\s+вас\s+)?(?:проходит|происходит|работает|делается|осуществля\w*)|подключени\w*|'
                          r'как\s+(?:подключ|активир)\w*|процесс\w*\s+(?:оформлени|подключени|активаци)')
GPT_HOW = ('Как проходит подключение ChatGPT Go и Plus: после оплаты в боте @neirosetkaa_bot придёт сообщение с кнопкой '
           '«Активировать подписку». Нажмите её и вставьте токен своего аккаунта по инструкции — весь текст со страницы '
           'chatgpt.com/api/auth/session. Активация занимает 2–5 минут, подписка оформляется на ваш аккаунт.')
AFTER_PAY_LINE = 'После оплаты подскажу здесь, что понадобится для подключения — для каждого сервиса шаг свой.'


def _must_stop(result, understanding, context):
    from .owner_scenarios import _human
    from .privacy import sensitive
    from .turn_understanding import _MONEY_COMPLAINT, _REFUND_WORD
    evidence = result.get('evidence') if isinstance(result.get('evidence'), dict) else {}
    burst = _client_text(context)
    if not burst.strip() or len(burst) > 1500:
        return 'нет текста клиента'
    if any(evidence.get(key) for key in OWNER_ACTION_KEYS):
        return 'нужно действие владельца'
    if _REFUND_WORD.search(burst) or _MONEY_COMPLAINT.search(burst):
        return 'возврат или жалоба на списание'
    if _human(burst):
        return 'клиент просит человека'
    if sensitive(burst):
        return 'данные доступа'
    if str((context or {}).get('answers_to_who') or '') in ('Александр', 'owner'):
        return 'чат ведёт владелец'
    u = understanding if isinstance(understanding, dict) else {}
    if u.get('owner_alignment') == 'contradicts':
        return 'расходится с владельцем'
    from .turn_understanding import _conflict
    if _conflict(u) == 'high' or evidence.get('conflict_hold'):
        return 'конфликт'
    if evidence.get('repeat_hold') or evidence.get('stale_price_hold'):
        return 'повтор'
    return ''


def _buy_answer(context):
    from .turn_understanding import BUY_STEPS, RENEW_LINE, _RENEW, _named_services, _service_rows, tariff_question
    burst = _client_text(context)
    if not BUY_INTENT.search(burst):
        return ''
    rows = []
    for service in sorted(_named_services(context or {})):
        rows = _service_rows(context, service)
        if rows:
            break
    parts = ['Здравствуйте!']
    if rows:
        parts.append(tariff_question(rows))
    if not rows:
        parts.append(BUY_STEPS)
    if _RENEW.search(burst):
        parts.append(RENEW_LINE)
    if HOW_IT_WORKS.search(burst):
        # 01.12.2026: «сколько стоит gpt плюс и как у вас проходит подключение» — answer the second question too.
        names = ' '.join(str(r.get('service') or '') + ' ' + str(r.get('plan') or '') for r in rows)
        if re.search(r'(?i)chatgpt', names) and not re.search(r'(?i)\bpro\b', burst):
            parts.append(GPT_HOW)
        elif rows:
            parts.append(AFTER_PAY_LINE)
    return '\n\n'.join(parts)


def _faq(topic_id):
    try:
        from .faq import load_faq
        return next((t['answer'] for t in load_faq()['topics'] if t['id'] == topic_id), '')
    except Exception:
        return ''


def _clean(result, reply, how):
    evidence = dict(result.get('evidence') or {}) if isinstance(result.get('evidence'), dict) else {}
    reason = str(evidence.get('handoff_reason') or evidence.get('diagnostic') or '')
    for key in HOLD_KEYS:
        evidence.pop(key, None)
    evidence.update(rescued=how, rescued_from=reason[:300], owner_followup=True)
    summary = (str(result.get('summary') or '') + ' Вместо остановки: ' + how + '.').strip()
    return dict(result, reply=reply, handoff=False, evidence=evidence, summary=summary)


def answer_instead_of_stop(result, understanding, context):
    from .handoff import HANDOFF
    if not isinstance(result, dict):
        return result
    # The model may write «Александр будет на связи» itself without asking for a stop.
    self_stop = not result.get('handoff') and HANDOFF in str(result.get('reply') or '')
    if not result.get('handoff') and not self_stop:
        return result
    from .turn_understanding import _CODEX_HOW, classify_draft, continue_step
    reason = _must_stop(result, understanding, context)
    if self_stop and reason in ('', 'чат ведёт владелец') and continue_step(context):
        # Owner 21.11.2026: «Александр продолжит/ответит здесь при первой возможности» inside his own step is
        # the right answer, not a stop: it goes to the client and the owner is alerted.
        prices = {row['price'] for row in (context or {}).get('tariffs') or [] if type(row.get('price')) is int}
        if classify_draft(str(result.get('reply') or ''), prices).get('send'):
            evidence = dict(evidence_of(result))
            evidence.update(continue_step=True, owner_alert=True, owner_followup=True)
            return dict(result, evidence=evidence)
    if reason:
        return dict(result, handoff=True) if self_stop else result
    burst = _client_text(context)
    if continue_step(context):
        # Owner 21.11.2026: inside Alexander's step no template replaces the draft; only the model's
        # own checked answer may go instead of a stop.
        draft = str(result.get('reply') or '').strip()
        prices = {row['price'] for row in (context or {}).get('tariffs') or [] if type(row.get('price')) is int}
        if (draft and HANDOFF not in draft and len(draft) > 20 and not evidence_of(result).get('owner_fact_hold')
                and classify_draft(draft, prices).get('send')):
            rescued = _clean(result, draft, 'черновик помощника в шаге Александра прошёл проверку')
            rescued['evidence']['continue_step'] = True
            return rescued
        return dict(result, handoff=True) if self_stop else result
    if PAID_CLAIM.search(burst) or PROBLEM.search(burst) or HAVE.search(burst):
        # Owner 13.11 (6.48, 6.56): paid or something fails — ask the order number and a screenshot.
        if ORDER_NO.search(burst):
            return _clean(result, ASK_SCREEN, 'номер заказа есть, запросил скриншот')
        return _clean(result, ASK_ORDER, 'запросил номер заказа и скриншот')
    if _CODEX_HOW.search(burst) and _faq('codex_install'):
        return _clean(result, 'Здравствуйте!\n\n' + _faq('codex_install'), 'инструкция по Codex')
    buy = _buy_answer(context)
    if buy:
        return _clean(result, buy, 'тарифы и как купить')
    draft = str(result.get('reply') or '').strip()
    prices = {row['price'] for row in (context or {}).get('tariffs') or [] if type(row.get('price')) is int}
    if evidence_of(result).get('owner_fact_hold'):
        return result  # the draft states facts about a topic the owner has no recorded answer for
    if draft and HANDOFF not in draft and len(draft) > 40 and classify_draft(draft, prices).get('send'):
        return _clean(result, draft, 'черновик помощника прошёл проверку')
    return dict(result, handoff=True) if self_stop else result


def evidence_of(result):
    return result.get('evidence') if isinstance(result.get('evidence'), dict) else {}


ASK_ORDER_REACTIVATE = ('Здравствуйте! Подскажите, пожалуйста, номер заказа и пришлите чек об оплате из банка. '
                        'По ним Александр проверит оплату и, если активация не прошла, выдаст повторную активацию.')
_ASKS_SOMETHING = re.compile(r'(?i)изображени|на\s+экране|на\s+скрин|номер\s+(?:заказа|kassa)|заказ\s*#|скриншот|скрин\b|токен|почт[уы]\s+и\s+парол|пришлите|подскажите')


def issue_first(answer, context):
    """Owner 17.11.2026: a client who paid or has a problem must be asked for what is needed.

    The model sometimes answers only the last line («Пробую)»). When the client's messages
    report a payment or a failure, no order number is known yet, and the reply asks for
    nothing, the reply becomes the order-number question.
    """
    if not isinstance(answer, dict) or answer.get('handoff'):
        return answer
    evidence = answer.get('evidence') if isinstance(answer.get('evidence'), dict) else {}
    if evidence.get('paid_notice') or evidence.get('payment_case'):
        return answer
    from .turn_understanding import continue_step
    if continue_step(context):
        return answer  # owner 21.11.2026: Alexander's step — no order-number template
    burst = _client_text(context)
    window = ' '.join(str(row.get('text') or '') for row in ((context or {}).get('history') or (context or {}).get('window') or []) if isinstance(row, dict))
    if not (PAID_CLAIM.search(burst) or PROBLEM.search(burst)):
        return answer
    reply = str(answer.get('reply') or '')
    # Only a reply that ignores the problem: short and asking for nothing.
    if len(re.sub(r'(?s)^Я ИИ-помощник.*?\)\s*', '', reply)) > 160 or '?' in reply:
        return answer
    if ORDER_NO.search(burst + ' ' + window) or _ASKS_SOMETHING.search(reply):
        return answer
    if str((context or {}).get('answers_to_who') or '') in ('Александр', 'owner'):
        return answer
    return _clean(dict(answer, handoff=True), ASK_ORDER_REACTIVATE, 'клиент сообщил об оплате или проблеме — запрошен номер заказа')


def _client_text(context):
    """The client's own words: service markers like «[Расшифровка голосового; возможны ошибки]» removed."""
    return re.sub(r'\[[^\]\n]{0,120}\]', ' ', str((context or {}).get('burst') or ''))
