"""Owner 25.11.2026: no repeats. One pass over every outgoing reply:

1. a sentence that says the same as an earlier sentence of the same reply is dropped;
2. a sentence the assistant already said in its last replies of this chat is dropped
   (numbered steps and lines with links stay — the client may need them again).
If too little would remain, the reply is left as it was.
"""
import re

_SPLIT = re.compile(r'(?<=[.!?])\s+(?=[А-ЯЁA-Z«"•])')
_WORD = re.compile(r'[а-яёa-z0-9]{4,}', re.I)


def _key(sentence):
    return {w.casefold()[:6] for w in _WORD.findall(sentence)}


def _same(a, b):
    if len(a) < 4 or len(b) < 4:
        return False
    return len(a & b) / len(a | b) >= 0.6 or (len(a & b) / min(len(a), len(b)) >= 0.85 and min(len(a), len(b)) >= 6)


def _protected(line):
    return bool(re.match(r'\s*\d+[.)]\s', line) or re.search(r'https?://|@\w{4,}_bot|chatgpt\.com/api', line))


_STEP = re.compile(r'^([ \t]*)(\d{1,2})([.)])\s+(\S.*)$')
_BULLET = re.compile(r'^\s*(?:[-*•–—]|\d{1,2}[.)])\s+')
_EMPTY = re.compile(r'(?:[-*•–—]|\d{1,2}[.)])\s*$')
_INTRO = re.compile(r'(?i)тариф|вариант|план[ыаов]*\b|цен[ыау]|прайс|следующ|шаг[аиов]*\b|инструкц|список|несколько|для этого|выберите')


def repair_lists(text):
    """Run after deletions. Blank lines between steps do not start a new list."""
    result = []
    counters = {}
    following = ''
    for line in reversed(text.splitlines()):
        label = line.strip().strip('*').rstrip()
        if _EMPTY.fullmatch(label):
            continue
        if label.endswith(':') and (not following or following.endswith(':') or
                (_INTRO.search(label) and not _BULLET.match(following)
                 and not re.search(r'₽|руб\b|https?://', following))):
            continue
        if label:
            following = line.strip()
        result.append(line.rstrip())
    out = []
    for line in reversed(result):
        step = _STEP.match(line)
        if step:
            indent, number, mark, body = step.groups()
            depth = len(indent)
            counters = {k: v for k, v in counters.items() if k <= depth}
            counters[depth] = 1 if number == '1' else counters.get(depth, 0) + 1
            line = f'{indent}{counters[depth]}{mark} {body}'
        elif line and not line[0].isspace() and not _BULLET.match(line):
            counters.clear()
        out.append(line)
    return re.sub(r'\n{3,}', '\n\n', '\n'.join(out)).strip()


_ACTION = re.compile(r'(?i)\b(?:пришлите|отправьте|скиньте|приложите|напишите|укажите|сообщите|уточните|'
                     r'подскажите|дайте|нуж(?:ен|на|но|ны)|откройте|перейдите|нажмите|войдите|зайдите|'
                     r'выйдите|перезайдите|проверьте|включите|отключите|скопируйте|попробуйте|выберите)\b')
_REQUEST = re.compile(r'(?i)пришлите|отправьте|скиньте|приложите|напишите|укажите|сообщите|уточните|подскажите|дайте|нуж')
_FIELDS = re.compile(r'(?i)номер\s+(?:заказ\w*|kassa)|скрин\w*|снимок|фото|почт\w*|e-?mail|парол\w*|ссылк\w*|токен\w*|чек\w*|код\b|причин\w*')


def _instruction(sentence):
    match = _ACTION.search(sentence)
    if not match or re.search(r'(?i)\bне\s*$', sentence[:match.start()]):
        return None
    words = re.sub(r'(?i)\b(?:пожалуйста|ещ[её] раз|заново|повторно|сюда|ваш\w*|сво[йюе]|мне|электронн\w+)\b', '', sentence[match.start():])
    words = re.sub(r'(?i)^(?:попробуйте\s+)?(?:войти|зайти|войдите|зайдите|перезайдите)\b', 'войдите', words)
    if _REQUEST.match(words):
        words = _REQUEST.sub('пришлите', words, count=1)
        words = re.sub(r'(?i)скрин\w*|снимок|фото', 'скрин', words)
        words = re.sub(r'(?i)e-?mail|почт[ауые]', 'почта', words)
    # Short tokens (VPN, GPT, Go, menu numbers) distinguish different steps.
    tokens = set(re.findall(r'[\w-]+', words.casefold())) - {'в', 'на', 'из', 'и', 'для'}
    return tokens, {w.casefold()[:4] for w in _FIELDS.findall(words)}


def sentences(text):
    # Keep a step number with its instruction so a deletion removes both.
    return re.split(r'((?<=[.!?])(?<!\d\.)[ \t]+|\n+)', text)


def without_repeated_steps(text, history):
    earlier = [m.get('text') or '' for m in history if m.get('role') == 'assistant'][-3:]
    seen = [key for message in earlier for part in sentences(message) if (key := _instruction(part))]
    if not seen:
        return text
    kept = []
    for part in sentences(text):
        key = _instruction(part)
        if key:
            words, fields = key
            if any(fields == old_fields and (words == old or
                   (fields and words <= old and 'пришлите' in words)) for old, old_fields in seen):
                continue
        kept.append(part)
    return ''.join(kept).strip()


def dedupe(reply, earlier=()):
    text = str(reply or '')
    seen = [_key(s) for message in earlier or () for s in _SPLIT.split(str(message or '')) if s.strip()]
    mine, out_paragraphs, dropped = [], [], 0
    for paragraph in re.split(r'\n\s*\n', text):
        kept_lines = []
        for line in paragraph.split('\n'):
            if _protected(line):
                kept_lines.append(line)
                continue
            parts = []
            for sentence in _SPLIT.split(line):
                key = _key(sentence)
                # The first paragraph is the direct answer: only exact repeats inside the reply go, never «already said earlier».
                if any(_same(key, k) for k in mine) or (out_paragraphs and any(_same(key, k) for k in seen)):
                    dropped += 1
                    continue
                mine.append(key)
                parts.append(sentence)
            if parts:
                kept_lines.append(' '.join(parts))
        kept = '\n'.join(kept_lines).strip()
        if kept and not re.fullmatch(r'[^:\n]{1,80}:', kept):
            out_paragraphs.append(kept)
    # A whole paragraph that only retells what was said before (in this reply or the last ones) goes too.
    pool = set().union(*seen) if seen else set()
    final = []
    for paragraph in out_paragraphs:
        key = _key(paragraph)
        # The first paragraph is the direct answer and always stays.
        if (final and len(key) >= 8 and not any(_protected(line) for line in paragraph.split('\n'))
                and len(key & pool) / len(key) >= 0.6):
            dropped += 1
            continue
        final.append(paragraph)
        pool |= key
    result = '\n\n'.join(final).strip()
    if not dropped or len(result) < 40:
        return repair_lists(text)
    return repair_lists(result)


DATA_RECEIVED = ('Данные получил, спасибо! Александр активирует при первой возможности и напишет здесь. '
                 'Повторно ничего отправлять не нужно.')


def same_message(a, b):
    """True when two replies say practically the same (a resent instruction)."""
    ka, kb = _key(str(a or '')), _key(str(b or ''))
    return len(ka) >= 8 and len(kb) >= 8 and len(ka & kb) / len(ka | kb) >= 0.8


def resent_after_data(reply, rows):
    """rows: recent messages, newest first, dicts with role/text/media kind.
    The reply repeats an earlier instruction, and the client has already sent data after it → short status."""
    sent_data = False
    for row in rows:
        if row['role'] == 'client' and row.get('kind') in ('sensitive', 'manual_text_file'):
            sent_data = True
        if row['role'] == 'assistant' and same_message(reply, row['text']):
            if sent_data:
                return DATA_RECEIVED
            if 'два варианта Claude Pro' in str(reply):
                return CLAUDE_PICK  # owner 25.11.2026: the same two options again → just ask which one
            return ''
        if row['role'] == 'owner':
            return ''
    return ''


CLAUDE_PICK = ('Уточните, пожалуйста, какой вариант Claude Pro оформляем: верификацию проходите сами '
               'или «Claude Pro + прохождение верификации» — её проходим мы. После выбора подскажу, как оплатить.')
