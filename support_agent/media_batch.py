"""Bounded, chronological media collection for one unanswered client turn."""
import json
import math
import re
from .turn_rules import fixed, UNCLEAR

from .clients import normalize_image
from .privacy import scrub, sensitive

MAX_PHOTOS=10
MAX_VOICES=2
MAX_VOICE_SECONDS=180
MAX_FILE_BYTES=8_000_000
MAX_TOTAL_BYTES=16_000_000


def _manual(reason):
    return [], {'reply':'Получил, спасибо! Это вложение передал Александру — он посмотрит и ответит здесь при первой возможности. Если есть вопрос, можно написать его текстом 🙂',
                'summary':reason+' Все вложения автоматически не разобраны; проверьте обращение в личке.',
                'handoff':True}


def _number(value):
    if isinstance(value,bool) or not isinstance(value,(int,float)):
        raise ValueError('Invalid media metadata')
    if not math.isfinite(value) or value<0:
        raise ValueError('Invalid media metadata')
    return value


def _save_media(service,job,row,media,text=None):
    # No await between revision check and update: edits cannot overwrite this row.
    if not service.store.still_current(job):return False
    if text is None:
        service.store.db.execute('UPDATE messages SET media=? WHERE chat=? AND mid=?',
                                (json.dumps(media,ensure_ascii=False),job['chat'],row['mid']))
    else:
        service.store.db.execute('UPDATE messages SET media=?,text=? WHERE chat=? AND mid=?',
                                (json.dumps(media,ensure_ascii=False),text,job['chat'],row['mid']))
    return True


def image_document(doc):
    mime = str(doc.get('mime_type') or '').partition(';')[0].lower().strip()
    return (mime in ('image/jpeg', 'image/jpg', 'image/png', 'image/webp') or
            mime in ('', 'application/octet-stream') and
            str(doc.get('file_name') or '').lower().endswith(('.jpg', '.jpeg', '.png', '.webp')))


def previous_screens(db, chat, first, rows):
    """Prefer an explicit reply. Otherwise keep only the most recent relevant photo/album."""
    target = None
    for row in reversed(rows):
        try:
            meta = json.loads(row['media'] or '{}')
            if meta.get('kind') == 'photo':
                return []
            target = target or meta.get('reply_mid')
        except (AttributeError, ValueError, TypeError):
            return []
    if not rows:
        return []
    question = ' '.join(r['text'] or '' for r in rows)
    refers = re.search(r'(?i)скрин|фото|экран|картинк|снимок|на них|всё ли|правильно|что (?:теперь|дальше|делать|это)', question)
    if not target and not refers and re.search(r'(?i)сколько стоит|купить|прайс|какие тарифы|другой вопрос', question):
        return []
    history = db.execute("""SELECT mid,role,text,media,at FROM messages WHERE chat=? AND mid<?
        AND (mid=? OR (? IS NULL AND at>=?)) ORDER BY mid DESC LIMIT 40""",
        (chat, first, target, target, rows[-1]['at'] - 3600)).fetchall()
    found = []
    for row in history:
        if row['role'] != 'client':
            continue
        try:
            meta = json.loads(row['media'] or '{}')
        except (TypeError, ValueError):
            break
        if not isinstance(meta, dict) or meta.get('kind') != 'photo':
            if found or not refers:
                break
            continue
        if found and (not meta.get('album') or meta.get('album') != album):
            break
        album = meta.get('album')
        found.append((row, meta))
        if len(found) == MAX_PHOTOS:
            break
    return list(reversed(found))


async def prepare_media(service,job,skip_hidden=False):
    """Return (images, manual_notice); (None, None) means job became stale.

    Files are validated as a whole before any paid transcription. Successful
    sanitized transcripts persist in the message's media metadata; uncertain
    transcription attempts never automatically consume the budget again.
    """
    if not service.store.still_current(job):return None,None
    first=service.store.chat(job['chat'])['batch_first']
    if not isinstance(first,int) or not 0<first<=job['mid']:
        first=job['mid']
    rows=service.store.db.execute('''SELECT mid,text,media,at FROM messages
        WHERE chat=? AND role='client' AND mid>=? AND mid<=? AND mid>COALESCE(
          (SELECT MAX(mid) FROM messages WHERE chat=? AND role IN ('owner','assistant') AND mid<?),0)
        ORDER BY mid''',(job['chat'],first,job['mid'],job['chat'],job['mid'])).fetchall()
    previous = previous_screens(service.store.db, job['chat'], rows[0]['mid'] if rows else first, rows)
    if previous:
        job['_previous_photo'] = True
        descriptions = []
        missing = []
        for row, meta in previous:
            seen = meta.get('seen')
            if isinstance(seen, str) and seen.strip() and not sensitive(seen):
                descriptions.append(scrub(seen[:600]))
            elif not seen:
                missing.append(row)
        job['_screen_text'] = list(dict.fromkeys(descriptions))
        rows = missing + rows
    files=[];photos=voices=0;duration=declared=0
    # Preflight the entire turn, including unsupported media among valid files.
    for row in rows:
        try:
            media=json.loads(row['media'] or '{}')
            if not isinstance(media,dict):raise ValueError()
            kind=media.get('kind','none')
            if kind=='none':continue
            if skip_hidden and kind in ('manual_text_file','sensitive','unsupported'):
                continue  # 04.12.2026: the client also wrote a question — the model answers it, the data stays hidden
            if kind=='manual_text_file':
                return [], {'reply':FILE_RECEIVED,'hidden_kind':'manual_text_file',
                    'summary':'Текстовый/JSON-файл оставлен для ручной обработки владельцем; файл не скачивался, содержимое и имя не передавались модели.',
                    'handoff':True,'evidence':{'status':'owner_policy','manual_secret_intake':True,
                        'diagnostic':'Этап: приём файла для ручной обработки. Тип=text/json; загрузка=не выполнялась; модель=не вызывалась. Содержимое и наличие токена не устанавливались.'}}
            if kind=='sensitive' and media.get('token_text'):
                return [], {'reply':TOKEN_AS_FILE,
                            'summary':'Клиент прислал токен текстом в чат; попросили переслать одним текстовым файлом.',
                            'handoff':False,'evidence':{'status':'owner_policy','owner_approved_wording':True,
                                'diagnostic':'Этап: приём токена. Токен пришёл текстом, модели не передавался.'}}
            if kind=='sensitive' or media.get('blocked_transcript'):
                return [], {'reply':DATA_RECEIVED_SHORT,'hidden_kind':'sensitive',
                            'summary':'Клиент прислал данные доступа (почта, пароль или токен). Они не переданы модели — откройте личку.',
                            'handoff':True}
            if kind=='document':
                # A PDF receipt stays with the owner. It is not sent to the model.
                continue
            if kind not in ('photo','voice'):
                return [], dict(_manual('В обращении есть неподдерживаемое вложение.')[1], hidden_kind='unsupported')
            if not isinstance(media.get('file_id'),str) or not media['file_id']:
                raise ValueError()
            size=_number(media.get('file_size',0))
            if size>MAX_FILE_BYTES:
                return _manual('Один файл превышает лимит 8 МБ.')
            declared+=size
            if kind=='photo':photos+=1
            else:
                voices+=1
                duration+=_number(media.get('duration'))
            if photos>MAX_PHOTOS or voices>MAX_VOICES or duration>MAX_VOICE_SECONDS:
                return _manual('Превышен лимит обращения: 10 изображений, 2 голосовых, суммарно 180 секунд голоса.')
            if declared>MAX_TOTAL_BYTES:
                return _manual('Суммарный размер вложений превышает 16 МБ.')
            cached=media.get('transcript') if kind=='voice' else None
            if cached is not None:
                if not isinstance(cached,str) or not cached.strip() or len(cached)>16000:
                    raise ValueError()
                if sensitive(cached) or scrub(cached)!=cached:
                    return _manual('Сохранённая расшифровка требует ручной проверки.')
                _number(media.get('transcript_bytes'))
            elif kind=='voice' and media.get('transcription_state') in ('pending','failed'):
                return [], fixed(UNCLEAR, 'Голосовое не распознано')
            files.append((row,media,cached))
        except (ValueError,TypeError,OverflowError):
            return _manual('Не удалось безопасно проверить параметры вложения.')
    images=[];voices_to_process=[];actual=0
    for row,media,cached in files:
        if not service.store.still_current(job):return None,None
        if cached is not None:
            size=media['transcript_bytes']
            if size>MAX_FILE_BYTES:return _manual('Сохранённые параметры файла превышают лимит.')
            actual+=size
            if actual>MAX_TOTAL_BYTES:return _manual('Суммарный размер вложений превышает 16 МБ.')
            continue
        try:
            data=await service.tg.download(media['file_id'])
            if not service.store.still_current(job):return None,None
            if not isinstance(data,bytes) or not data or len(data)>MAX_FILE_BYTES:
                return _manual('Вложение пустое или превышает лимит 8 МБ.')
            actual+=len(data)
            if actual>MAX_TOTAL_BYTES:return _manual('Суммарный размер вложений превышает 16 МБ.')
            if media['kind']=='photo':
                images.append({'mid':row['mid'],'caption':row['text'] or '', 'data':normalize_image(data)})
            else:
                if not data.startswith(b'OggS'):
                    return _manual('Формат голосового не поддерживается: требуется Telegram OGG.')
                voices_to_process.append((row,media,data))
        except Exception:
            if not service.store.still_current(job):return None,None
            return _manual('Не удалось загрузить или проверить одно из вложений. Анализ неполного набора не запускался.')
    for row,media,data in voices_to_process:
        if not service.store.still_current(job):return None,None
        try:
            service.charge_call('transcribe')
        except ValueError:
            raise
        except Exception:
            return _manual('Не удалось выделить лимит API для расшифровки голосового.')
        media=dict(media,transcription_state='pending')
        if not _save_media(service,job,row,media):return None,None
        try:
            transcript=await service.ai.transcribe(data)
        except Exception:
            if not service.store.still_current(job):return None,None
            _save_media(service,job,row,dict(media,transcription_state='failed'))
            return [], fixed(UNCLEAR, 'Голосовое не распознано')
        if not service.store.still_current(job):return None,None
        if not isinstance(transcript,str) or not transcript.strip() or len(transcript)>16000 or re.fullmatch(
                r'(?i)\W*(?:неразборчиво|не слышно|шум|тишина|музыка|inaudible|спасибо за просмотр|продолжение следует)?\W*',transcript):
            _save_media(service,job,row,dict(media,transcription_state='failed'))
            return [], fixed(UNCLEAR, 'Голосовое не распознано')
        if sensitive(transcript):
            _save_media(service,job,row,dict(media,transcription_state='blocked',blocked_transcript=True))
            return _manual('В голосовом возможны данные доступа. Расшифровка не сохранена и не включена в ответ.')
        clean=scrub(transcript)
        media.update(transcript=clean,transcript_bytes=len(data),transcription_state='done')
        caption=row['text'] or ''
        text=(caption+'\n' if caption else '')+'[Расшифровка голосового; возможны ошибки]\n'+clean
        if not _save_media(service,job,row,media,text):return None,None
    return images,None


# 04.12.2026 (ночи 26.11–03.12, ~31 случай): без «Повторно ничего отправлять не нужно» — клиент мог прислать не то.
FILE_RECEIVED = 'Файл получил, спасибо! Александр продолжит здесь при первой возможности.'
DATA_RECEIVED_SHORT = 'Получил, спасибо! Александр продолжит здесь при первой возможности.'
ASK_WHAT_FOR = ('Получил, спасибо! Подскажите, пожалуйста, для какого сервиса это и что нужно сделать? '
                'Если заказ уже оплачен — пришлите его номер из бота.')
SAFE_RECEIPTS = ('Файл получил, спасибо! Александр обработает его при первой возможности и напишет здесь. Повторно ничего отправлять не нужно.', 'Данные получил, спасибо! Александр обработает их при первой возможности и напишет здесь. Повторно ничего отправлять не нужно.',
                 FILE_RECEIVED, DATA_RECEIVED_SHORT, ASK_WHAT_FOR)

_FILLER = {'вот', 'держите', 'пожалуйста', 'спасибо', 'готово', 'отправил', 'отправила', 'отправляю', 'скинул', 'скинула',
           'файл', 'данные', 'почта', 'пароль', 'логин', 'токен', 'это', 'там', 'как', 'просили', 'прошу', 'ваш', 'мой',
           'моя', 'мои', 'здравствуйте', 'добрый', 'день', 'вечер', 'привет', 'скрыты', 'доступа', 'данных', 'сюда'}


def question_text(service, job):
    """The client's own words in this turn besides the hidden data/file (masked rows keep ordinary words)."""
    import re
    first=service.store.chat(job['chat'])['batch_first']
    if not isinstance(first,int) or not 0<first<=job['mid']:
        first=job['mid']
    rows=service.store.db.execute('''SELECT text FROM messages
        WHERE chat=? AND role='client' AND mid>=? AND mid<=? AND mid>COALESCE(
          (SELECT MAX(mid) FROM messages WHERE chat=? AND role IN ('owner','assistant') AND mid<?),0)
        ORDER BY mid''',(job['chat'],first,job['mid'],job['chat'],job['mid'])).fetchall()
    text=' '.join(str(row['text'] or '') for row in rows)
    text=re.sub(r'🔒\s*\[данные доступа скрыты\]','',text)
    words=[w for w in re.findall(r'[А-Яа-яЁё]{3,}', text) if w.casefold() not in _FILLER]
    return text.strip() if (len(words)>=3 or '?' in text) else ''


# Owner 24.11.2026: a token pasted as text is asked again as one text file, with the steps.
TOKEN_AS_FILE = ('Спасибо! Токен нужно прислать одним текстовым файлом — в сообщениях Telegram он часто обрезается. Как сделать:\n'
                 '1. На компьютере откройте Блокнот (на Mac — TextEdit в режиме «Простой текст»).\n'
                 '2. Вставьте туда весь скопированный текст со страницы chatgpt.com/api/auth/session (Ctrl+V).\n'
                 '3. Сохраните файл, например token.txt.\n'
                 '4. Отправьте его сюда как файл: скрепка → «Файл».\n'
                 'Если вы с телефона и не получается создать файл, напишите — Александр подскажет.')
