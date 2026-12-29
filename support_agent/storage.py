"""Durable, single-process test service state. Never imports the shop database."""
import json
import sqlite3
import time
from contextlib import contextmanager

HISTORY_MESSAGES = 60
HISTORY_CHARACTERS = 24000
HISTORY_TRUNCATED = '[Начало сообщения не включено в контекст]\n'
MANUAL_PAUSE_SECONDS = 600


class Store:
    def __init__(self, path, batch_seconds=180):
        if type(batch_seconds) is not int or not 0<=batch_seconds<=3600:
            raise ValueError('Batch delay must be an integer from 0 to 3600 seconds')
        self.batch_seconds=batch_seconds
        self.db = sqlite3.connect(path, timeout=10, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''
          PRAGMA journal_mode=WAL;
          PRAGMA synchronous=FULL;
          CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT);
          INSERT OR IGNORE INTO settings VALUES ('mode','off'),('revision','0'),('offset','0');
          CREATE TABLE IF NOT EXISTS connections(id TEXT PRIMARY KEY,enabled INTEGER,can_reply INTEGER);
          CREATE TABLE IF NOT EXISTS chats(
            id INTEGER PRIMARY KEY, connection TEXT, uid INTEGER, mode TEXT DEFAULT 'draft',
            revision INTEGER DEFAULT 0, latest INTEGER DEFAULT 0, inbound REAL DEFAULT 0,
            UNIQUE(connection,uid));
          CREATE TABLE IF NOT EXISTS messages(
            chat INTEGER, mid INTEGER, role TEXT, text TEXT, media TEXT, at REAL,
            state TEXT, PRIMARY KEY(chat,mid));
          CREATE TABLE IF NOT EXISTS drafts(
            id INTEGER PRIMARY KEY, chat INTEGER, mid INTEGER, revision INTEGER,
            global_revision INTEGER, text TEXT, summary TEXT, handoff INTEGER,
            created REAL, state TEXT DEFAULT 'ready', admin_mid INTEGER,
            telegram_mid INTEGER);
          CREATE TABLE IF NOT EXISTS quota(day TEXT PRIMARY KEY,calls INTEGER DEFAULT 0);
          CREATE TABLE IF NOT EXISTS chat_profiles(
            chat INTEGER PRIMARY KEY, username TEXT, name TEXT);
          CREATE TABLE IF NOT EXISTS draft_evidence(
            draft INTEGER PRIMARY KEY, data TEXT);
          CREATE TABLE IF NOT EXISTS auto_notices(
            original INTEGER PRIMARY KEY, draft INTEGER UNIQUE, kind TEXT);
          CREATE INDEX IF NOT EXISTS client_activity ON messages(at) WHERE role='client';
          CREATE INDEX IF NOT EXISTS messages_queue ON messages(state,at,chat);
          CREATE INDEX IF NOT EXISTS drafts_state ON drafts(state,id);
          CREATE INDEX IF NOT EXISTS chats_inbound ON chats(inbound DESC,id);
        ''')

        columns={row['name'] for row in self.db.execute('PRAGMA table_info(chats)')}
        for name,kind in (('batch_due','REAL'),('batch_start','REAL'),('batch_first','INTEGER'),
                          ('manual_pause_until','REAL'),('owner_answered_mid','INTEGER'),
                          ('introduced','INTEGER'),('waiting_owner','INTEGER DEFAULT 0')):
            if name not in columns:
                self.db.execute(f'ALTER TABLE chats ADD COLUMN {name} {kind} NOT NULL DEFAULT 0')
        with self.transaction():
            persisted=self.db.execute("SELECT value FROM settings WHERE key='batch_seconds'").fetchone()
            first_setting=persisted is None
            if first_setting:self.put('batch_seconds',batch_seconds)
            else:
                try:self.batch_seconds=int(persisted[0])
                except (TypeError,ValueError):raise ValueError('Persisted batch delay is invalid') from None
                if not 0<=self.batch_seconds<=3600:
                    raise ValueError('Persisted batch delay is invalid')
            self.db.execute("INSERT OR IGNORE INTO settings VALUES ('activation_outage','0')")
            self.db.execute("INSERT OR IGNORE INTO settings VALUES ('activation_alert_at','-3600')")
            self.db.execute("INSERT OR IGNORE INTO settings VALUES ('model_failures','0'),('model_alert_at','0')")
            self.db.execute("INSERT OR IGNORE INTO settings VALUES ('batch_delay_revision','0')")
            self.db.execute("INSERT OR IGNORE INTO settings VALUES ('batch_saved_seconds',?)",
                            (str(self.batch_seconds or 180),))
            now=time.time()
            # Legacy queued batches without collection fields receive an origin
            # once. A settings change never changes their first message/start.
            self.db.execute("""UPDATE chats SET batch_start=?,batch_due=?,batch_first=latest
                WHERE batch_due=0 AND EXISTS (SELECT 1 FROM messages m
                WHERE m.chat=chats.id AND m.mid=chats.latest AND m.state='queued')""",
                (now,now+self.batch_seconds))
            if first_setting:self._recalculate_batch_deadlines(now,self.batch_seconds)

    @contextmanager
    def transaction(self):
        self.db.execute('BEGIN IMMEDIATE')
        try:
            yield
            self.db.execute('COMMIT')
        except BaseException:
            self.db.execute('ROLLBACK')
            raise

    def get(self, key):
        return self.db.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()[0]

    def put(self, key, value):
        self.db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', (key, str(value)))

    @property
    def batch_delay_revision(self):
        return int(self.get('batch_delay_revision'))

    def _recalculate_batch_deadlines(self,now,seconds):
        """Adjust only current queued, enabled batches; caller owns transaction.

        Increasing delay also applies to a queued 'prepare now' batch: the
        explicit global setting defines its new deadline. Work already claimed
        by a worker is never cancelled or queued again here.
        """
        if self.get('mode') not in ('draft','auto'):return
        self.db.execute("""UPDATE chats SET batch_due=CASE WHEN ?=0 THEN ? ELSE MAX(?,batch_start+?) END
            WHERE mode IN ('draft','auto') AND EXISTS (
                SELECT 1 FROM messages m WHERE m.chat=chats.id AND m.mid=chats.latest
                AND m.role='client' AND m.state='queued')""",(seconds,now,now,seconds))

    def set_batch_seconds(self,seconds,expected_revision=None):
        if type(seconds) is not int or not 0<=seconds<=3600:
            raise ValueError('Batch delay must be an integer from 0 to 3600 seconds')
        if expected_revision is not None and (type(expected_revision) is not int or expected_revision<0):
            raise ValueError('Batch delay revision must be a nonnegative integer')
        with self.transaction():
            revision=self.batch_delay_revision
            if expected_revision is not None and revision!=expected_revision:return False
            current=int(self.get('batch_seconds'))
            if current==seconds:
                self.batch_seconds=current
                return False
            self.put('batch_seconds',seconds)
            if seconds:self.put('batch_saved_seconds',seconds)
            self.put('batch_delay_revision',revision+1)
            self._recalculate_batch_deadlines(time.time(),seconds)
        self.batch_seconds=seconds
        return True

    def restore_batch_seconds(self,expected_revision=None):
        # Restoration and expected-revision comparison share one transaction;
        # another owner action cannot turn an old restore button into an edit.
        if expected_revision is not None and (type(expected_revision) is not int or expected_revision<0):
            raise ValueError('Batch delay revision must be a nonnegative integer')
        with self.transaction():
            revision=self.batch_delay_revision
            if expected_revision is not None and revision!=expected_revision:return False
            try:seconds=int(self.get('batch_saved_seconds'))
            except (TypeError,ValueError):raise ValueError('Saved batch delay is invalid') from None
            if not 1<=seconds<=3600:raise ValueError('Saved batch delay is invalid')
            if int(self.get('batch_seconds'))==seconds:return False
            self.put('batch_seconds',seconds)
            self.put('batch_delay_revision',revision+1)
            self._recalculate_batch_deadlines(time.time(),seconds)
        self.batch_seconds=seconds
        return True

    def chat(self, cid):
        return self.db.execute('SELECT * FROM chats WHERE id=?', (cid,)).fetchone()

    def save_profile(self, cid, username, name):
        self.db.execute('INSERT OR REPLACE INTO chat_profiles VALUES (?,?,?)',
                        (cid,username,name))

    def profile(self, cid):
        return self.db.execute('SELECT * FROM chat_profiles WHERE chat=?',(cid,)).fetchone()

    def switch(self, mode, cid=None):
        if mode not in ('off', 'draft', 'auto'):
            raise ValueError('Unknown support mode')
        with self.transaction():
            # Stale resume buttons must not invalidate an already active draft.
            chat=self.chat(cid) if cid is not None else None
            if cid is not None and chat is None:
                raise ValueError('Unknown chat')
            current=chat['mode'] if chat is not None else self.get('mode')
            if mode in ('draft','auto') and current==mode:
                return False
            if cid is None:
                self.put('mode', mode)
                self.put('revision', int(self.get('revision')) + 1)
                self.db.execute("UPDATE messages SET state='stale' WHERE state IN ('queued','working')")
                self.db.execute("UPDATE drafts SET state='stale' WHERE state='ready'")
            else:
                self.db.execute('UPDATE chats SET mode=?,revision=revision+1 WHERE id=?', (mode,cid))
                self.db.execute("UPDATE messages SET state='stale' WHERE chat=? AND state IN ('queued','working')", (cid,))
                self.db.execute("UPDATE drafts SET state='stale' WHERE chat=? AND state='ready'", (cid,))
        return True

    def set_outage(self, enabled):
        """Invalidate old answers and let workers re-evaluate interrupted batches."""
        with self.transaction():
            if self.get('activation_outage') == str(int(enabled)):
                return
            self.put('activation_outage', int(enabled))
            self.put('revision', int(self.get('revision')) + 1)
            self.db.execute("UPDATE messages SET state='queued' WHERE state='working'")
            self.db.execute("UPDATE drafts SET state='stale' WHERE state='ready'")

    def effective_mode(self,cid):
        """AUTO requires two independent persisted opt-ins; no cached mode."""
        c=self.chat(cid)
        global_mode=self.get('mode')
        if not c or global_mode not in ('draft','auto') or c['mode'] not in ('draft','auto'):
            return 'off'
        row=self.db.execute("SELECT value FROM settings WHERE key='auto_all'").fetchone()
        if global_mode=='auto' and c['mode']=='draft' and row is not None and row[0]=='1':
            return 'auto'  # owner 21.11.2026: AUTO for every client once the global switch is on
        return 'auto' if global_mode=='auto' and c['mode']=='auto' else 'draft'

    def connection(self, ident, enabled, can_reply):
        with self.transaction():
            previous = self.db.execute('SELECT * FROM connections WHERE id=?', (ident,)).fetchone()
            self.db.execute('INSERT OR REPLACE INTO connections VALUES (?,?,?)',
                            (ident, int(enabled), int(can_reply)))
            if previous and (previous['enabled'] != int(enabled) or previous['can_reply'] != int(can_reply)):
                self.db.execute('UPDATE chats SET revision=revision+1 WHERE connection=?', (ident,))
                self.db.execute("UPDATE messages SET state='stale' WHERE chat IN (SELECT id FROM chats WHERE connection=?) AND state IN ('queued','working')",(ident,))
                self.db.execute("UPDATE drafts SET state='stale' WHERE chat IN (SELECT id FROM chats WHERE connection=?) AND state='ready'",(ident,))

    def ingest(self, connection, uid, mid, role, text, media, at, edited=False):
        with self.transaction():
            self.db.execute('INSERT OR IGNORE INTO chats(connection,uid) VALUES (?,?)', (connection,uid))
            chat = self.db.execute('SELECT * FROM chats WHERE connection=? AND uid=?', (connection,uid)).fetchone()
            cid = chat['id']
            existing = self.db.execute('SELECT role FROM messages WHERE chat=? AND mid=?', (cid,mid)).fetchone()
            # The assistant stores its own outgoing row before Telegram echoes it.
            # That echo must not start a manual pause or cancel the client's turn.
            if existing and existing['role']=='assistant':
                return cid
            if existing and not edited:
                return cid
            if role=='owner':
                self._pause_after_manual_reply(cid,mid,time.time())
                self.db.execute('INSERT OR REPLACE INTO messages VALUES (?,?,?,?,?,?,?)',
                                (cid,mid,role,text,json.dumps(media),at,'stored'))
                return cid
            pending=self.db.execute("SELECT state FROM messages WHERE chat=? AND mid=?",
                                    (cid,chat['latest'])).fetchone()
            collecting=bool(pending and pending['state']=='queued' and chat['batch_due']>0)
            # A message that arrives while this chat is being answered joins the
            # unanswered burst. The in-flight draft is discarded and the next
            # reply is generated for the whole burst, not for the previous line.
            join_burst=collecting or bool(pending and pending['state']=='working' and role=='client')
            self.db.execute('UPDATE chats SET latest=MAX(latest,?),inbound=MAX(inbound,?),revision=revision+1 WHERE id=?', (mid,at,cid))
            self.db.execute("UPDATE messages SET state='stale' WHERE chat=? AND state IN ('queued','working')", (cid,))
            self.db.execute("UPDATE drafts SET state='stale' WHERE chat=? AND state='ready'", (cid,))
            chat = self.chat(cid)
            queued = role == 'client' and not chat['waiting_owner'] and mid == chat['latest'] and self.effective_mode(cid)!='off'
            if queued and not join_burst:
                start=time.time() if edited else min(float(at),time.time())
                from .turn_stages import next_batch_due
                due=next_batch_due(start,time.time(),self.answer_wait(cid),0,False)
                self.db.execute('UPDATE chats SET batch_start=?,batch_due=?,batch_first=? WHERE id=?',
                                (start,due,mid,cid))
            elif queued and collecting:
                # A later fragment joins the open batch. It must not push the deadline out.
                from .turn_stages import next_batch_due
                due=next_batch_due(chat['batch_start'],time.time(),self.answer_wait(cid),chat['batch_due'],True)
                self.db.execute('UPDATE chats SET batch_due=? WHERE id=? AND batch_due>?',(due,cid,due))
            self.db.execute('INSERT OR REPLACE INTO messages VALUES (?,?,?,?,?,?,?)',
                            (cid,mid,role,text,json.dumps(media),at,'queued' if queued else 'stored'))
            if role=='client' and mid!=chat['latest'] and pending and pending['state'] in ('queued','working') and self.effective_mode(cid)!='off':
                # Editing an earlier fragment must not strand the last fragment.
                self.db.execute("UPDATE messages SET state='queued' WHERE chat=? AND mid=? AND role='client'",
                                (cid,chat['latest']))
                if not collecting:
                    self.db.execute('UPDATE chats SET batch_start=?,batch_due=? WHERE id=?',
                                    (time.time(),time.time()+self.batch_seconds,cid))
            return cid

    def _pause_after_manual_reply(self, cid, owner_mid, now):
        """Pause the chat and remember which client messages the owner covered.

        Caller holds the write transaction. Client messages with a smaller id
        are treated as answered. Later client messages stay queued for after
        the pause. Assistant rows are ignored by ingest before this runs.
        """
        answered=self.db.execute(
            "SELECT MAX(mid) FROM messages WHERE chat=? AND role='client' AND mid<?",
            (cid, owner_mid)).fetchone()[0] or 0
        self.db.execute('UPDATE chats SET waiting_owner=0 WHERE id=? AND waiting_owner<?',(cid, owner_mid))
        until=float(now)+MANUAL_PAUSE_SECONDS
        self.db.execute('''UPDATE chats SET revision=revision+1,
            manual_pause_until=max(COALESCE(manual_pause_until,0), ?),
            owner_answered_mid=max(COALESCE(owner_answered_mid,0), ?)
            WHERE id=?''', (until, int(answered), cid))
        self.db.execute("""UPDATE messages SET state='stale'
            WHERE chat=? AND role='client' AND mid<=? AND state IN ('queued','working')""",
            (cid, int(answered)))
        self.db.execute("UPDATE drafts SET state='stale' WHERE chat=? AND state='ready'", (cid,))
        latest=self.db.execute('SELECT latest FROM chats WHERE id=?',(cid,)).fetchone()[0]
        if latest and int(latest)>int(answered):
            first=self.db.execute(
                "SELECT MIN(mid) FROM messages WHERE chat=? AND role='client' AND mid>?",
                (cid, int(answered))).fetchone()[0] or latest
            self.db.execute('UPDATE chats SET batch_first=? WHERE id=?',(int(first),cid))
            # A draft that was not sent is not an answer. Keep the latest
            # unanswered client message claimable once the pause ends.
            self.db.execute("""UPDATE messages SET state='queued'
                WHERE chat=? AND mid=? AND role='client' AND state IN ('working','done','stale')
                AND NOT EXISTS (SELECT 1 FROM drafts d WHERE d.chat=? AND d.mid=messages.mid
                                 AND d.state IN ('sent','sending'))""",
                (cid, int(latest), cid))

    def introduced(self, cid, now=None):
        """Owner 20.11.2026: the assistant introduces itself in its first reply of the day (Moscow time).

        If Alexander or the assistant already wrote in this chat today, no introduction.
        """
        import datetime
        now = time.time() if now is None else float(now)
        msk = datetime.timezone(datetime.timedelta(hours=3))
        day = datetime.datetime.fromtimestamp(now, msk).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        c=self.chat(cid)
        if c and float(c['introduced'] or 0) >= day:
            return True
        row=self.db.execute(
            "SELECT 1 FROM messages WHERE chat=? AND role IN ('assistant','owner') AND at>=? LIMIT 1",
            (cid, day)).fetchone()
        return bool(row)

    def mark_introduced(self, cid, now=None):
        self.db.execute('UPDATE chats SET introduced=? WHERE id=?', (int(time.time() if now is None else now), cid))

    OWNER_GRACE_SECONDS = 600
    OWNER_ACTIVE_SECONDS = 24 * 3600

    def answer_wait(self, cid, now=None):
        """Owner 21.11.2026: in a chat Alexander is handling, give him 10 minutes to answer first.

        With AUTO on and an owner message in the last 24 hours, the assistant answers only when the client's
        message has waited 10 minutes; an owner reply in that time cancels it (his reply marks the burst stale).
        Fresh chats and draft mode keep the normal short batching.
        """
        now = time.time() if now is None else float(now)
        try:
            if self.effective_mode(cid) != 'auto':
                return self.batch_seconds
            row = self.db.execute("SELECT MAX(at) FROM messages WHERE chat=? AND role='owner'", (cid,)).fetchone()
            if row and row[0] and now - float(row[0]) <= self.OWNER_ACTIVE_SECONDS:
                return max(self.batch_seconds, self.OWNER_GRACE_SECONDS)
        except Exception:
            pass
        return self.batch_seconds

    def manual_pause_blocks(self, cid, now):
        c=self.chat(cid)
        return bool(c and float(c['manual_pause_until'] or 0)>float(now))

    def release_unsent(self, did):
        """Drop a reserved send that has not been handed to Telegram."""
        with self.transaction():
            d=self.db.execute('SELECT * FROM drafts WHERE id=?',(did,)).fetchone()
            if not d or d['state']!='sending':
                return False
            c=self.chat(d['chat'])
            answered=int(c['owner_answered_mid'] or 0) if c else 0
            self.db.execute("UPDATE drafts SET state='stale' WHERE id=?",(did,))
            if d['mid']>answered:
                self.db.execute("""UPDATE messages SET state='queued'
                    WHERE chat=? AND mid=? AND role='client'""",(d['chat'],d['mid']))
            return True

    def delete_messages(self, connection, uid, mids):
        with self.transaction():
            row=self.db.execute('SELECT id FROM chats WHERE connection=? AND uid=?',(connection,uid)).fetchone()
            if not row:
                return
            cid=row[0]
            c=self.chat(cid)
            pending=self.db.execute('SELECT state FROM messages WHERE chat=? AND mid=?',
                                    (cid,c['latest'])).fetchone()
            for mid in mids:
                self.db.execute('DELETE FROM messages WHERE chat=? AND mid=?',(cid,mid))
            self.db.execute('UPDATE chats SET revision=revision+1 WHERE id=?',(cid,))
            self.db.execute("UPDATE messages SET state='stale' WHERE chat=? AND state IN ('queued','working')",(cid,))
            self.db.execute("UPDATE drafts SET state='stale' WHERE chat=? AND state='ready'",(cid,))

            if pending and pending['state'] in ('queued','working') and self.effective_mode(cid)!='off':
                latest=self.db.execute("SELECT mid FROM messages WHERE chat=? AND role='client' AND mid>=? ORDER BY mid DESC LIMIT 1",
                                       (cid,c['batch_first'])).fetchone()
                if latest:
                    self.db.execute('UPDATE chats SET latest=? WHERE id=?',(latest[0],cid))
                    self.db.execute("UPDATE messages SET state='queued' WHERE chat=? AND mid=?",(cid,latest[0]))
                    if pending['state']=='working':
                        self.db.execute('UPDATE chats SET batch_start=?,batch_due=? WHERE id=?',
                                        (time.time(),time.time()+self.batch_seconds,cid))

    def claim(self, now, excluded_chats=()):
        if self.get('mode') not in ('draft','auto'):
            return None
        with self.transaction():
            excluded=tuple(set(excluded_chats))
            exclusion=(' AND c.id NOT IN ('+','.join('?' for _ in excluded)+')') if excluded else ''
            row=self.db.execute('''SELECT m.*,c.uid,c.connection,c.revision FROM messages m
                JOIN chats c ON c.id=m.chat JOIN connections b ON b.id=c.connection
                WHERE m.state='queued' AND COALESCE(c.waiting_owner,0)=0 AND c.mode IN ('draft','auto') AND b.enabled=1 AND b.can_reply=1
                AND NOT EXISTS (SELECT 1 FROM drafts d WHERE d.chat=c.id AND d.state='sending')
                AND COALESCE(c.manual_pause_until,0)<=?
                AND m.mid>COALESCE(c.owner_answered_mid,0)
                AND m.mid=c.latest AND c.batch_due<=?'''+exclusion+' ORDER BY m.at,m.chat LIMIT 1',
                (now,now,*excluded)).fetchone()
            if row:
                self.db.execute("UPDATE messages SET state='working' WHERE chat=? AND mid=?",(row['chat'],row['mid']))
                return dict(row, global_revision=int(self.get('revision')))

    def prepare_now(self,cid,now):
        """Expedite only an existing queued batch; never revive completed work."""
        with self.transaction():
            c=self.chat(cid)
            if not c or self.effective_mode(cid)=='off':return False
            if float(c['manual_pause_until'] or 0)>now:return False
            if int(c['latest'] or 0)<=int(c['owner_answered_mid'] or 0):return False
            b=self.db.execute('SELECT * FROM connections WHERE id=?',(c['connection'],)).fetchone()
            if not b or not b['enabled'] or not b['can_reply']:return False
            pending=self.db.execute("SELECT 1 FROM messages WHERE chat=? AND mid=? AND state='queued'",
                                    (cid,c['latest'])).fetchone()
            if not pending:return False
            self.db.execute('UPDATE chats SET batch_due=MIN(batch_due,?) WHERE id=?',(now,cid))
            return True

    def still_current(self, job):
        c=self.chat(job['chat'])
        if not c:
            return False
        b=self.db.execute('SELECT * FROM connections WHERE id=?',(c['connection'],)).fetchone()
        return (self.effective_mode(job['chat'])!='off' and b and b['enabled'] and b['can_reply']
                and c['revision']==job['revision'] and c['latest']==job['mid']
                and int(self.get('revision'))==job['global_revision'])

    def finish(self, job, reply, summary, handoff, evidence=None):
        with self.transaction():
            if not self.still_current(job):
                return None
            pending=self.db.execute('SELECT state FROM messages WHERE chat=? AND mid=?',
                                    (job['chat'],job['mid'])).fetchone()
            if not pending or pending['state']!='working':
                return None
            cur=self.db.execute('''INSERT INTO drafts(chat,mid,revision,global_revision,text,summary,handoff,created)
                VALUES (?,?,?,?,?,?,?,?)''',(job['chat'],job['mid'],job['revision'],job['global_revision'],reply,summary,int(handoff),time.time()))
            self.db.execute("UPDATE messages SET state='done' WHERE chat=? AND mid=?",(job['chat'],job['mid']))
            self.db.execute('INSERT INTO draft_evidence VALUES (?,?)',
                            (cur.lastrowid,json.dumps(evidence or {'status':'not_requested','sources':[]})))
            return cur.lastrowid

    def evidence(self,did):
        row=self.db.execute('SELECT data FROM draft_evidence WHERE draft=?',(did,)).fetchone()
        return json.loads(row[0]) if row else {'status':'not_recorded','sources':[]}

    def calls_today(self, day=None):
        import datetime as dt
        day = day or dt.datetime.now(dt.timezone.utc).date().isoformat()
        row = self.db.execute('SELECT calls FROM quota WHERE day=?', (day,)).fetchone()
        return int(row[0]) if row else 0

    def reserve_call(self, day, limit):
        with self.transaction():
            self.db.execute('INSERT OR IGNORE INTO quota(day) VALUES (?)',(day,))
            count=self.db.execute('SELECT calls FROM quota WHERE day=?',(day,)).fetchone()[0]
            if count>=limit:
                return False
            self.db.execute('UPDATE quota SET calls=calls+1 WHERE day=?',(day,))
            return True

    def send_block_reason(self, did, now):
        """Explain current send guards without exposing customer content or secrets."""
        d=self.db.execute('SELECT * FROM drafts WHERE id=?',(did,)).fetchone()
        if not d:return 'черновик не найден или удалён по сроку хранения'
        c=self.chat(d['chat'])
        if not c:return 'чат не найден'
        if c['latest']!=d['mid']:return 'поступило новое или изменённое сообщение клиента; этот черновик относится к предыдущему обращению'
        if d['state'] not in ('ready','stale'):
            states={'sent':'черновик уже отправлен; повторная отправка заблокирована',
                    'sending':'отправка этого черновика уже выполняется',
                    'uncertain':'результат прошлой отправки неизвестен; сначала проверьте личку',
                    'stale':'черновик отменён после изменения сообщений или режима работы'}
            return states.get(d['state'],'черновик не находится в состоянии готовности к отправке')
        if self.get('mode') not in ('draft','auto'):return 'помощник остановлен глобально'
        if c['mode'] not in ('draft','auto'):return 'помощник в этом чате на паузе'
        b=self.db.execute('SELECT * FROM connections WHERE id=?',(c['connection'],)).fetchone()
        if not b or not b['enabled']:return 'подключение Telegram Business отсутствует или отключено'
        if not b['can_reply']:return 'Telegram Business не предоставляет право ответа в этом чате'
        if d['state']=='stale':return 'черновик отменён после изменения сообщений или режима работы'
        if c['revision']!=d['revision'] or int(self.get('revision'))!=d['global_revision']:
            return 'после подготовки черновика изменился режим работы; подготовьте новый ответ'
        if float(c['manual_pause_until'] or 0)>now:
            return 'в чате пауза после ручного ответа владельца'
        if self.db.execute("SELECT 1 FROM drafts WHERE chat=? AND state='sending' LIMIT 1",(d['chat'],)).fetchone():
            return 'в этом чате уже отправляется другой ответ'
        if not 0<=now-c['inbound']<86340:return 'истекло допустимое окно ответа Telegram либо время последнего обращения некорректно'
        if not 0<=now-d['created']<86340:return 'черновику больше суток — подготовьте свежий ответ'
        return 'первопричина отказа не установлена; требуется проверка состояния отправки'

    def reserve_send(self, did, now):
        with self.transaction():
            d=self.db.execute('SELECT * FROM drafts WHERE id=?',(did,)).fetchone()
            if not d or d['state']!='ready' or not self.still_current(d):
                return None
            if self.db.execute("SELECT 1 FROM drafts WHERE chat=? AND state='sending' LIMIT 1",(d['chat'],)).fetchone():
                return None
            c=self.chat(d['chat'])
            b=self.db.execute('SELECT * FROM connections WHERE id=?',(c['connection'],)).fetchone()
            if not b['can_reply'] or not 0<=now-c['inbound']<86340 or not 0<=now-d['created']<86340:
                return None  # owner 17.11.2026: a current draft can be sent by hand within Telegram's day
            if float(c['manual_pause_until'] or 0)>now:
                return None
            self.db.execute("UPDATE drafts SET state='sending' WHERE id=?",(did,))
            return dict(d, connection=c['connection'], uid=c['uid'])

    OWNER_WINDOW = 12 * 3600

    def reserve_owner_send(self, did, now):
        """Owner 19.11.2026: a draft the owner sends or corrects by hand stays usable for 12 hours.

        The owner is looking at the card, so a newer client message, a mode change or a
        manual pause do not cancel his decision. Still enforced: the chat and Telegram
        Business connection with reply rights, Telegram's 24-hour reply window, one send
        at a time, no double sending.
        """
        with self.transaction():
            d=self.db.execute('SELECT * FROM drafts WHERE id=?',(did,)).fetchone()
            if not d or d['state'] not in ('ready','stale'):
                return None
            c=self.chat(d['chat'])
            if not c:
                return None
            b=self.db.execute('SELECT * FROM connections WHERE id=?',(c['connection'],)).fetchone()
            if not b or not b['enabled'] or not b['can_reply']:
                return None
            if not 0<=now-c['inbound']<86340 or not 0<=now-d['created']<self.OWNER_WINDOW:
                return None
            if self.db.execute("SELECT 1 FROM drafts WHERE chat=? AND state='sending' LIMIT 1",(d['chat'],)).fetchone():
                return None
            self.db.execute("UPDATE drafts SET state='sending' WHERE id=?",(did,))
            return dict(d, connection=c['connection'], uid=c['uid'])

    def owner_send_block_reason(self, did, now):
        d=self.db.execute('SELECT * FROM drafts WHERE id=?',(did,)).fetchone()
        if not d:return 'черновик не найден'
        if d['state']=='sent':return 'черновик уже отправлен'
        if d['state']=='sending':return 'отправка уже выполняется'
        if d['state']=='uncertain':return 'результат прошлой отправки неизвестен; проверьте личку'
        c=self.chat(d['chat'])
        b=self.db.execute('SELECT * FROM connections WHERE id=?',(c['connection'],)).fetchone() if c else None
        if not b or not b['enabled'] or not b['can_reply']:return 'подключение Telegram Business отключено или без права ответа'
        if not 0<=now-c['inbound']<86340:return 'прошло больше суток с последнего сообщения клиента — Telegram не даёт ответить через бота'
        if not 0<=now-d['created']<self.OWNER_WINDOW:return 'черновику больше 12 часов — нажмите «Переписать»'
        return 'в этом чате уже отправляется другой ответ'

    def auto_send_block_reason(self,did,now):
        """Return a safe exact reason, or None if AUTO dispatch may be reserved.

        This is scheduling/state validation only. The service must independently
        authorize the test recipient and content immediately before reservation.
        """
        d=self.db.execute('SELECT * FROM drafts WHERE id=?',(did,)).fetchone()
        if not d:return 'черновик не найден или удалён по сроку хранения'
        c=self.chat(d['chat'])
        if not c:return 'чат не найден'
        if self.get('mode')!='auto':return 'автоответы не разрешены глобальным режимом'
        # Owner 24.11.2026: «AUTO для всех» keeps chats at 'draft'; the effective mode decides, as everywhere else.
        if self.effective_mode(d['chat'])!='auto':return 'автоответы не разрешены в этом чате'
        if d['state']!='ready':
            states={'sent':'ответ уже отправлен; автоматический повтор запрещён',
                    'sending':'отправка ответа уже выполняется',
                    'uncertain':'результат прошлой отправки неизвестен; автоматический повтор запрещён',
                    'stale':'ответ отменён после изменения обращения или режима'}
            return states.get(d['state'],'ответ не находится в состоянии готовности')
        if c['latest']!=d['mid']:return 'получено более новое сообщение клиента'
        if c['revision']!=d['revision'] or int(self.get('revision'))!=d['global_revision']:
            return 'после подготовки ответа изменилось обращение или режим работы'
        if float(c['manual_pause_until'] or 0)>now:
            return 'в чате пауза после ручного ответа владельца'
        b=self.db.execute('SELECT * FROM connections WHERE id=?',(c['connection'],)).fetchone()
        if not b or not b['enabled']:return 'подключение Telegram Business отсутствует или отключено'
        if not b['can_reply']:return 'Telegram Business не предоставляет право ответа'
        if d['handoff']:return 'ответ требует проверки или действия владельца'
        if self.db.execute("SELECT 1 FROM drafts WHERE chat=? AND state='sending' LIMIT 1",(d['chat'],)).fetchone():
            return 'в этом чате уже отправляется другой ответ'
        if not 0<=now-c['inbound']<86340:return 'истекло окно ответа Telegram либо время обращения некорректно'
        if not 0<=now-d['created']<=120:return 'ответ старше 120 секунд либо время создания некорректно'
        return None

    def reserve_auto_send(self,did,now):
        """Atomically consume a ready answer once; never recover it for replay."""
        with self.transaction():
            if self.auto_send_block_reason(did,now) is not None:return None
            c=self.chat(self.db.execute('SELECT chat FROM drafts WHERE id=?',(did,)).fetchone()['chat'])
            if c and float(c['manual_pause_until'] or 0)>now:return None
            d=self.db.execute('SELECT * FROM drafts WHERE id=?',(did,)).fetchone()
            c=self.chat(d['chat'])
            self.db.execute("UPDATE drafts SET state='sending' WHERE id=?",(did,))
            return dict(d,connection=c['connection'],uid=c['uid'])

    def pause_auto_for_review(self,did,now):
        """Check that an answer can be flagged for review without changing modes.

        Legacy method name retained for callers. No stale work is revived.
        """
        with self.transaction():
            d=self.db.execute('SELECT * FROM drafts WHERE id=?',(did,)).fetchone()
            if not d or d['state']!='ready' or not self.still_current(d):return False
            c=self.chat(d['chat'])
            if self.effective_mode(d['chat'])!='auto':return False
            return True

    def auto_notice(self,did,kind):
        """Create one deterministic notice per rejected answer, without changing modes."""
        from .auto_notice import text_for
        text=text_for(kind)
        with self.transaction():
            if self.db.execute('SELECT 1 FROM auto_notices WHERE original=? OR draft=?',(did,did)).fetchone():return None
            d=self.db.execute('SELECT * FROM drafts WHERE id=?',(did,)).fetchone()
            if not d or d['state']!='ready' or not self.still_current(d):return None
            if self.effective_mode(d['chat'])!='auto' or self.chat(d['chat'])['waiting_owner']:return None
            previous=self.db.execute("SELECT role,text FROM messages WHERE chat=? AND role IN ('owner','assistant') ORDER BY mid DESC LIMIT 1",(d['chat'],)).fetchone()
            if previous and previous['role']=='assistant' and previous['text'].endswith(text):
                return None
            cur=self.db.execute('''INSERT INTO drafts(chat,mid,revision,global_revision,text,summary,handoff,created)
                VALUES (?,?,?,?,?,?,0,?)''',(d['chat'],d['mid'],d['revision'],d['global_revision'],text,
                'Служебный ответ клиенту; исходный черновик и причина сохранены владельцу.',time.time()))
            nid=cur.lastrowid
            self.db.execute('INSERT INTO draft_evidence VALUES (?,?)',(nid,json.dumps({'status':'clarification','sources':[]})))
            self.db.execute('INSERT INTO auto_notices VALUES (?,?,?)',(did,nid,kind))
            return nid

    def recover(self):
        # A process crash during a paid request or send is NOT safe to replay.
        self.db.execute("UPDATE messages SET state='failed' WHERE state='working'")
        self.db.execute("UPDATE drafts SET state='uncertain' WHERE state='sending'")
        # Unknown sends are never replayed; the owner's selected mode persists.

    def history(self, cid):
        # Recent context is bounded in both turns and characters, per chat.
        # Preserve newest messages first; never silently splice unrelated chats.
        rows=self.db.execute('SELECT role,text FROM messages WHERE chat=? ORDER BY mid DESC LIMIT ?',
                             (cid,HISTORY_MESSAGES)).fetchall()
        chosen=[];remaining=HISTORY_CHARACTERS
        for row in rows:
            text=row['text'] or ''
            if len(text)>remaining:
                if not chosen:
                    text=HISTORY_TRUNCATED+text[-(remaining-len(HISTORY_TRUNCATED)):]
                    chosen.append({'role':row['role'],'text':text})
                break
            chosen.append({'role':row['role'],'text':text})
            remaining-=len(text)
            if remaining<=0:
                break
        return list(reversed(chosen))

    def cleanup(self, before):
        with self.transaction():
            self.db.execute('DELETE FROM messages WHERE at<?',(before,))
            self.db.execute('DELETE FROM drafts WHERE created<?',(before,))
            self.db.execute('DELETE FROM draft_evidence WHERE draft NOT IN (SELECT id FROM drafts)')
            self.db.execute('DELETE FROM auto_notices WHERE original NOT IN (SELECT id FROM drafts) OR draft NOT IN (SELECT id FROM drafts)')
            if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='plural_context_refs'").fetchone():
                self.db.execute("DELETE FROM plural_context_refs WHERE NOT EXISTS (SELECT 1 FROM messages WHERE messages.chat=plural_context_refs.chat AND messages.mid=plural_context_refs.mid AND role='client')")
            if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_context_refs'").fetchone():
                self.db.execute("DELETE FROM session_context_refs WHERE NOT EXISTS (SELECT 1 FROM messages WHERE messages.chat=session_context_refs.chat AND messages.mid=session_context_refs.mid AND role='client')")
