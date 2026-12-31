"""Draft review and explicitly enabled, single-test-recipient automatic replies."""
import asyncio
import datetime as dt
import json
import html
import logging
from contextvars import ContextVar
import os
import re

_REFUND_RECENT=re.compile(r'(?i)оформил\w*\s+возврат|возврат\s+(?:оформ|сделал|прош)|верн[уё]\w*\s+(?:деньги|средства)|деньги\s+вернул')
import time
from pathlib import Path

from .clients import OpenAI, RemoteError, ShopReader, Telegram
from .privacy import scrub, sensitive
from .storage import Store
from .research import lookup, attach_evidence, outgoing_text, unavailable, failure_details, with_public_trace
from .response_policy import continuing_reply, missing_shop_reply, consultation_plan, current_request


# Polling must persist local controls before moving to the next update, while
# owner-only rendering/network work must not hold up reception of /stop.
_POLL_INGEST=ContextVar('support_poll_ingest',default=False)
_COMMAND_IO_GATE=ContextVar('support_command_io_gate',default=None)


def buttons(rows):
    def item(value):
        if isinstance(value,dict):
            return dict(value)
        label,data=value
        return dict(text=label,callback_data=data,
                    **({'style':'success'} if data.startswith('dialog:') else {}))
    return {'inline_keyboard':[[item(value) for value in row] for row in rows]}



def _research_note(evidence):
    """Owner 20.11.2026 (№302, systemic): one card section. A missing field drops this section, never the card."""
    try:
        return _research_note_unsafe(evidence if isinstance(evidence, dict) else {})
    except Exception as exc:
        logging.error('Draft card section failed', exc_info=exc)
        return '🛠 <i>Часть служебных сведений не показана: ' + html.escape(where_failed(exc)) + '</i>\n\n'


def where_failed(exc):
    """«KeyError 'checked_at' — service.py:905»: the exact place, so any crash is found in a minute."""
    import traceback
    frames = traceback.extract_tb(exc.__traceback__) if exc.__traceback__ else []
    own = [f for f in frames if 'support_agent' in f.filename] or frames
    place = (own[-1].filename.rsplit('/', 1)[-1] + ':' + str(own[-1].lineno)) if own else '?'
    return type(exc).__name__ + ' ' + str(exc)[:80] + ' — ' + place


def _research_note_unsafe(evidence):
    # Owner 20.11.2026 (№302): a paid-order reply has no web research — the card must not need checked_at.
    if evidence.get('status') in ('checked','insufficient') and evidence.get('checked_at'):
        checked=dt.datetime.fromtimestamp(evidence['checked_at'],dt.timezone(dt.timedelta(hours=5)))
        label=('Источники проверены' if evidence.get('status')=='checked'
               else 'Поиск выполнен, сведений недостаточно для ответа')
        research_note=f'🌐 <b>{label}:</b> {checked:%d.%m.%Y %H:%M} (UTC+5)\n'
        for index,source in enumerate(evidence.get('sources') or []):
            research_note+=f'<a href="{html.escape(source["url"],quote=True)}">Официальный источник [{source["id"]}]</a>\n'
            if (index+1)%8==0:research_note+='\n'
        for name,identity in evidence.get('discoveries',{}).items():
            research_note+=f'Сайт {html.escape(name)} найден поиском: <a href="{html.escape(identity["corroboration_url"],quote=True)}">проверка принадлежности</a>\n'
        for name,reason in evidence.get('failures',{}).items():
            research_note+=f'Не проверено: <b>{html.escape(name)}</b> — {html.escape(str(reason)[:180])}\n'
        research_note+='<i>Проверьте соответствие источников ответу. Это не прайс магазина.</i>\n\n'
        if evidence.get('citation_mode')=='bibliography':
            research_note+='<i>Модель не привязала все источники к фразам. Перед отправкой проверьте, подтверждают ли они ответ. Ссылки видны только вам.</i>\n\n'
    else:
        research_note={'catalog_direct':'📋 <b>Цены:</b> ответ собран из каталога без генерации моделью.\n\n',
                       'installation_consultation':'📲 <b>Установка:</b> инструкция или уточнение собраны по подтверждённым правилам; оформление заказа не выполнялось.\n\n',
                       'owner_policy':'📋 <b>Условия:</b> ответ по правилам владельца; право клиента ещё не подтверждено.\n\n',
                       'clarification':'💬 <b>Уточнение:</b> запрошены сведения для разбора; причина проблемы не установлена.\n\n',
                       'visual_clarification':'📷 <b>Фото:</b> нужна более чёткая деталь; распознавание не запускалось.\n\n',
                       'visual_review':'📷 <b>Фото:</b> ответ не прошёл проверку; нужен ручной разбор.\n\n',
                       'catalog_review':'📋 <b>Каталог:</b> показана только подтверждённая часть; свободный ответ отклонён проверкой.\n\n',
                       'unavailable':'🌐 <b>Интернет:</b> свежие сведения не подтверждены; нужна ручная проверка.\n\n',
                       'not_recorded':'🌐 <i>Для старого черновика сведения о проверке не сохранены.</i>\n\n'}.get(
                           evidence.get('status'),'')
        if evidence.get('status') in ('unavailable','catalog_review','visual_clarification','visual_review') and evidence.get('diagnostic'):
            from .auto_policy import owner_reason
            research_note+=f'🛠 <b>Диагностика для владельца</b>\n{html.escape(owner_reason(evidence["diagnostic"]))}\n\n'
    atomic_diagnostics=evidence.get('atomic_diagnostics',[])
    if evidence.get('auto_block_reason'):
        from .auto_policy import owner_reason
        research_note+='🛑 <b>Почему этот ответ не отправлен автоматически</b>\n'+html.escape(owner_reason(evidence['auto_block_reason']))+'\nВыбранный режим не изменён. Исходный ответ оставлен вам для проверки.\n\n'
    if atomic_diagnostics:
        research_note+='🛠 <b>Проверка отдельных утверждений</b>\n'+html.escape('\n'.join(str(x) for x in atomic_diagnostics)[:1500])+'\n\n'
    return research_note



TELEGRAM_HINTS={401:'токен бота недействителен — проверьте SUPPORT_BOT_TOKEN',
                404:'неверный токен бота — проверьте SUPPORT_BOT_TOKEN',
                409:'этим же токеном одновременно пользуется второй экземпляр бота — оставьте один сервис или одну реплику в Railway',
                429:'Telegram временно ограничил частоту запросов — подождите несколько минут'}


def model_failure(exc):
    """Owner 24.11.2026: «Сбой разбора: RemoteError» said nothing. Name the OpenAI reason, status and what to do."""
    reason=str(getattr(exc,'reason','') or '')
    status=getattr(exc,'status',None)
    code=str(getattr(exc,'api_code','') or '')
    param=str(getattr(exc,'param','') or '')
    hint=str(getattr(exc,'api_hint','') or '')
    parts=[type(exc).__name__]+[x for x in (reason,str(status) if status else '',code,param) if x]
    advice={'api_timeout':'модель не ответила за 150 секунд','api_transport':'нет связи с OpenAI',
            'draft_incomplete':'модель оборвала ответ'}.get(reason,'')
    if status==429:advice='лимит или баланс OpenAI — проверьте оплату и лимиты в OpenAI'
    elif status in (401,403):advice='ключ OpenAI не принят — проверьте OPENAI_API_KEY'
    elif status==404:advice='модель не найдена — проверьте SUPPORT_MODEL'
    elif status==400:advice='OpenAI отклонил запрос'+(': '+hint if hint else '')
    return ' '.join(parts)+(' — '+advice if advice else '')


def remote_detail(exc):
    """Owner 21.11.2026: «Polling failed: RemoteError» said nothing. Name the safe reason, HTTP status and what to do."""
    reason=str(getattr(exc,'reason','') or '')
    if reason.startswith('api_'):
        return model_failure(exc)  # OpenAI, not Telegram: 401 here means the model key
    code=getattr(exc,'telegram_code',None) or getattr(exc,'status',None)
    text=type(exc).__name__+(' '+reason if reason else '')+(' '+str(code) if code else '')
    hint=TELEGRAM_HINTS.get(code) if type(code) is int else None
    if not hint and reason in ('telegram_timeout','telegram_transport_uncertain'):
        hint='нет связи с Telegram со стороны сервера — обычно проходит само'
    return text+(' — '+hint if hint else '')

def present_outgoing(answer, info=None, introduced=False, facts=None):
    """The exact text and seal the send path stores. Tests must use this, not a hand-built string."""
    from .conversation_style import decorate_reply
    from .dialog_state import prepare_outgoing
    from .auto_policy import consultation_evidence, _local_consultation
    result=dict(answer or {})
    result['reply']=decorate_reply(result.get('reply') or '', info, introduced=introduced)
    cleaned,replaced=prepare_outgoing(result['reply'], facts or {})
    result['reply']=cleaned
    evidence=dict(result.get('evidence') or {})
    contract=evidence.get('consultation_contract')
    if isinstance(contract,dict) and contract.get('kind') and not replaced:
        from .auto_policy import _consultation_text
        original=str((answer or {}).get('reply') or '')
        if _consultation_text(original)==_consultation_text(cleaned) and not _local_consultation(cleaned, evidence):
            fresh=consultation_evidence(cleaned, contract['kind'])
            evidence['consultation_contract']=fresh['consultation_contract']
            evidence['status']=fresh['status']
            result['evidence']=evidence
    result['_presentation_replaced']=replaced
    return result,replaced


class Service:
    def __init__(self,store,tg,ai,shop,owner,allowed,daily_limit=100,auto_test_id=None,
                 auto_test_ids=(),auto_for_all=False):
        self.store,self.tg,self.ai,self.shop=store,tg,ai,shop
        self.edit_prompts={}
        from .rollout import AllowedChats
        self.owner,self.daily_limit=owner,daily_limit
        self.allowed=allowed if isinstance(allowed,AllowedChats) else set(allowed)
        # AUTO is possible only for clients named in the settings, never for «drafts for all».
        self.test_ids=frozenset(getattr(self.allowed,'explicit',self.allowed))
        ids=set(auto_test_ids or ())
        if type(auto_test_id) is int and auto_test_id>0:
            ids.add(auto_test_id)
        self.auto_test_ids=frozenset(i for i in ids if i in self.test_ids and i!=owner)
        self.auto_test_id=next(iter(sorted(self.auto_test_ids)), None)
        self.auto_for_all=bool(auto_for_all)
        try:
            # A chat left in the default (draft) state follows the global AUTO switch; «Отвечаю сам» (off) stays off.
            store.put('auto_all','1' if self.auto_for_all else '0')
        except Exception:
            pass
        self.auto_suspended=False
        self.bot_id=None
        self.daily_cleanup=0
        self.active_chats=set()
        self.approval_tasks={}
        self.owner_delivery_lock=asyncio.Lock()
        self.owner_interval=0
        self.owner_last_send=0
        self.admin_tasks={}
        self.callback_tasks={}
        self.admin_retiring=set()
        self.admin_sequence=0
        self._business_locks={}
        from .catalog_cache import CatalogCache
        self.catalog_cache=CatalogCache()

    def _business_lock(self, ident, uid):
        key=(str(ident), int(uid))
        lock=self._business_locks.get(key)
        if lock is None:
            lock=asyncio.Lock()
            self._business_locks[key]=lock
        return lock

    def release_command_io_gate(self):
        gate=_COMMAND_IO_GATE.get()
        if gate is not None:gate.set()

    def schedule_admin_job(self,factory,*,readonly=False):
        """Bound owner I/O. Mutable command tasks reach their first I/O in order.

        At capacity, another read-only refresh is discarded. A local control
        may cancel an older presentation task whose local phase has completed;
        owner UI delivery can be lost, but a stop is never discarded for it.
        """
        running=[(key,value) for key,value in self.admin_tasks.items() if not value['task'].done()]
        if len(running)>=4:
            if readonly:
                logging.warning('Owner read-only task not queued: capacity=4; local controls remain available')
                return None
            candidates=[(key,value) for key,value in running if value['readonly'] or value['gate'].is_set()]
            if not candidates:
                raise RuntimeError('Owner command local phases exhausted capacity')
            key,value=candidates[0]
            value['task'].cancel()
            self.admin_retiring.add(value['task'])
            value['task'].add_done_callback(self.admin_retiring.discard)
            self.admin_tasks.pop(key,None)
        self.admin_sequence+=1
        ident=self.admin_sequence;gate=asyncio.Event()
        async def run():
            token=_COMMAND_IO_GATE.set(gate)
            try:
                await factory()
            except (ValueError,IndexError):
                try:await self.owner_message('Некорректная команда. Используйте /status.')
                except Exception:logging.warning('Invalid command notification unavailable')
            except Exception as exc:
                logging.warning('Owner task unavailable: %s',type(exc).__name__)
                try:
                    await self.owner_message('Этап: обработка команды владельца. Результат панели не получен. '
                        'Локальные переключения режима могли уже примениться; проверьте /status. '
                        'Первопричина не установлена; необработанная ошибка скрыта.')
                except Exception:
                    logging.warning('Owner task failure notification unavailable')
            finally:
                gate.set()
                _COMMAND_IO_GATE.reset(token)
                self.admin_tasks.pop(ident,None)
        task=asyncio.create_task(run())
        self.admin_tasks[ident]={'task':task,'gate':gate,'readonly':readonly}
        return gate

    async def dispatch_polled_command(self,text,admin_mid=None):
        parts=text.strip().split()
        if not parts:return
        cmd=parts[0].split('@')[0]
        readonly=(cmd in ('/start','/status','/auto','/diag','/lessons','/shop_status','/workflow_test','/catalog_test','/chats','/pending','/holds','/stats','/review','control:refresh','auto:settings')
                  or cmd in ('delay:view','delay:custom') or cmd=='/delay' and len(parts)==1
                  or cmd in ('/help','menu:settings','menu:tests','menu:stats')
                  or cmd.startswith(('chats:','pending:','view:','draft:','dialog:','dlg:','attention:','more:','info:')))
        gate=self.schedule_admin_job(lambda:self.command(text,admin_mid),readonly=readonly)
        if gate is not None and not readonly:
            # Stop/resume/retry/prepare mutate state synchronously before their
            # first owner I/O. Never let an older resume run after a newer stop.
            await gate.wait()

    def schedule_callback_ack(self,ident):
        if len(self.callback_tasks)>=4:
            logging.warning('Callback acknowledgement not queued: capacity=4')
            return
        self.admin_sequence+=1;key=self.admin_sequence
        async def run():
            try:
                await self.tg.call('answerCallbackQuery',callback_query_id=ident)
            except Exception:
                logging.warning('Callback acknowledgement unavailable')
            finally:self.callback_tasks.pop(key,None)
        self.callback_tasks[key]=asyncio.create_task(run())

    def chat_controls(self,c):
        controls=([('Возобновить помощника',f'chat:draft:{c["id"]}')] if c['mode']=='off' else
                  [('Отвечаю сам',f'chat:off:{c["id"]}')])
        if c['mode']=='auto':controls.append(('Только черновики',f'chat:draft:{c["id"]}'))
        elif self.auto_permitted(c):controls.append(('Включить автоответы',f'auto:confirm:{c["id"]}'))
        return controls

    def auto_permitted(self,c):
        if self.auto_suspended or not c or c['uid'] not in self.allowed:
            return False
        if self.auto_for_all:
            # Owner 21.11.2026: «сразу для всех» — every client the assistant reads (SUPPORT_DRAFTS_FOR_ALL=yes covers all).
            return c['uid'] in self.allowed
        return c['uid'] in self.auto_test_ids

    async def show_control(self,admin_mid=None,settings=False):
        from .auto_panel import overview,settings as settings_view
        from .owner_ui import main_menu
        text,rows=settings_view(self) if settings else main_menu(self)
        await self.admin_panel(text,rows,admin_mid)

    async def show_attention(self,page=0,admin_mid=None):
        from .auto_panel import attention_chats,chat_details
        chats=attention_chats(self);page=max(0,min(page,max(0,(len(chats)-1)//8)))
        lines=['⚠️ Требуют внимания'];rows=[]
        for c in chats[page*8:page*8+8]:
            from .auto_panel import latest
            event=latest(self.store,c['id'])
            lines.append(self.chat_identity(c['id'])+'\n'+(event['reason'][:200] if event and event['reason'] else 'Откройте карточку: требуется проверка ответа или ошибки обработки.'))
            rows.append([(self.chat_label(c['id'],c['uid']),f'view:{c["id"]}')])
        if not chats:lines.append('Необработанных обращений с отмеченной необходимостью проверки нет.')
        if page:rows.append([('← Раньше',f'attention:{page-1}')])
        if (page+1)*8<len(chats):rows.append([('Позже →',f'attention:{page+1}')])
        rows.append([('Обновить',f'attention:{page}'),('Все чаты','chats:0')])
        rows.append([('Управление','control:refresh')])
        await self.admin_panel('\n\n'.join(lines),rows,admin_mid)

    def chat_identity(self,cid):
        """Plain-text context for every per-client owner confirmation."""
        c=self.store.chat(cid)
        if not c:
            return f'Чат №{cid} · клиент не найден'
        profile=self.store.profile(cid)
        username=''.join(str(profile['username'] or '').split())[:64] if profile else ''
        name=' '.join(str(profile['name'] or '').split())[:100] if profile else ''
        label='@'+username.lstrip('@') if username else name or 'Клиент без ника'
        return f'Чат №{cid} · {label} · ID {c["uid"]}'

    async def owner_message(self,text,reply_markup=None,parse_mode=None):
        self.release_command_io_gate()
        # Cards have complete HTML tags within paragraphs. Split only between
        # paragraphs; never truncate an answer the owner is being asked to approve.
        parts=[];current=''
        def size(value):
            visible=html.unescape(re.sub(r'<[^>]*>','',value)) if parse_mode=='HTML' else value
            return len(visible.encode('utf-16-le'))//2
        for paragraph in text.split('\n\n'):
            candidate=current+'\n\n'+paragraph if current else paragraph
            if current and size(candidate)>3900:
                parts.append(current);current=paragraph
            else:
                current=candidate
        if current:
            parts.append(current)
        if any(size(part)>4096 for part in parts):
            raise ValueError('Owner message paragraph exceeds Telegram limit')
        data={'chat_id':self.owner}
        if parse_mode:
            data['parse_mode']=parse_mode
        result=None
        async with self.owner_delivery_lock:
            for index,part in enumerate(parts):
                delay=self.owner_interval-(time.monotonic()-self.owner_last_send)
                if delay>0:
                    await asyncio.sleep(delay)
                payload=dict(data,text=part)
                if reply_markup and index==len(parts)-1:
                    payload['reply_markup']=reply_markup
                self.owner_last_send=time.monotonic()
                result=await self.tg.call('sendMessage',**payload)
        return result

    async def load_connection(self,ident):
        value=await self.tg.call('getBusinessConnection',business_connection_id=ident)
        self.record_connection(value)

    def record_connection(self,value):
        if value.get('user',{}).get('id') != self.owner:
            return
        self.store.connection(value['id'],bool(value.get('is_enabled')),
                              bool(value.get('rights',{}).get('can_reply',value.get('can_reply',False))))
        if not value.get('is_enabled') or not value.get('rights',{}).get('can_reply',value.get('can_reply',False)):
            from .auto_panel import record
            for c in self.store.db.execute("SELECT id FROM chats WHERE connection=? AND mode='auto'",(value['id'],)).fetchall():
                record(self.store,c['id'],None,'auto_blocked','Этап: обновление подключения Telegram. Право ответа недоступно. Выбранный режим сохранён; отправка возможна только после восстановления прав.')

    async def ingest(self,update):
        if 'business_connection' in update:
            self.record_connection(update['business_connection'])
            return
        if 'callback_query' in update:
            q=update['callback_query']
            if q.get('from',{}).get('id')==self.owner and q.get('message',{}).get('chat',{}).get('id')==self.owner:
                try:
                    if _POLL_INGEST.get():
                        await self.dispatch_polled_command(q.get('data',''),q.get('message',{}).get('message_id'))
                    else:
                        await self.command(q.get('data',''),admin_mid=q.get('message',{}).get('message_id'))
                except (ValueError,IndexError):
                    await self.owner_message('Некорректная команда. Используйте /status.')
            # Expired callback acknowledgement must not block the update queue
            # or replay an already handled command after a restart.
            if _POLL_INGEST.get():self.schedule_callback_ack(q['id'])
            else:
                try:
                    await self.tg.call('answerCallbackQuery',callback_query_id=q['id'])
                except Exception:
                    logging.warning('Callback acknowledgement unavailable')
            return
        if 'message' in update:
            m=update['message']
            if (m.get('text','').strip()=='/id' and m.get('chat',{}).get('type')=='private'
                    and m.get('from',{}).get('id')==m.get('chat',{}).get('id')):
                if _POLL_INGEST.get():
                    self.schedule_admin_job(lambda:self.tg.call('sendMessage',chat_id=m['chat']['id'],text=f'Ваш Telegram ID: {m["chat"]["id"]}'),readonly=True)
                else:
                    await self.tg.call('sendMessage',chat_id=m['chat']['id'],text=f'Ваш Telegram ID: {m["chat"]["id"]}')
                return
            if m.get('from',{}).get('id')==self.owner and m.get('chat',{}).get('id')==self.owner:
                did=self.edit_target(m)
                if did:
                    job=lambda:self.owner_edit(did,m.get('text',''))
                    if _POLL_INGEST.get():
                        gate=self.schedule_admin_job(job,readonly=False)
                        if gate is not None:await gate.wait()
                    else:await job()
                    return
                try:
                    if _POLL_INGEST.get():await self.dispatch_polled_command(m.get('text',''))
                    else:await self.command(m.get('text',''))
                except (ValueError,IndexError):
                    await self.owner_message('Некорректная команда. Используйте /status.')
            elif m.get('chat',{}).get('type')=='private' and m.get('from',{}).get('id') not in (None,self.owner):
                # Owner 17.11.2026: a client who found the service bot gets pointed to the shop, once a day.
                uid=m['from']['id']
                key='stranger_note:%s:%s'%(uid,dt.date.today().isoformat())
                if not self.store.db.execute('SELECT 1 FROM settings WHERE key=?',(key,)).fetchone():
                    self.store.put(key,'1')
                    text=('Здравствуйте! Это служебный бот, он не принимает заказы. '
                          'Оформить подписку можно в нашем боте @neirosetkaa_bot, а с вопросами пишите в личные сообщения Александру — там вам ответят.')
                    try:
                        if _POLL_INGEST.get():
                            self.schedule_admin_job(lambda:self.tg.call('sendMessage',chat_id=uid,text=text),readonly=True)
                        else:
                            await self.tg.call('sendMessage',chat_id=uid,text=text)
                    except Exception:
                        logging.warning('Stranger note not sent')
            return
        if 'deleted_business_messages' in update:
            d=update['deleted_business_messages']
            if d['chat']['id'] in self.allowed:
                self.store.delete_messages(d['business_connection_id'],d['chat']['id'],d['message_ids'])
            return
        m=update.get('business_message') or update.get('edited_business_message')
        from .diag import note_business  # owner 23.11.2026: a dropped message must be visible in /diag
        if not m or m.get('chat',{}).get('type')!='private':
            return
        if m['chat']['id'] not in self.allowed:
            note_business(self.store,'not_allowed');return
        ident=m.get('business_connection_id')
        if not ident:
            note_business(self.store,'no_connection');return
        if not self.store.db.execute('SELECT 1 FROM connections WHERE id=?',(ident,)).fetchone():
            await self.load_connection(ident)
        con=self.store.db.execute('SELECT * FROM connections WHERE id=?',(ident,)).fetchone()
        if not con or not con['enabled']:
            note_business(self.store,'connection_disabled');return
        # Bots' outgoing messages must not masquerade as manual owner replies.
        if m.get('sender_business_bot'):
            return
        sender=m.get('from',{}).get('id')
        uid=m['chat']['id']
        if sender not in (uid,self.owner):
            note_business(self.store,'foreign_sender');return
        note_business(self.store)
        role='owner' if sender==self.owner else 'client'
        raw=m.get('text') or m.get('caption') or ''
        from .course_sheets import EMAIL
        email=EMAIL.search(raw)
        secret=sensitive(raw)
        # An address followed by an unlabelled password is one private message.
        if email:
            rest=EMAIL.sub('',raw).strip(' \t\n,:-')
            secret=secret or bool(re.fullmatch(r'(?i)(?!почта$|email$|логин$)\S{4,}',rest))
        previous=self.store.db.execute('''SELECT m.text,m.media,m.role FROM messages m JOIN chats c ON c.id=m.chat
            WHERE c.connection=? AND c.uid=? ORDER BY m.mid DESC LIMIT 1''',(ident,uid)).fetchone()
        if previous and role=='client' and re.fullmatch(r'[a-zA-Z0-9!@#$%^&*_.+-]{5,}',raw.strip()):
            secret=secret or bool(re.search(r'(?i)парол|токен|код для|\[email скрыт\]',previous['text'] or ''))
        from .media_batch import image_document
        media={'kind':'none'}
        if m.get('photo'):
            media=dict(m['photo'][-1],kind='photo')
        elif m.get('voice'):
            media=dict(m['voice'],kind='voice')
        elif m.get('document') and image_document(m['document']):
            media={k:v for k,v in m['document'].items() if k in ('file_id','file_size')}
            media['kind']='photo'
            media['delivery_kind']='document'
        elif m.get('document') and m['document'].get('mime_type')=='application/pdf':
            # Bank receipt. Keep the file id only; never the name or the bytes.
            media={'kind':'document','file_id':str(m['document'].get('file_id') or '')[:128]}
        elif m.get('document') and (m['document'].get('mime_type') in ('text/plain','application/json')
                or str(m['document'].get('file_name','')).casefold().endswith(('.txt','.json'))):
            # Send the existing Telegram file to the owner without downloading or storing its name.
            media={'kind':'manual_text_file'}
        elif any(m.get(key) for key in ('document','video','animation','audio','video_note','sticker','contact','location','venue','poll')) or not raw:
            media={'kind':'unsupported'}
        if media['kind']=='photo' and m.get('media_group_id'):
            media['album']=str(m['media_group_id'])[:64]
        if secret and media.get('kind')!='manual_text_file':
            media={'kind':'sensitive'}
        if not secret and not email:
            from .external_quote import public_sites
            sites=public_sites(raw)
            if sites:media['public_service_sites']=sites
        # Keep only a local message reference, never Telegram's quoted text or
        # credentials. Context resolution validates the same-chat stored row.
        reply_mid=m.get('reply_to_message',{}).get('message_id')
        if role=='client' and type(reply_mid) is int and 0<reply_mid<m['message_id']:
            media['reply_mid']=reply_mid
        text='[клиент прислал пароль/код/токен]' if secret else scrub(raw)
        if email and secret:
            text+=' [email скрыт]'
        if role=='client' and (secret or email or media['kind']=='manual_text_file'):
            media['private_delivery']='pending'
        # Same lock as dispatch, so a stored manual reply cannot race an auto-send
        # that has not yet been handed to Telegram.
        async with self._business_lock(ident, uid):
            cid=self.store.ingest(ident,uid,m['message_id'],role,text,media,m['date'],
                                  edited='edited_business_message' in update)
            if not cid:
                return
            if role=='owner':
                if self.store.db.execute("SELECT 1 FROM messages WHERE chat=? AND mid=? AND role='owner'",
                                         (cid,m['message_id'])).fetchone():
                    from .auto_panel import record
                    record(self.store,cid,None,'manual')
                return
            from .course_sheets import remember
            if email and not secret:
                from .course_sheets import course_email_turn
                from .turn_understanding import burst_and_window
                if course_email_turn(*burst_and_window(self.store.db,cid)):
                    remember(cid,email.group())
            person=m.get('from',{})
            name=' '.join(str(person.get(k) or '') for k in ('first_name','last_name')).strip()
            self.store.save_profile(cid,str(person.get('username') or '')[:64],name[:160])
            if media.get('private_delivery') and self.store.effective_mode(cid)!='off':
                stored=self.store.db.execute('SELECT media FROM messages WHERE chat=? AND mid=?',(cid,m['message_id'])).fetchone()
                if not stored or json.loads(stored[0]).get('private_delivery')!='pending':
                    return
                # Transient Telegram payload only. Never place the value in a job, diagnostic or draft.
                try:
                    header=self.chat_identity(cid)+'\n🔒 Данные для оформления'
                    if media['kind']=='manual_text_file':
                        await self.tg.call('sendDocument',chat_id=self.owner,document=m['document']['file_id'],
                                           caption=header,protect_content=True)
                    if raw:
                        for pos in range(0,len(raw),1700):
                            await self.tg.call('sendMessage',chat_id=self.owner,text=header+'\n'+raw[pos:pos+1700],
                                               protect_content=True,link_preview_options={'is_disabled':True})
                    media['private_delivery']='sent'
                except Exception:
                    logging.warning('Private delivery not confirmed')
                    media['private_delivery']='failed'
                self.store.db.execute('UPDATE messages SET media=? WHERE chat=? AND mid=?',
                                      (json.dumps(media),cid,m['message_id']))

    async def admin_panel(self,text,rows,admin_mid=None,parse_mode=None):
        """Bounded owner-only pages; callback navigation edits the existing panel."""
        self.release_command_io_gate()
        markup=buttons(rows)
        if admin_mid is None:
            return await self.owner_message(text,markup,parse_mode=parse_mode)
        try:
            return await self.tg.call('editMessageText',chat_id=self.owner,
                message_id=admin_mid,text=text,reply_markup=markup,
                **({'parse_mode':parse_mode} if parse_mode else {}))
        except Exception:
            # A deleted panel or an unchanged-page error must not replay actions.
            logging.warning('Admin panel update unavailable')
            return None

    def chat_label(self,cid,uid):
        profile=self.store.profile(cid)
        label=('@'+profile['username']) if profile and profile['username'] else (
            profile['name'] if profile and profile['name'] else str(uid))
        return ' '.join(label.split())[:60]

    async def list_chats(self,page=0,admin_mid=None):
        count=self.store.db.execute('SELECT count(*) FROM chats').fetchone()[0]
        pages=max(1,(count+7)//8);page=min(max(0,page),pages-1)
        chats=self.store.db.execute('SELECT * FROM chats ORDER BY inbound DESC,id DESC LIMIT 8 OFFSET ?',
                                   (page*8,)).fetchall()
        lines=[f'💬 Чаты · {count} · страница {page+1}/{pages}',
               'Глобальный режим: '+self.store.get('mode'),'']
        rows=[]
        for c in chats:
            pending=self.store.db.execute("SELECT count(*) FROM drafts WHERE chat=? AND state='ready'",(c['id'],)).fetchone()[0]
            queued=self.store.db.execute("SELECT count(*) FROM messages WHERE chat=? AND state IN ('queued','working')",(c['id'],)).fetchone()[0]
            label=self.chat_label(c['id'],c['uid'])
            from .auto_panel import MODES
            mode=MODES.get(self.store.effective_mode(c['id']),'неизвестно')
            if c['uid'] not in self.allowed:
                mode='не разрешён настройками'
            lines.append(f'№{c["id"]} · {label} · {mode}\nЧерновиков: {pending} · в обработке/очереди: {queued}')
            rows.append([(f'№{c["id"]} · {label}',f'view:{c["id"]}')])
        if not chats:
            lines.append('Пока нет сообщений из разрешённых чатов.')
        nav=[]
        if page:nav.append(('← Назад',f'chats:{page-1}'))
        if page+1<pages:nav.append(('Далее →',f'chats:{page+1}'))
        if nav:rows.append(nav)
        rows.append([('Обновить',f'chats:{page}'),('Ожидают проверки','pending:0')])
        await self.admin_panel('\n\n'.join(lines),rows,admin_mid)

    async def list_pending(self,page=0,admin_mid=None):
        count=self.store.db.execute("SELECT count(*) FROM drafts WHERE state IN ('ready','uncertain')").fetchone()[0]
        pages=max(1,(count+7)//8);page=min(max(0,page),pages-1)
        drafts=self.store.db.execute("""SELECT d.id,d.chat,d.state,d.created,c.uid FROM drafts d JOIN chats c ON c.id=d.chat
            WHERE d.state IN ('ready','uncertain') ORDER BY d.id DESC LIMIT 8 OFFSET ?""",(page*8,)).fetchall()
        lines=[f'📝 Ожидают проверки · {count} · страница {page+1}/{pages}'];rows=[]
        for d in drafts:
            label=self.chat_label(d['chat'],d['uid'])
            state=('исход отправки неизвестен — проверить личку' if d['state']=='uncertain' else
                   'черновику больше суток — нужна новая подготовка' if time.time()-d['created']>=86340 else
                   'готов к проверке')
            lines.append(f'Черновик №{d["id"]} · чат №{d["chat"]} · {label} · ID {d["uid"]}\n{state}')
            rows.append([(f'№{d["id"]} · {label}',f'draft:{d["id"]}')])
        if not drafts:lines.append('Ожидающих черновиков нет.')
        nav=[]
        if page:nav.append(('← Назад',f'pending:{page-1}'))
        if page+1<pages:nav.append(('Далее →',f'pending:{page+1}'))
        if nav:rows.append(nav)
        rows.append([('Обновить',f'pending:{page}'),('Все чаты','chats:0')])
        await self.admin_panel('\n\n'.join(lines),rows,admin_mid)

    async def show_chat(self,cid,admin_mid=None):
        c=self.store.chat(cid)
        if not c:
            await self.admin_panel('Чат не найден.',[[('Все чаты','chats:0')]],admin_mid)
            return
        label=self.chat_label(cid,c['uid'])
        connection=self.store.db.execute('SELECT * FROM connections WHERE id=?',(c['connection'],)).fetchone()
        access=bool(connection and connection['enabled'] and connection['can_reply'])
        queued=self.store.db.execute("SELECT state FROM messages WHERE chat=? AND mid=?",(cid,c['latest'])).fetchone()
        status={'queued':'ожидает обработки','working':'готовится ответ','done':'обработано',
                'failed':'ошибка обработки','stale':'отменено/устарело','stored':'сохранено, не в очереди'}
        batching=''
        waiting=bool(queued and queued[0]=='queued')
        if waiting:
            count=self.store.db.execute(
                "SELECT count(*) FROM messages WHERE chat=? AND role='client' AND mid>=? AND mid<=?",
                (cid,c['batch_first'],c['latest'])).fetchone()[0]
            due=dt.datetime.fromtimestamp(c['batch_due'],dt.timezone(dt.timedelta(hours=5))).strftime('%H:%M:%S')
            batching=(f'Собираем обращение · сообщений: {count} · подготовка в {due} (UTC+5)\n'
                      if c['batch_due']>time.time() else
                      f'Обращение собрано · сообщений: {count} · ожидает свободного обработчика\n')
        from .auto_panel import MODES,chat_details
        from .auto_panel import clock
        text=(f'👤 {label}\nЧат №{cid} · Telegram ID {c["uid"]}\nСостояние на {clock(time.time())} (UTC+5)\n\n'
              f'Чат: {MODES.get(c["mode"],"неизвестно")}\n'
              f'Глобальный режим: {self.store.get("mode")}\n'
              f'Разрешён настройками: {"да" if c["uid"] in self.allowed else "нет"}\n'
              f'Подключение и право ответа: {"есть" if access else "нет"}\n'
              f'Последнее обращение: {status.get(queued[0],queued[0]) if queued else "нет сохранённого сообщения"}\n\n'
              +batching+chat_details(self,c)+'\n\n'
              +('AUTO разрешён только настроенному тестовому получателю. Каждый ответ проверяется перед отправкой.'
                if self.store.effective_mode(cid)=='auto' and self.auto_permitted(c)
                else 'Отправка только после вашего одобрения. Перед повтором проверьте, не ответили ли уже клиенту.'))
        rows=[self.chat_controls(c)]
        if c['uid'] in self.allowed:
            if waiting and self.store.effective_mode(cid)!='off' and access and cid not in self.active_chats:
                rows.append([('Подготовить сейчас',f'prepare:{cid}')])
            else:
                rows.append([('Повторить подготовку',f'retry:{cid}')])
        rows.append([('Весь диалог',f'dialog:{cid}')])
        last=self.store.db.execute('SELECT id FROM drafts WHERE chat=? ORDER BY id DESC LIMIT 1',(cid,)).fetchone()
        if last:rows.append([('Последний черновик',f'draft:{last[0]}')])
        rows.append([('Все чаты','chats:0'),('Ожидают проверки','pending:0')])
        rows.append([('Обновить',f'view:{cid}'),('Управление','control:refresh')])
        await self.admin_panel(text,rows,admin_mid)

    async def command(self,text,admin_mid=None):
        parts=text.strip().split()
        if not parts:
            return
        cmd=parts[0].split('@')[0]
        if cmd in ('outage:on','outage:off'):
            self.store.set_outage(cmd=='outage:on')
            from .owner_ui import settings_menu
            await self.admin_panel(*settings_menu(self),admin_mid)
            return
        if cmd=='/offchat' and len(parts)==2 and parts[1].isdigit():
            cmd='chat:off:'+parts[1]
        if cmd in ('delay:view','/delay') and len(parts)==1:
            from .auto_panel import delay_settings
            text,rows=delay_settings(self)
            await self.admin_panel(text,rows,admin_mid)
        elif cmd=='delay:custom':
            await self.admin_panel('Напишите /delay и количество минут от 0 до 60.\nНапример: /delay 3\n/delay 0 — без ожидания.',
                                   [[('Назад','delay:view')]],admin_mid)
        elif cmd.startswith(('delay:set:','delay:restore:')):
            fields=cmd.split(':')
            expected=int(fields[-1])
            if expected!=int(self.store.get('batch_delay_revision')):
                await self.owner_message('Настройка таймера уже изменилась. Обновите меню таймера; старая кнопка не применена.')
                return
            if fields[1]=='restore':self.store.restore_batch_seconds(expected_revision=expected)
            else:self.store.set_batch_seconds(int(fields[2]),expected_revision=expected)
            from .auto_panel import delay_settings
            text,rows=delay_settings(self)
            await self.admin_panel(text,rows,admin_mid)
        elif cmd=='/delay':
            if len(parts)!=2 or not parts[1].isascii() or not parts[1].isdigit() or len(parts[1])>2 or not 0<=int(parts[1])<=60:
                await self.owner_message('Таймер не изменён. Используйте /delay 3 — минуты от 0 до 60; 0 отключает ожидание.')
                return
            self.store.set_batch_seconds(int(parts[1])*60)
            from .auto_panel import delay_settings
            text,rows=delay_settings(self)
            await self.admin_panel(text,rows,admin_mid)
        elif cmd in ('/auto','auto:settings'):
            await self.show_control(admin_mid,settings=True)
        elif cmd.startswith('attention:'):
            await self.show_attention(int(cmd.split(':')[1]),admin_mid)
        elif cmd.startswith('auto:arm:'):
            expected=int(cmd.split(':')[2])
            if not (self.auto_test_ids or self.auto_for_all) or expected!=int(self.store.get('revision')):
                await self.owner_message('AUTO не включён: тестовая группа не настроена или кнопка устарела. Откройте /status.')
                return
            self.store.switch('auto')
            await self.show_control(admin_mid,settings=True)
        elif cmd.startswith('auto:confirm:'):
            cid=int(cmd.split(':')[2]);c=self.store.chat(cid)
            if not self.auto_permitted(c) or self.store.get('mode')!='auto':
                await self.show_control(admin_mid,settings=True);return
            text=(self.chat_identity(cid)+'\n\nВключить автоматические ответы только для этого тестового чата?'
                  '\nСтарые ответы не отправятся. Новые сообщения будут собираться в одно обращение. '
                  'Ручные случаи перейдут в черновики. «Отвечаю сам» или /stop остановят следующие отправки.')
            await self.admin_panel(text,[[('Включить для новых сообщений',f'auto:on:{cid}:{self.store.get("revision")}:{c["revision"]}')],
                                         [('Назад',f'view:{cid}')]],admin_mid)
        elif cmd.startswith('auto:on:'):
            _,_,raw,global_rev,chat_rev=cmd.split(':');cid=int(raw);c=self.store.chat(cid)
            if (not self.auto_permitted(c) or self.store.get('mode')!='auto'
                    or int(global_rev)!=int(self.store.get('revision')) or int(chat_rev)!=c['revision']):
                await self.owner_message('AUTO не включён: разрешение отсутствует либо режим/сообщения изменились после подтверждения. Обновите карточку.')
                return
            self.store.switch('auto',cid)
            from .auto_panel import record
            record(self.store,cid,None,'auto_enabled')
            await self.show_chat(cid,admin_mid)
        elif cmd in ('/stop','global:off'):
            self.store.switch('off')
            if admin_mid is not None:await self.show_control(admin_mid)
            else:await self.owner_message('Помощник остановлен. Черновики отменены. Уже отправленный Telegram запрос остановка не отзывает.')
        elif cmd=='/night':
            self._night_task=asyncio.create_task(self.night_review(manual=True))
            await self.owner_message('🌙 Запустил разбор ответов за последние сутки. Пришлю итог, когда закончу.')
        elif cmd=='/learn':
            await self.learn_now(manual=True)
        elif cmd=='/lessons':
            from .learning import listing
            text,rows=listing(self.store.db)
            await self.admin_panel(text,rows,admin_mid)
        elif cmd=='/lesson' and len(parts)>=3 and parts[1].isdigit():
            from .learning import edit as edit_lesson
            ok=edit_lesson(self.store.db,int(parts[1]),text.strip().split(None,2)[2])
            await self.owner_message('Урок №%s %s.'%(parts[1],'сохранён и действует' if ok else 'не найден или текст слишком короткий'))
        elif cmd.startswith('lesson:'):
            from .learning import decide,remove,listing
            _,action,lid=cmd.split(':')
            if action=='del':
                remove(self.store.db,int(lid))
                text,rows=listing(self.store.db)
                await self.admin_panel('Урок №%s убран.\n\n'%lid+text,rows,admin_mid)
            else:
                decide(self.store.db,int(lid),action=='ok')
                await self.admin_panel('🎓 Урок №%s: %s'%(lid,'утверждён ✅ — помощник отвечает с его учётом.' if action=='ok' else 'отклонён.'),[],admin_mid)
        elif cmd=='/diag':
            from .diag import report
            text,rows=report(self)
            await self.admin_panel(text,rows,admin_mid)
        elif cmd=='diag:unpause':
            from .diag import unpause_all,report
            n=unpause_all(self.store)
            text,rows=report(self)
            await self.admin_panel('Пауза снята в %d чат(ах). Помощник снова отвечает в них на новые сообщения.\n\n'%n+text,rows,admin_mid)
        elif cmd in ('/draft','global:draft'):
            self.store.switch('draft')
            if admin_mid is not None:await self.show_control(admin_mid)
            else:await self.owner_message('Режим черновиков включён для новых сообщений в разрешённых чатах. Клиентам автоматически ничего не отправляется.')
        elif cmd in ('/start','/status','control:refresh'):
            await self.show_control(admin_mid)
        elif cmd=='/dialog_test':
            running=getattr(self,'research_probe_task',None)
            if running and not running.done():
                await self.owner_message('Другой тест уже выполняется. Дождитесь окончания или используйте /stop.')
                return
            from .dialog_probe import run_probe
            self.research_probe_task=asyncio.create_task(run_probe(self))
            await self.owner_message('Запускаю 3 тестовых диалога, 6 ответов. До 20 учтённых этапов API в пределах дневного лимита; это не денежный лимит. История изолирована, отправки клиентам запрещены. /stop остановит следующие этапы; начатый запрос может списать средства.')
        elif cmd=='/live':
            from .dialog_check import run_dialogs
            from .draft_stats import live_cases
            running=getattr(self,'research_probe_task',None)
            if running and not running.done():
                await self.owner_message('Другая проверка уже выполняется. Дождитесь её окончания.')
                return
            cases=live_cases(self.store.db,30)
            if not cases:
                await self.owner_message('Пока нет черновиков, которые вы исправили или заменили своим ответом. Исправляйте неверные черновики кнопкой «✏️ Исправить» — они станут проверкой.')
                return
            self.research_probe_task=asyncio.create_task(run_dialogs(self,0,cases,'Проверка на ваших исправлениях'))
            await self.owner_message('Запускаю проверку на ваших исправлениях: %d случаев за 30 дней. Помощник отвечает заново, ответ сравнивается с вашим. Клиентам ничего не отправляется.'%len(cases))
        elif cmd=='/bench':
            from .bench import load as bench_cases,run_bench
            running=getattr(self,'research_probe_task',None)
            if running and not running.done():
                await self.owner_message('Другая проверка уже выполняется. Дождитесь её окончания.')
                return
            mode='all' if len(parts)>1 and parts[1]=='all' else 'new'
            self.research_probe_task=asyncio.create_task(run_bench(self,mode))
            await self.owner_message(('Запускаю полную эталонную проверку: %d случаев.'%len(bench_cases()) if mode=='all'
                                      else 'Запускаю проверку новых и непрошедших случаев эталона.')+' Клиентам ничего не отправляется.')
        elif cmd=='/dialogs':
            from .dialog_check import parts as dialog_parts,run_dialogs
            total=dialog_parts()
            arg=parts[1] if len(parts)>1 else ''
            if not arg.isdecimal() or not 1<=int(arg)<=total:
                await self.owner_message('Проверка на настоящих диалогах с оценкой. Команды: '+', '.join('/dialogs %d'%k for k in range(1,total+1))
                    +'. В части 100 диалогов, около 250–350 запросов к модели. Клиентам ничего не отправляется.')
                return
            running=getattr(self,'research_probe_task',None)
            if running and not running.done():
                await self.owner_message('Другая проверка уже выполняется. Дождитесь её окончания.')
                return
            self.research_probe_task=asyncio.create_task(run_dialogs(self,int(arg)))
            await self.owner_message('Запускаю проверку диалогов, часть %s. Сообщу о ходе каждые 25 диалогов; в конце придут сводка и файл.'%arg)
        elif cmd=='/check':
            from .check_cases import PARTS
            arg=parts[1] if len(parts)>1 else ''
            if not arg.isdecimal() or int(arg) not in PARTS:
                await self.owner_message('Проверка ответов на готовых вопросах. Команды: '+', '.join('/check %d (%d вопр.)'%(k,sum(len(d) for d in v)) for k,v in PARTS.items())
                    +'. Одна часть — примерно 30–45 запросов к модели из дневного лимита. Клиентам ничего не отправляется.')
                return
            running=getattr(self,'research_probe_task',None)
            if running and not running.done():
                await self.owner_message('Другая проверка уже выполняется. Дождитесь её окончания.')
                return
            from .check_run import run_check
            self.research_probe_task=asyncio.create_task(run_check(self,int(arg)))
            await self.owner_message('Запускаю часть %s. Ответы придут сюда по 5 штук, это займёт несколько минут. Клиентам ничего не отправляется.'%arg)
        elif cmd=='/research_test':
            running=getattr(self,'research_probe_task',None)
            if running and not running.done():
                await self.owner_message('Проверка интернета уже выполняется.')
                return
            from .research_probe import run_probe
            self.research_probe_task=asyncio.create_task(run_probe(self))
            await self.owner_message('Проверяю Zoom, Krea и Lovable через API. Это платные запросы в пределах дневного лимита. Клиентам ничего не отправляется. /stop остановит дальнейшие этапы.')
        elif cmd=='/shop_status':
            facts=await self.shop.facts(self.owner)
            labels={'available':'доступны','truncated':'доступны первые 150 записей',
                    'read_error':'ошибка чтения / прав доступа','not_connected':'не подключены'}
            await self.owner_message('Магазин · проверка доступа только на чтение\n\n'
                +'Каталог: '+labels.get(facts.get('catalog_status'),'статус неизвестен')
                +'\nТарифов с подтверждённой базовой ценой: '+str(len(facts.get('catalog',[])))
                +'\nЗаказы: '+labels.get(facts.get('orders_status'),'статус неизвестен')
                +'\nПерсональные цены: '+('расчёт доступен' if facts.get('customer_prices_status')=='available' else 'не подключены; доступен обычный прайс')
                +'\nЖивой каталог магазина: '+str(facts.get('live_shop_status','not_connected'))
                +('\nДиагностика подключения: '+scrub(str(facts['live_shop_diagnostic']))[:700] if facts.get('live_shop_diagnostic') else '')
                +'\nСпособы оформления: '+str(facts.get('workflow_status','not_connected'))
                +'\nНавигация по боту: '+str(facts.get('bot_navigation',{}).get('status','not_connected'))
                +'\nБот магазина: '+('@'+facts['bot_navigation']['username'] if facts.get('bot_navigation',{}).get('status')=='available' else 'ник не подтверждён')
                +'\nApp Store: '+str(facts.get('appstore',{}).get('status','not_connected'))
                +'\nРегионов App Store: '+str(len(facts.get('appstore',{}).get('regions',[])))
                +'\n\nПроверка не вызывает модель. Статусы оплаты и активации различаются.')
        elif cmd=='/workflow_test':
            from .catalog_context import annotate
            query=' '.join(parts[1:])[:120]
            facts=await self.shop.facts(self.owner)
            rows=annotate(facts,query)['requested_catalog'] if query else facts.get('catalog',[])
            lines=['Проверка инструкций оформления','Живой источник: '+str(facts.get('live_shop_status','not_connected'))]
            groups={}
            reasons={
                'manual_not_projected':'ручная ветка: точные поля и шаги отдельно не описаны в экспорте',
                'code_steps_not_projected':'кодовая ветка: инструкции активации в эту проекцию ещё не включены',
                'invalid_instruction_type':'в настройках инструкции получен неподдерживаемый тип значения',
                'default_fields_changed':'стандарт полей магазина изменился; прежняя схема не применена',
                'custom_fields_not_projected':'нестандартная инструкция не распознана как однозначный список полей',
                'fields_confirmed':'поля подтверждены действующей инструкцией',
                'default_steps_unavailable':'стандартная инструкция по ссылке не передана в проекцию',
                'default_steps_changed':'стандарт шагов магазина отличается от поддерживаемого',
                'custom_steps_not_projected':'у товара нестандартная инструкция по ссылке; её шаги не подтверждены',
                'steps_confirmed':'шаги подтверждены действующей инструкцией'}
            for row in rows:
                item=(str(row.get('service','')),str(row.get('fulfillment','not_verified')),
                      str(row.get('required_fields_status','not_verified')),str(row.get('workflow_steps_status','not_verified')),
                      row.get('workflow_reason',''))
                groups.setdefault(item,[]).append(str(row.get('plan','')))
            for index,(item,plans) in enumerate(groups.items()):
                if index>=40:
                    lines.append('Показаны первые 40 вариантов. Укажите сервис после команды.');break
                name,method,fields,steps,reason=item
                coverage=(f'поля={fields}' if method=='account_details' else
                          f'пошаговая инструкция={steps}' if method=='checkout_link' else
                          'поля и шаги не проверяются этой проекцией')
                lines.append(f'{name}: тарифы '+', '.join(dict.fromkeys(plans))+
                             f'\nСпособ={method}; {coverage}.'+
                             '\nПричина: '+reasons.get(reason,'точная причина не получена из экспорта; нужна проверка текущей версии магазина'))
                from .workflow_policy import policies_for
                policy=policies_for({'requested_catalog':[{'service':name}]})
                if policy:
                    for confirmed in policy:
                        fields=','.join(confirmed['required_fields']) or 'данные аккаунта клиента не требуются'
                        lines.append(name+': подтверждено владельцем '+confirmed['confirmed_on']+'; поля клиента='+fields+'.')
                        if confirmed.get('field_alternatives'):
                            lines.append(name+': альтернативные наборы (достаточно одного)='+
                                ' ИЛИ '.join(','.join(option) for option in confirmed['field_alternatives'])+'.')
                        if confirmed.get('workflow_steps_status')=='available':
                            lines.append(name+': пошаговая инструкция подтверждена владельцем '+confirmed['confirmed_on']
                                         +'; источник='+confirmed.get('workflow_steps_source','owner_confirmed')+'.')
                        if confirmed.get('provided_fields'):
                            lines.append(name+': клиенту выдаются '+','.join(confirmed['provided_fields'])+'; тип аккаунта='+confirmed.get('account_ownership','not_confirmed')+'; срок='+confirmed['duration']+'.')
                        compatible=confirmed.get('compatible_fulfillment',['account_details'])
                        if method in ('manual','account_details','checkout_link','code_activation_conditional') and method not in compatible:
                            lines.append('Конфликт '+name+': правило владельца='+confirmed['expected_fulfillment']+'; настройка магазина='+method+'. Метод не изменён автоматически.')
            if not rows:lines.append('В прочитанной выборке сервис не сопоставлен; это не подтверждает отсутствие товара.')
            lines.append('not_verified означает, что конкретные поля/шаги ещё не подтверждены, а не что оформить нельзя. Модель не вызывается.')
            await self.owner_message('\n\n'.join(lines))
        elif cmd=='/catalog_test':
            from .catalog_context import annotate
            name=' '.join(parts[1:])[:120] or 'Krea App Store'
            facts=annotate(await self.shop.facts(self.owner),name)
            rows=facts['requested_catalog']
            lines=['Проверка каталога · '+name,'Источник: '+str(facts.get('source')),
                   'Живой экспорт: '+str(facts.get('live_shop_status','not_connected'))]
            for row in rows[:30]:
                lines.append(str(row['service'])+' · '+str(row['plan'])+' — '+str(row.get('catalog_price_rub'))+' ₽')
            if not rows:lines.append('Совпадений в прочитанных данных нет. Это не доказательство отсутствия товара.')
            apple=facts.get('appstore',{})
            lines.append('App Store: '+str(apple.get('status','not_connected')))
            lines.extend(str(r['name'])+' · номиналов: '+str(len(r['denoms'])) for r in apple.get('regions',[])[:50])
            lines.append('Цены показаны для владельца до промокода/монет. Модель не вызывается.')
            await self.owner_message('\n\n'.join(lines))
        elif cmd=='/chats' or cmd.startswith('chats:'):
            await self.list_chats(int(cmd.split(':')[1]) if ':' in cmd else 0,admin_mid)
        elif cmd.startswith('view:'):
            await self.show_chat(int(cmd.split(':')[1]),admin_mid)
        elif cmd.startswith('draft:'):
            did=int(cmd.split(':')[1])
            if self.store.db.execute('SELECT 1 FROM drafts WHERE id=?',(did,)).fetchone():
                await self.show_draft(did,admin_mid)
            else:
                await self.owner_message('Черновик не найден или удалён по сроку хранения. Используйте /pending.')
        elif cmd.startswith('prepare:'):
            cid=int(cmd.split(':')[1]);c=self.store.chat(cid)
            if c and c['uid'] in self.allowed and cid not in self.active_chats:
                self.store.prepare_now(cid,time.time())
            await self.show_chat(cid,admin_mid)
        elif cmd.startswith('retry:'):
            await self.command('/retry '+str(int(cmd.split(':')[1])))
        elif cmd.startswith('dialog:'):
            from .dialog_view import show_dialog
            await show_dialog(self,int(cmd.split(':')[1]))
        elif cmd.startswith('dlg:'):
            from .dialog_view import show_dialog
            _,cid,page,mid,part=cmd.split(':')
            await show_dialog(self,int(cid),int(page),int(mid) or None,int(part),admin_mid)
        elif cmd.startswith('chat:'):
            _,mode,raw=cmd.split(':')
            cid=int(raw)
            if mode not in ('off','draft'):
                await self.owner_message('Для AUTO используйте отдельную кнопку подтверждения в карточке тестового чата.')
                return
            if not self.store.chat(cid):
                return
            changed=self.store.switch(mode,cid)
            draft=self.store.db.execute('SELECT id FROM drafts WHERE chat=? AND admin_mid=? ORDER BY id DESC LIMIT 1',
                                        (cid,admin_mid)).fetchone() if admin_mid is not None else None
            if draft:
                await self.show_draft(draft['id'],admin_mid)
                return
            if admin_mid is not None:
                await self.show_chat(cid,admin_mid)
                return
            await self.owner_message(self.chat_identity(cid)+'\n'+(
                'помощник уже включён. Готовые черновики сохранены.' if not changed else
                'подготовка ответов включена для новых сообщений.' if mode=='draft' else
                'помощник на паузе. Ожидающие черновики отменены.'),
                buttons([self.chat_controls(self.store.chat(cid))]))
        elif cmd=='/help':
            from .owner_ui import HELP
            await self.owner_message(HELP)
        elif cmd in ('menu:settings','menu:tests'):
            from .owner_ui import settings_menu,tests_menu
            text,rows=settings_menu(self) if cmd=='menu:settings' else tests_menu()
            await self.admin_panel(text,rows,admin_mid)
        elif cmd=='menu:stats':
            from .draft_stats import summary as draft_summary
            await self.admin_panel(draft_summary(self.store.db,7),[[('📄 Файл с исправлениями','/review')],[('← Назад','control:refresh')]],admin_mid)
        elif cmd.startswith(('more:','info:')):
            await self.show_draft(int(cmd.split(':')[1]),admin_mid,view='more' if cmd.startswith('more:') else 'info')
        elif cmd.startswith('skip:'):
            did=int(cmd.split(':')[1])
            self.store.db.execute("UPDATE drafts SET state='stale' WHERE id=? AND state='ready'",(did,))
            await self.show_draft(did,admin_mid)
        elif cmd.startswith('edit:'):
            did=int(cmd.split(':')[1])
            d=self.store.db.execute('SELECT state FROM drafts WHERE id=?',(did,)).fetchone()
            d=self.store.db.execute('SELECT state,created FROM drafts WHERE id=?',(did,)).fetchone()
            if not d or d['state'] not in ('ready','stale') or time.time()-d['created']>=self.store.OWNER_WINDOW:
                await self.owner_message('Этот черновик уже отправлен или ему больше 12 часов. Нажмите «Переписать» или ответьте в личке.')
            else:
                sent=await self.tg.call('sendMessage',chat_id=self.owner,
                                        text=f'✏️ Черновик №{did}: пришлите исправленный текст ответом на это сообщение. Клиент получит именно его.',
                                        reply_markup={'force_reply':True,'input_field_placeholder':'Исправленный ответ клиенту'})
                self.edit_prompts[sent['message_id']]=did
        elif cmd=='/stats':
            from .draft_stats import summary as draft_summary
            days=int(parts[1]) if len(parts)>1 and parts[1].isdecimal() and 1<=int(parts[1])<=60 else 7
            await self.owner_message(draft_summary(self.store.db,days))
        elif cmd=='/review':
            from .draft_stats import review_file
            days=int(parts[1]) if len(parts)>1 and parts[1].isdecimal() and 1<=int(parts[1])<=60 else 7
            try:
                await self.tg.send_text_file(self.owner,'review_%dd.txt'%days,review_file(self.store.db,days),
                                             'Черновики, которые вы заменили. Перешлите файл Claude.')
            except Exception:
                await self.owner_message('Не удалось отправить файл. Попробуйте позже.')
        elif cmd=='/holds':
            from .hold_stats import summary
            days=int(parts[1]) if len(parts)==2 and parts[1].isdigit() and 0<int(parts[1])<=60 else 7
            await self.owner_message(summary(self.store.db,days))
        elif cmd=='/pending' or cmd.startswith('pending:'):
            await self.list_pending(int(cmd.split(':')[1]) if ':' in cmd else 0,admin_mid)
        elif cmd.startswith('send:'):
            if not self.schedule_approval(int(cmd.split(':')[1])):
                await self.owner_message('Уже отправляются четыре ответа. Этот черновик сохранён; повторите нажатие после завершения отправки.')
        elif cmd.startswith('sendpause:'):
            if not self.schedule_approval(int(cmd.split(':')[1]),pause_after=True):
                await self.owner_message('Уже отправляются четыре ответа. Этот черновик сохранён; повторите нажатие после завершения отправки.')
        elif cmd=='/retry' and len(parts)==2 and parts[1].isdigit():
            cid=int(parts[1]);c=self.store.chat(cid)
            if not c or self.store.effective_mode(cid)=='off':
                await self.owner_message(self.chat_identity(cid)+'\nСначала включите черновики для этого чата и глобально.')
                return
            m=self.store.db.execute("SELECT * FROM messages WHERE chat=? AND mid=? AND role='client'",(cid,c['latest'])).fetchone()
            if not m:
                await self.owner_message(self.chat_identity(cid)+'\nПоследнее сообщение уже недоступно. Нужно новое сообщение клиента.')
                return
            if m['state'] in ('queued','working') or cid in self.active_chats:
                await self.owner_message(self.chat_identity(cid)+'\nОтвет уже в очереди или готовится. Повторный запрос не запущен.')
                return
            previous=self.store.db.execute("SELECT state FROM drafts WHERE chat=? AND mid=? AND state IN ('sent','sending','uncertain') LIMIT 1",(cid,c['latest'])).fetchone()
            if previous:
                await self.owner_message(self.chat_identity(cid)+'\nНа это сообщение уже отправлялся ответ либо исход отправки неизвестен. Проверьте личку; повтор автоматически не создаю. Для продолжения нужно новое сообщение клиента.')
                return
            if m:
                self.store.ingest(c['connection'],c['uid'],m['mid'],'client',m['text'],json.loads(m['media']),m['at'],edited=True)
                self.store.prepare_now(cid,time.time())
                await self.owner_message(self.chat_identity(cid)+'\nПодготовка поставлена в очередь заново. Это может расходовать API-баланс.')

    def edit_target(self,m):
        text=str(m.get('text') or '').strip()
        reply=(m.get('reply_to_message') or {}).get('message_id')
        if not text or text.startswith('/') or not reply:return None
        if reply in self.edit_prompts:return self.edit_prompts[reply]
        row=self.store.db.execute("SELECT id FROM drafts WHERE admin_mid=? AND state IN ('ready','stale')",(reply,)).fetchone()
        return row['id'] if row else None

    async def owner_edit(self,did,text):
        d=self.store.db.execute('SELECT * FROM drafts WHERE id=?',(did,)).fetchone()
        if not d or d['state'] not in ('ready','stale') or time.time()-d['created']>=self.store.OWNER_WINDOW:
            await self.owner_message('Черновик уже отправлен или ему больше 12 часов — исправление не отправлено. Ответьте клиенту в личке.');return
        from .owner_ui import mark_edited
        mark_edited(self.store,did,d['text'])
        self.store.db.execute('UPDATE drafts SET text=? WHERE id=?',(text.strip()[:3800],did))
        self.edit_prompts={k:v for k,v in self.edit_prompts.items() if v!=did}
        if not self.schedule_approval(did):
            await self.owner_message('Сейчас отправляются другие ответы. Исправленный текст сохранён — нажмите «Отправить» в карточке.')

    async def show_draft(self,did,admin_mid=None,view='card'):
        """Owner 20.11.2026 (systemic): the owner always gets the draft and its buttons, whatever breaks."""
        try:
            return await self._show_draft_full(did,admin_mid,view)
        except Exception as exc:
            logging.error('Draft card failed; sending the short card', exc_info=exc)
            d=self.store.db.execute('SELECT * FROM drafts WHERE id=?',(did,)).fetchone()
            if not d:
                return
            c=self.store.chat(d['chat'])
            from .owner_ui import draft_rows
            usable=d['state'] in ('ready','stale')
            expired=usable and time.time()-d['created']>=self.store.OWNER_WINDOW
            rows=draft_rows(d,c['id'],usable and not expired,expired)
            text=(f'📝 <b>Черновик №{did}</b> · Чат №{c["id"]} · ID <code>{c["uid"]}</code>\n\n'
                  f'💬 <b>Ответ клиенту</b>\n{html.escape(str(d["text"] or "")[:3000])}\n\n'
                  f'🛠 <i>Полная карточка не собралась: {html.escape(where_failed(exc))}</i>')
            if admin_mid is not None:
                await self.admin_panel(text,rows,admin_mid,parse_mode='HTML')
            else:
                sent=await self.owner_message(text,buttons(rows),parse_mode='HTML')
                self.store.db.execute('UPDATE drafts SET admin_mid=? WHERE id=?',(sent['message_id'],did))

    async def _show_draft_full(self,did,admin_mid=None,view='card'):
        d=self.store.db.execute('SELECT * FROM drafts WHERE id=?',(did,)).fetchone()
        if not d:
            return
        c=self.store.chat(d['chat'])
        from .owner_ui import compact_card,draft_rows,more_rows
        usable=d['state'] in ('ready','stale')
        expired=usable and time.time()-d['created']>=self.store.OWNER_WINDOW
        rows=draft_rows(d,c['id'],usable and not expired,expired)
        if view=='more':rows=[r for r in more_rows(self,d,c) if r]
        profile=self.store.profile(c['id'])
        label=('@'+profile['username']) if profile and profile['username'] else (
            profile['name'] if profile and profile['name'] else 'Клиент')
        client=f'<a href="tg://user?id={int(c["uid"])}">{html.escape(label)}</a>'
        states={'ready':'Готов к проверке','sent':'Отправлен','stale':'Отменён — данные изменились',
                'sending':'Отправляется','uncertain':'Результат отправки неизвестен'}
        state=states.get(d['state'],'Требует проверки')
        if expired:
            state='Истёк срок проверки (15 минут) — подготовьте свежий ответ'
        evidence=self.store.evidence(did)
        research_note=_research_note(evidence)
        note=('Проверьте личку перед дальнейшими действиями. Автоповтора нет.'
              if d['state']=='uncertain' else 'Клиент получит только текст ответа после вашего одобрения.'
              if d['state']=='ready' else 'Эта карточка показывает сохранённый черновик.')
        from .customer_format import format_customer
        _,customer_preview=format_customer(d['text'][:1800])
        from .auto_panel import MODES
        mode_label=MODES.get(self.store.effective_mode(c['id']),'неизвестно')
        full=(f'📝 <b>Черновик ответа №{did}</b>\n\n'
              f'👤 <b>Клиент:</b> {client}\n'
              f'<b>Telegram ID:</b> <code>{c["uid"]}</code> · <b>Чат:</b> №{c["id"]}\n\n'
              f'<b>Статус:</b> {state}\n'
              f'<b>Помощник в чате:</b> {mode_label}\n'
              f'<b>Проверка ответа владельцем:</b> {"нужна" if d["handoff"] else "не запрошена; перед AUTO действуют дополнительные проверки"}\n'
              +('<b>Выполнение оформления:</b> Александр; это не запрещает отправку подтверждённой инструкции.\n' if evidence.get('owner_action_required') else '')+'\n'
              f'🔎 <b>Разбор обращения</b>\n<i>Вывод модели — проверьте перед отправкой.</i>\n'
              f'{html.escape(d["summary"][:700])}\n\n'
              f'💬 <b>Ответ клиенту</b>\n{customer_preview}\n\n'
              f'{research_note}'
              f'<i>{note}</i>')
        if view=='info':
            text=full;rows=[[('← К черновику',f'draft:{did}')]]
        else:
            from .auto_policy import owner_reason
            reason=evidence.get('auto_block_reason') or evidence.get('handoff_reason') or ''
            try:reason=owner_reason(reason) if reason else ''
            except Exception:reason=str(reason)
            text=compact_card(self,d,c,client,state,customer_preview,reason)
        if admin_mid is not None:
            if view=='info' and len(html.unescape(re.sub(r'<[^>]*>','',text)).encode('utf-16-le'))//2>3900:
                # A long draft was initially sent in several parts. Its final
                # action panel is updated without duplicating those parts.
                text=(f'📝 <b>Черновик ответа №{did}</b>\n\n'
                      f'👤 {client} · <code>{c["uid"]}</code> · Чат №{c["id"]}\n\n'
                      f'<b>Статус:</b> {state}\n'
                      f'<b>Помощник в чате:</b> {mode_label}\n\n'
                      f'💬 <b>Ответ клиенту</b>\n{customer_preview}\n\n'
                      f'<i>Разбор и источники сохранены в предыдущих частях карточки. {note}</i>')
            updated=await self.admin_panel(text,rows,admin_mid,parse_mode='HTML')
            if updated is not None:
                self.store.db.execute('UPDATE drafts SET admin_mid=? WHERE id=?',(admin_mid,did))
        else:
            sent=await self.owner_message(text,buttons(rows),parse_mode='HTML')
            self.store.db.execute('UPDATE drafts SET admin_mid=? WHERE id=?',(sent['message_id'],did))

    def schedule_approval(self,did,pause_after=False):
        if did in self.approval_tasks:
            return True
        if len(self.approval_tasks)>=4:
            return False  # Draft remains ready; the owner can retry later.
        async def run():
            try:
                await self.approve(did,pause_after=pause_after)
            except Exception:
                logging.warning('Approval task failed; inspect pending drafts')
            finally:
                self.approval_tasks.pop(did,None)
        self.approval_tasks[did]=asyncio.create_task(run())
        return True

    async def auto_review(self,did,reason,notify_client=True):
        """Keep a current answer for owner approval; never revive stale work."""
        d=self.store.db.execute('SELECT * FROM drafts WHERE id=?',(did,)).fetchone()
        if not d or not self.store.pause_auto_for_review(did,time.time()):return
        from .auto_panel import record
        record(self.store,d['chat'],did,'auto_blocked',reason)
        evidence=self.store.evidence(did)
        from .auto_policy import owner_reason
        evidence['auto_block_reason']=owner_reason(reason)
        self.store.db.execute('UPDATE draft_evidence SET data=? WHERE draft=?',(json.dumps(evidence),did))
        self.store.db.execute('UPDATE drafts SET handoff=1 WHERE id=?',(did,))
        if notify_client:
            from .auto_notice import kind_for
            chat=self.store.chat(d['chat'])
            first=chat['batch_first'] or d['mid']
            current='\n'.join(row['text'] or '' for row in self.store.db.execute(
                "SELECT text FROM messages WHERE chat=? AND role='client' AND mid BETWEEN ? AND ? ORDER BY mid",
                (d['chat'],first,d['mid'])).fetchall())
            nid=self.store.auto_notice(did,kind_for(evidence,reason,current,usable_reply=bool(str(d['text'] or '').strip())))
            if nid:
                await self.auto_send(nid)
        try:await self.show_draft(did,d['admin_mid'])
        except Exception:logging.warning('AUTO review card unavailable; saved for /pending')

    async def auto_send(self,did):
        await self.approve(did,automatic=True)

    def auto_content_reason(self,d):
        notice=self.store.db.execute('SELECT kind FROM auto_notices WHERE draft=?',(d['id'],)).fetchone()
        if notice:
            from .auto_notice import matches_template
            from .handoff import HANDOFF, OFF_HOURS, CONTINUE
            allowed_notices={HANDOFF+'. '+CONTINUE, HANDOFF+'. '+OFF_HOURS+'. '+CONTINUE}
            if not d['handoff'] and (matches_template(notice['kind'], d['text']) or d['text'] in allowed_notices):return None
            return 'Этап: проверка служебного ответа. Сохранённый текст не совпал с шаблоном.'
        from .auto_policy import block_reason
        c=self.store.chat(d['chat'])
        first=c['batch_first'] or d['mid']
        rows=self.store.db.execute("SELECT text,media FROM messages WHERE chat=? AND role='client' AND mid>=? AND mid<=? ORDER BY mid",
                                   (d['chat'],first,d['mid'])).fetchall()
        current='\n'.join(row['text'] or '' for row in rows)
        meta=self.store.evidence(d['id'])
        if meta.get('fixed_reply') and not d['handoff']:
            from .auto_policy import owner_gate
            return owner_gate({'reply':d['text'],'handoff':False},meta,current)
        for row in rows:
            try:kind=json.loads(row['media'] or '{}').get('kind')
            except (ValueError,TypeError):kind='unsupported'
            if kind in ('sensitive','manual_text_file','unsupported'):
                # Owner 25.11.2026: fixed safe receipts («данные получил», «пришлите токен файлом») go out by themselves;
                # the data itself never reaches the model and the owner still sees it in the chat.
                from .repeat_guard import DATA_RECEIVED
                from .media_batch import TOKEN_AS_FILE
                from .media_batch import SAFE_RECEIPTS
                safe={DATA_RECEIVED,TOKEN_AS_FILE,*SAFE_RECEIPTS}
                if kind!='unsupported' and str(d['text'] or '').strip() in safe:
                    continue
                return 'Этап: допуск AUTO. Во входящем обращении есть вложение или данные для ручного разбора; автоматическая отправка запрещена.'
        if self.auto_for_all:
            # Owner 24.11.2026: AUTO for all clients uses the owner's gate (real hand-over and safety rules only).
            from .auto_policy import owner_gate
            return owner_gate({'reply':d['text'],'summary':d['summary'],'handoff':bool(d['handoff'])},
                              self.store.evidence(d['id']),current)
        return block_reason({'reply':d['text'],'summary':d['summary'],'handoff':bool(d['handoff'])},
                            self.store.evidence(d['id']),current)

    def _repeat_handoff(self,d):
        """True when the draft is the waiting phrase and the last reply in this chat was the same phrase."""
        from .handoff import HANDOFF
        last=self.store.db.execute(
            "SELECT role,text FROM messages WHERE chat=? AND role IN ('assistant','owner') ORDER BY at DESC, mid DESC LIMIT 1",
            (d['chat'],)).fetchone()
        if not last or last['role']!='assistant':
            return False
        text,prev=' '.join(str(d['text'] or '').split()),' '.join(str(last['text'] or '').split())
        # Owner 24.11.2026: no reply goes out twice in a row — the waiting phrase or any identical answer.
        return (text.startswith(HANDOFF) and prev.startswith(HANDOFF)) or (len(text)>20 and text==prev)

    async def approve(self,did,pause_after=False,automatic=False):
        d=self.store.db.execute('SELECT * FROM drafts WHERE id=?',(did,)).fetchone()
        if not d:
            return
        c=self.store.chat(d['chat'])
        if c['uid'] not in self.allowed:
            return
        if automatic:
            if not self.auto_permitted(c) or self.store.effective_mode(c['id'])!='auto':return
            if d['state']!='ready' or not self.store.still_current(d):return
            reason=self.auto_content_reason(d)
            if reason:
                await self.auto_review(did,reason);return
            if self._repeat_handoff(d):
                # Owner 24.11.2026: «Александр ответит…» is never sent twice in a row; the owner still sees the draft.
                try:await self.show_draft(did)
                except Exception:logging.warning('Repeat handoff kept as draft')
                return
        # Recheck current Telegram permissions, then atomically consume draft.
        try:
            if automatic:
                try:
                    value=await self.tg.call('getBusinessConnection',business_connection_id=c['connection'])
                except Exception:
                    # One short retry: a single network hiccup must not stop an answer.
                    await asyncio.sleep(1.5)
                    value=await self.tg.call('getBusinessConnection',business_connection_id=c['connection'])
                if (not isinstance(value,dict) or value.get('id')!=c['connection']
                        or not isinstance(value.get('user'),dict) or value['user'].get('id')!=self.owner
                        or type(value.get('is_enabled')) is not bool
                        or not isinstance(value.get('rights',{}),dict)
                        or type(value.get('rights',{}).get('can_reply',value.get('can_reply'))) is not bool):
                    raise ValueError('AUTO connection identity mismatch')
                self.record_connection(value)
                if not value['is_enabled'] or not value.get('rights',{}).get('can_reply',value.get('can_reply')):
                    from .auto_panel import record
                    record(self.store,c['id'],did,'auto_blocked','Этап: свежие права Telegram. Подключение отключено либо право ответа отсутствует; отправка не начиналась.')
                    try:await self.show_chat(c['id'])
                    except Exception:logging.warning('AUTO permission failure panel unavailable; pause saved')
                    return
            else:await self.load_connection(c['connection'])
        except Exception as exc:
            if automatic:
                reason=('Ответ Telegram не подтвердил принадлежность подключения владельцу или его ID.'
                        if isinstance(exc,ValueError) and str(exc)=='AUTO connection identity mismatch'
                        else 'Свежие права Telegram не получены; точная первопричина недоступна; тип='+type(exc).__name__+'.')
                for label,value in (('HTTP',getattr(exc,'status',None)),('Код Telegram',getattr(exc,'telegram_code',None))):
                    if type(value) is int and 100<=value<=599:reason+=' '+label+'='+str(value)+'.'
                if getattr(exc,'reason',None)=='telegram_timeout':reason+=' Превышено время ожидания Telegram.'
                await self.auto_review(did,'Этап: проверка Telegram перед AUTO. '+reason,notify_client=False)
                return
            status=getattr(exc,'status',None)
            detail=(' HTTP='+str(status)+'.') if type(status) is int and 100<=status<=599 else ''
            cause=('Время ожидания истекло.' if isinstance(exc,asyncio.TimeoutError) else
                   'Telegram не подтвердил доступность подключения; точная первопричина не получена.')
            await self.owner_message(self.chat_identity(c['id'])+f'\nЧерновик №{did}. '
                'Этап: проверка прав Telegram Business перед отправкой. '+cause+detail+
                ' Этим нажатием отправка клиенту не начиналась. Состояние черновика можно проверить через /pending.')
            return
        if automatic:
            fresh=self.store.db.execute('SELECT * FROM drafts WHERE id=?',(did,)).fetchone()
            if not self.auto_permitted(self.store.chat(d['chat'])):return
            reason=self.auto_content_reason(fresh)
            if reason:
                await self.auto_review(did,reason);return
        lock=self._business_lock(c['connection'], c['uid'])
        await lock.acquire()
        try:
            # The owner's own press is never blocked by the pause his manual replies create.
            if automatic and (self.store.manual_pause_blocks(c['id'], time.time()) or self.store.chat(c['id'])['waiting_owner']):
                from .auto_panel import record
                record(self.store,c['id'],did,'auto_blocked','Вы писали в этом чате меньше 10 минут назад — помощник не отправил ответ, чтобы не перебивать вас.')
                return
            reserved=(self.store.reserve_auto_send(did,time.time()) if automatic else self.store.reserve_owner_send(did,time.time()))
            if not reserved:
                if automatic:
                    current=self.store.db.execute('SELECT * FROM drafts WHERE id=?',(did,)).fetchone()
                    now=time.time()
                    if current and current['state']=='ready' and self.store.still_current(current):
                        # Owner 24.11.2026: a ready answer that could not go out by itself is never left silent.
                        why=self.store.auto_send_block_reason(did,now)
                        from .auto_panel import record
                        record(self.store,c['id'],did,'auto_blocked','Этап: отправка AUTO. '+str(why or 'отправка не зарезервирована'))
                        await self.show_draft(did)
                    return
                reason=self.store.owner_send_block_reason(did,time.time())
                if d['admin_mid']:
                    await self.show_draft(did,d['admin_mid'])
                await self.owner_message(self.chat_identity(c['id'])+f'\nЧерновик №{did}: отправка заблокирована. Этап: проверка перед отправкой. Причина: {reason}. Клиенту ничего не отправлено этим нажатием.')
                return
            if pause_after:
                # Pause before yielding to the network so a new incoming message cannot
                # be queued and then silently discarded after this send completes.
                self.store.switch('off',c['id'])
            if automatic and (self.store.manual_pause_blocks(c['id'], time.time()) or self.store.chat(c['id'])['waiting_owner']):
                self.store.release_unsent(did)
                return
            try:
                text=outgoing_text(reserved['text'],self.store.evidence(did))
                from .customer_format import customer_payload
                text,payload=customer_payload(text)
                sent=await self.tg.call('sendMessage',chat_id=c['uid'],business_connection_id=c['connection'],**payload)
            except Exception:
                self.store.db.execute("UPDATE drafts SET state='uncertain' WHERE id=?",(did,))
                if automatic:
                    from .auto_panel import record
                    record(self.store,c['id'],did,'send_uncertain','Этап: отправка AUTO. Telegram не подтвердил результат. Повтор запрещён; проверьте личку.')
                    try:
                        await self.owner_message(self.chat_identity(c['id'])+'\nНеизвестен результат AUTO-отправки. Режим сохранён; проверьте личку. Повтора этого ответа не будет.',
                                                 buttons([[('Карточка чата',f'view:{c["id"]}')]]))
                    except Exception:logging.warning('AUTO uncertain notification unavailable; persistent pause saved')
                    return
                if d['admin_mid']:
                    await self.show_draft(did,d['admin_mid'])
                await self.owner_message(self.chat_identity(c['id'])+f'\nНеизвестен результат отправки черновика №{did}. Режим сохранён. Проверьте личку. Автоматического повтора не будет.',
                                         buttons([self.chat_controls(self.store.chat(c['id']))]))
                return
            try:
                if not isinstance(sent,dict) or type(sent.get('message_id')) is not int:
                    raise ValueError('Telegram message confirmation missing')
                with self.store.transaction():
                    self.store.db.execute("UPDATE drafts SET state='sent',telegram_mid=? WHERE id=?",(sent['message_id'],did))
                    self.store.db.execute('INSERT OR IGNORE INTO messages VALUES (?,?,?,?,?,?,?)',
                        (c['id'],sent['message_id'],'assistant',text,'{}',time.time(),'done'))
                    if self.store.evidence(did).get('wait_owner'):
                        self.store.db.execute('UPDATE chats SET waiting_owner=? WHERE id=?',(sent['message_id'],c['id']))
                    from .conversation_style import INTRO,INTRO_PLAIN
                    if str(text or '').startswith((INTRO,INTRO_PLAIN)):
                        self.store.mark_introduced(c['id'])
            except Exception:
                self.auto_suspended=True
                try:
                    self.store.db.execute("UPDATE drafts SET state='uncertain' WHERE id=?",(did,))
                except Exception:logging.warning('Send result persistence unavailable; AUTO suspended in memory')
                try:
                    await self.owner_message(f'Чат №{c["id"]} · ID {c["uid"]}\nЭтап: сохранение результата отправки. '
                        'Запрос уже передан Telegram, но подтверждённый результат не удалось сохранить или проверить. '
                        'AUTO остановлен в этом процессе; повтор запрещён. Проверьте личку перед продолжением.')
                except Exception:logging.warning('Send persistence failure notification unavailable')
                return
        finally:
            lock.release()
        current=self.store.chat(c['id'])
        if automatic:
            from .auto_panel import record
            try:
                notice=self.store.db.execute('SELECT 1 FROM auto_notices WHERE draft=?',(did,)).fetchone()
                record(self.store,c['id'],did,'notice_sent' if notice else 'auto_sent')
            except Exception:logging.warning('AUTO action log unavailable; confirmed send is persisted')
            from .dialog_state import asks_for_check
            if asks_for_check(text):
                try:
                    await self.owner_message(self.chat_identity(c['id'])+'\nКлиенту отправлен вопрос для проверки. '
                                             'Причина: ответ собирает данные, решение по ним остаётся за вами. Ничего не оформлено.')
                except Exception:logging.warning('Owner check notice unavailable; client question remains sent')
            # The confirmed customer result is persisted before optional UI I/O.
            if d['admin_mid']:
                try:await self.show_draft(did,d['admin_mid'])
                except Exception:logging.warning('AUTO sent card refresh unavailable; send remains confirmed')
            return
        from .auto_panel import record
        try:record(self.store,c['id'],did,'owner_sent')
        except Exception:logging.warning('Manual send action log unavailable; confirmed send is persisted')
        if d['admin_mid']:
            await self.show_draft(did,d['admin_mid'])
        await self.owner_message(self.chat_identity(c['id'])+f'\nЧерновик №{did} отправлен. '+(
            'Чат на паузе; отвечаете вы.' if current['mode']=='off' else
            'Помощник продолжит готовить черновики следующих сообщений.'),
            buttons([self.chat_controls(current),[('Все чаты','chats:0'),('Обновить',f'draft:{did}')]]))

    def _mark_stage(self,job,name):
        job.setdefault('_stages',[]).append((str(name)[:40],time.time()))

    async def _in_client_language(self, job, answer, context):
        """Translate a ready Russian reply for a client who writes in another language."""
        from .turn_understanding import foreign_language
        reply=str((answer or {}).get('reply') or '')
        if (not answer or answer.get('handoff') or not foreign_language(context.get('burst'))
                or not re.search(r'[А-Яа-яЁё]',reply) or not hasattr(self.ai,'translate_reply')):
            return answer
        try:
            self.charge_call('translate')
            translated=await self.ai.translate_reply(reply, context.get('burst'))
        except Exception as exc:
            logging.info('translation unavailable: %s',type(exc).__name__)
            evidence=dict(answer.get('evidence') or {})
            evidence['diagnostic']='Клиент пишет не по-русски, перевод ответа не получен. Ответ оставлен вам.'
            return dict(answer, handoff=True, evidence=evidence)
        if not self.store.still_current(job):
            return None
        # Links, promo codes and prices must survive translation unchanged.
        must=set(re.findall(r'https?://\S+|@[A-Za-z0-9_]{4,}|\b(?:NAVSEX|CHATIK10)\b|\d[\d\s]*₽',reply))
        if any(item.strip() not in translated for item in must):
            evidence=dict(answer.get('evidence') or {})
            evidence['diagnostic']='Перевод потерял ссылку, промокод или цену. Ответ оставлен вам.'
            return dict(answer, handoff=True, evidence=evidence)
        evidence=dict(answer.get('evidence') or {})
        evidence['translated_from_russian']=reply
        return dict(answer, reply=translated, evidence=evidence)

    async def _order_action_notice(self, job, acted):
        """The owner always learns about a repeat activation and about orders that need him."""
        ev=(acted or {}).get('evidence') or {}
        if ev.get('order_action')=='reactivated' or ev.get('owner_alert') or acted.get('handoff'):
            try:
                await self.owner_message(self.chat_identity(job['chat'])+'\n🧾 '+str(ev.get('diagnostic') or '')[:900])
            except Exception:
                logging.warning('Order action note was not delivered')

    def _course_start_reply(self, job, context, images=None):
        """30.11.2026: «в рамках обучения доступна бонусная подписка», «сказали вам написать… кодекс в рамках
        обучения» — ask for the course e-mail right away instead of «Александр ответит» or a generic answer."""
        from . import course_sheets
        burst=str(context.get('burst') or '')
        kind=course_sheets.course_start_turn(burst, context.get('history') or [])
        if not kind:
            return None
        return {'reply':course_sheets.course_start_text(burst, kind),
                'summary':'Бонус курса: клиент пришёл с курса, попросили почту регистрации для проверки по таблицам.',
                'handoff':False,'source_ids':[],
                'evidence':{'status':'owner_policy','sources':[],'reply_class':'collect','owner_approved_wording':True,
                            'owner_text_used':True,'course_start':kind,
                            'content_review':{'passed':True,'issues':[]},
                            'diagnostic':'Этап: бонус курса. Клиент с курса (обучение, бонусная подписка) — запрошена почта регистрации на курсе.'}}

    async def _course_email_reply(self, job, context):
        """Owner 25.11.2026: the client sent an e-mail after we asked for the course e-mail → check the sheets now."""
        from . import course_sheets
        burst=str(context.get('burst') or '')
        email=course_sheets.recall(job['chat'])
        second=bool(re.search(r'(?i)(?:втор\w*|ещ[её] од\w*|друг\w*).{0,25}(?:бонус|курс|подписк)|бонус.{0,20}(?:втор|друг)',burst))
        if not second and not course_sheets.course_email_turn(burst, context.get('history') or []):
            return None
        if not email:
            from .turn_rules import fixed
            if '[email скрыт]' in str(context.get('history')):
                answer=fixed('Александр проверит почту из переписки и ответит здесь.', 'Проверить бонус по почте из чата.',owner_alert=True)
                await self.maybe_owner_alert(job,answer)
                return answer
            return fixed('Пришлите почту регистрации на другом курсе. Проверю, доступен ли второй бонус.', 'Проверка второго курса')
        previous=course_sheets.checked_sheets(self.store,job['chat'])
        result=await course_sheets.check(email,exclude=previous)
        if not self.store.still_current(job):
            return None
        key=course_sheets.sheet_key(result)
        if result.get('status')=='eligible':
            confirmed=set(result.get('confirmed_sheets') or [])
            if second and not previous and len(confirmed)<2:
                result=dict(result,status='review')
            elif key in previous or (previous and not key) or len(previous)>=2:
                result=dict(result,status='repeat')
            elif key:
                self.store.put(f"course:{job['chat']}:{key}",1)
                if second and not previous:
                    other=next(iter(confirmed-{key}))
                    self.store.put(f"course:{job['chat']}:{other}",1)
        text={'eligible':course_sheets.ELIGIBLE,'not_eligible':course_sheets.NOT_ELIGIBLE,
              'not_found':course_sheets.NOT_FOUND}.get(result.get('status'))
        if result.get('status')=='repeat':
            text='Второй бонус доступен по другой таблице курса. Пока вижу только прежнюю запись. Александр проверит.'
        elif result.get('status')=='review':
            text='Не могу подтвердить вторую таблицу курса. Александр проверит право на бонус и ответит здесь.'
        elif result.get('status')=='eligible' and (previous or second):
            text='Нашёл запись в другой таблице курса. Вам доступен второй бонус.\n\n'+course_sheets.ELIGIBLE
        try:
            await self.owner_message(course_sheets.owner_card(self.chat_identity(job['chat']),email,result),parse_mode='HTML')
        except Exception:
            logging.warning('Course note was not delivered')
        if not text:
            from .turn_understanding import COURSE_RECEIVED
            text=COURSE_RECEIVED
        return {'reply':text,'summary':'Бонус курса: почта проверена по таблицам — '+str(result.get('status')),
                'handoff':False,'source_ids':[],
                'evidence':{'status':'owner_policy','sources':[],'reply_class':'instruct','owner_approved_wording':True,
                            'owner_text_used':True,'course_sheet':result.get('status'),
                            'content_review':{'passed':True,'issues':[]},
                            'diagnostic':'Этап: бонус курса. Почта проверена по таблицам владельца: '+str(result.get('status'))}}

    async def _paid_notice_reply(self, job, context):
        """The shop's «Оплатил заказ #N» message: look the order up, then name the next step."""
        from . import paid_notice
        from . import order_action
        found=paid_notice.parse(context.get('burst'))
        if not found:
            # Owner 21.11.2026: «оплатил … Заказ #9974» in the client's own words is checked the same way.
            number=order_action.find_reference(context.get('burst'))
            if not number:
                from .hard_routes import _paid_service_step, _PAID_FREE, _NOT_YET, _WRONG_PLAN, _REFUND
                text=context.get('burst','')
                if _PAID_FREE.search(text) and not any(p.search(text) for p in (_NOT_YET,_WRONG_PLAN,_REFUND)):
                    step=_paid_service_step(text,context)
                    if step:
                        from .turn_rules import fixed
                        result=fixed(step,'Клиент сообщил об оплате ручного заказа.',owner_alert=True)
                        await self.maybe_owner_alert(job,result)
                        return result
                return None
            from .payment_case import receipt_files
            if receipt_files(self.store.db,job['chat']):
                return None  # a receipt goes the checked path: forwarded to the owner, amount compared
            acted=await order_action.decide(self,job,number,context)
            if acted is not None:
                await self._order_action_notice(job,acted)
            return acted
        status,row,lookup_diag='не проверен',None,''
        if found.get('order'):
            try:
                lookup=await self.shop.order_facts(job['uid'],{'untyped':found['order']})
            except Exception:
                lookup={'orders_status':'read_error','orders':[]}
            orders=lookup.get('orders') if isinstance(lookup,dict) and isinstance(lookup.get('orders'),list) else []
            state=str((lookup or {}).get('orders_status') or 'read_error') if isinstance(lookup,dict) else 'read_error'
            row=orders[0] if state=='available' and len(orders)==1 and isinstance(orders[0],dict) else None
            status=str(row.get('status') or 'нет статуса') if row else state
            lookup_diag=str((lookup or {}).get('orders_diagnostic') or '') if isinstance(lookup,dict) else ''
        if row and str(row.get('activation_status') or '') in ('not_checked','in_progress','code_consumed','fulfilled_recorded','manual_pending') \
                and str(row.get('status') or '').casefold()=='paid':
            # The window is not open any more: act on the order's real state, not the generic first-time steps.
            acted=await order_action.decide(self,job,found.get('order') or found.get('fk'),context)
            if acted is not None:
                await self._order_action_notice(job,acted)
                return acted
        found['emoji']=paid_notice.service_emoji(found.get('service'),context.get('tariffs') or [])
        kind,reply=paid_notice.compose(found,context.get('tariffs') or [])
        note=paid_notice.owner_note(found,kind,status,lookup_diag)
        refused=row is not None and str(row.get('status') or '').casefold() not in ('paid','')
        if refused or status=='not_found':
            # The shop does not show this order as paid for this client: Alexander decides.
            from .handoff import handoff_text
            try:
                await self.owner_message(html.escape(self.chat_identity(job['chat']),quote=False)+'\n'+note,parse_mode='HTML')
            except Exception:
                logging.warning('Paid-order note was not delivered')
            return {'reply':handoff_text(),'summary':'Клиент сообщил об оплате; заказ в базе не оплачен или не найден.',
                    'handoff':True,'source_ids':[],
                    'evidence':{'status':'owner_policy','sources':[],'reply_class':'outcome','diagnostic':note,
                                'handoff_reason':'Заказ не найден или не оплачен в базе магазина. Нужен Александр.'}}
        try:
            if self.store.effective_mode(job['chat'])=='auto':
                await self.owner_message(html.escape(self.chat_identity(job['chat']),quote=False)+'\n'+note,parse_mode='HTML')
        except Exception:
            logging.warning('Paid-order note was not delivered')
        return {'reply':reply,'summary':'Клиент сообщил об оплате заказа; назван следующий шаг.',
                'handoff':False,'source_ids':[],
                'evidence':{'status':'catalog_direct','sources':[],'reply_class':'instruct','owner_approved_wording':True,
                            'owner_text_used':True,'paid_notice':dict(found,kind=kind,shop_status=status),
                            'content_review':{'passed':True,'issues':[]},'diagnostic':note}}

    def _versions_from_guide(self, reply, context):
        """29.12.2026: every version in the reply stands in the shop's live plan description or the checked guide."""
        try:
            from .service_guide import for_context
            known=json.dumps(for_context({'catalog':(context or {}).get('tariffs') or []}),ensure_ascii=False)
            known+=json.dumps((context or {}).get('service_guide') or {},ensure_ascii=False)
        except Exception:
            return False
        flat=lambda v:re.sub(r'[\s\-*]+','',str(v)).casefold()
        named=re.findall(r'\b[A-Za-z]+[-\s]?\d+(?:\.\d+)?\b',reply)
        return bool(named) and all(flat(name) in flat(known) for name in named)

    def _models_answer_checked(self, answer, context):
        """Model versions go out only with the check date and the official link; otherwise Alexander answers."""
        research=(context or {}).get('official_research')
        if not isinstance(research,dict) or not isinstance(answer,dict) or answer.get('handoff'):
            return answer
        reply=str(answer.get('reply') or '')
        if research.get('status')!='checked':
            # Owner 16.11.2026: keep a useful answer; only an unchecked model version is the problem.
            if not re.search(r'(?i)\b(?:gpt|o\d|claude|opus|sonnet|haiku|fable|gemini|grok|luna|terra|sol|astra|mythos)[-\s]?\d|\b\d+\.\d+\b|\b[A-Z][A-Za-z]*-\d',reply):
                return answer
            if self._versions_from_guide(reply,context):
                return answer
            names=', '.join(str(x) for x in research.get('products') or [] if x) or 'сервиса'
            return dict(answer,reply='Актуальный список моделей '+names+' уточнит Александр и ответит здесь.')
        # Owner 12.11.2026 (evening): no source links for the client; only the check date.
        reply=re.sub(r'\s*\(?https?://[^\s<>)]+\)?','',reply)
        reply=re.sub(r'(?m)^.*(?:Проверено\s+\d|Данные официального|Источник|можно посмотреть страниц|Для подробностей|в табличном виде|подготовить таблиц).*$\n?','',reply).rstrip()
        # Owner 12.11.2026: no «официальные данные» signature either; it goes without saying.
        reply=re.sub(r'(?i),?\s*по\s+официальн\w+\s+(?:данным|информации)(?:\s+на\s+[а-яё]+\s+\d{4}(?:\s+года)?)?','',reply)
        reply=re.sub(r'(?i)\bофициально\s+','',reply).strip()
        return dict(answer,reply=reply)

    async def _attach_official_research(self, context):
        """Owner 12.11.2026: questions about current models are checked on the official site.

        One cached search per service per day; only a fixed product label and topic reach
        the search, never the client's words. On any failure the model is told it is
        unavailable and must not name versions.
        """
        from .turn_understanding import research_request
        plan=research_request(context)
        if not plan:
            return
        try:
            from .research import lookup
            self.charge_call('research')
            evidence=await asyncio.wait_for(lookup(self.ai,plan),timeout=40)
            checked=dt.datetime.fromtimestamp(float(evidence.get('checked_at') or time.time()),
                                              dt.timezone(dt.timedelta(hours=5))).strftime('%d.%m.%Y')
            context['official_research']={'status':'checked','products':list(plan['products']),'checked':checked,
                'digest':str(evidence.get('digest') or '')[:4000],
                'sources':[{'id':src.get('id'),'url':src.get('url')} for src in (evidence.get('sources') or [])[:6]]}
        except Exception as exc:
            logging.info('official research unavailable: %s',type(exc).__name__)
            context['official_research']={'status':'unavailable','products':list(plan['products'])}

    def charge_call(self, reason='model'):
        """Reserve intent for the next real API request. The quota moves in request()."""
        from .usage import current_meter
        meter=current_meter()
        if meter is not None:
            meter.arm(reason)
            return
        day=dt.datetime.now(dt.timezone.utc).date().isoformat()
        if not self.store.reserve_call(day,self.daily_limit):
            raise ValueError('Daily API request limit reached')

    async def generate(self,job):
        answer=await self._generate(job)
        if not answer:
            return answer
        from .catalog_prices import guard
        if not hasattr(self.ai,'understand_turn') or job.get('_legacy'):
            from .turn_understanding import catalog_index, nominal_index
            facts=job.get('_facts') or {}
            cleaned=guard(answer, {'tariffs':catalog_index(facts), 'nominals':nominal_index(facts),
                                   'bot_generation':facts.get('bot_generation')})
        else:
            from .turn_rules import clean
            context=job.get('_context') or {'burst':job.get('text') or ''}
            context['outage']=self.store.get('activation_outage')=='1'
            from .shop_services import guard as section_guard
            cleaned=guard(section_guard(clean(answer,context),context),context)
        if cleaned.get('evidence',{}).get('owner_alert') and not answer.get('evidence',{}).get('owner_alert'):
            await self.maybe_owner_alert(job,cleaned)
        return cleaned

    async def _generate(self,job):
        """One structured reading when the model supports it. Older routers stay for tests."""
        try:
            if hasattr(self.ai,'understand_turn') and not job.get('_legacy'):
                try:
                    return await self._understood_reply(job)
                except Exception as exc:
                    logging.exception('Turn reading failed')
                    from .handoff import handoff_text
                    why=('дневной лимит запросов к модели исчерпан — поднимите SUPPORT_DAILY_CALL_LIMIT'
                         if 'limit' in str(exc).lower() else 'модель вернула ответ не по формату' if 'intent' in str(exc)
                         else model_failure(exc))
                    logging.warning('Turn failure reason: %s',why)
                    await self.model_failed(exc,why)
                    fallback={'reply':handoff_text(),'summary':'Разбор хода не завершился: '+why+'.',
                              'handoff':True,'source_ids':[],
                              'evidence':{'status':'owner_policy','sources':[],'reply_class':'unverified',
                                          'diagnostic':'Сбой разбора: '+why+'.'}}
                    if True:  # the rescue needs no model call, so it works after the daily limit too
                      try:
                        # Owner 16.11.2026: a crash still gives an answerable question its answer.
                        from .turn_understanding import burst_and_window
                        from .rescue import answer_instead_of_stop
                        try:
                            from .glossary import load_glossary as _lg
                            _gl=_lg()
                        except Exception:
                            _gl={}
                        rescued=answer_instead_of_stop(fallback,{},{'burst':burst_and_window(self.store.db,job['chat'])[0],
                                                                    'tariffs':list(job.get('_context',{}).get('tariffs') or []),'glossary':_gl})
                        if not rescued.get('handoff'):
                            return rescued
                      except Exception:
                        logging.exception('Rescue after failure failed')
                    return {'reply':handoff_text(),'summary':'Разбор хода не завершился. Клиенту оставлено ожидание владельца.',
                            'handoff':True,'source_ids':[],
                            'evidence':{'status':'owner_policy','sources':[],'reply_class':'unverified',
                                        'diagnostic':'Сбой разбора: '+why+'. Текст клиента не отправлялся.'}}
            return await self._generate_legacy(job)
        finally:
            await self.maybe_quota_notice()

    async def model_failed(self,exc,why):
        """Clients already get the waiting phrase; the owner must learn about a dead model at once.

        A rejected key is reported on the first failure, anything else on the third in a row,
        then at most once in three hours until a model call succeeds."""
        try:
            if not str(getattr(exc,'reason','') or '').startswith('api_'):
                return
            count=int(float(self.store.get('model_failures') or 0))+1
            self.store.put('model_failures',str(count))
            now=time.time()
            if count<3 and getattr(exc,'status',None) not in (401,403):
                return
            if now-float(self.store.get('model_alert_at') or 0)<10800:
                return
            self.store.put('model_alert_at',str(now))
            try:
                await self.owner_message('🔴 Помощник не может получить ответ от модели\n'+why+
                                         '\nСбоев подряд: '+str(count)+'. Клиентам пока уходит запасной ответ или фраза про ожидание.')
            except Exception:
                self.store.put('model_alert_at','0')
                raise
        except Exception:
            logging.warning('Model failure alert was not sent')

    async def model_recovered(self):
        try:
            if not float(self.store.get('model_failures') or 0):
                return
            self.store.put('model_failures','0')
            if float(self.store.get('model_alert_at') or 0):
                self.store.put('model_alert_at','0')
                await self.owner_message('🟢 Модель снова отвечает. Проверьте /pending: пока был сбой, клиенты могли не получить ответ по сути.')
        except Exception:
            logging.warning('Model recovery notice was not sent')

    async def maybe_quota_notice(self):
        """One owner note at 80% of the daily call limit and one when it is full."""
        try:
            count=self.store.calls_today()
            limit=int(self.daily_limit)
            if limit<1 or count<1:
                return
            day=dt.datetime.now(dt.timezone.utc).date().isoformat()
            if count>=limit:
                await self._quota_notice(day,'100','Дневной лимит запросов к модели исчерпан: %s из %s. Новым клиентам уходит фраза про Александра, пока сутки не сменятся.'%(count,limit))
            elif count>=max(1,(limit*80+99)//100):
                await self._quota_notice(day,'80','Использовано %s из %s запросов к модели за сутки, это уже 80%% или больше.'%(count,limit))
        except Exception:
            logging.warning('Quota notice was not sent')

    async def _quota_notice(self,day,level,text):
        key='quota_notice_%s:%s'%(level,day)
        if self.store.db.execute('SELECT 1 FROM settings WHERE key=?',(key,)).fetchone():
            return
        await self.owner_message(text)
        self.store.put(key,'1')

    async def maybe_conflict_alert(self,job,answer,context):
        evidence=(answer or {}).get('evidence') or {}
        if not (evidence.get('conflict_hold') or evidence.get('urgent')):
            return
        now=time.time()
        key='conflict_alert:%s'%job['chat']
        row=self.store.db.execute('SELECT value FROM settings WHERE key=?',(key,)).fetchone()
        previous=float(row[0]) if row else 0.0
        if now-previous<1800 and not evidence.get('wait_owner'):
            return
        from .privacy import scrub
        turn=evidence.get('turn_understanding') or {}
        reason=scrub(str(turn.get('conflict_reason') or evidence.get('diagnostic') or 'Высокий конфликт.'))[:300]
        lines=[self.chat_identity(job['chat']),'Конфликт, нужна ваша реплика.','Причина: '+reason,'Последние сообщения:']
        for item in (context or {}).get('history') or []:
            role={'owner':'владелец','assistant':'помощник'}.get(item.get('role'),'клиент')
            text=scrub(str(item.get('text') or '')).replace('\n',' ')[:240]
            if text:
                lines.append(role+': '+text)
        try:
            await self.owner_message('\n'.join(lines)[:3500])
        except Exception:
            logging.warning('Conflict alert was not delivered')
            return
        self.store.put(key,str(now))

    async def _understood_reply(self,job):
        from .turn_understanding import build_context, package
        from .media_batch import prepare_media
        if not self.store.still_current(job):
            return None
        if 'private_delivery' in (job.get('media') or ''):
            # Ingest holds this lock until Telegram confirms or rejects private delivery.
            async with self._business_lock(job['connection'], job['uid']):
                if not self.store.still_current(job):
                    return None
        images,notice=await prepare_media(self,job)
        if images is None and notice is None:
            return None
        from .turn_rules import fixed, direct, human_requested, HUMAN, RECEIVED
        from .turn_understanding import burst_and_window
        burst,history=burst_and_window(self.store.db,job['chat'])
        outage=self.store.get('activation_outage')=='1'
        job['_context']={'burst':burst,'history':history,'outage':outage}
        if human_requested(burst):
            reason='Клиент грозит жалобой.' if re.search('(?i)жалоб|жалова',burst) else 'Клиент просит ответить лично.'
            result=fixed(HUMAN,reason,wait_owner=True,urgent=True)
            await self.maybe_conflict_alert(job,result,job['_context'])
            return result
        first=self.store.chat(job['chat'])['batch_first'] or job['mid']
        batch=[json.loads(r[0] or '{}') for r in self.store.db.execute(
            "SELECT media FROM messages WHERE chat=? AND role='client' AND mid BETWEEN ? AND ?",
            (job['chat'],first,job['mid']))]
        from .course_sheets import course_email_turn
        private=[m for m in batch if m.get('private_delivery')]
        if private and (notice or not course_email_turn(burst,history)):
            sent=all(m['private_delivery']=='sent' for m in private)
            result=fixed(RECEIVED if sent else 'Получил. Александр посмотрит данные здесь.',
                         'Данные переданы владельцу.' if sent else 'Проверьте данные в личке.',private_ack=True,owner_alert=not sent)
            if not sent:
                await self.maybe_owner_alert(job,result)
            return result
        if any(m.get('kind')=='document' for m in batch):
            from .receipts import check_pdf
            return await check_pdf(self,job,batch)
        hidden_note=''
        if notice and notice.get('hidden_kind'):
            # 04.12.2026 (ночи 26.11–03.12, ~31 случай): a file or hidden data no longer swallows the client's question.
            from .media_batch import question_text, ASK_WHAT_FOR
            hidden_kind=notice.get('hidden_kind')
            step_open=False
            try:
                from .turn_understanding import build_context as _bc, owner_open_step as _oos
                step_open=bool(_oos(_bc(self.store.db, job['chat'], {})))
            except Exception:
                step_open=False
            if not step_open and question_text(self, job):
                images2,notice2=await prepare_media(self,job,skip_hidden=True)
                if images2 is None and notice2 is None:
                    return None
                if notice2 is None:
                    images,notice=images2,None
                    hidden_note=('[клиент также прислал ' + ('файл' if hidden_kind=='manual_text_file' else
                                 'данные доступа' if hidden_kind=='sensitive' else 'вложение')
                                 + ': содержимое скрыто и передано владельцу — не проси прислать снова, ответь на вопрос клиента]')
                    try:
                        await self.maybe_owner_alert(job, {'reply':'(помощник ответил на вопрос клиента)','summary':'',
                            'evidence':{'owner_alert':True,'diagnostic':'клиент прислал '+('файл' if hidden_kind=='manual_text_file' else 'данные доступа или вложение')+' — откройте личку'}})
                    except Exception:
                        logging.warning('Hidden data alert failed')
            if notice is not None and not step_open and hidden_kind in ('sensitive','manual_text_file'):
                try:
                    from .turn_understanding import burst_and_window as _bw
                    _w=_bw(self.store.db, job['chat'])[1]
                    _said=next((str(r.get('text') or '') for r in reversed(_w) if r.get('role') in ('assistant','owner')),'')
                except Exception:
                    _said=''
                if not re.search(r'(?i)парол|почт|токен|файл|ссылк|sessionkey|куки|cookie|\bкод|данны|username|юзернейм', _said):
                    notice['reply']=ASK_WHAT_FOR  # nobody asked for data — ask what it is for, do not promise processing
        if notice:
            notice.setdefault('evidence',{'status':'owner_policy','sources':[],'reply_class':'unverified',
                                          'diagnostic':notice.get('summary') or 'Вложение не передано в разбор.'})
            notice=await self.maybe_secret_setup_notice(job,notice)
            if notice.get('handoff') and (notice.get('hidden_kind') or 'Сообщение получил' in str(notice.get('reply') or '')):
                # Bench 14 (22.11.2026): a code or data that Alexander himself asked for is his step going on —
                # «Получил, Александр продолжит здесь» goes out, the data stays hidden from the model, he is alerted.
                try:
                    from .turn_understanding import build_context, owner_open_step
                    step_context=build_context(self.store.db, job['chat'], {})
                    if owner_open_step(step_context):
                        ack={'reply':'Получил, Александр продолжит здесь.','handoff':False,'summary':notice.get('summary'),
                             'evidence':{'status':'owner_policy','sources':[],'reply_class':'instruct','owner_approved_wording':True,
                                         'owner_step_ack':True,'owner_step_ack_kind':'data','owner_alert':True,'continue_step':True,
                                         'diagnostic':'Клиент прислал данные по шагу, который ведёт Александр. Данные модели не передавались — откройте личку.'}}
                        await self.maybe_owner_alert(job, ack)
                        return ack
                except Exception:
                    logging.warning('Owner step check for hidden data failed')
            return notice
        from .catalog_cache import load_catalog
        facts,freshness=await load_catalog(self.catalog_cache,self.shop,job['uid'])
        if freshness['status'] in ('unavailable','refresh_failed'):
            facts=dict(facts,catalog=[],appstore={},bot_generation={})
        context=build_context(self.store.db, job['chat'], facts)
        job['_context']=context
        job['_facts']=dict(facts)
        context['outage']=outage
        context['stale_catalog']=freshness['status']=='refresh_failed'
        context['images']=len(images or [])
        context['previous_screens']=job.get('_screen_text',[])
        context['has_screenshot']=bool(images or job.get('_previous_photo'))
        from .followup import priority
        choice=None if context['has_screenshot'] else direct(context)
        from .hard_routes import case as dialog_case
        if choice:
            choice=dialog_case(choice, context)
            await self.maybe_owner_alert(job,choice)
            return choice
        if hidden_note:
            context['burst']=(str(context.get('burst') or '')+'\n'+hidden_note).strip()
        from .learning import active as active_lessons
        context['owner_lessons']=active_lessons(getattr(self,'lessons_db',None) or self.store.db)
        from .turn_understanding import owner_open_step
        from . import paid_notice as _paid
        from .playbook import tidy
        if not context['has_screenshot'] and owner_open_step(context) and not _paid.parse(context.get('burst')) and not self._step_question(context, images):
            # Owner 21.11.2026: Alexander is doing his own step — the client gets a short honest ack
            # (may be auto-sent), and the owner is alerted. Hard rules (anger, «вы бот?») still apply.
            ack=self._owner_step_ack(context, images)
            if ack is not None:
                ack=tidy(ack, context)
                await self.maybe_owner_alert(job, ack)
                return ack
        if not context['has_screenshot']:
            # Owner 21.11.2026: quick answers see the chat — mid-step «спасибо, пошла искать» is not a closing.
            from .owner_scenarios import quick_reply
            quick=quick_reply(context.get('burst'), context=context)
            if quick:
                quick.setdefault('evidence',{}).update(reply_class='instruct',owner_approved_wording=True)
                return tidy(quick, context)
        course=await self._course_email_reply(job, context)
        if course is not None:
            return course
        course=self._course_start_reply(job, context, images)
        if course is not None:
            return tidy(course, context)
        paid=None if images else await self._paid_notice_reply(job, context)
        if paid is not None:
            return dialog_case(paid, context)
        await self._attach_official_research(context)
        if (context.get('official_research') or {}).get('status')=='checked':
            job['_facts']['official_research']=context['official_research']
        if not self.store.still_current(job):
            return None
        self.charge_call('understand_image' if images else 'understand')
        understanding=await self.ai.understand_turn(context, images=images or None)
        await self.model_recovered()
        if not self.store.still_current(job):
            return None
        if images:
            from .receipts import check_photo
            self._remember_screenshot(job, images, understanding, context)
            checked=await check_photo(self,job,batch,understanding,context)
            if checked:
                return checked
        if context['has_screenshot']:
            choice=priority(context)
            if choice:
                await self.maybe_owner_alert(job,choice)
                return choice
        from .shop_services import sold_here
        if understanding.get('owner_topic')=='off_catalog' and sold_here(context):
            understanding['owner_topic']='none'  # «спотифай семейный?», «нетфликс»: the shop sells it, the model's answer stands
        if understanding.get('owner_topic')=='off_catalog' and not _paid.parse(context['burst']):
            from .faq import usable_answer
            choice=fixed(usable_answer('off_catalog'),'Сервис вне каталога',owner_alert=True)
            await self.maybe_owner_alert(job,choice)
            return choice
        from .payment_case import resolve_payment
        payment=await resolve_payment(self, job, understanding, context)
        if not self.store.still_current(job):
            return None
        if payment is None:
            from . import order_action
            seen=re.sub(r'\D','',str((understanding or {}).get('order_number') or ''))
            if not seen:
                # Owner 25.11.2026: no number given, but the client has exactly one paid order with no activation
                # and talks about activation / a problem → that order.
                def _recent(o):
                    try:return (dt.datetime.now()-dt.datetime.fromisoformat(str(o.get('paid_at'))[:16])).days<=7
                    except Exception:return False
                fresh=[o for o in ((context.get('client_orders') or {}).get('orders') or [])
                       if o.get('paid') and _recent(o) and o.get('state_code') in ('not_checked','fulfilled_recorded','pending_window')]
                # 04.12.2026: only the client's own words — «SMS не пришла» on a screenshot of the numbers bot is not an activation.
                own_words=re.sub(r'\[(?:скриншот|фото|изображение)[^\]]*\]','',str(context.get('burst') or ''))
                problem=re.search(r'(?i)не\s+(?:актив|работа|пришл|появ|получа|открыва|прош)|кнопк|ошибк|проверк\w*\s+(?:заказ|подтвержд|оплат)|активир',
                                  own_words)
                if _REFUND_RECENT.search(' '.join(str(m.get('text') or '') for m in (context.get('history') or [])[-6:]
                                                  if m.get('role') in ('assistant','owner'))):
                    problem=None  # the money was refunded — «Спасибо» is not an activation request
                if len(fresh)==1 and problem:
                    seen=str(fresh[0].get('order') or '').lstrip('#')
            # Owner 25.11.2026: an old order from the history is not today's question («Как обстановка с Клодом?»).
            # Only a number in this message (or its screenshot) about payment/activation is checked.
            burst_now=str(context.get('burst') or '')
            from .order_action import _CONTEXT as _ORDER_TOPIC
            recent_client=' '.join(str(m.get('text') or '') for m in (context.get('history') or [])[-6:] if m.get('role')=='client')
            own=[o for o in ((context.get('client_orders') or {}).get('orders') or [])
                 if str(o.get('order') or '').lstrip('#')==seen]
            # Owner 25.11.2026: the client's own fresh paid order with no activation yet → act on it (repeat activation),
            # even when the number is not in this message — «ChatGPT» after «проверка не проходит».
            own_now=re.sub(r'\[(?:скриншот|фото|изображение)[^\]]*\]','',burst_now)
            problem_now=re.search(r'(?i)не\s+(?:актив|работа|пришл|появ|получа|открыва|прош|понял|поняла)|кнопк|ошибк|активир|провер',own_now)
            if problem_now and _REFUND_RECENT.search(' '.join(str(m.get('text') or '') for m in (context.get('history') or [])[-6:]
                                                              if m.get('role') in ('assistant','owner'))):
                problem_now=None
            actionable=bool(own and own[0].get('paid') and own[0].get('state_code') in ('not_checked','fulfilled_recorded','pending_window')
                            and problem_now)
            if seen and not actionable and not ((seen in re.sub(r'\D',' ',burst_now).split() or images) and _ORDER_TOPIC.search(burst_now+' '+str(images and 'заказ' or ''))):
                seen=''
            if seen:
                # Owner 21.11.2026: the number may come from a screenshot — the same order check applies.
                payment=await order_action.decide(self,job,seen,context,source='model')
                if payment is not None:
                    await self._order_action_notice(job,payment)
        answer=payment if payment is not None else package(understanding, context, self.store.db, job['chat'])
        if payment is not None and isinstance(answer,dict) and isinstance(answer.get('evidence'),dict):
            answer['evidence']['payment_case']=True
        from .turn_understanding import enforce_turn_policy
        answer=enforce_turn_policy(answer, understanding, context, freshness)
        answer=self._models_answer_checked(answer, context)
        from .rescue import answer_instead_of_stop
        answer=answer_instead_of_stop(answer, understanding, context)
        from .playbook import finalize
        from .rescue import issue_first
        validated_situation=(understanding or {}).get('situation') if isinstance(understanding,dict) else ''
        if validated_situation:
            answer=finalize(answer, __import__('support_agent.turn_understanding',fromlist=['validate']).validate(understanding, context), context)
        else:
            answer=issue_first(answer, context)
            try:
                # Owner 26.11.2026: a link to a service outside the catalogue gets the «Другой сервис» steps on this path too.
                from . import hard_routes
                if hard_routes._offcat_link_detect(str(context.get('burst') or ''), context, answer):
                    answer=hard_routes._offcat_link_act(answer, str(context.get('burst') or ''), context)
            except Exception:
                logging.warning('Hard routes skipped')
        answer=tidy(answer, context)
        from .turn_understanding import continue_step
        if continue_step(context) and isinstance(answer,dict) and isinstance(answer.get('evidence'),dict):
            answer['evidence']['continue_step']=True
        from .playbook import auto_hold_reason
        hold=auto_hold_reason(validated_situation, understanding)
        ev_now=answer.get('evidence') if isinstance(answer,dict) else None
        if isinstance(ev_now,dict) and (ev_now.get('hard_route_auto') or ev_now.get('owner_step_ack')):
            hold=None  # owner 23.11.2026: his own fixed text (refund ask, Claude block, «Получил…») goes out in any situation
        if hold and isinstance(answer,dict):
            answer.setdefault('evidence',{})
            if isinstance(answer['evidence'],dict):
                answer['evidence']['situation_hold']=True
                answer['evidence']['diagnostic']=hold  # the real reason, not the earlier classification note
        if isinstance(answer,dict) and not answer.get('handoff'):
            from .voice import greet_back
            answer=dict(answer,reply=greet_back(answer.get('reply'),context.get('burst'),context.get('history')))
        answer=await self._in_client_language(job, answer, context)
        if answer is None:
            return None
        turn=answer.get('evidence',{}).get('turn_understanding') or {}
        if turn.get('conflict')=='high':
            answer.setdefault('evidence',{}).setdefault('turn_understanding',{})['conflict_reason']=str((understanding or {}).get('conflict_reason') or '')[:300]
        await self.maybe_conflict_alert(job, answer, context)
        await self.maybe_refund_alert(job, answer)
        await self.maybe_account_setup_alert(job, answer)
        await self.maybe_followup_alert(job, answer)
        await self.maybe_owner_alert(job, answer)
        return answer


    def _remember_screenshot(self, job, images, understanding, context):
        """Owner 24.11.2026: what the model read on a screenshot stays with the message (no secrets), so the
        hard rules see it now and later turns and Alexander's card see «[скриншот: …]»."""
        try:
            from .privacy import sensitive, scrub
            seen=' '.join(str((understanding or {}).get('image_text') or '').split())[:600]
            if not seen or sensitive(seen):
                return
            seen=scrub(seen)
            for picture in images:
                row=self.store.db.execute('SELECT media FROM messages WHERE chat=? AND mid=?',(job['chat'],picture.get('mid'))).fetchone()
                if not row:continue
                media=json.loads(row['media'] or '{}')
                if isinstance(media,dict) and media.get('kind')=='photo':
                    media['seen']=seen
                    self.store.db.execute('UPDATE messages SET media=? WHERE chat=? AND mid=?',(json.dumps(media),job['chat'],picture.get('mid')))
            context['images']=len(images)
            context['burst']=(str(context.get('burst') or '').strip()+' [скриншот: '+seen+']').strip()
            if isinstance(understanding,dict):
                understanding['summary']=(str(understanding.get('summary') or '')+' На скрине: '+seen)[:900]
        except Exception:
            logging.warning('Screenshot reading was not saved')

    @staticmethod
    def _step_question(context, images=None):
        """Owner 21.11.2026 (round 5): a simple question inside Alexander's step is answered by the assistant
        («куда вставить?», «с телефона или с компьютера?»); data, codes, screenshots and «как там?» still get the ack."""
        from .turn_understanding import _STATUS_PING
        burst=str((context or {}).get('burst') or '')
        if images or _STATUS_PING.search(burst):
            return False
        if re.search(r'\d{4,}|@|\[email|\[(?:фото|файл|документ|скрин|изображ)|\S{25,}',burst,re.I):
            return False
        return bool(re.search(r'\?|(?i:\b(?:как|куда|где|что|чем|можно|почему|зачем|какой|какая|какое|какие|нужно\s+ли|надо\s+ли|или)\b)',burst))

    def _owner_step_ack(self, context, images=None):
        """Owner 21.11.2026: the client answered Alexander's hands-on step (code, password, screenshot, data)."""
        from .turn_understanding import _STATUS_PING
        burst=str((context or {}).get('burst') or '')
        # Night 24–27.11: «на почте ничего нет», «не получается», «думаю» is not data for Alexander's step —
        # the model answers with one concrete action (Spam folder, screenshot) instead of «Хорошо, Александр продолжит».
        if not images and len(burst)<=200 and re.search(
                r'(?i)ничего\s+(?:нет|не\s+приш)|не\s+(?:приш\w*|приход\w*|получа\w*|получил\w*|выходит|работа\w*|могу|вижу|нахожу|открыва\w*)|'
                r'\bдума\w*|подума\w*|не\s+знаю|страшно|сомнева', burst):
            return None
        if re.search(r'(?i)есть\s+подписк|подписк\w*\s+(?:появил|есть|активн|работа)|вс[её]\s+(?:вроде\s+)?(?:получилось|работает|ок|готово|хорошо|норм\w*|отлично|супер)|'
                     r'получилось|заработал\w*|появил\w*\s+(?:подписк|plus|плюс|pro)|👌|спасибо,?\s+всё',burst) \
                and not re.search(r'(?i)не\s+(?:получилось|работает|появил)',burst):
            # Live 6 (#D-24): «Есть подписка👌» is the happy end of the step, not a hand-over.
            reply='Отлично, рад, что всё получилось! 🙂 Обращайтесь, если что-то понадобится.'
            kind='done'
        elif _STATUS_PING.search(burst) and not images:
            reply='Александр продолжит здесь при первой возможности.'
            kind='ping'
        elif images or re.search(r'\d{4,}|@|\[email|\[(?:фото|файл|документ|скрин|изображ)|\S{25,}',burst,re.I) or len(burst)>60:
            reply='Получил, Александр продолжит здесь.'
            kind='data'
        else:
            reply='Хорошо, Александр продолжит здесь.'
            kind='answer'
        return {'reply':reply,'handoff':False,
                'summary':'Клиент ответил на шаг Александра.',
                'evidence':{'status':'owner_policy','sources':[],'reply_class':'instruct','owner_approved_wording':True,
                            'owner_step_ack':True,'owner_step_ack_kind':kind,'owner_alert':kind!='done','continue_step':True,
                            'diagnostic':'Александр сам ведёт этот шаг (просил данные, код или подтверждение) — клиенту отправлено короткое подтверждение, дальше ответ за вами.'}}

    _ALERT_REASONS={'refund_request':'просьба о возврате','wrong_plan':'оплачен не тот тариф или сервис',
                    'claude_consent':'клиент согласился с рисками Claude — нужна почта и оформление',
                    'human_or_bot':'клиент зовёт Александра','paid_issue_draft_only':'оплатил, но не работает',
                    'invoice_legal':'документы или оплата от юрлица/ИП','receipt_no_order':'чек есть, а заказа в боте нет — проверьте оплату',
                    'claude_blocked_money':'Claude заблокировал аккаунт, клиент просит деньги','chatgpt_team':'ChatGPT на команду'}

    async def maybe_owner_alert(self, job, answer):
        """Owner 21.11.2026: in AUTO the owner hears only when he is needed — one short note, not every reply.

        Conflicts (urgent) and order actions have their own notes; a draft card already reaches the owner in DRAFT mode."""
        evidence=(answer or {}).get('evidence') or {}
        if not evidence.get('owner_alert') or evidence.get('urgent') or evidence.get('order_action') or (answer or {}).get('handoff'):
            return
        try:
            if self.store.effective_mode(job['chat'])!='auto':
                return
        except Exception:
            return
        key='owner_alert:%s'%job['chat']
        row=self.store.db.execute('SELECT value FROM settings WHERE key=?',(key,)).fetchone()
        now=time.time()
        if row and now-float(row[0])<600 and not evidence.get('fixed_reply'):
            return  # one note per chat per 10 minutes
        routes=evidence.get('hard_routes') or []
        reason=next((self._ALERT_REASONS[r] for r in routes if r in self._ALERT_REASONS),'')
        if not reason and evidence.get('owner_step_ack'):
            reason='клиент ответил на ваш шаг'
        if not reason:
            reason=str(evidence.get('diagnostic') or 'нужен ваш ответ')[:200]
        try:
            await self.owner_message('\n'.join([self.chat_identity(job['chat']),'🔔 Нужны вы: '+reason,
                                                 'Помощник ответил: '+str((answer or {}).get('reply') or '')[:300]]))
            self.store.put(key,str(now))
        except Exception:
            logging.warning('Owner alert was not delivered')
            if evidence.get('reminder'):
                answer['reply']='Извините за ожидание. Отправить напоминание Александру пока не удалось.'
                answer['handoff']=True

    async def maybe_followup_alert(self, job, answer):
        """The client got the owner's rule plus «остальное уточнит Александр».

        In draft mode the draft card already reaches the owner, so the note is sent
        only when the reply may go out automatically.
        """
        evidence=(answer or {}).get('evidence') or {}
        if not evidence.get('owner_followup') or (answer or {}).get('handoff'):
            return
        try:
            if self.store.effective_mode(job['chat'])!='auto':
                return
        except Exception:
            return
        topic=str(evidence.get('owner_followup_topic') or '')
        try:
            from .faq import load_faq
            title=next((row['title'] for row in load_faq()['topics'] if row['id']==topic),topic)
        except Exception:
            title=topic
        try:
            await self.owner_message('\n'.join([self.chat_identity(job['chat']),
                '❓ Клиент спросил шире вашего правила «'+title+'». Помощник отправил ваш ответ и написал, что остальное уточните вы.']))
        except Exception:
            logging.warning('Follow-up note was not delivered')

    async def maybe_refund_alert(self, job, answer):
        evidence=(answer or {}).get('evidence') or {}
        if not evidence.get('refund_hold'):
            return
        collected=evidence.get('refund_collected') or {}
        from .privacy import scrub
        topic=str(evidence.get('collect_topic') or 'refund_terms')
        head='Возврат: номер, сервис и причина собраны. Клиенту обещания нет.'
        if topic!='refund_terms':
            from .faq import load_faq
            try:title=next((row['title'] for row in load_faq()['topics'] if row['id']==topic),topic)
            except Exception:title=topic
            head='Нужна ваша помощь: '+title+'. Номер заказа получен. Клиенту обещания нет.'
        reason_label='Причина: '
        if topic=='off_catalog':
            head='🛒 Заказ сервиса вне каталога: клиент описал, что нужно. Клиенту обещания нет.'
            reason_label='Тариф, регион, срок: '
        lines=[self.chat_identity(job['chat']),head]
        if collected.get('order_number'):
            lines.append('Номер заказа: '+scrub(str(collected.get('order_number') or '')))
        lines+=['Сервис: '+scrub(str(collected.get('service') or '')),
                reason_label+scrub(str(collected.get('reason') or ''))]
        markup=None
        number=re.sub(r'\D','',str(collected.get('order_number') or ''))
        if topic in ('activation_expired','activation_failed') and 0<len(number)<=20 and type(job.get('uid')) is int:
            # The link opens the shop bot for the owner only; the shop shows the order and asks to confirm.
            nav=(job.get('_facts') or {}).get('bot_navigation') or {}
            username=nav.get('username') if nav.get('status')=='available' else ''
            if not (isinstance(username,str) and re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{4,31}',username)):
                username='neirosetkaa_bot'
            lines.append('Кнопка ниже откроет бота магазина с карточкой этого заказа и кнопкой повторной активации.')
            markup=buttons([[{'text':'📨 Повторная активация','url':'https://t.me/'+username+'?start=resend_'+str(job['uid'])+'_'+number}]])
        try:
            await self.owner_message('\n'.join(lines),markup)
        except Exception:
            logging.warning('Refund note was not delivered')

    async def maybe_secret_setup_notice(self, job, notice):
        """Client sent the new-mailbox password while we were collecting Outlook details.

        The message itself is never stored or forwarded (privacy rule), so the owner
        gets a note to open the chat, and the client gets the usual waiting line.
        """
        if 'данные доступа' not in str(notice.get('summary') or ''):
            return notice
        try:
            from .dialog_state import load as load_dialog
            state=load_dialog(self.store.db, job['chat'])
        except Exception:
            return notice
        collected=state.get('collected') or {}
        if not collected.get('setup_topic'):
            return notice
        from .handoff import handoff_text
        service=str(state.get('service_label') or state.get('service_key') or '')
        lines=[self.chat_identity(job['chat']),
               '📨 Новая почта outlook.com'+(' для '+service if service else '')+': клиент прислал данные доступа.',
               'Сами данные помощник не хранит и не пересылает, они в переписке с клиентом.']
        for key,label in (('setup_email','Адрес нового ящика'),('setup_recovery','Резервная почта')):
            if collected.get(key):
                lines.append(label+': '+str(collected[key])[:200])
        try:
            await self.owner_message('\n'.join(lines))
        except Exception:
            logging.warning('Outlook setup note was not delivered')
        evidence=dict(notice.get('evidence') or {})
        evidence['account_setup_manual']=True
        return dict(notice, reply=handoff_text(), evidence=evidence)

    async def maybe_account_setup_alert(self, job, answer):
        evidence=(answer or {}).get('evidence') or {}
        if evidence.get('course_email_hold'):
            # Owner 25.11.2026: check the e-mail in the course sheets; tick → bonus with the choice, no tick → refusal.
            from . import course_sheets
            email=course_sheets.recall(job['chat'])
            if not email:
                found=course_sheets.EMAIL.search(str(evidence.get('course_email') or ''))
                email=found.group(0).casefold() if found else ''
            result=await course_sheets.check(email) if email else {'status':'error','reason':'почта скрыта в тексте'}
            text={'eligible':course_sheets.ELIGIBLE,'not_eligible':course_sheets.NOT_ELIGIBLE,
                  'not_found':course_sheets.NOT_FOUND}.get(result.get('status'))
            if text and isinstance(answer,dict):
                answer['reply']=text
                answer['handoff']=False
                answer.setdefault('evidence',{}).update(course_sheet=result.get('status'),owner_approved_wording=True)
            try:
                await self.owner_message(course_sheets.owner_card(self.chat_identity(job['chat']),email,result),parse_mode='HTML')
            except Exception:
                logging.warning('Course note was not delivered')
        if not evidence.get('account_setup_hold'):
            return
        got=evidence.get('account_setup') or {}
        service=str(evidence.get('account_service') or '')
        lines=[self.chat_identity(job['chat']),
               '📨 Заказ: новая почта outlook.com и аккаунт'+(' '+service if service else '')+'. Данные собраны, клиенту обещания нет.',
               'Адрес нового ящика: '+str(got.get('setup_email') or ''),
               'Пароль ящика: '+str(got.get('setup_password') or ''),
               'Резервная почта: '+str(got.get('setup_recovery') or '')]
        try:
            await self.owner_message('\n'.join(lines))
        except Exception:
            logging.warning('New-account note was not delivered')

    async def _generate_legacy(self,job):
        """Owned payment evidence composes with, never replaces, another goal."""
        from .order_status import order_reply,is_status_request
        first=self.store.chat(job['chat'])['batch_first']
        rows=self.store.db.execute("SELECT text,media FROM messages WHERE chat=? AND role='client' AND mid>=? AND mid<=? ORDER BY mid",
                                   (job['chat'],first,job['mid'])).fetchall()
        current='\n'.join(r['text'] or '' for r in rows)
        from .topic_boundary import boundary_reply
        if boundary_reply(current):return await self._generate_body(job)
        from .privacy import sensitive
        from .legal_payment_question import reply as legal_payment_reply
        from .payment_guard import reply as payment_guard_reply
        has_media=False
        has_context_media=False
        for row in rows:
            try:
                kind=json.loads(row['media'] or '{}').get('kind')
                has_media=has_media or kind not in (None,'none')
                has_context_media=has_context_media or kind not in (None,'none')
            except (ValueError,TypeError,AttributeError):
                has_media=True
                has_context_media=True
        legal=legal_payment_reply(current)
        guarded=payment_guard_reply(current) if not has_media and not sensitive(current) else None
        if legal and guarded:
            legal=dict(legal,
                reply=guarded['reply']+'\n\n'+legal['reply'],
                summary=guarded.get('summary','')+' '+legal['summary'])
            legal['evidence']=dict(legal['evidence'],
                payment_guard_diagnostic=guarded.get('evidence',{}).get('diagnostic',''))
            if not is_status_request(current):return legal
        elif legal and not is_status_request(current):return legal
        if guarded and not legal:return guarded
        if not has_context_media and not sensitive(current):
            from .expired_activation_context import reply as expired_activation_reply
            prior_client=self.store.db.execute("SELECT mid,at,text FROM messages WHERE chat=? AND role='client' AND mid<? ORDER BY mid DESC LIMIT 1",(job['chat'],first)).fetchone()
            prior_assistant=self.store.db.execute("SELECT mid,at,role,text FROM messages WHERE chat=? AND role IN ('assistant','owner') AND mid<? ORDER BY mid DESC LIMIT 1",(job['chat'],first)).fetchone()
            safe_context=bool(prior_client and prior_assistant)
            if safe_context:
                span=self.store.db.execute("SELECT role,media FROM messages WHERE chat=? AND mid>=? AND mid<? ORDER BY mid",(job['chat'],prior_client['mid'],first)).fetchall()
                for item in span:
                    try: has_prior_media=json.loads(item['media'] or '{}').get('kind') not in (None,'none')
                    except (ValueError,TypeError,AttributeError): has_prior_media=True
                    if item['role']=='owner' or has_prior_media:
                        safe_context=False
                        break
            continued=expired_activation_reply(current,dict(prior_client),dict(prior_assistant)) if safe_context else None
            if continued:return continued
        previous=self.store.db.execute("SELECT text FROM messages WHERE chat=? AND role='client' AND mid<? ORDER BY mid DESC LIMIT 1",
                                       (job['chat'],first)).fetchone()
        order=await order_reply(self.shop,job['uid'],current,context=previous['text'] if previous else '')
        if not self.store.still_current(job):return None
        if order is None:
            if legal:return legal
            return await self._generate_body(job)
        if order.get('order_context',{}).get('status')=='pending':
            has_photo=False
            for row in rows:
                try:has_photo=has_photo or json.loads(row['media'] or '{}').get('kind')=='photo'
                except (ValueError,TypeError):pass
            if has_photo:
                order['reply']='Магазин пока ожидает подтверждение оплаты. Изображение уже приложено; нужна ручная сверка, является ли оно чеком и что произошло с платежом. Сам снимок не подтверждает зачисление. Повторно оплачивать сейчас не нужно.'
                order['evidence']['diagnostic']+=' Изображение в текущем обращении уже есть; содержимое не распознавалось, повторный запрос того же вложения не сделан.'
                from .auto_policy import consultation_evidence
                order['evidence']=consultation_evidence(order['reply'],'order',owner_action_required=True,
                    diagnostic=order['evidence']['diagnostic'])
        if legal:
            body=order['reply']+'\n\n'+legal['reply']
            legal=dict(legal,reply=body,
                       summary=order.get('summary','')+' '+legal['summary'])
            legal['evidence']=dict(legal['evidence'],
                order_status_diagnostic=order.get('evidence',{}).get('diagnostic',''))
            return legal
        from .request_goals import goals
        other=goals(current)-{'problem'}
        # A bank receipt is not proof of settlement and need not be downloaded
        # to read an already-owned shop status. New account/activation guidance
        # is still preserved when explicitly requested in the same message.
        new_account=bool(re.search(r'нов[а-яё]*\s+аккаунт|new\s+account',current,re.I))
        if not other and not new_account:return order
        status=order.get('order_context',{}).get('status')
        if status is None:
            # A missing reference or failed owned lookup is not authority to
            # compose catalogue prices/activation claims for an unknown order.
            return order
        if status in ('pending','failed','cancelled','canceled','expired'):return order
        inner=await self._generate_body(dict(job,_order_context=order.get('order_context',{})))
        if inner is None:return None
        if inner.get('evidence',{}).get('manual_secret_intake') and status!='paid':return order
        body=order['reply']+'\n\n'+inner['reply']
        if len(body)>3500:
            order['reply']+='\n\nВопрос по оформлению тоже требует ответа; разберём его отдельно после проверки оплаты.'
            order['handoff']=True
            order['evidence']['diagnostic']+=' Этап: сборка нескольких целей. Длина='+str(len(body))+'; лимит=3500. Инструкция не обрезалась.'
            return order
        inner=dict(inner,reply=body,handoff=bool(order.get('handoff') or inner.get('handoff')))
        inner.setdefault('evidence',{})['order_status_diagnostic']=order.get('evidence',{}).get('diagnostic','')
        inner['evidence'].setdefault('atomic_diagnostics',[]).append(order.get('evidence',{}).get('diagnostic',''))
        return inner

    async def _generate_body(self,job):
        """Classify, then keep the reply consistent with the last 10 messages."""
        job['_situation']=None
        answer=await self._generate_body_inner(job)
        return self._guard_situation(job,answer)

    def _guard_situation(self,job,answer):
        situation=job.get('_situation')
        if not situation:
            return answer
        from .situation import guard_reply, remember
        from .tariff_choice import safe_client_reply
        facts=job.get('_facts') or {}
        guarded=guard_reply(answer,situation,facts) if isinstance(answer,dict) else answer
        guarded=safe_client_reply(guarded)
        try:
            remember(self.store.db,job['chat'],situation)
        except Exception:
            logging.warning('Situation was not saved')
        return guarded

    async def _generate_body_inner(self,job):
        """Classify the turn and gather facts. Model work continues in _draft_checked."""
        self._mark_stage(job,'classify')
        from .storage import HISTORY_MESSAGES,HISTORY_CHARACTERS
        batch_first=self.store.chat(job['chat'])['batch_first']
        from .topic_boundary import boundary_reply
        incoming=self.store.db.execute('SELECT text FROM messages WHERE chat=? AND role=\'client\' AND mid>=? AND mid<=? ORDER BY mid',
                                       (job['chat'],batch_first,job['mid'])).fetchall()
        previous=self.store.db.execute('SELECT text FROM messages WHERE chat=? AND role=\'client\' AND mid<? ORDER BY mid DESC LIMIT 1',
                                       (job['chat'],batch_first)).fetchone()
        blocked=boundary_reply('\n'.join(r['text'] or '' for r in incoming),previous['text'] if previous else '')
        if blocked:return blocked
        turn=self.store.db.execute('''SELECT count(*),COALESCE(sum(length(text)),0) FROM messages
            WHERE chat=? AND role='client' AND mid>=? AND mid<=?''',
            (job['chat'],batch_first,job['mid'])).fetchone()
        if turn[0]>HISTORY_MESSAGES or turn[1]>HISTORY_CHARACTERS:
            return {'reply':'Обращение слишком большое, чтобы разобрать его целиком автоматически. Пришлите, пожалуйста, главный вопрос отдельно, и я отвечу по нему. Если нужно разобрать всё сообщение, ожидайте Александра.',
                    'summary':'Обращение превышает безопасный объём контекста. Автоматический анализ не запускался; проверьте весь диалог вручную.',
                    'handoff':True}
        from .media_batch import prepare_media
        image,notice=await prepare_media(self,job)
        if notice:return notice
        if image is None or not self.store.still_current(job):return None
        # Transcripts can make a previously small request exceed context capacity.
        size=self.store.db.execute('''SELECT COALESCE(sum(length(text)),0) FROM messages
            WHERE chat=? AND role='client' AND mid>=? AND mid<=?''',
            (job['chat'],batch_first,job['mid'])).fetchone()[0]
        if size>HISTORY_CHARACTERS:
            return {'reply':'После расшифровки обращение слишком большое для одного автоматического ответа. Пришлите, пожалуйста, главный вопрос отдельно. Если нужно разобрать всё, ожидайте Александра.',
                    'summary':'После расшифровки обращение превышает объём контекста. Проверьте весь диалог вручную; частичный ответ не подготовлен.',
                    'handoff':True}
        facts=await self.shop.facts(job['uid'])
        from .offer_terms import enrich as confirmed_offer_terms
        facts=confirmed_offer_terms(facts)
        from .app_installation import policy_facts as installation_policy
        from .email_registration import POLICY as email_policy
        facts=dict(facts,installation_policy=installation_policy(),verified_order_context=job.get('_order_context',{}),
                   owner_registration_email_policy=dict(email_policy))
        from .referral_guide import referral_facts
        from .claude_policy import claude_policy_facts
        from .external_quote import POLICY
        facts=dict(facts,referral_policy=referral_facts(facts),owner_claude_policy=claude_policy_facts(),external_quote_policy=POLICY)
        if not self.store.still_current(job):return None
        facts=dict(facts,context_scope='История содержит только последние 60 сообщений в пределах 24000 символов; более ранние договорённости могут отсутствовать. Не придумывай их.')
        if not self.store.still_current(job):
            return None
        history=self.store.history(job['chat'])
        recent=self.store.db.execute('SELECT mid,at,role,text FROM messages WHERE chat=? AND at>=? AND mid<=? ORDER BY mid DESC LIMIT 40',
                                     (job['chat'],time.time()-86400,job['mid'])).fetchall()
        guide_history=[dict(r) for r in reversed(recent)]
        # Full history remains context for references; only the fixed collection
        # batch is a new request. An unapproved old draft must not revive its topic.
        batch=self.store.db.execute('''SELECT mid,role,text,media FROM messages
            WHERE chat=? AND role='client' AND mid>=? AND mid<=? ORDER BY mid''',
            (job['chat'],batch_first,job['mid'])).fetchall()
        raw_batch='\n'.join(row['text'] or '' for row in batch)
        previous_assistant=self.store.db.execute('''SELECT text FROM messages
            WHERE chat=? AND role='assistant' AND mid<? AND at>=?
            ORDER BY mid DESC LIMIT 1''',
            (job['chat'],batch_first,time.time()-900)).fetchone()
        # A client's Telegram reply may point to an earlier Apple offer even
        # after an unrelated assistant message. Use the stored message ID, not
        # Telegram's quoted text, and only as a subject hint for a short amount.
        for row in reversed(batch):
            try:reply_mid=json.loads(row['media'] or '{}').get('reply_mid')
            except (ValueError,TypeError,AttributeError):continue
            if not isinstance(reply_mid,int) or isinstance(reply_mid,bool):continue
            quoted=self.store.db.execute('''SELECT text FROM messages
                WHERE chat=? AND mid=? AND role='assistant' AND at>=?''',
                (job['chat'],reply_mid,time.time()-900)).fetchone()
            if quoted:
                previous_assistant=quoted
                break
        from .current_questions import reply as current_questions_reply
        current_answer=current_questions_reply(raw_batch,previous_assistant['text'] if previous_assistant else '')
        if current_answer and not image and 'устройствам ChatGPT=0' in current_answer['evidence']['diagnostic']:
            # The dialog may already hold the Apple region; then the stored situation answers, not a new region question.
            try:
                from .dialog_state import load as load_dialog
                from .situation import analyze, window
                known=analyze(window(self.store.db,job['chat']),load_dialog(self.store.db,job['chat']),facts.get('catalog',[])).get('known') or {}
                if 'region' in known:current_answer=None
            except Exception:
                logging.warning('Dialog situation was not read')
        if current_answer and not image:return current_answer
        latest=current_request(batch,batch_first,job['mid'])
        from .request_context import resolve_request
        latest=resolve_request(self.store.db,job['chat'],batch_first,job['mid'],latest,facts.get('catalog',[]))
        from .session_context import enrich_request
        latest=enrich_request(self.store.db,job['chat'],batch_first,job['mid'],latest,facts.get('catalog',[]))
        if not latest and image:
            latest='Клиент прислал изображение без подписи. Разбери, что на нём видно; если цель обращения неясна, уточни её. Не придумывай ошибку или намерение клиента.'
        if not latest:
            return {'reply':'Напомните, пожалуйста, ваш вопрос — не хочу ответить про другой сервис.',
                    'summary':'Клиент ждёт ответ, но исходный вопрос отсутствует в сохранённом контексте.',
                    'handoff':True}
        from .catalog_context import annotate
        facts=annotate(facts,latest)
        raw_batch='\n'.join(row['text'] or '' for row in batch)
        from .situation import prepare as prepare_situation
        prepared=prepare_situation(self.store.db,job['chat'],facts)
        job['_situation']=prepared['situation']
        facts=dict(facts,situation=prepared['situation'])
        job['_facts']=facts
        # Quotes and slot questions for a topic the dialog already identified.
        # Unknown-service and safety turns stay on their own paths.
        sit=prepared['situation']
        if (not image and sit.get('intent')=='continuation' and sit.get('offered')
                and 'option' in (sit.get('asked_slots') or []) and not sit.get('service_changed')):
            from .tariff_choice import confirmation, narrowed_question, resolve_selection
            choice=await resolve_selection(self.ai, sit['offered'], sit.get('burst') or raw_batch)
            if choice.get('decision')=='chosen' and choice.get('row'):
                sit['option_label']=choice['row'].get('plan') or ''
                sit['offered']=[choice['row']]
                sit['asked_slots']=[]
                picked=confirmation(choice['row'], facts)
                if picked:return picked
            elif choice.get('decision')=='ambiguous' and choice.get('candidates'):
                sit['offered']=choice['candidates']
                asked=narrowed_question(choice['candidates'])
                if asked:return asked
            elif choice.get('decision')=='new_topic':
                prepared['reply']=None
        if (prepared.get('reply') and not image and prepared['situation'].get('want') in ('appstore_topup','tariff')
                and not re.search(r'возврат|верн\w*\s+деньг|парол|токен|сесси', raw_batch, re.I)):
            return prepared['reply']
        from .workflow_policy import ambiguity_reply
        if not image:
            unclear=ambiguity_reply(raw_batch)
            if unclear:return unclear
            from .owner_scenarios import reply as scenario_reply
            scenario=scenario_reply(raw_batch)
            if scenario:return scenario
        from .catalog_context import apple_region_intake_reply
        apple_intake=apple_region_intake_reply(facts,raw_batch)
        if apple_intake and not image:return apple_intake
        facts=dict(facts,case_fields={
            'payment_reference_supplied':bool(re.search(r'(?:номер\s+(?:заказа|платежа|kassa)|intid|заказ\s*№)\s*[:#№]?\s*\d{3,12}(?!\d)',raw_batch,re.I)),
            'payment_provider_supplied':bool(re.search(r'(?:free\s*)?kassa|фр[ие]кас[с]?а',raw_batch,re.I))})
        site_rows=self.store.db.execute('SELECT media FROM messages WHERE chat=? AND role=\'client\' AND mid>=? AND mid<=? ORDER BY mid',
                                        (job['chat'],batch_first,job['mid'])).fetchall()
        sites=[]
        for row in site_rows:
            try:media=json.loads(row['media'] or '{}')
            except (ValueError,TypeError):continue
            sites.extend(media.get('public_service_sites',[]))
        facts=dict(facts,public_service_sites=list(dict.fromkeys(sites))[:2])
        from .new_account_guide import enrich_facts as new_account_context
        facts=new_account_context(facts,raw_batch,guide_history)
        if len(facts['public_service_sites'])==1 and re.fullmatch(r'\s*\[ссылка скрыта\]\s*',raw_batch):
            # A homepage sent after our clarification is a new identity hint,
            # not an instruction to reuse the last unrelated purchased service.
            from .service_discovery import public_name
            brand=facts['public_service_sites'][0].split('.')[0].replace('-',' ')
            if public_name(brand):
                latest='Как оформить '+brand+'? Какие тарифы и стоимость?'
                facts=annotate(facts,latest)
                raw_batch=latest
        from .referral_guide import referral_reply
        from .suno_guidance import reply as suno_reply
        from .gemini_guidance import reply as gemini_reply
        from .gamma_guidance import reply as gamma_reply
        from .capcut_guidance import reply as capcut_reply
        from .chatgpt_image_guidance import reply as chatgpt_image_reply
        from .claude_policy import claude_risk_reply,claude_purchase_disclosure
        # Claude purchase terms are an owner-set prerequisite.  Keep this
        # before all catalogue/payment paths so a price or checkout instruction
        # cannot bypass the client's explicit acknowledgement.
        claude_disclosure=claude_purchase_disclosure(facts,raw_batch,guide_history)
        if claude_disclosure and not image:return claude_disclosure
        known_reply=(referral_reply(facts,raw_batch) or suno_reply(raw_batch) or gemini_reply(raw_batch)
                     or gamma_reply(raw_batch) or capcut_reply(raw_batch) or chatgpt_image_reply(raw_batch)
                     or claude_risk_reply(facts,raw_batch))
        if known_reply and not image:return known_reply
        from .external_quote import intake_reply
        external_intake=intake_reply(facts,raw_batch)
        if external_intake and not image:return external_intake
        from .consultation_intent import context as consultation_context
        consultation=consultation_context(latest,facts)
        from .selection_help import is_selection_request,has_selection_purpose
        transactional=bool(re.search(r'как[^.!?\n]{0,30}(?:оплат|активир|оформ)|я\s+оплат|уже\s+оплат|что[^.!?\n]{0,30}(?:нужно|потребуется)',raw_batch,re.I))
        current_consultation=consultation_context(raw_batch,facts)
        task_followup=has_selection_purpose(raw_batch) and not transactional
        if not (current_consultation.get('active') or is_selection_request(raw_batch,facts) or task_followup):
            consultation={'active':False}
        if consultation.get('active'):
            facts=dict(facts,consultation_intent=consultation)
        from .dialog_state import bind_turn
        binding=bind_turn(self.store.db,job['chat'],raw_batch,facts)
        facts=binding['facts']
        job['_facts']=facts
        if binding.get('grounded') and not image:
            return binding['grounded']
        if binding.get('continue_text'):
            latest=binding['continue_text']
            facts=annotate(facts,latest)
            job['_facts']=facts
        from .turn_scope import scope as scope_turn,purchase_reply
        resolved_context=latest
        facts,latest=scope_turn(facts,resolved_context,raw_batch)
        from .turn_contract import load_reference,project_turn,intent_questions,scoped_current_question
        reference=load_reference(self.store.db,job['chat'],job['mid'])
        turn=project_turn(facts,resolved_context,raw_batch,reference)
        facts=dict(facts,conversation_turn=turn)
        scoped_question=scoped_current_question(turn)
        if scoped_question:latest=scoped_question
        if turn['inherited_goals']:
            labels=turn['reference_labels']
            latest=', '.join(labels)+'\n'+intent_questions(turn['inherited_goals'],turn['product_kind'])
        if getattr(self,'_probe_capture',False):
            self._probe_facts=facts
            self._probe_question=latest
        if turn['clarification_required'] and not image and not (facts.get('situation') or {}).get('service_key'):
            from .app_installation import reply as installation_reply
            installation=installation_reply(facts,raw_batch,guide_history)
            if installation:return installation
            labels=', '.join(turn['reference_labels'])
            reply=(f'Что хотите узнать о {labels}: стоимость, порядок оформления или возможности?' if labels else
                   'О каком сервисе хотите узнать? Уточните, пожалуйста, название.')
            return {'reply':reply,
                    'summary':'Назван сервис, но текущая цель вопроса не подтверждена клиентским контекстом; задан уточняющий вопрос.',
                    'handoff':False,'source_ids':[],'evidence':{'status':'clarification','sources':[],
                    'diagnostic':('Этап: проверка истории клиента. Причина='+turn['context_condition']
                                  +'; проверено источников='+str(turn['checked_sources'])
                                  +'; отсутствующих источников='+str(turn['missing_sources'])
                                  +'. История не использована; задан уточняющий вопрос.' if turn['context_condition'] else
                                  'Этап: определение текущего вопроса. Причина='+turn['reference_reason']
                                  +'; источник намерения mid='+str(turn['source_mid'])
                                  +'. Подтверждённого информационного намерения нет; задан уточняющий вопрос.')}}
        if facts.get('cancelled_entities') and not image and not (set(turn['goals'])-{'purchase'}) and '?' not in raw_batch:
            from .catalog_context import service_mentions
            labels=', '.join(service_mentions(raw_batch,facts.get('catalog',[])).values())
            return {'reply':f'Хорошо, убираем {labels} из подбора.',
                    'summary':'Подтверждённая клиентом отмена выбора; операций с заказом не выполнялось.',
                    'handoff':False,'source_ids':[],'evidence':{'status':'clarification','sources':[]}}
        if image:
            boundary=missing_shop_reply(latest,facts,has_images=True)
            if boundary:return boundary
            from .visual_quality import assess_images,VisualQualityError
            from .troubleshooting import low_detail_reply,visual_failure
            try:
                clarification=low_detail_reply(assess_images(image),latest)
            except VisualQualityError as exc:
                return visual_failure(str(exc))
            if clarification:return clarification
        from .bot_guide import navigation_facts,navigation_reply
        facts=dict(facts,shop_navigation=navigation_facts(facts))
        from .consultation_intent import intro_reply as creative_intro
        creative=creative_intro(facts,raw_batch)
        if creative and not image:return creative
        from .request_goals import covers,goals
        facts=dict(facts,request_goals=sorted(goals(raw_batch or latest,facts)))
        # Job-local only, never a cross-chat cache or an authority for facts.
        # A later provider/model exception can still use the verified scope
        # and deterministic renderers instead of abandoning the conversation.
        job['_consultation_facts']=facts
        job['_consultation_question']=latest
        from .fulfillment_reply import transaction_ack
        acknowledgement=transaction_ack(raw_batch)
        if acknowledgement and not image:return acknowledgement
        from .email_registration import reply as email_reply
        email_guide=email_reply(facts,raw_batch,guide_history)
        if email_guide and not image:return email_guide
        from .new_account_guide import reply as new_account_reply
        account_guide=new_account_reply(facts,raw_batch,guide_history)
        if account_guide and not image:return account_guide
        from .app_installation import reply as installation_reply
        installation=installation_reply(facts,raw_batch,guide_history)
        if installation and not image:return installation
        from .activation_guidance import reply as activation_help
        activation=activation_help(facts,latest,raw_batch) if not image else None
        if activation:return activation
        purchase=purchase_reply(facts,raw_batch) if not image else None
        if purchase:return purchase
        from .troubleshooting import screenshot_request
        problem=screenshot_request(raw_batch or latest,has_images=bool(image))
        if problem:return problem
        from .troubleshooting import refund_decision_reply
        refund_policy=refund_decision_reply(raw_batch or latest,facts,has_images=bool(image))
        if refund_policy:return refund_policy
        from .course_bonus import context as course_context, reply as course_reply
        course=course_context(raw_batch or latest,history)
        if course:
            intake=course_reply(course)
            if intake and not image:return intake
            facts=dict(facts,course_bonus=course)
            if course['comparison_requested']:
                latest+='\nСравни ChatGPT и Claude для выбора бонусной подписки курса; учти актуальные региональные ограничения и условия доступа в России. Не подтверждай право на бонус.'
        from .selection_help import is_selection_request,selection_reply
        # Intent belongs to this batch; relevant past tasks may enrich the
        # facts, but an old request to choose must not override "more details".
        selection=(is_selection_request(raw_batch or latest,facts) or consultation.get('active',False)
                   or task_followup and bool(facts.get('requested_catalog'))) if not image and not course else False
        if selection:
            clarification=selection_reply(facts,latest)
            if clarification:return clarification
        facts=dict(facts,task_consultation=bool(selection))
        navigation=navigation_reply(facts,raw_batch or latest) if not image and covers(raw_batch,{'purchase'},facts) else None
        if navigation and not course:return navigation
        from .catalog_context import direct_workflow_reply,direct_apple_reply
        apple=direct_apple_reply(facts,latest,current=raw_batch) if not image and not course and covers(raw_batch,{'purchase','price','activation'},facts) else None
        if apple:return apple
        from .fulfillment_reply import workflow_reply
        fulfillment=workflow_reply(facts,latest,current=raw_batch) if not image and not course and not selection and covers(raw_batch,{'purchase','price','activation'},facts) else None
        if fulfillment:return fulfillment
        workflow=direct_workflow_reply(facts,latest) if not image and not course and not selection and covers(raw_batch,{'purchase','price'},facts) else None
        if workflow:return workflow
        shortcut=missing_shop_reply(latest,facts,has_images=bool(image)) if not course and not selection else None
        if shortcut:
            return shortcut
        from .catalog_context import direct_catalog_reply
        catalog_goals={'price','purchase'} if 'appstore' in facts.get('catalog_selection',{}).get('mentioned_known_services',[]) else {'price'}
        direct=direct_catalog_reply(facts,latest) if not image and not course and not selection and covers(raw_batch,catalog_goals,facts) else None
        if direct:return direct
        from .conversation_style import session_info
        replied=session_info(self.store.db,job['chat'],batch_first,job['mid'])['continuing']
        from .conversation_style import address_mode
        facts=dict(facts,conversation={'continuing':replied,
                                      'latest_client_message':latest,
                                      'latest_message':batch[-1]['text'] if batch else '',
                                      'address_mode':address_mode(raw_batch)})
        if selection and not image and not course:
            from .recommendation_flow import run as recommend_for_task
            recommendation=await recommend_for_task(self,facts,latest,raw_batch,job)
            if recommendation is not None:return recommendation
        if facts.get('public_service_sites') and not image and not course and not facts.get('requested_catalog'):
            from .external_quote import run as quote_external
            external=await quote_external(self,facts,latest,{'products':[]},job)
            if external is not None:return external
        self._mark_stage(job,'draft')
        return await self._draft_checked(job,facts,history,image,latest,course,selection,raw_batch,resolved_context)

    async def _draft_checked(self,job,facts,history,image,latest,course,selection,raw_batch,resolved_context):
        """Draft, check, and look up official pages when the route still needs them."""
        from .catalog_context import annotate
        from .turn_scope import scope as scope_turn
        from .request_goals import covers
        batch_first=self.store.chat(job['chat'])['batch_first']
        self.charge_call('draft')
        answer=await self.ai.draft(history,facts,image)
        if not self.store.still_current(job):
            return None
        plan=consultation_plan(latest,answer.get('research',{'topic':'none','products':[]}),facts)
        from .response_policy import public_question
        if public_question(latest):
            facts=dict(facts,public_research_required=True,public_question_products=list(plan.get('products',[])))
        if not image and not course and (not public_question(latest) or facts.get('public_service_sites')):
            from .external_quote import run as quote_external
            if not facts.get('public_service_sites') and len(plan.get('products',[]))==1:
                brand=re.sub(r'[^a-z0-9]','',plan['products'][0].casefold())
                for previous in self.store.db.execute('SELECT media FROM messages WHERE chat=? AND role=\'client\' AND mid<? ORDER BY mid DESC LIMIT 6',
                                                     (job['chat'],batch_first)).fetchall():
                    try:oldsites=json.loads(previous['media'] or '{}').get('public_service_sites',[])
                    except (ValueError,TypeError):continue
                    matching=[s for s in oldsites if brand and brand in re.sub(r'[^a-z0-9]','',s.split('.')[0])]
                    if matching:
                        facts=dict(facts,public_service_sites=matching[:1]);break
            external=await quote_external(self,facts,latest,plan,job)
            if external is not None:return external
        if course and course['comparison_requested']:plan={'topic':'comparison','products':['chatgpt','claude']}
        facts=annotate(facts,latest,plan['products'])
        facts,_=scope_turn(facts,resolved_context,raw_batch,discovered=True)
        if getattr(self,'_probe_capture',False):
            self._probe_facts=facts
        if plan['topic']=='none':
            replanned=False
            if facts.get('public_research_required'):
                # A router returning none is not evidence. Never let a second
                # model approve public plans/features using its own memory.
                return {'reply':'Пришлите, пожалуйста, ссылку на официальный сайт сервиса, чтобы я проверил нужные тарифы и условия.',
                        'summary':'Для публичного вопроса не определён проверяемый сервис; ответ из памяти модели не использован.',
                        'handoff':False,'source_ids':[],'evidence':{'status':'clarification','sources':[],
                        'diagnostic':'Этап: маршрутизация публичного вопроса. Запрос требует официальных сведений; тема поиска=none; подтверждённых названий сервисов=0; источников=0. Запрошена публичная ссылка вместо утверждений из памяти.'}}
            # An unknown product has no selected rows. That must not exempt a
            # free-form promise about our ability to fulfil/pay from review.
            store_consultation=bool(re.search(r'оформ|актив|подписк|тариф|оплат|каталог|магазин|пополн',
                                             latest+' '+answer['reply'],re.I))
            if image or store_consultation or facts.get('requested_catalog') or facts.get('appstore') or (facts.get('catalog') and re.search(r'₽|руб|\bRUB\b',answer['reply'],re.I)):
                self.charge_call()
                review=await self.ai.check_answer(answer,facts,**({'images':image} if image else {}))
                if not self.store.still_current(job):return None
                if not review['supported']:
                    self.charge_call()
                    corrected=dict(facts,research_correction={'issue':'catalog_conflict',
                        'content_review':review['reason'],'instruction':'Исправь ответ по requested_catalog и appstore. Не отрицай имеющийся товар и не подменяй рублёвую цену официальной. Если новых фактов нет, не придумывай их.'})
                    answer=await self.ai.draft(history,corrected,image)
                    if not self.store.still_current(job):return None
                    if answer.get('research',{}).get('topic','none')!='none':
                        plan=consultation_plan(latest,answer['research'],facts)
                        replanned=plan.get('topic')!='none'
                        if replanned:
                            facts=annotate(facts,latest,plan.get('products',[]))
                            facts,_=scope_turn(facts,resolved_context,raw_batch,discovered=True)
                            facts=dict(facts,public_research_required=True,
                                       public_question_products=list(plan.get('products',[])),
                                       autonomous_research_replan=True)
                    if not replanned:
                        self.charge_call()
                        review=await self.ai.check_answer(answer,corrected,**({'images':image} if image else {}))
                        if not self.store.still_current(job):return None
                    if not replanned and not review['supported']:
                        if image:
                            from .troubleshooting import visual_failure
                            result=visual_failure(review['reason'],latest)
                            result['evidence']['content_review']=review
                            if getattr(self,'_probe_capture',False):result['evidence']['rejected_reply']=scrub(answer.get('reply',''))[:1800]
                            return result
                        from .consultation_intent import fallback as consultation_fallback
                        useful=consultation_fallback(facts,review['reason'])
                        if useful:return useful
                        from .autonomous_fallback import reply as autonomous_continuation
                        continuation=autonomous_continuation(facts,review['reason'],latest)
                        if continuation:return continuation
                        from .catalog_context import verified_catalog_reply
                        return verified_catalog_reply(facts,review['reason'])
                if not replanned:
                    answer.setdefault('evidence',{'status':'catalog_checked','sources':[]})['content_review']=review
            if not replanned:
                from .consultation_delivery import finish as finish_consultation
                return finish_consultation(answer,facts,latest)
        stage='search'
        evidence={}
        try:
            self.charge_call()
            def charge_search():
                if not self.store.still_current(job):
                    raise ValueError('Stale research job')
                self.charge_call()
            try:
                from .research import public_facets
                evidence=await lookup(self.ai,plan,charge_extra=charge_search,question_facets=public_facets(latest))
            except Exception as exc:
                if str(exc) in ('Stale research job','Daily API request limit reached'):
                    raise
                # Retain usable shop facts even when the public lookup fails.
                evidence={'status':'partial','checked_at':time.time(),'sources':[],
                    'products':[],'requested_products':plan['products'],'digest':'',
                    'failures':{p:failure_details(exc,'search') for p in plan['products']}}
            if not self.store.still_current(job):
                return None
            from .research import CitationError, evidence_domains, safe_url
            correction=None
            from .feature_reply import price_block,compose
            # Partial evidence still uses deterministic prices when at least
            # one product has sources; unknown products get explicit blocks.
            # A feature table cannot represent a recommendation or a mixed
            # request with purchase steps. Keep these in full reviewed prose.
            retail_block=price_block(facts,latest,topic=plan['topic']) if evidence.get('sources') and not course and not image and not selection and covers(raw_batch,{'price','features'},facts) else ''
            if retail_block:
                # Unknown services may need official prices; do not suppress
                # that part of a mixed question with the store-price-only mode.
                if any(not annotate({'catalog':facts.get('requested_catalog',[])},p)['requested_catalog'] for p in plan['products']):
                    retail_block=''
            for attempt in range(2):
                if not self.store.still_current(job):
                    return None
                stage='final_draft'
                self.charge_call()
                final_facts=dict(facts,public_research=evidence)
                if retail_block:
                    final_facts['feature_only']=True
                    final_facts['feature_claims_v2']=True
                if correction:final_facts['research_correction']=correction
                atomic_reviewed=False
                try:
                    final=await self.ai.draft(history,final_facts,image)
                    if not self.store.still_current(job):
                        return None
                    if final_facts.get('feature_claims_v2') and 'feature_claims' in final:
                        atomic_reviewed=True
                        # Review atomic records before citation formatting.
                        # A failed/uncited product must not bypass review, and
                        # a rejected optional claim must not erase other facts.
                        stage='answer_check'
                        self.charge_call()
                        review=await self.ai.check_answer(final,final_facts)
                        if not self.store.still_current(job):return None
                        if not review.get('supported'):
                            raise ValueError('Answer content unsupported')
                        target_labels={t['target_id']:t['service']+(' '+t['plan'] if t.get('plan') else '')
                                       for t in final['feature_claims'].get('targets',[])}
                        final=review.get('revised_answer',final)
                        atomic_diagnostics=final.get('evidence',{}).get('atomic_diagnostics',[])
                        from .response_decision import verified_atomic_decision
                        decision_evidence={**evidence,**final.get('evidence',{}),
                                           'feature_projection':final.get('feature_projection',{})}
                        decision=verified_atomic_decision(final,decision_evidence)
                        checked=attach_evidence(dict(final),evidence,allow_catalog_only=True,semantic_review=True)
                        checked.setdefault('evidence',{})['content_review']={k:v for k,v in review.items() if k!='revised_answer'}
                        checked['evidence']['atomic_diagnostics']=atomic_diagnostics
                        if decision:
                            checked['evidence']['response_decision']=decision
                            checked['evidence']['feature_projection']=final['feature_projection']
                        if final.get('handoff'):
                            checked['evidence']['status']='insufficient'
                            missing=[target_labels[tid] for tid in review.get('missing_targets',[]) if tid in target_labels]
                            if not decision:
                                checked['evidence']['handoff_reason']=('Не подтверждены все запрошенные функции: '+', '.join(missing)+'.'
                                    if missing else 'Проверка оставила неполные публичные сведения; конкретные причины указаны в проверке утверждений.')
                        from .consultation_delivery import finish as finish_consultation
                        return finish_consultation(with_public_trace(checked,evidence),final_facts,latest)
                    if retail_block:
                        composed,reason=compose(final,retail_block)
                        if reason:
                            review={'supported':False,'reason':reason}
                            raise ValueError('Answer content unsupported')
                        final=composed
                    stage='citations'
                    checked=attach_evidence(dict(final),evidence,allow_catalog_only=bool(facts.get('catalog') or evidence.get('failures')),semantic_review=True)
                    missing=checked.get('evidence',{}).get('missing_products',[])
                    covered=all(any(safe_url(s['url'],evidence_domains(evidence,p))
                                for s in evidence['sources']) for p in missing)
                    if not missing:
                        stage='answer_check'
                        self.charge_call()
                        review=await self.ai.check_answer(final,final_facts,**({'images':image} if image else {}))
                        if not self.store.still_current(job):return None
                        if not review['supported']:
                            raise ValueError('Answer content unsupported')
                        checked.setdefault('evidence',{})['content_review']=review
                        # The full prose was reviewed against all available
                        # material, including its explicit gaps. Missing source
                        # selection/formatting and a failed second provider do
                        # not invalidate the verified statements of the first.
                        # Keep actual owner/intake reasons and run the ordinary
                        # delivery gate on the unchanged text before releasing
                        # informational handoff flags introduced by attachment.
                        original_meta=final.get('evidence',{})
                        if not isinstance(original_meta,dict):original_meta={}
                        for key in ('owner_action_required','manual_secret_intake','review_required',
                                    'handoff_reason','new_account_stage'):
                            if key in original_meta:checked['evidence'][key]=original_meta[key]
                        source_gap=bool(evidence.get('failures') or checked['evidence'].get('coverage_review')
                                        or checked['evidence'].get('missing_products')
                                        or checked['evidence'].get('citation_mode'))
                        from .autonomous_fallback import _requires_owner
                        owner_needed=_requires_owner(raw_batch or latest)
                        if not owner_needed and (final.get('handoff') is False or source_gap):
                            candidate={**checked,'handoff':False,
                                       'evidence':{**checked['evidence'],'status':'checked'}}
                            from .reviewed_workflow import attach_reviewed_workflow
                            from .auto_policy import block_reason
                            candidate=attach_reviewed_workflow(candidate,final_facts)
                            if (candidate['evidence'].get('owner_action_required') is not True
                                    and block_reason(candidate,current_text=raw_batch or latest) is None):
                                checked=candidate
                    if not missing or not covered or attempt:
                        if course:
                            checked['handoff']=True
                            checked.setdefault('evidence',{})['handoff_reason']='Доступность бонуса проверяет владелец вручную по почте регистрации на курсе.'
                        from .consultation_delivery import finish as finish_consultation
                        return finish_consultation(with_public_trace(checked,evidence),final_facts,latest)
                    issue='missing_products'
                except Exception as exc:
                    # Retry citation formatting only, not transport, privacy,
                    # unsupported facts, or arbitrary model failures.
                    if (atomic_reviewed or 'feature_claims' in (locals().get('final') or {}) or attempt or not (isinstance(exc,CitationError) or
                                       getattr(exc,'reason',None) in ('feature_length','feature_incomplete') or
                                       getattr(exc,'reason',None)=='draft_source_ids' or
                                       str(exc)=='Answer content unsupported')):
                        raise
                    issue=(getattr(exc,'reason') if getattr(exc,'reason',None) in ('feature_length','feature_incomplete') else
                           'unsupported_content' if str(exc)=='Answer content unsupported'
                           else getattr(exc,'citation_reason','unknown_ids'))
                    missing=[]
                correction={'missing_products':missing,'issue':issue,
                    'content_review':review['reason'] if issue=='unsupported_content' else '',
                    'allowed_source_ids':[s['id'] for s in evidence['sources']],
                    'instruction':'Перепиши ответ только по имеющимся источникам. source_ids должен перечислять ID подтверждающих источников, а каждый [ID] в тексте должен входить в source_ids. Для каждого сервиса используй его источники. Не придумывай ссылки или факты. Если часть сведений отсутствует, сохрани подтверждённые сведения и их source_ids, явно обозначь пробел и продолжи консультацию с handoff=false. Не обещай последующую проверку без инструмента. handoff=true нужен для действия с заказом, полученных данных доступа, реального конфликта подтверждённых условий или прямой просьбы о человеке. Пустой source_ids допустим только без публичных фактических утверждений.'}
        except Exception as exc:
            if not self.store.still_current(job):
                return None
            from .consultation_intent import fallback as consultation_fallback
            useful=consultation_fallback(facts,review['reason'] if str(exc)=='Answer content unsupported' else failure_details(exc,stage))
            if useful:return with_public_trace(useful,evidence)
            if (locals().get('final_facts') or {}).get('feature_claims_v2'):
                diagnostic=failure_details(exc,stage)
                from .autonomous_fallback import reply as autonomous_continuation
                continuation=autonomous_continuation(facts,diagnostic,latest)
                if continuation:return with_public_trace(continuation,evidence)
                # A failed public-feature contract is not a purchase request.
                # Keep exact retail facts without unrelated password/workflow
                # fallback text; never release unchecked feature candidates.
                result={'reply':retail_block+'\n\nПодробности возможностей этих тарифов сейчас подтвердить не получилось. Уточню их перед рекомендацией.',
                        'summary':'Цены прочитаны из магазина. Проверка описаний возможностей не завершена; неподтверждённые функции не включены.',
                        'handoff':True,'source_ids':[],
                        'research':{'topic':'none','products':[]},
                        'evidence':{'status':'catalog_review','diagnostic':diagnostic,
                                    'sources':evidence.get('sources',[]),
                                    'handoff_reason':'Нужна проверка описаний функций; цены не являются подтверждением функций.'}}
                return with_public_trace(result,evidence)
            if image:
                from .troubleshooting import visual_failure
                diagnostic=review['reason'] if str(exc)=='Answer content unsupported' else failure_details(exc,stage)
                result=visual_failure(diagnostic,latest)
                if str(exc)=='Answer content unsupported':result['evidence']['content_review']=review
                if getattr(self,'_probe_capture',False):result['evidence']['rejected_reply']=scrub((locals().get('final') or {}).get('reply',''))[:1800]
                return with_public_trace(result,evidence)
            if course:
                # A failed public comparison must never become a paid order
                # recommendation just because ordinary catalogue rows exist.
                result=course_reply(dict(course,comparison_requested=False))
                result['reply']='Актуальные условия для полного сравнения сейчас подтвердить не получилось. '+result['reply']
                diagnostic=review['reason'] if str(exc)=='Answer content unsupported' else failure_details(exc,stage)
                result['evidence']={'status':'unavailable','sources':evidence.get('sources',[]),
                    'diagnostic':'Этап: сравнение бонусных подписок курса. '+diagnostic,
                    'handoff_reason':'Нужна ручная проверка бонуса и неподтверждённых условий сравнения.'}
                return with_public_trace(result,evidence)
            if str(exc)=='Answer content unsupported' and facts.get('requested_catalog'):
                from .autonomous_fallback import reply as autonomous_continuation
                continuation=autonomous_continuation(facts,review['reason'],latest)
                if continuation:return with_public_trace(continuation,evidence)
                from .catalog_context import verified_catalog_reply
                fallback=verified_catalog_reply(facts,review['reason'])
                fallback['evidence'].update(sources=evidence.get('sources',[]),content_review=review,
                                            checked_at=evidence.get('checked_at'))
                # Store only a scrubbed candidate, never raw model payload/history.
                if getattr(self,'_probe_capture',False):
                    fallback['evidence']['rejected_reply']=scrub(final.get('reply',''))[:2500]
                return with_public_trace(fallback,evidence)
            if str(getattr(exc,'reason','')).startswith('feature_') and facts.get('requested_catalog'):
                from .autonomous_fallback import reply as autonomous_continuation
                continuation=autonomous_continuation(facts,failure_details(exc,stage),latest)
                if continuation:return with_public_trace(continuation,evidence)
                from .catalog_context import verified_catalog_reply
                fallback=verified_catalog_reply(facts,failure_details(exc,stage))
                fallback['evidence'].update(sources=evidence.get('sources',[]),checked_at=evidence.get('checked_at'))
                return with_public_trace(fallback,evidence)
            diagnostic=failure_details(exc,stage)
            logging.warning('Public research unavailable: %s',diagnostic)
            from .autonomous_fallback import reply as autonomous_continuation
            continuation=autonomous_continuation(facts,diagnostic,latest)
            if continuation:return with_public_trace(continuation,evidence)
            result=unavailable(diagnostic)
            if getattr(exc,'discovery_reason',None)=='uncertain':
                result['reply']='Не удалось однозначно определить официальный сайт сервиса. Уточните, пожалуйста, его полное название и для чего вы хотите его использовать?'
            elif str(exc)=='Service identity unconfirmed':
                result['reply']='Сейчас не получилось проверить актуальные условия сервиса. Не хочу назвать вам неверные тарифы или ограничения.'
            return with_public_trace(result,evidence)

    async def work_once(self):
        job=self.store.claim(time.time(),self.active_chats)
        if not job:
            return False
        self.active_chats.add(job['chat'])
        if job['uid'] not in self.allowed or time.time()-job['at']>=86340:
            self.store.db.execute("UPDATE messages SET state='stale' WHERE chat=? AND mid=?",(job['chat'],job['mid']))
            self.active_chats.discard(job['chat'])
            return True
        try:
            from .usage import CallMeter, reset_meter, use_meter
            started=time.time()
            meter=CallMeter(self.store,self.daily_limit,job['chat'])
            token=use_meter(meter)
            try:
                answer=await self.generate(job)
                if answer:
                    chat=self.store.chat(job['chat'])
                    waited=max(0.0,started-float(chat['batch_start'] or started)) if chat else 0.0
                    generated=time.time()-started
                    reasons=[event['reason'] for event in meter.events]
                    answer.setdefault('evidence',{})['timing']={
                        'batch_wait_seconds':round(waited,1),
                        'generate_seconds':round(generated,1),
                        'api_calls':len(meter.events),
                        'api_reasons':reasons}
                    logging.info('support_turn chat=%s calls=%s reasons=%s batch_wait=%.1f generate=%.1f',
                                 job['chat'],len(meter.events),','.join(reasons),waited,generated)
                    from .conversation_style import session_info
                    from .catalog_order import sort_price_lines
                    if not answer.get('evidence',{}).get('consultation_contract'):
                        answer['reply']=sort_price_lines(answer['reply'])
                    from .dialog_state import record_outgoing
                    first=self.store.chat(job['chat'])['batch_first']
                    answer,replaced=present_outgoing(answer,session_info(self.store.db,job['chat'],first,job['mid']),
                                                     introduced=self.store.introduced(job['chat']) or answer['evidence'].get('wait_owner'),
                                                     facts=job.get('_facts') or {})
                    if replaced:
                        answer['handoff']=True
                        answer['summary']='В черновике остались только неподтверждённые названия моделей. Клиенту оставлено ожидание владельца.'
                        answer.setdefault('evidence',{})['diagnostic']=(
                            'Этап: проверка утверждений. Названия моделей не найдены в каталоге и переданных источниках. '
                            'Клиенту отправлена фраза ожидания.')
                    if not replaced:
                        try:
                            record_outgoing(self.store.db,job['chat'],answer['reply'],job.get('_facts') or {})
                        except Exception:
                            logging.warning('Dialog state was not saved')
                    if isinstance(answer.get('feature_projection'),dict):
                        answer.setdefault('evidence',{})['feature_projection']=answer['feature_projection']
                    from .voice import masculine
                    from .voice import trim_filler
                    answer['reply']=trim_filler(masculine(answer['reply']))  # owner 12.11.2026: masculine voice, no filler tail
                    try:
                        # Owner 25.11.2026: no repeats inside the reply or of what the assistant already said here.
                        from .repeat_guard import dedupe
                        earlier=[row['text'] for row in self.store.db.execute(
                            "SELECT text FROM messages WHERE chat=? AND role='assistant' ORDER BY at DESC, mid DESC LIMIT 3",
                            (job['chat'],)).fetchall()]
                        ev=answer.get('evidence') or {}
                        if ev.get('course_sheet') or ev.get('owner_approved_wording') or ev.get('hard_route_auto'):
                            earlier=[]  # owner 26.11.2026: an owner text is sent whole, even if said to this client before
                        answer['reply']=dedupe(answer['reply'],earlier)
                        from .repeat_guard import resent_after_data
                        recent=[]
                        for row in self.store.db.execute(
                                "SELECT role,text,media FROM messages WHERE chat=? ORDER BY at DESC, mid DESC LIMIT 12",(job['chat'],)).fetchall():
                            try:kind=json.loads(row['media'] or '{}').get('kind')
                            except (ValueError,TypeError,AttributeError):kind=None
                            recent.append({'role':row['role'],'text':row['text'] or '','kind':kind})
                        status=resent_after_data(answer['reply'],recent)
                        if status and not ev.get('fixed_reply'):
                            # Owner 25.11.2026: the client already sent what the instruction asked for — no resend.
                            answer['reply']=status
                            answer['handoff']=False
                    except Exception:
                        logging.warning('Repeat guard skipped')
                    if not self.store.still_current(job):
                        return True
                    did=self.store.finish(job,answer['reply'],answer['summary'],answer['handoff'],answer.get('evidence'))
                    if did and not self.store.still_current(job):
                        logging.info('support_turn chat=%s draft discarded: a newer client message arrived', job['chat'])
                        did=None
                    if did:
                        if self.store.effective_mode(job['chat'])=='auto' and self.auto_permitted(self.store.chat(job['chat'])):
                            await self.auto_send(did)
                        else:await self.show_draft(did)
            finally:
                reset_meter(token)
        except Exception as exc:
            self.store.db.execute("UPDATE messages SET state='failed' WHERE chat=? AND mid=? AND state='working'",(job['chat'],job['mid']))
            logging.error('Draft processing crashed', exc_info=exc)
            diagnostic=failure_details(exc,'draft')+' Место: '+where_failed(exc)+'.'
            if self.store.still_current(job) and self.store.effective_mode(job['chat'])=='auto':
                from .auto_panel import record
                record(self.store,job['chat'],None,'auto_blocked',diagnostic)
                # A local deterministic notice needs no model quota. Finish
                # only the still-current job, then use normal send guards.
                self.store.db.execute("UPDATE messages SET state='working' WHERE chat=? AND mid=? AND state='failed'",(job['chat'],job['mid']))
                failure_evidence={'status':'unavailable','sources':[],'diagnostic':diagnostic}
                from .auto_notice import helpful_reply
                recovered=helpful_reply(job.get('_consultation_facts'),failure_evidence,diagnostic,
                                        job.get('_consultation_question',''))
                from .auto_policy import block_reason
                current=job.get('_consultation_facts',{}).get('conversation_turn',{}).get('current_text','')
                if recovered and block_reason(recovered,current_text=current) is None:
                    recovered['evidence']['preparation_failure']=diagnostic
                    did=self.store.finish(job,recovered['reply'],recovered['summary'],False,recovered['evidence'])
                    if did:await self.auto_send(did)
                else:
                    did=self.store.finish(job,'Требуется ручная проверка обращения.',diagnostic,True,failure_evidence)
                    if did:await self.auto_review(did,diagnostic)
            logging.warning('Draft processing failed: %s',diagnostic)
            await self.owner_message(self.chat_identity(job['chat'])+f'\nНе удалось подготовить содержательный ответ. Режим сохранён. Проверьте /pending: там виден результат служебного уведомления клиенту, если оно было доступно. {diagnostic}')
        finally:
            self.active_chats.discard(job['chat'])
        return True

    async def learn_now(self, manual=False):
        """Owner 24.11.2026: propose lessons from live dialogs; Alexander approves each one."""
        from .learning import signals, propose, card
        try:
            cases=signals(self.store.db,time.time()-7*86400)
            if not cases:
                if manual:await self.owner_message('🎓 Новых случаев для обучения нет: нет черновиков, которые вы исправили или дописали, и жалоб клиентов.')
                return
            new=await propose(self,cases)
            if not new:
                if manual:await self.owner_message('🎓 Разобрал %d случ. — новых уроков нет, всё уже покрыто.'%len(cases))
                return
            await self.owner_message('🎓 Разобрал %d случ. из живых диалогов. Предлагаю уроков: %d. Утвердите нужные.'%(len(cases),len(new)))
            for row in new:
                text,rows=card(row)
                await self.owner_message(text,buttons(rows))
        except Exception as exc:
            logging.warning('Learning failed: %s',remote_detail(exc))
            if manual:await self.owner_message('🎓 Не получилось разобрать диалоги: '+model_failure(exc))

    async def night_review(self, manual=False):
        """Owner 24.11.2026: every evening review all of the day's answers; lessons go to Alexander for approval."""
        from . import nightly_review as nr
        from .learning import add_proposals, card, mark_seen
        day=dt.datetime.now(nr.LOCAL).date().isoformat()
        try:
            items=nr.collect(self.store.db,time.time()-86400)
            if not items:
                if manual:await self.owner_message('🌙 За последние сутки ответов помощника не было.')
                return
            grades={}
            try:
                grades=await nr.review(self,items)
            except ValueError:
                await self.owner_message('🌙 Разбор остановлен: дневной лимит запросов к модели. Проверено, сколько успел.')
            nr.save(self.store.db,grades,day)
            mark_seen(self.store.db,list(grades))
            await self.owner_message(nr.report_text(items,grades,day))
            try:
                await self.tg.send_text_file(self.owner,'night_%s.txt'%day,nr.report_file(items,grades,day),
                                             'Слабые ответы за день и как надо было ответить.')
            except Exception:
                logging.warning('Night review file not sent')
            new=add_proposals(self.store.db,nr.lesson_candidates(grades))
            if new:
                await self.owner_message('🎓 Из разбора предлагаю уроков: %d. Утвердите нужные — помощник начнёт так отвечать.'%len(new))
                for row in new:
                    text,rows=card(row)
                    await self.owner_message(text,buttons(rows))
        except Exception as exc:
            logging.warning('Night review failed: %s',remote_detail(exc))
            if manual:await self.owner_message('🌙 Разбор не получился: '+model_failure(exc))

    async def maybe_night_review(self):
        try:
            from .nightly_review import due,LOCAL
            last=self.store.get('night:last') if self.store.db.execute("SELECT 1 FROM settings WHERE key='night:last'").fetchone() else ''
            if due(None,last):
                self.store.put('night:last',dt.datetime.now(LOCAL).date().isoformat())
                self._night_task=asyncio.create_task(self.night_review())
        except Exception:
            logging.warning('Night review check failed')

    async def maybe_learn(self):
        """Once a day, at most, when there are at least 3 new cases."""
        try:
            last=float(self.store.get('learn:last')) if self.store.db.execute("SELECT 1 FROM settings WHERE key='learn:last'").fetchone() else 0.0
            if time.time()-last<86400:return
            self.store.put('learn:last',str(time.time()))
            from .learning import signals
            if len(signals(self.store.db,time.time()-7*86400))>=3:
                self._learn_task=asyncio.create_task(self.learn_now())  # never holds up client answers
        except Exception:
            logging.warning('Daily learning check failed')

    async def worker(self):
        while True:
            try:
                await self.maybe_learn()
                await self.maybe_night_review()
                await self.work_once()
                if time.time()-self.daily_cleanup>3600:
                    self.store.cleanup(time.time()-7*86400)
                    self.daily_cleanup=time.time()
            except Exception as exc:
                logging.warning('Worker unavailable: %s',remote_detail(exc))
            await asyncio.sleep(1)

    async def poll(self):
        allowed=['business_connection','business_message','edited_business_message','deleted_business_messages','message','callback_query']
        while True:
            try:
                updates=await self.tg.call('getUpdates',offset=int(self.store.get('offset')),timeout=25,allowed_updates=allowed)
                for update in updates:
                    # Advance only after local persistence/handling. Message dedup and
                    # send reservation protect against replay after a crash here.
                    token=_POLL_INGEST.set(True)
                    try:await self.ingest(update)
                    finally:_POLL_INGEST.reset(token)
                    self.store.put('offset',update['update_id']+1)
            except Exception as exc:
                logging.warning('Polling failed: %s',remote_detail(exc))
                await asyncio.sleep(5)


def process_lock(path):
    file=open(str(path)+'.lock','a+b')
    try:
        if os.name=='nt':
            import msvcrt
            file.seek(0);file.write(b'0');file.flush();file.seek(0)
            msvcrt.locking(file.fileno(),msvcrt.LK_NBLCK,1)
        else:
            import fcntl
            fcntl.flock(file,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except Exception:
        file.close()
        raise RuntimeError('Another support process owns this state volume') from None
    return file


async def main():
    import aiohttp
    required=('SUPPORT_BOT_TOKEN','SUPPORT_OWNER_ID',
              'OPENAI_API_KEY','SUPPORT_MODEL','SUPPORT_AUDIO_MODEL','SUPPORT_STATE_PATH')
    missing=[k for k in required if not os.environ.get(k,'').strip()]
    if missing:
        raise ValueError('Missing variables: '+', '.join(missing))
    if os.environ.get('SUPPORT_MEDIA_CONSENT')!='yes':
        raise ValueError('Set SUPPORT_MEDIA_CONSENT=yes only after approving transfer of test chat media to OpenAI')
    owner=int(os.environ['SUPPORT_OWNER_ID'])
    from .rollout import allowed_chats,auto_recipients
    allowed=allowed_chats(os.environ.get('SUPPORT_TEST_CHAT_IDS',''),owner,os.environ.get('SUPPORT_DRAFTS_FOR_ALL',''))
    if owner<=0 or any(x<=0 or x==owner for x in allowed.explicit):
        raise ValueError('Positive, separate test client IDs are required')
    auto_ids,auto_for_all=auto_recipients(
        os.environ.get('SUPPORT_AUTO_TEST_CHAT_IDS',''),
        os.environ.get('SUPPORT_AUTO_TEST_CHAT_ID',''),
        os.environ.get('SUPPORT_AUTO_FOR_ALL',''),
        allowed,owner)
    limit=int(os.environ.get('SUPPORT_DAILY_CALL_LIMIT','100'))
    if not 1<=limit<=2000:
        raise ValueError('Invalid daily request limit')
    path=Path(os.environ['SUPPORT_STATE_PATH'])
    if not path.is_absolute():
        raise ValueError('State path must be absolute and on a persistent volume')
    if os.environ.get('RAILWAY_ENVIRONMENT_ID'):
        mount=os.environ.get('RAILWAY_VOLUME_MOUNT_PATH')
        if not mount or not path.resolve().is_relative_to(Path(mount).resolve()):
            raise ValueError('Railway requires a volume; SUPPORT_STATE_PATH must be inside it')
    path.parent.mkdir(parents=True,exist_ok=True)
    lock=process_lock(path)
    store=Store(str(path))
    interrupted=store.db.execute("SELECT count(*) FROM messages WHERE state='working'").fetchone()[0]
    interrupted_sends=store.db.execute("SELECT count(*) FROM drafts WHERE state IN ('sending','uncertain')").fetchone()[0]
    store.recover()
    # Configuration controls dispatch eligibility, never the owner's saved mode.
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=75)) as session:
            tg=Telegram(session,os.environ['SUPPORT_BOT_TOKEN'])
            me=None
            for attempt in range(10**6):  # Owner 21.11.2026: wait for Telegram as long as it takes, never crash-loop
                # Owner 21.11.2026: a passing Telegram network hiccup must not kill the start.
                try:
                    me=await tg.call('getMe');break
                except RemoteError as exc:
                    if getattr(exc,'reason','') not in ('telegram_timeout','telegram_transport_uncertain') and getattr(exc,'status',None) not in (429,500,502,503,504):
                        raise
                    logging.warning('Startup: Telegram unavailable, attempt %s, next in %ss: %s',attempt+1,min(60,10*(attempt+1)),remote_detail(exc))
                    await asyncio.sleep(min(60,10*(attempt+1)))
            if me is None:
                raise RemoteError('Telegram transport uncertain',reason='telegram_transport_uncertain')
            if me.get('username','').lower()!='neirosetkaalexbot':
                raise ValueError('Token must belong to neirosetkaalexbot, not the shop bot')
            webhook=await tg.call('getWebhookInfo')
            if webhook.get('url'):
                raise ValueError('This bot already has a webhook; do not start polling over an existing service')
            shop=ShopReader(os.environ.get('SHOP_READONLY_DATABASE_URL',''),
                            os.environ.get('SUPPORT_SHOP_URL',''),os.environ.get('SUPPORT_SHOP_READ_TOKEN',''))
            await shop.start()
            ai=OpenAI(session,os.environ['OPENAI_API_KEY'],os.environ['SUPPORT_MODEL'],
                      os.environ['SUPPORT_AUDIO_MODEL'],os.getenv('SUPPORT_SEARCH_MODEL'))
            service=Service(store,tg,ai,shop,owner,allowed,limit,auto_test_ids=auto_ids,auto_for_all=auto_for_all);service.bot_id=me['id']
            service.owner_interval=1.05
            try:
                from .owner_ui import COMMANDS
                await tg.call('setMyCommands',commands=[{'command':c,'description':d} for c,d in COMMANDS],
                              scope={'type':'chat','chat_id':owner})
            except Exception:
                logging.warning('Command menu not updated')
            # Fail startup if owner has not started the bot; no client processing yet.
            await service.owner_message('Тестовый помощник запущен. Режим: '+store.get('mode')+'. /status — управление. '+
                ('\n⚠️ Автоответы сейчас ВЫКЛЮЧЕНЫ: клиенты получают только черновики. Включить: /auto → «Включить AUTO для всех клиентов».\n'
                 if auto_for_all and store.get('mode')!='auto' else '')+
                ('Черновики для всех клиентов: включены, AUTO только для тестовых ID. ' if allowed.drafts_for_all else '')+
                ('AUTO для всех разрешённых чатов после включения режима.' if auto_for_all else
                 'AUTO доступен тестовой группе после включения в карточке: '+', '.join(str(i) for i in sorted(auto_ids))+'.' if auto_ids else
                 'AUTO не настроен; автоматических отправок нет.')+
                ('\nПрерванных подготовок ответа: '+str(interrupted)+'. Автоматически не повторяются; проверьте /chats.' if interrupted else '')+
                ('\nНеопределённых отправок: '+str(interrupted_sends)+'. Режимы сохранены; повторы этих ответов запрещены. Проверьте личку и /pending.' if interrupted_sends else ''))
            from .probe_api import start_server,startup_diagnostic
            probe_server=None
            try:
                probe_server=await start_server(service)
            except Exception as exc:
                diagnostic=startup_diagnostic(exc)
                logging.warning('Remote test API unavailable: %s',diagnostic)
                await service.owner_message('Удалённый тестовый интерфейс не запущен. Этап: настройка HTTP-сервера; '
                    +diagnostic+' Основной помощник продолжает работу.')
            try:
                from .outage import monitor
                await asyncio.gather(monitor(service),service.poll(),service.worker(),service.worker(),service.worker())
            finally:
                if probe_server:await probe_server.cleanup()
                tasks=list(service.approval_tasks.values())
                tasks.extend(item['task'] for item in service.admin_tasks.values())
                tasks.extend(service.callback_tasks.values())
                tasks.extend(service.admin_retiring)
                probe=getattr(service,'research_probe_task',None)
                if probe and not probe.done():tasks.append(probe)
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks,return_exceptions=True)
                if shop.pool:
                    await shop.pool.close()
    finally:
        store.db.close();lock.close()


if __name__=='__main__':
    logging.basicConfig(level=logging.INFO,format='%(levelname)s %(message)s')
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        # Config errors have controlled messages; network exceptions never expose URLs.
        logging.error('Startup failed: %s',str(exc) if isinstance(exc,ValueError) else remote_detail(exc))
        raise SystemExit(1)
