"""Conservative filtering. Not a guarantee that all secrets can be detected."""
import re


_PUBLIC_MODEL_PATTERN = (r'(?:gpt-\d+(?:\.\d+)?(?:-(?:mini|nano|pro|turbo|preview))?'
                         r'|claude-(?:sonnet|opus|haiku)-\d+(?:[-.]\d+)?'
                         r'|gemini-\d+(?:\.\d+)?-(?:pro|flash)'
                         r'|glm-\d+(?:\.\d+)?(?:-(?:turbo|air|flash|vision))?)')


def public_token_quantity_question(text):
    """Recognise one bounded public quantity question, never a token value.

    Unknown short brand names are allowed in the product position; mixed
    identifiers are allowed only as explicit public model version syntax.
    This is routing evidence for research, not proof of a quota or identity.
    """
    value = str(text or '').strip()
    if not value or len(value) > 240 or '\n' in value or '\r' in value:
        return False
    if re.search(r'[:={}\[\]"\'`@/\\]|\b(?:мой|моя|мои|наш|ваш|твой|bearer|password|session|cookie)\b'
                 r'|sk-|eyj|access.?token|refresh.?token|session.?key', value, re.I):
        return False
    # A one-word product label is deliberately narrower than arbitrary prose.
    # Cyrillic labels and familiar model versions remain ordinary public text.
    brand = r'(?:' + _PUBLIC_MODEL_PATTERN + r'|[a-zа-яё][a-zа-яё-]{1,35})'
    scope = r'(?:(?:\s+в\s+(?:контексте|контекстном\s+окне))|(?:\s+на\s+(?:запрос|сообщение|ответ)))?'
    product = r'(?:\s+(?:у|в|для)\s+(?:(?:модели|сервиса|модель|сервис)\s+)?' + brand + r')?'
    question = (r'(?:а\s+)?(?:сколько\s+(?:всего\s+)?токен(?:ов|а)?'
                r'|какой\s+(?:максимальный\s+)?лимит\s+токенов'
                r'|каково\s+(?:максимальное\s+)?количество\s+токенов)'
                + scope + product + r'\s*\??')
    # Also accept «в контексте ChatGPT» without the extra preposition.
    direct = (r'(?:а\s+)?сколько\s+(?:всего\s+)?токен(?:ов|а)?'
              r'\s+в\s+(?:контексте|контекстном\s+окне)\s+'
              + brand + r'\s*\??')
    return bool(re.fullmatch(question, value, re.I) or re.fullmatch(direct, value, re.I))


def _redact(text):
    text=str(text or '')[:16000]
    if re.search(r'(?i)access.?token|refresh.?token|session.?key|\bbearer\b|eyJ[\w-]{20}|sk-[\w-]{16}',text):
        return '[Скрыто: сообщение может содержать данные доступа]',['access_secret']
    categories=[]
    rules=[('url',r'https?://\S+','[ссылка скрыта]'),
           ('credential_line',r'(?im)^.*(?:пароль|password|\bpass\s*:|\bcvv\b|код (?:входа|подтверждения))\s*[:=].*$','[данные доступа скрыты]'),
           ('email',r'[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}','[email скрыт]'),
           ('payment_number',r'(?<!\d)(?:\d[ -]?){13,19}(?!\d)','[номер скрыт]'),
           ('voucher_code',r'\b(?:GPT\w*|CL\w*)-(?:[A-Za-z0-9]{3,}-){2,}[A-Za-z0-9]{3,}\b','[код скрыт]')]
    # Voucher codes have several groups. GPT-4.1 / GPT-5 are model names, not secrets.
    for category,pattern,replacement in rules:
        text,count=re.subn(pattern,replacement,text)
        if count:categories.append(category)
    return text,categories


def scrub(text):
    return _redact(text)[0]


def redaction_categories(text):
    """Only safe condition labels; never the matched values or raw input."""
    return _redact(text)[1]


def _embedded_secret(text):
    """A supplied access value, not a question about one."""
    value=str(text or '')
    if re.search(r'(?i)access.?token|refresh.?token|session.?key|\bbearer\b|eyJ[\w-]{20}|sk-[\w-]{16}',value):
        return True
    if re.search(r'(?i)(?:парол\w*|password|\bpass\b|токен\w*|token|сесси\w*|session|код|code)\s*[:=]\s*\S{3,}',value):
        return True
    if re.search(r'(?i)(?:парол\w*|password|токен\w*|token|код|code)\s+\d{4,8}\b',value):
        return True
    if re.search(r'(?i)\b\d{4,8}\b(?:\s+\S+){0,3}\s+(?:парол|код|token|токен)\b',value):
        return True
    return False


# Public promo codes the owner approved (12.11.2026). They look like passwords, but are not.
PROMO_CODES = ('NAVSEX', 'CHATIK10', 'NEWYEAR')
_PROMO = re.compile(r'(?i)(?<![\w-])(?:' + '|'.join(PROMO_CODES) + r')(?![\w-])')


# «Пароля нет», «вхожу по коду с почты» describe how the client logs in; no secret is given.
_NO_SECRET = re.compile(
    r'(?i)парол\w*\s+(?:нет|нету|не\s+(?:нужен|помню|знаю|устанавливал\w*|создавал\w*))|(?:нет|нету|без)\s+парол\w+|'
    r'(?:токен|token)\w*\s+(?:не\s+(?:найден|подходит|работает|принимает\w*|вставля\w*)|недействител\w*|истёк|истек)|'
    r'не\s+(?:помню|знаю)\s+парол\w+|(?:по|через)\s+код\w*\s+(?:с|из|на|от)\s+(?:почт\w+|email|e-mail|смс|sms)(?!\s*[:\-—]?\s*\w*\d)|'
    r'код\w*\s+(?:с|из|на)\s+почт\w+(?=\s*(?:[,.!?]|$|\s+(?:не|и|а|но)\b))')


# The activation instruction itself names these pages and the word «токен»; a client
# quoting the step («не получается открыть страницу с токеном chatgpt.com/api/auth/session»)
# gives no secret. A real token is long and is still caught by the checks below.
_PUBLIC_STEP = re.compile(
    r'(?i)(?:https?://)?(?:chatgpt\.com|perplexity\.ai)/api/auth/session|(?:https?://)?claude\.ai/settings/account|'
    r'страниц\w*\s+с\s+токеном|(?:куда|где|как)\s+(?:мне\s+)?(?:вставить|вставлять|взять|найти|скопировать|получить)\s+(?:этот\s+)?токен\w*'
    r'(?=\s*(?:[?.!,]|$))')


# The shop bot prepares «Оплатил заказ #N / Номер FreeKassa: … / ID: shop_…» for the client.
# Order numbers are not credentials; without this the most common first message was hidden.
_ORDER_LINES = re.compile(
    r'(?im)^\s*(?:ID:\s*shop_[\w-]{3,60}|Номер\s+(?:(?:Free)?Kassa|заказа):\s*[\w-]{1,40}|'
    r'Монетки:[^\n]{0,60})\s*$|оплатил\w*\s+заказ\s*#?\s*[\w-]{1,40}')


# Codes printed by the shop bot itself («Код активации: GPTP-5CWM-AXF9-RFV0», «Ключ: …»), masked
# e-mails from those messages and promo codes the client asks about are not the client's secrets.
_SHOP_CODES = re.compile(
    r'(?im)(?:код\s+активации|ключ)\s*:?\s*[A-Z0-9]{3,6}(?:-[A-Z0-9]{3,6}){0,4}\b|'
    r'(?:промо\w*|промик\w*)[^\n]{0,30}?\b[A-Z][A-Z0-9]{3,14}\b|'
    r'(?:токен|token)\w*\s+(?:надо|нужно|нужен|заново|снова|ещ[её]|опять|присылать|отправлять)[^?\n]{0,50}\?|'
    r'\b[A-Z]{3,5}-[A-Z0-9]{4}-[A-Z0-9]{4}-[A-Z0-9]{4}\b|\b[\w.]{1,4}\*{2,}@[\w.\[\]-]+')


def sensitive(text):
    # Owner 16.11.2026 (systemic): a message made only of ordinary words holds no secret value,
    # whatever it says about passwords or tokens. Only something that looks like a value can be one.
    # Strip only explicit public prices. An assignment or a bare OTP remains sensitive.
    text = str(text or '')
    if re.search(r'(?i)(?:пароль|токен|password|token|код|code)\s*[:=]\s*\S+', text):
        return True
    text = re.sub(r'(?i)(?<![\w:])\d{1,3}(?:[ \u00a0]?\d{3})?\s*(?:₽|руб\w*\b|р\.)', 'цена', text)
    text = re.sub(r'(?i)\b(стоит|за|цена|стоимость|тариф|plus|pro|go)\s*[:—-]?\s*\d{4,6}\b', r'\1 цена', text)
    if not _has_value(text):
        return False
    text = _PROMO.sub('[промокод]', str(text or ''))
    text = _NO_SECRET.sub('[упоминание]', text)
    text = _PUBLIC_STEP.sub('[шаг инструкции]', text)
    text = _ORDER_LINES.sub('[данные заказа]', text)
    text = _SHOP_CODES.sub('[код магазина]', text)
    # Prefer manual handling over leaking unlabelled passwords or one-time codes.
    if 'access_secret' in redaction_categories(text):return True
    if _embedded_secret(text):return True
    # Recognition uses the original model label, before model-name projection.
    original_lines=re.split(r'(?<=[?!])\s*|\n',text or '')
    quantity_questions=[public_token_quantity_question(line) for line in original_lines]
    text=re.sub(r'(?i)\b(?:gpt-\d+(?:\.\d+)?(?:-(?:mini|nano|pro|turbo|preview))?|claude-(?:sonnet|opus|haiku)-\d+(?:[-.]\d+)?|gemini-\d+(?:\.\d+)?-(?:pro|flash)|glm-\d+(?:\.\d+)?(?:-(?:turbo|air|flash|vision))?)(?![\w-]|\.(?=\S))',
                '[название модели]',text or '')
    # An explicitly labelled public order reference is not an OTP merely
    # because the number happens to contain 4–8 digits on the following line.
    # Only the detection copy changes; output scrub still masks card-sized IDs.
    text=re.sub(r'(?i)((?:номер\s+(?:заказа|платежа)|заказ\w*\s*[#№]|(?:free\s*)?kassa|фри\s*касс\w*|\bintid\b)\s*[:#№]?\s*)\d{1,18}\b',
                r'\1[номер заказа]',text)
    # Discussing a required field is not supplying its value. Keep that intent
    # so support can answer e.g. whether Apple ID credentials are required.
    # This affects intake only; output scrub/redaction stays unchanged.
    # A collected batch may combine a harmless field question with several
    # other messages. Remove only independently recognised question lines from
    # the detection copy, never from stored text. A secret on another line is
    # still detected normally (including an unlabelled password/code).
    # A message may contain several independent questions on one line. A
    # purchase question can mention an unfamiliar brand/amount; neither is a
    # credential value belonging to the following field question. Split only
    # at explicit question/exclamation boundaries (not dots in URLs/emails).
    # Keep every unrecognised fragment for the sensitive-value checks below.
    lines=re.split(r'(?<=[?!])\s*|\n',text)
    field_questions=[_credential_field_question(line) or _credential_help_question(line)
                     or _credential_consultation(line)
                     or (i<len(quantity_questions) and quantity_questions[i])
                     for i,line in enumerate(lines)]
    remaining=[line for line,is_question in zip(lines,field_questions) if not is_question]
    if any(quantity_questions) and any(re.fullmatch(
            r'\s*(?:вот|держи(?:те)?)\s+[a-zA-Z0-9!@$%^&*_.+\-]{5,}\s*',line,re.I)
            for line in remaining):return True
    if len(remaining)!=len(lines):
        # A password question followed by a bare Latin string can be the
        # supplied password on the next line. Do not erase that association.
        if any(re.fullmatch(r'[a-zA-Z0-9!@$%^&*_.+\-]{5,}',line.strip().rstrip('?!'))
               and line.strip().rstrip('?!').casefold() not in _PUBLIC_FIELD_WORDS for line in remaining):return True
        first_question=field_questions.index(True)
        # An unknown Latin string following the field question may be its
        # value even when introduced with prose ("Вот qwerty"). Earlier,
        # independent product questions do not have that association.
        if any(word.casefold() not in _PUBLIC_FIELD_WORDS
               for line,is_question in zip(lines[first_question+1:],field_questions[first_question+1:])
               if not is_question for word in re.findall(r'[a-zA-Z]+',line)):
            return True
    text='\n'.join(remaining)
    return bool(re.search(r'(?im)парол|password|\bpass\b|токен|token|session|cookie|cvv|код.{0,15}(?:почт|вход|подтверж)|^\s*\d{4,8}\s*$|(?=\S{8,})(?=\S*[a-zA-Z])(?=\S*\d)\S{8,}',text or ''))


_PUBLIC_FIELD_WORDS={'apple','id','google','krea','zoom','canva','cursor','github','suno',
                     'midjourney','spotify','youtube','openrouter','gemini','grok','chatgpt',
                     'claude','password','token','session','cookie','cvv','email','login'}


_CONSULT_PUBLIC_WORDS=_PUBLIC_FIELD_WORDS|{'forgot','expired','expire','code','account','ctrl','plus','pro','help'}


def _credential_consultation(text):
    """A problem question about access, without a supplied secret value.

    «забыл пароль», «истёк токен» and «не приходит код» stay available for a
    consultation. Assignments, one-time codes and unknown tokens do not.
    """
    raw=str(text or '').strip()
    if not raw or len(raw)>500 or '\n' in raw:return False
    if _embedded_secret(raw):return False
    if re.search(r'[={\[\]"\'`]|sk-|eyj|bearer|access.?token|refresh.?token|session.?key',raw,re.I):
        return False
    lower=raw.casefold().replace('ё','е')
    if not re.search(r'парол|password|\bpass\b|токен|token|сесси|session|код',lower):return False
    if not re.search(r'забыл|не\s+помню|не\s+приходит|не\s+пришел|не\s+вставля|истек|'
                     r'протух|не\s+действует|что\s+делать|как\s+восстанов|где\s+(?:взять|найти)|'
                     r'не\s+могу\s+(?:войти|вставить|скопировать)|проверить\s+спам|'
                     r'запросить\s+(?:код\s+)?повтор|expired|expire|forgot',lower):
        return False
    for word in re.findall(r'[a-z][a-z0-9!@$%^&*_.+\-]{3,}',lower):
        if word not in _CONSULT_PUBLIC_WORDS:return False
    return True


def _credential_help_question(text):
    """A request for instructions is not a supplied credential value.

    Narrow syntax only; assignment, numbers, payloads and unknown Latin values
    stay manual. A separate secret line is still inspected by sensitive().
    """
    text=str(text or '').strip()
    if not text or len(text)>500:return False
    lower=text.casefold().replace('ё','е')
    if re.search(r'[:={}\[\]"\'`@\d]|sk-|eyj|bearer|access.?token|refresh.?token|session.?key',lower):return False
    if not re.search(r'токен|пароль|сесси[яию]',lower):return False
    if any(w not in _PUBLIC_FIELD_WORDS for w in re.findall(r'[a-z]+',lower)):return False
    if not re.search(r'(?:где|откуда|как)[^.!?]{0,70}(?:получить|взять|найти|открыть|скопировать)|не\s+(?:могу|получается|удается)[^.!?]{0,50}(?:получить|взять|найти|открыть|скопировать)',lower):return False
    if re.search(r'(?:токен|пароль|сесси[яию])\s+(?!для\b|на\b|в\b|от\b|не\b|нуж\w*\b|получ\w*\b|взять\b|найти\b|скопировать\b|открыть\b)\w+',lower):return False
    return True


def _credential_field_question(text):
    """Narrow non-secret questions; fail closed on payload-like syntax/values."""
    text=str(text or '').strip()
    if not text or len(text)>500 or '\n' in text:return False
    lower=text.casefold().replace('ё','е')
    # Values, JSON, credential assignments, email addresses, long mixed
    # identifiers and numeric codes remain sensitive even beside a question.
    if re.search(r'[:={}\[\]"\'`]|@|\d|sk-|eyj|bearer|access.?token|refresh.?token|session.?key',lower):return False
    if not re.search(r'парол|password|токен|token|session|cookie|cvv|код\s+(?:входа|подтверждения)',lower):return False
    if not re.search(r'\?$|^(?:как|где|почему|что\s+значит)\b',lower):return False
    if not re.search(r'нуж(?:ен|на|но|ны)|требу\w*|зачем|как|где|почему|что\s+значит|надо\s+(?:ли\s+)?(?:прислать|отправить)|можно\s+ли',lower):
        if not re.fullmatch(r'(?:а\s+)?(?:пароль|токен|код\s+входа)\s+тоже\?',lower):return False
    # Unrecognised Latin text may be an unlabelled password. Public field and
    # common brand words are harmless; new names can still be handled manually.
    if any(word not in _PUBLIC_FIELD_WORDS for word in re.findall(r'[a-z]+',lower)):return False
    # "пароль qwerty нужен?" is not an approved field-name pattern even if
    # somebody deliberately uses a harmless brand as a purported secret.
    # Apple ID is the public name of the account field, not a supplied value.
    # Do not generalise this to arbitrary words after "пароль": those can be
    # actual passwords (including names of other products).
    field_syntax=re.sub(r'\b(пароль|password)\s+(apple\s+id)\b',r'\1 от \2',lower)
    if re.search(r'(?:пароль|password|токен|token)\s+(?!от\b|для\b|вам\b|мне\b|нуж\w*\b|надо\b|треб\w*\b|присыл\w*\b|отправ\w*\b|перед\w*\b|в\b|это\b|тоже\b|можно\b|обязател\w*\b)[a-zа-я]+',field_syntax):return False
    return True


def masked_preview(text):
    """Owner 16.11.2026: show the owner what the client sent, with secret-looking parts hidden.

    Ordinary words stay; emails keep their first letter and domain; any token with
    digits or symbols (passwords, codes, tokens) becomes •••. Nothing secret is stored.
    """
    def email(m):
        return m.group(1)[0] + '***@' + m.group(2)
    safe_latin = {'gmail', 'outlook', 'chatgpt', 'gpt', 'claude', 'plus', 'pro', 'max', 'email', 'mail', 'login',
                  'password', 'pass', 'apple', 'id', 'google', 'token', 'ok', 'hi', 'hello'}
    out = []
    for line in str(text or '').splitlines()[:12]:
        words = []
        hide_next = False
        for word in line.split()[:60]:
            bare = word.strip('.,:;!?)(«»"-').casefold()
            m = re.fullmatch(r'([\w.+-]+)@([\w-]+(?:\.[\w-]+)+)', word)
            if m:
                words.append(email(m))
            elif hide_next:
                words.append('•••')
            elif re.fullmatch(r'[А-Яа-яЁё]{1,20}[.,:;!?)(«»"-]*', word) or bare in safe_latin:
                words.append(word)
            else:
                words.append('•••')
            hide_next = bool(re.fullmatch(r'(?:пароль|парол\w*|password|pass|код|code|токен|token)[:\-—]*', bare))
        out.append(' '.join(words))
    return '\n'.join(out)[:500]


def _has_value(text):
    """True when some word could be a password, code or token.

    Owner 20.11.2026 (systemic): plain words are not secrets — «Game Pass Ultimate», «Notion Plus»
    are product names. A value is a token with digits or symbols, an email, or any word that
    directly follows a password/code label («пароль qwerty», «pass: abc»).
    """
    raw = str(text or '')
    if len(raw.splitlines()) > 12 or len(raw.split()) > 60 * 12:
        return True
    label = re.compile(r'(?i)(?:пароль|парол\w*|password|код|code|токен|token)[:\-—]*|pass[:\-—]+')
    words = raw.split()
    for i, word in enumerate(words):
        bare = word.strip('.,;!?)(«»"')
        if not bare:
            continue
        if re.fullmatch(r'[\w.+-]+@[\w-]+(?:\.[\w-]+)+', bare):
            return True
        if label.fullmatch(bare.rstrip(':')) or label.fullmatch(bare):
            if i + 1 < len(words) and not re.fullmatch(r'[А-Яа-яЁё]{1,20}[.,:;!?)(«»"-]*', words[i + 1]):
                return True
            continue
        core = bare.strip(':-—')
        if re.search(r'\d', core) and len(core) >= 4:
            return True
        if re.search(r'[^\w\s.,:;!?()«»"\'—-]', core) and len(core) >= 6:
            return True
    return False


_LABELLED_VALUE = re.compile(r'(?i)(?<![\w-])(?:парол\w*|password|логин|login|код|code|токен|token|sessionkey|cookie)(?![\w-])'
                             r'\s*(?:[:=]|\s[—–-]\s)\s*[^\s,.;…]{4,}')
_INSTRUCTION_NOISE = re.compile(r'(?i)https?://\S+|\b[\w-]+\.(?:com|ai|ru|io|me|org)/\S*|'
                                r'\b(?:sk-ant-[\w-]*?|eyJ\w*?)(?:\.{3}|…)|cookie-editor')


def reply_leaks_secret(text):
    """Owner 24.11.2026 (live: «не могу активировать ИИ» got «Александр ответит…»): for the assistant's own reply only
    a real value counts — a password, code, token or key written out. Instructions that mention a token or a
    password («скопируйте новый токен», «пришлите почту и пароль после оплаты») are not a leak."""
    if re.search(r'(?i)\b(?:пароль|токен|password|token|код|code|sessionkey)\s*[:=]\s*[^\s,;]{3,}',str(text or '')):
        return True
    # Links, «начинается на sk-ant-sid02-...» and the Cookie-Editor name are parts of an instruction, not values.
    text = _INSTRUCTION_NOISE.sub(' ', str(text or ''))
    # Intake detectors flag the bare word «sessionKey»; a reply is judged by written-out values only.
    if re.search(r'sk-ant-[\w-]{20,}|eyJ[\w-]{15,}\.[\w-]{10,}|\bsess-[A-Za-z0-9]{20,}|(?<!\d)(?:\d[ -]?){15}\d(?!\d)', text):
        return True
    if re.search(r'(?i)\b(?:пароль|токен|password|token|код|code)\s+(?:\d{4,8}\b|(?!ChatGPT\b|Claude\b|Google\b|Apple\b)[A-Za-z0-9!@#$%^&*_]{5,}\b)', text):
        return True
    return bool(_LABELLED_VALUE.search(_ORDER_LINES.sub('', _SHOP_CODES.sub('', _PROMO.sub('', text)))))
