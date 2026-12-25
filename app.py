"""Forwardmer: Mini App для сотрудников, накладная для покупателя, админка.
Статусы обновляются администратором с подтверждением скриншотом из СДЭК.
Python 3.10+, библиотеки не нужны."""
import base64, hashlib, hmac, html, json, os, re, secrets, smtplib, sqlite3, sys, threading, time
import urllib.error, urllib.parse, urllib.request
from datetime import datetime
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email import encoders
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
TRACK_URL = 'https://www.cdek.ru/ru/tracking?order_id='
PAY = {'cod': 'Наложенный платёж', 'pre': 'Предоплата'}

STATUSES = [
    ('created', 'Создан'),
    ('processing', 'Собирается'),
    ('sent', 'Передан в СДЭК'),
    ('transit', 'В пути'),
    ('arrived', 'Прибыл в город'),
    ('ready', 'Готов к выдаче'),
    ('delivered', 'Доставлен'),
    ('returned', 'Возвращён'),
    ('lost', 'Утерян'),
]
STATUS_NAMES = dict(STATUSES)
STATUS_CODES = [s[0] for s in STATUSES]

SELLER_FIELDS = [
    ('seller_name', 'Название магазина', 'SELLER_NAME'),
    ('seller_legal', 'Юрлицо (ООО/ИП)', 'SELLER_LEGAL'),
    ('seller_inn', 'ИНН', 'SELLER_INN'),
    ('seller_contact', 'Телефон или email', 'SELLER_CONTACT'),
]


def load_config(path):
    cfg = {}
    if os.path.exists(path):
        for line in open(path, encoding='utf-8'):
            if '=' in line and not line.lstrip().startswith('#'):
                k, v = line.split('=', 1)
                cfg[k.strip()] = v.strip()
    for k in ('SELLER_NAME', 'SELLER_LEGAL', 'SELLER_INN', 'SELLER_CONTACT',
              'BOT_TOKEN', 'ADMIN_PASSWORD', 'ADMIN_TG_ID',
              'GMAIL_USER', 'GMAIL_APP_PASSWORD',
              'PUBLIC_URL', 'PORT'):
        if k in os.environ:
            cfg[k] = os.environ[k]
    cfg.setdefault('PUBLIC_URL', 'http://localhost:8080')
    cfg.setdefault('PORT', '8080')
    return cfg


def check_config(c):
    bad = []
    if len(c.get('ADMIN_PASSWORD', '')) < 10:
        bad.append('ADMIN_PASSWORD: пароль не короче 10 символов')
    return bad


# ---------- база ----------
class DB:
    def __init__(self, path):
        self.c = sqlite3.connect(path, check_same_thread=False)
        self.c.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self.c.executescript('''
        CREATE TABLE IF NOT EXISTS staff(id INTEGER PRIMARY KEY, name TEXT NOT NULL, code TEXT UNIQUE, tg INTEGER UNIQUE, active INTEGER NOT NULL DEFAULT 1);
        CREATE TABLE IF NOT EXISTS orders(
            num TEXT PRIMARY KEY, staff INTEGER NOT NULL, created REAL NOT NULL,
            src TEXT, dst TEXT, dims TEXT, weight REAL,
            sender TEXT, recipient TEXT, items TEXT, pay TEXT,
            track TEXT, client_email TEXT, status TEXT NOT NULL DEFAULT 'created'
        );
        CREATE TABLE IF NOT EXISTS status_log(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_num TEXT NOT NULL, status TEXT NOT NULL,
            screenshot TEXT, reason TEXT, changed_by TEXT, changed_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS photos(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_num TEXT NOT NULL, data TEXT NOT NULL,
            name TEXT, uploaded_by TEXT, uploaded_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS log(at REAL, who TEXT, what TEXT);
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, val TEXT NOT NULL);''')
        for col, default in [('status', "'created'"), ('client_email', 'NULL')]:
            try:
                self.c.execute(f'SELECT {col} FROM orders LIMIT 0')
            except sqlite3.OperationalError:
                self.c.execute(f'ALTER TABLE orders ADD COLUMN {col} TEXT DEFAULT {default}')
        try:
            self.c.execute('SELECT reason FROM status_log LIMIT 0')
        except sqlite3.OperationalError:
            self.c.execute('ALTER TABLE status_log ADD COLUMN reason TEXT')
        self.c.commit()

    def q(self, sql, *a):
        with self.lock, self.c:
            return self.c.execute(sql, a).fetchall()

    def one(self, sql, *a):
        r = self.q(sql, *a)
        return r[0] if r else None

    def setting(self, key, default=''):
        r = self.one('SELECT val FROM settings WHERE key=?', key)
        return r['val'] if r else default

    def set_setting(self, key, val):
        self.q('INSERT OR REPLACE INTO settings(key,val) VALUES(?,?)', key, val)


# ---------- helpers ----------
def http_json(url, data=None, headers=None, timeout=20):
    req = urllib.request.Request(url, data=data, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


STEPS = [('src', 'Откуда? Город отправки.'), ('dst', 'Куда? Город получателя.'),
         ('dims', 'Размеры (см): длина ширина высота. Пример: 30 20 15'), ('weight', 'Вес (кг). Пример: 1,5'),
         ('sender', 'Отправитель: имя или название.'), ('recipient', 'Получатель: имя и фамилия.'),
         ('items', 'Товары — каждый с новой строки: название, количество, цена.\nПример:\nКроссовки, 1, 4990'),
         ('pay', 'Способ оплаты?'), ('client_email', 'Email клиента (или /skip).')]


def parse(field, t):
    t = t.strip()
    if field in ('dims', 'weight'):
        n = [float(x.replace(',', '.')) for x in re.findall(r'\d+(?:[.,]\d+)?', t)]
        if field == 'dims':
            if len(n) != 3 or not all(0 < x <= 300 for x in n):
                raise ValueError('Нужны три числа до 300. Пример: 30 20 15')
            return ' × '.join(f'{x:g}'.replace('.', ',') for x in n) + ' см'
        if len(n) != 1 or not 0 < n[0] <= 200:
            raise ValueError('Одно число до 200 кг. Пример: 1,5')
        return n[0]
    if field == 'items':
        out = []
        for line in filter(str.strip, t.splitlines()):
            m = re.fullmatch(r'\s*(.+?)\s*[,;]\s*(\d{1,4})\s*[,;]\s*([\d ]+(?:[.,]\d{1,2})?)\s*(?:₽|р|руб)?\.?\s*', line)
            if not m or int(m[2]) < 1:
                raise ValueError(f'Не понял строку «{line.strip()[:60]}». Формат: название, количество, цена')
            out.append([m[1][:120], int(m[2]), float(m[3].replace(' ', '').replace(',', '.'))])
        if not 0 < len(out) <= 30:
            raise ValueError('Нужно от 1 до 30 товаров.')
        return out
    if field == 'pay':
        if t not in PAY:
            raise ValueError('Выберите способ оплаты кнопкой.')
        return t
    if field == 'client_email':
        if t == '/skip' or not t:
            return ''
        if not re.fullmatch(r'[^@\s]{1,64}@[^@\s]+\.[^@\s]+', t):
            raise ValueError('Некорректный email. Введите заново или /skip.')
        return t
    if not 2 <= len(t) <= 100:
        raise ValueError('Нужно от 2 до 100 символов.')
    return t


def total(items):
    return sum(q * p for _, q, p in items)


def rub(x):
    s = f'{x:,.2f}'.replace(',', ' ').replace('.', ',')
    return (s[:-3] if s.endswith(',00') else s) + ' ₽'


E = lambda s: html.escape(str(s))


def when_ts(ts):
    return datetime.fromtimestamp(ts).strftime('%d.%m.%Y %H:%M')


def mask(name):
    a = name.split()
    return ' '.join([a[0]] + [x[0] + '.' for x in a[1:]])


# ---------- Mini App auth ----------
def validate_webapp(init_data, bot_token):
    params = dict(urllib.parse.parse_qsl(init_data, keep_blank_values=True))
    received_hash = params.pop('hash', '')
    if not received_hash:
        return None
    try:
        if time.time() - int(params.get('auth_date', '0')) > 86400:
            return None
    except ValueError:
        return None
    data_check = '\n'.join(f'{k}={v}' for k, v in sorted(params.items()))
    secret = hmac.new(b'WebAppData', bot_token.encode(), 'sha256').digest()
    computed = hmac.new(secret, data_check.encode(), 'sha256').hexdigest()
    if not hmac.compare_digest(computed, received_hash):
        return None
    user = json.loads(params.get('user', '{}'))
    return user if user.get('id') else None


# ---------- приложение ----------
class App:
    def __init__(self, cfg, db_path):
        self.cfg, self.db = cfg, DB(db_path)
        self.sessions, self.hits, self.chats, self.botname = {}, {}, {}, ''
        self.webapp_sessions = {}

    def log(self, who, what):
        self.db.q('INSERT INTO log VALUES(?,?,?)', time.time(), who, what)

    def service_name(self):
        return self.db.setting('service_name') or self.cfg.get('SELLER_NAME', 'Магазин')

    def is_admin_tg(self, tg_id):
        admin = self.cfg.get('ADMIN_TG_ID', '')
        return admin.isdigit() and int(admin) == tg_id

    def create(self, staff_id, staff_name, d):
        while True:
            num = str(secrets.randbelow(9 * 10**9) + 10**9)
            if not self.db.one('SELECT 1 FROM orders WHERE num=?', num):
                break
        self.db.q('INSERT INTO orders(num,staff,created,src,dst,dims,weight,sender,recipient,items,pay,client_email,status) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                  num, staff_id, time.time(), d['src'], d['dst'], d['dims'], d['weight'],
                  d['sender'], d['recipient'], json.dumps(d['items'], ensure_ascii=False), d['pay'], d.get('client_email', ''), 'created')
        self.log(staff_name, 'создал заказ ' + num)
        self.db.q('INSERT INTO status_log(order_num,status,changed_by,changed_at) VALUES(?,?,?,?)',
                  num, 'created', staff_name, time.time())
        return num

    def attach_track(self, num, track, who):
        o = self.db.one('SELECT * FROM orders WHERE num=?', num)
        if not o:
            raise ValueError('Заказ не найден.')
        if o['track']:
            raise ValueError('У заказа уже есть трек ' + o['track'])
        if not re.fullmatch(r'\d{5,30}', track):
            raise ValueError('Трек-номер: от 5 до 30 цифр.')
        if self.db.one('SELECT 1 FROM orders WHERE track=?', track):
            raise ValueError('Этот трек уже привязан к другому заказу.')
        self.db.q('UPDATE orders SET track=? WHERE num=?', track, num)
        self.log(who, f'привязал трек {track} к заказу {num}')

    def set_status(self, num, status, screenshot_b64, who, reason=''):
        if status not in STATUS_NAMES:
            raise ValueError('Неизвестный статус.')
        o = self.db.one('SELECT * FROM orders WHERE num=?', num)
        if not o:
            raise ValueError('Заказ не найден.')
        cur_idx = STATUS_CODES.index(o['status']) if o['status'] in STATUS_CODES else 0
        new_idx = STATUS_CODES.index(status)
        if new_idx <= cur_idx and status not in ('returned', 'lost'):
            raise ValueError(f'Нельзя вернуть статус назад. Текущий: {STATUS_NAMES.get(o["status"], o["status"])}')
        if not screenshot_b64 and status not in ('created', 'processing'):
            raise ValueError('Для этого статуса нужен скриншот подтверждения из СДЭК.')
        if status == 'lost' and not reason.strip():
            raise ValueError('Для статуса «Утерян» укажите причину.')
        self.db.q('UPDATE orders SET status=? WHERE num=?', status, num)
        self.db.q('INSERT INTO status_log(order_num,status,screenshot,reason,changed_by,changed_at) VALUES(?,?,?,?,?,?)',
                  num, status, screenshot_b64 or None, reason.strip()[:500] or None, who, time.time())
        self.log(who, f'статус {num} → {STATUS_NAMES[status]}')

    def add_photo(self, num, data_b64, name, who):
        if not self.db.one('SELECT 1 FROM orders WHERE num=?', num):
            raise ValueError('Заказ не найден.')
        if len(data_b64) > 10_000_000:
            raise ValueError('Фото слишком большое (макс. 7 МБ).')
        self.db.q('INSERT INTO photos(order_num,data,name,uploaded_by,uploaded_at) VALUES(?,?,?,?,?)',
                  num, data_b64, name or 'photo.jpg', who, time.time())
        self.log(who, f'добавил фото к заказу {num}')

    def send_client_email(self, num, who):
        o = self.db.one('SELECT * FROM orders WHERE num=?', num)
        if not o:
            raise ValueError('Заказ не найден.')
        email_to = o['client_email']
        if not email_to or not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', email_to):
            raise ValueError('Email клиента не указан или некорректен.')
        gmail_user = self.db.setting('gmail_user') or self.cfg.get('GMAIL_USER')
        gmail_pass = self.db.setting('gmail_password') or self.cfg.get('GMAIL_APP_PASSWORD')
        if not gmail_user or not gmail_pass:
            raise ValueError('Gmail не настроен. Настройте почту в админке бота.')
        sname = self.service_name()
        public = self.cfg.get('PUBLIC_URL', '')
        items = json.loads(o['items'])
        items_html = ''.join(f'<tr><td style="padding:8px;border-bottom:1px solid #eee">{E(i[0])}</td><td style="padding:8px;border-bottom:1px solid #eee;text-align:center">{i[1]}</td><td style="padding:8px;border-bottom:1px solid #eee;text-align:right">{rub(i[2])}</td></tr>' for i in items)
        track_html = f'<p>Трек-номер СДЭК: <a href="{TRACK_URL}{E(o["track"])}">{E(o["track"])}</a></p><p style="color:#888;font-size:13px">Нажмите, чтобы проверить статус на сайте СДЭК</p>' if o['track'] else ''
        body = f'''<div style="font-family:Arial,sans-serif;max-width:600px;margin:auto;padding:20px">
<h2 style="color:#24326b">{E(sname)}</h2>
<p>Здравствуйте!</p>
<p>Информация по заказу <b>№ {E(o["num"])}</b>:</p>
<p>{E(o["src"])} → {E(o["dst"])}</p>
<table style="width:100%;border-collapse:collapse;margin:16px 0"><tr style="background:#f5f5f5"><th style="padding:8px;text-align:left">Товар</th><th style="padding:8px;text-align:center">Кол-во</th><th style="padding:8px;text-align:right">Цена</th></tr>{items_html}</table>
<p><b>Итого: {rub(total(items))}</b></p>
{track_html}
<p><a href="{E(public)}/n/{E(o["num"])}" style="display:inline-block;padding:12px 24px;background:#24326b;color:#fff;text-decoration:none;border-radius:6px">Посмотреть накладную</a></p>
<p style="color:#888;font-size:13px">Перевозит СДЭК. На нашем сайте нет оплаты — не вводите данные карты по ссылкам из сообщений.</p></div>'''
        msg = MIMEMultipart()
        msg['From'] = gmail_user
        msg['To'] = email_to
        msg['Subject'] = f'Заказ № {o["num"]} — {sname}'
        msg.attach(MIMEText(body, 'html', 'utf-8'))
        for photo in self.db.q('SELECT * FROM photos WHERE order_num=?', num):
            try:
                raw = photo['data']
                if ',' in raw:
                    raw = raw.split(',', 1)[1]
                file_data = base64.b64decode(raw)
                part = MIMEBase('image', 'jpeg')
                part.set_payload(file_data)
                encoders.encode_base64(part)
                part.add_header('Content-Disposition', f'attachment; filename="{photo["name"]}"')
                msg.attach(part)
            except Exception:
                pass
        try:
            with smtplib.SMTP_SSL('smtp.gmail.com', 465, timeout=30) as s:
                s.login(gmail_user, gmail_pass)
                s.send_message(msg)
        except Exception as e:
            raise ValueError(f'Не удалось отправить: {type(e).__name__}')
        self.log(who, f'письмо клиенту по заказу {num}')

    def order_json(self, o):
        db, c = self.db, self.cfg
        items = json.loads(o['items'])
        history = db.q('SELECT * FROM status_log WHERE order_num=? ORDER BY changed_at ASC', o['num'])
        statuses = [{'name': STATUS_NAMES.get(h['status'], h['status']), 'at': datetime.fromtimestamp(h['changed_at']).isoformat(), 'city': '', 'reason': h.get('reason') or ''} for h in history]
        photos = [{'id': p['id'], 'name': p['name'], 'at': when_ts(p['uploaded_at'])} for p in db.q('SELECT id,name,uploaded_at FROM photos WHERE order_num=?', o['num'])]
        return {
            'num': o['num'], 'src': o['src'], 'dst': o['dst'],
            'sender': o['sender'], 'recipient': mask(o['recipient']),
            'dims': o['dims'], 'weight': o['weight'],
            'created': datetime.fromtimestamp(o['created']).strftime('%d.%m.%Y'),
            'pay': PAY.get(o['pay'], o['pay']), 'track': o['track'] or '',
            'client_email': o['client_email'] or '',
            'status': o['status'] or 'created', 'status_name': STATUS_NAMES.get(o['status'], 'Создан'),
            'items': [{'name': i[0], 'qty': i[1], 'price': i[2]} for i in items],
            'total': total(items), 'statuses': statuses, 'photos': photos,
            'seller': {
                'name': db.setting('seller_legal') or c.get('SELLER_LEGAL') or db.setting('seller_name') or c.get('SELLER_NAME', ''),
                'inn': db.setting('seller_inn') or c.get('SELLER_INN', ''),
                'contact': db.setting('seller_contact') or c.get('SELLER_CONTACT', ''),
            },
            'service': self.service_name(), 'test': False,
        }

    def limited(self, ip, n=20):
        now = time.time()
        if len(self.hits) > 5000:
            self.hits.clear()
        h = self.hits[ip] = [t for t in self.hits.get(ip, []) if now - t < 60] + [now]
        return len(h) > n


# ---------- бот ----------
HELP = 'Нажмите кнопку ниже, чтобы открыть панель сотрудника.\n\nТакже доступны текстовые команды:\n/new — новый заказ\n/track — привязать трек\n/list — мои заказы\n/cancel — отменить'


class Bot:
    def __init__(self, app):
        self.app, self.url = app, f'https://api.telegram.org/bot{app.cfg["BOT_TOKEN"]}/'

    def call(self, method, **p):
        return http_json(self.url + method, json.dumps(p).encode(), {'Content-Type': 'application/json'}, 65)['result']

    def send(self, chat, text, keys=None, webapp=False):
        p = {'chat_id': chat, 'text': text}
        if webapp:
            url = self.app.cfg.get('PUBLIC_URL', '') + '/webapp'
            p['reply_markup'] = {'inline_keyboard': [[{'text': '📦 Открыть панель', 'web_app': {'url': url}}]]}
        elif keys:
            p['reply_markup'] = {'inline_keyboard': [[{'text': t, 'callback_data': d}] for t, d in keys]}
        self.call('sendMessage', **p)

    def ask(self, chat, st):
        f, text = STEPS[st['i']]
        if f == 'pay':
            self.send(chat, text, [('Наложенный платёж', 'cod'), ('Предоплата', 'pre')])
        else:
            self.send(chat, text)

    def handle(self, u):
        app, db = self.app, self.app.db
        cb = u.get('callback_query')
        m = cb['message'] if cb else u.get('message')
        if not m or m['chat']['type'] != 'private':
            return
        chat = m['chat']['id']
        text = cb['data'] if cb else m.get('text', '')
        if cb:
            self.call('answerCallbackQuery', callback_query_id=cb['id'])
        if text.startswith('/start ') and not db.one('SELECT 1 FROM staff WHERE tg=?', chat):
            s = db.one('SELECT * FROM staff WHERE code=? AND tg IS NULL AND active=1', text[7:].strip())
            if s:
                db.q('UPDATE staff SET tg=?,code=NULL WHERE id=?', chat, s['id'])
                app.log(s['name'], 'подключился к боту')
                return self.send(chat, f'{s["name"]}, доступ открыт!', webapp=True)
        s = db.one('SELECT * FROM staff WHERE tg=? AND active=1', chat)
        if not s:
            return self.send(chat, 'Бот только для сотрудников. Попросите у администратора ссылку.')
        st = app.chats.get(chat)
        if text == '/cancel':
            app.chats.pop(chat, None)
            return self.send(chat, 'Ввод отменён.', webapp=True)
        if text in ('/start', '/help', '/menu'):
            return self.send(chat, HELP, webapp=True)
        admin_id = int(app.cfg['ADMIN_TG_ID']) if app.cfg.get('ADMIN_TG_ID', '').isdigit() else None
        if text in ('/name', '/domain', '/seller') and chat != admin_id:
            return self.send(chat, 'Эта команда доступна только администратору.')
        if text == '/seller':
            cur = '\n'.join(f'  {label}: {db.setting(key) or app.cfg.get(env, "не задано")}' for key, label, env in SELLER_FIELDS)
            app.chats[chat] = {'seller_step': 0}
            key, label, env = SELLER_FIELDS[0]
            val = db.setting(key) or app.cfg.get(env, '')
            return self.send(chat, f'Данные продавца:\n{cur}\n\nВведите {label} (сейчас: {val or "не задано"}).\n/skip — оставить, /cancel — отменить.')
        if text == '/name':
            app.chats[chat] = {'rename': 1}
            return self.send(chat, 'Новое название сервиса (2–60 символов).')
        if text.startswith('/name ') and chat == admin_id:
            n = text[6:].strip()
            if 2 <= len(n) <= 60:
                db.set_setting('service_name', n)
                app.log(s['name'], 'сменил название на ' + n)
                return self.send(chat, f'Название: «{n}».', webapp=True)
            return self.send(chat, 'Нужно от 2 до 60 символов.')
        if text == '/domain':
            app.chats[chat] = {'domain': 1}
            return self.send(chat, 'Доменное имя, например: delivery.example.com')
        if text.startswith('/domain ') and chat == admin_id:
            d = text[8:].strip().lower()
            if re.fullmatch(r'[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+', d):
                db.set_setting('domain', d)
                app.log(s['name'], 'привязал домен ' + d)
                return self.send(chat, f'Домен «{d}» сохранён.\n\n1. CNAME {d} → ваш сервер\n2. PUBLIC_URL=https://{d}\n3. HTTPS (Caddy / nginx + Let\'s Encrypt)', webapp=True)
            return self.send(chat, 'Пример: delivery.example.com')
        if st and 'rename' in st:
            if chat != admin_id:
                app.chats.pop(chat, None)
                return self.send(chat, 'Только для администратора.')
            n = text.strip()
            if 2 <= len(n) <= 60:
                db.set_setting('service_name', n)
                app.log(s['name'], 'сменил название на ' + n)
                app.chats.pop(chat, None)
                return self.send(chat, f'Название: «{n}».', webapp=True)
            return self.send(chat, 'Нужно от 2 до 60 символов.')
        if st and 'domain' in st:
            if chat != admin_id:
                app.chats.pop(chat, None)
                return self.send(chat, 'Только для администратора.')
            d = text.strip().lower()
            if re.fullmatch(r'[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+', d):
                db.set_setting('domain', d)
                app.log(s['name'], 'привязал домен ' + d)
                app.chats.pop(chat, None)
                return self.send(chat, f'Домен «{d}» сохранён.', webapp=True)
            return self.send(chat, 'Пример: delivery.example.com')
        if st and 'seller_step' in st:
            if chat != admin_id:
                app.chats.pop(chat, None)
                return self.send(chat, 'Только для администратора.')
            step = st['seller_step']
            if text != '/skip':
                val = text.strip()
                if len(val) > 100:
                    return self.send(chat, 'Максимум 100 символов.')
                key, label, _ = SELLER_FIELDS[step]
                db.set_setting(key, val)
                app.log(s['name'], f'изменил {label} на {val}')
            step += 1
            if step >= len(SELLER_FIELDS):
                app.chats.pop(chat, None)
                cur = '\n'.join(f'  {label}: {db.setting(key) or app.cfg.get(env, "не задано")}' for key, label, env in SELLER_FIELDS)
                return self.send(chat, f'Сохранено.\n{cur}', webapp=True)
            st['seller_step'] = step
            key, label, env = SELLER_FIELDS[step]
            val = db.setting(key) or app.cfg.get(env, '')
            return self.send(chat, f'Введите {label} (сейчас: {val or "не задано"}).\n/skip — оставить, /cancel — отменить.')
        if text == '/new':
            st = app.chats[chat] = {'i': 0, 'd': {}}
            return self.ask(chat, st)
        if text == '/list':
            rows = db.q('SELECT * FROM orders WHERE staff=? ORDER BY created DESC LIMIT 10', s['id'])
            lines = [f'{o["num"]}: {o["src"]} → {o["dst"]}, {STATUS_NAMES.get(o["status"], "?")}' for o in rows]
            return self.send(chat, '\n'.join(lines) or 'Заказов нет.', webapp=True)
        if text == '/track':
            app.chats[chat] = {'track': 1}
            return self.send(chat, 'Номер заказа и трек через пробел. Пример: 1234567890 1101010101')
        if st and 'track' in st:
            a = text.split()
            if len(a) != 2:
                return self.send(chat, 'Нужно два числа через пробел: номер_заказа трек_сдэк')
            o = db.one('SELECT * FROM orders WHERE num=? AND staff=?', a[0], s['id'])
            if not o:
                return self.send(chat, 'Заказ не найден среди ваших.')
            try:
                app.attach_track(o['num'], re.sub(r'\D', '', a[1]), s['name'])
            except ValueError as e:
                return self.send(chat, str(e))
            app.chats.pop(chat, None)
            return self.send(chat, f'Трек привязан.\n{app.cfg["PUBLIC_URL"]}/n/{o["num"]}', webapp=True)
        if st and st.get('i') is not None and st['i'] < len(STEPS):
            f = STEPS[st['i']][0]
            try:
                st['d'][f] = parse(f, text)
            except ValueError as e:
                return self.send(chat, str(e))
            st['i'] += 1
            if st['i'] < len(STEPS):
                return self.ask(chat, st)
            d = st['d']
            items_text = '\n'.join(f'{n}, {q} шт., {rub(p)}' for n, q, p in d['items'])
            return self.send(chat, f'Проверьте:\n{d["src"]} → {d["dst"]}\n{d["dims"]}, {d["weight"]:g} кг\nОтпр: {d["sender"]}\nПолуч: {d["recipient"]}\n{items_text}\nИтого: {rub(total(d["items"]))}\n{PAY[d["pay"]]}\nEmail: {d.get("client_email") or "нет"}',
                             [('Создать', 'yes'), ('Отменить', '/cancel')])
        if st and text == 'yes':
            app.chats.pop(chat, None)
            num = app.create(s['id'], s['name'], st['d'])
            return self.send(chat, f'Заказ {num} создан.', webapp=True)
        self.send(chat, HELP, webapp=True)

    def loop(self):
        off = 0
        while True:
            try:
                if not self.app.botname:
                    me = self.call('getMe')
                    self.app.botname = me['username']
                    try:
                        url = self.app.cfg.get('PUBLIC_URL', '') + '/webapp'
                        self.call('setChatMenuButton', menu_button={'type': 'web_app', 'text': 'Панель', 'web_app': {'url': url}})
                    except Exception:
                        pass
                for u in self.call('getUpdates', offset=off, timeout=50):
                    off = u['update_id'] + 1
                    try:
                        self.handle(u)
                    except Exception as e:
                        print('Бот:', type(e).__name__)
            except Exception as e:
                print('Telegram:', type(e).__name__)
                time.sleep(5)


# ---------- накладная ----------
CSS = '''*{box-sizing:border-box;min-width:0}body{margin:0;background:#f3efe6;color:#1d2440;font:16px/1.5 "Segoe UI",Roboto,Arial,sans-serif}
.w{width:min(820px,100% - 32px);margin:auto}header{background:#24326b;color:#fff}header .w{display:flex;justify-content:space-between;align-items:center;gap:16px;min-height:62px}header a{color:#fff;text-decoration:none;font-weight:700;font-size:20px}
main{padding:32px 0 56px}h1{font-size:clamp(26px,5vw,38px);line-height:1.1;margin:0 0 12px}h2{font-size:18px;margin:26px 0 8px}
input,button,select{font:inherit;min-height:48px;border-radius:6px;border:1.5px solid #b9b4a6;padding:0 14px;background:#fff;color:inherit;max-width:100%}button{background:#e2572b;border-color:#e2572b;color:#fff;font-weight:700;cursor:pointer}button.s{background:#fff;color:#1d2440;border-color:#b9b4a6;font-weight:400;min-height:40px}
form.r{display:flex;gap:10px;flex-wrap:wrap}form.r input{flex:1 1 220px}
.p{background:#fff;border:1.5px solid #1d2440;padding:clamp(18px,4vw,34px);position:relative}.top{display:flex;justify-content:space-between;gap:16px;flex-wrap:wrap;border-bottom:1.5px solid #1d2440;padding-bottom:16px}.top b{font-size:22px}
.g{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:14px 24px;margin-top:18px}.g small,.m{color:#5d6278;font-size:14px}.g small{display:block}
table{width:100%;border-collapse:collapse}td,th{padding:8px 6px;border-bottom:1px solid #d9d4c7;text-align:left;vertical-align:top;overflow-wrap:anywhere}td.n,th.n{text-align:right;white-space:nowrap}.x{overflow-x:auto}
ol{list-style:none;margin:0;padding:0}li{padding:8px 0 8px 24px;position:relative;border-left:2px solid #24326b;margin-left:6px}li::before{content:"";position:absolute;left:-7px;top:14px;width:12px;height:12px;border-radius:50%;background:#24326b}li:first-child{font-weight:700}li:first-child::before{background:#e2572b}li small{display:block;color:#5d6278;font-weight:400}
.e{background:#fbe3dc;padding:12px 16px;border-radius:6px}a{color:#24326b}
@media print{header,form{display:none}body{background:#fff}}'''


def waybill_html(app, o):
    db, c = app.db, app.cfg
    items = json.loads(o['items'])
    rows = ''.join(f'<tr><td>{E(n)}</td><td class=n>{q}</td><td class=n>{rub(p)}</td></tr>' for n, q, p in items)
    history = db.q('SELECT * FROM status_log WHERE order_num=? ORDER BY changed_at DESC', o['num'])
    if history:
        st = '<ol>' + ''.join(f'<li>{E(STATUS_NAMES.get(h["status"], h["status"]))}{" — " + E(h["reason"]) if h.get("reason") else ""}<small>{when_ts(h["changed_at"])}</small></li>' for h in history) + '</ol>'
    else:
        st = f'<p>{E(STATUS_NAMES.get(o["status"], "Создан"))}</p>'
    if o['track']:
        tr = f'<a href="{TRACK_URL}{E(o["track"])}" rel=noreferrer target=_blank>{E(o["track"])}</a><br><span class=m>Проверить статус на сайте СДЭК</span>'
    else:
        tr = 'ещё нет'
    cell = lambda k, v: f'<div><small>{k}</small>{v}</div>'
    seller = E(db.setting('seller_legal') or c.get('SELLER_LEGAL') or db.setting('seller_name') or c.get('SELLER_NAME', ''))
    inn = db.setting('seller_inn') or c.get('SELLER_INN', '')
    contact = E(db.setting('seller_contact') or c.get('SELLER_CONTACT', ''))
    return f'''<div class=p><div class=top><div><small class=m>Накладная</small><br><b>№ {E(o["num"])}</b></div><div><small class=m>Трек-номер СДЭК</small><br>{tr}</div></div>
<div class=g>{cell("Откуда",E(o["src"]))}{cell("Куда",E(o["dst"]))}{cell("Отправитель",E(o["sender"]))}{cell("Получатель",E(mask(o["recipient"])))}{cell("Размер",E(o["dims"]))}{cell("Вес",f"{o['weight']:g} кг".replace(".",","))}{cell("Создана",datetime.fromtimestamp(o["created"]).strftime("%d.%m.%Y"))}{cell("Оплата",PAY.get(o["pay"],o["pay"]))}</div>
<h2>Товары</h2><table><tr><th>Название<th class=n>Кол-во<th class=n>За штуку</tr>{rows}<tr><td colspan=2><b>Итого</b></td><td class=n><b>{rub(total(items))}</b></td></tr></table>
<h2>Доставка</h2>{st}
{"<div style='background:#fee;border:1px solid #c00;border-radius:8px;padding:12px 16px;margin:12px 0;color:#900'><b>Посылка утеряна.</b><br>Пожалуйста, обратитесь по почте: <a href=mailto:" + E(contact) + ">" + contact + "</a></div>" if o["status"] == "lost" else ""}
<h2>Продавец</h2><p>{seller}{", ИНН " + E(inn) if inn else ""}<br>{contact}</p>
<p class=m>Перевозит СДЭК. На этом сайте нет оплаты: не вводите данные карты по ссылкам из сообщений.</p></div>'''


# ---------- сайт ----------
class Web(BaseHTTPRequestHandler):
    app = None

    def log_message(self, *a):
        pass

    def out(self, body, code=200, head=()):
        name = E(self.app.service_name())
        b = f'<!DOCTYPE html><html lang=ru><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1"><meta name=robots content=noindex><title>{name}</title><style>{CSS}</style><header><div class=w><a href="/">{name}</a></div></header><main class=w>{body}</main></html>'.encode()
        self.send_response(code)
        for k, v in [('Content-Type', 'text/html; charset=utf-8'), ('Content-Length', str(len(b))), ('Cache-Control', 'no-store'), ('X-Frame-Options', 'DENY'), ('X-Content-Type-Options', 'nosniff'), ('Referrer-Policy', 'same-origin'),
                     ('Content-Security-Policy', "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'"), *head]:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(b)

    def ip(self):
        return self.headers.get('X-Forwarded-For', self.client_address[0]).split(',')[-1].strip()

    def go(self, to, head=()):
        self.send_response(303)
        for k, v in [('Location', to), ('Content-Length', '0'), *head]:
            self.send_header(k, v)
        self.end_headers()

    def session(self):
        ck = SimpleCookie(self.headers.get('Cookie', '')).get('s')
        s = ck and self.app.sessions.get(ck.value)
        return s if s and s['until'] > time.time() else None

    def json_out(self, data, code=200):
        b = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(code)
        for k, v in [('Content-Type', 'application/json; charset=utf-8'), ('Content-Length', str(len(b))),
                     ('Cache-Control', 'no-store'), ('Access-Control-Allow-Origin', '*')]:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(b)

    def serve_file(self, path, ctype='text/html; charset=utf-8'):
        if not os.path.exists(path):
            return self.out('<h1>Файл не найден</h1>', 404)
        b = open(path, 'rb').read()
        self.send_response(200)
        for k, v in [('Content-Type', ctype), ('Content-Length', str(len(b))), ('Cache-Control', 'no-store')]:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(b)

    def read_json(self, max_size=10_000_000):
        size = int(self.headers.get('Content-Length') or 0)
        if size > max_size:
            return None
        try:
            return json.loads(self.rfile.read(size))
        except (json.JSONDecodeError, ValueError):
            return None

    def webapp_auth(self):
        tok = (self.headers.get('Authorization') or '').removeprefix('Bearer ').strip()
        s = self.app.webapp_sessions.get(tok)
        if s and s['until'] > time.time():
            return s
        return None

    def do_OPTIONS(self):
        self.send_response(204)
        for k, v in [('Access-Control-Allow-Origin', '*'), ('Access-Control-Allow-Methods', 'GET,POST,OPTIONS'),
                     ('Access-Control-Allow-Headers', 'Content-Type,Authorization'), ('Content-Length', '0')]:
            self.send_header(k, v)
        self.end_headers()

    def do_GET(self):
        u = urllib.parse.urlsplit(self.path)
        path, qs = u.path, urllib.parse.parse_qs(u.query)
        if path == '/' or path == '/index.html':
            return self.serve_file(os.path.join(HERE, 'demo', 'index.html'))
        if path == '/webapp':
            return self.serve_file(os.path.join(HERE, 'webapp.html'))
        if path == '/find':
            n = re.sub(r'\D', '', qs.get('num', [''])[0])
            return self.go('/n/' + n if n else '/')
        if m := re.fullmatch(r'/api/waybill/(\d{1,20})', path):
            if self.app.limited(self.ip()):
                return self.json_out({'error': 'Слишком много запросов.'}, 429)
            o = self.app.db.one('SELECT * FROM orders WHERE num=?', m[1])
            if not o or (not o['track'] and o['status'] == 'created'):
                return self.json_out({'error': 'Накладная не найдена.'}, 404)
            return self.json_out(self.app.order_json(o))
        if re.fullmatch(r'/api/settings', path):
            db = self.app.db
            return self.json_out({
                'name': self.app.service_name(),
                'test': False,
                'footer_text': db.setting('footer_text') or 'служба доставки',
                'support_email': db.setting('support_email') or '',
                'support_phone': db.setting('support_phone') or '',
            })
        if m := re.fullmatch(r'/webapp/api/orders', path):
            s = self.webapp_auth()
            if not s:
                return self.json_out({'error': 'Не авторизован.'}, 401)
            if s['is_admin']:
                rows = self.app.db.q('SELECT * FROM orders ORDER BY created DESC LIMIT 200')
            else:
                rows = self.app.db.q('SELECT * FROM orders WHERE staff=? ORDER BY created DESC LIMIT 100', s['staff_id'])
            orders = []
            for o in rows:
                orders.append({'num': o['num'], 'src': o['src'], 'dst': o['dst'], 'track': o['track'] or '',
                               'status': o['status'] or 'created', 'status_name': STATUS_NAMES.get(o['status'], '?'),
                               'created': datetime.fromtimestamp(o['created']).strftime('%d.%m.%Y'),
                               'client_email': o['client_email'] or ''})
            return self.json_out({'orders': orders, 'is_admin': s['is_admin']})
        if m := re.fullmatch(r'/webapp/api/order/(\d{1,20})', path):
            s = self.webapp_auth()
            if not s:
                return self.json_out({'error': 'Не авторизован.'}, 401)
            o = self.app.db.one('SELECT * FROM orders WHERE num=?', m[1])
            if not o:
                return self.json_out({'error': 'Не найден.'}, 404)
            if not s['is_admin'] and o['staff'] != s['staff_id']:
                return self.json_out({'error': 'Нет доступа.'}, 403)
            d = self.app.order_json(o)
            d['recipient'] = o['recipient']
            d['client_email'] = o['client_email'] or ''
            return self.json_out(d)
        if m := re.fullmatch(r'/webapp/api/statuses', path):
            return self.json_out({'statuses': STATUSES})
        if path == '/webapp/api/seller':
            token = (self.headers.get('Authorization') or '').removeprefix('Bearer ').strip()
            if not token or token not in self.app.webapp_sessions:
                return self.json_out({'error': 'Нет авторизации.'}, 401)
            c = self.app.cfg
            return self.json_out({
                'name': self.app.db.setting('seller_name') or c.get('SELLER_NAME', ''),
                'legal': self.app.db.setting('seller_legal') or c.get('SELLER_LEGAL', ''),
                'inn': self.app.db.setting('seller_inn') or c.get('SELLER_INN', ''),
                'contact': self.app.db.setting('seller_contact') or c.get('SELLER_CONTACT', ''),
            })
        if path == '/webapp/api/admin/settings':
            s = self.webapp_auth()
            if not s or not s.get('is_admin'):
                return self.json_out({'error': 'Только для администратора.'}, 403)
            db, c = self.app.db, self.app.cfg
            return self.json_out({
                'service_name': db.setting('service_name') or c.get('SELLER_NAME', ''),
                'domain': db.setting('domain') or '',
                'gmail_user': db.setting('gmail_user') or c.get('GMAIL_USER', ''),
                'gmail_has_password': bool(db.setting('gmail_password') or c.get('GMAIL_APP_PASSWORD', '')),
                'live_mode': db.setting('live_mode') == '1',
            })
        if path == '/webapp/api/admin/staff':
            s = self.webapp_auth()
            if not s or not s.get('is_admin'):
                return self.json_out({'error': 'Только для администратора.'}, 403)
            rows = self.app.db.q('SELECT * FROM staff ORDER BY id')
            bot_name = self.app.botname
            staff = []
            for x in rows:
                link = ''
                if x['code'] and bot_name:
                    link = f'https://t.me/{bot_name}?start={x["code"]}'
                elif x['code']:
                    link = f'/start {x["code"]}'
                staff.append({
                    'id': x['id'], 'name': x['name'], 'active': bool(x['active']),
                    'connected': bool(x['tg']), 'link': link
                })
            return self.json_out({'staff': staff})
        if path == '/webapp/api/admin/support':
            s = self.webapp_auth()
            if not s or not s.get('is_admin'):
                return self.json_out({'error': 'Только для администратора.'}, 403)
            db = self.app.db
            return self.json_out({
                'support_email': db.setting('support_email') or '',
                'support_phone': db.setting('support_phone') or '',
                'support_tg': db.setting('support_tg') or '',
                'support_hours': db.setting('support_hours') or '',
            })
        if path == '/webapp/api/admin/content':
            s = self.webapp_auth()
            if not s or not s.get('is_admin'):
                return self.json_out({'error': 'Только для администратора.'}, 403)
            db = self.app.db
            return self.json_out({
                'site_description': db.setting('site_description') or '',
                'promo_text': db.setting('promo_text') or '',
                'footer_text': db.setting('footer_text') or '',
            })
        if path == '/webapp/api/admin/stats':
            s = self.webapp_auth()
            if not s or not s.get('is_admin'):
                return self.json_out({'error': 'Только для администратора.'}, 403)
            db = self.app.db
            total = db.one('SELECT COUNT(*) as c FROM orders')['c']
            delivered = db.one("SELECT COUNT(*) as c FROM orders WHERE status='delivered'")['c']
            lost = db.one("SELECT COUNT(*) as c FROM orders WHERE status='lost'")['c']
            returned = db.one("SELECT COUNT(*) as c FROM orders WHERE status='returned'")['c']
            active = total - delivered - lost - returned
            staff_count = db.one('SELECT COUNT(*) as c FROM staff WHERE active=1')['c']
            return self.json_out({'stats': {
                'total': total, 'active': active, 'delivered': delivered,
                'lost': lost, 'returned': returned, 'staff_count': staff_count,
            }})
        if path == '/webapp/api/admin/logs':
            s = self.webapp_auth()
            if not s or not s.get('is_admin'):
                return self.json_out({'error': 'Только для администратора.'}, 403)
            rows = self.app.db.q('SELECT * FROM log ORDER BY at DESC LIMIT 50')
            logs = [{'at': datetime.fromtimestamp(r['at']).isoformat(), 'who': r['who'], 'action': r['what']} for r in rows]
            return self.json_out({'logs': logs})
        if m := re.fullmatch(r'/webapp/api/photo/(\d+)', path):
            photo = self.app.db.one('SELECT data FROM photos WHERE id=?', int(m[1]))
            if not photo:
                return self.json_out({'error': 'Не найдено.'}, 404)
            raw = photo['data']
            if ',' in raw:
                ctype_part, raw = raw.split(',', 1)
                ctype = ctype_part.split(':')[1].split(';')[0] if ':' in ctype_part else 'image/jpeg'
            else:
                ctype = 'image/jpeg'
            b = base64.b64decode(raw)
            self.send_response(200)
            for k, v in [('Content-Type', ctype), ('Content-Length', str(len(b))), ('Cache-Control', 'private, max-age=3600')]:
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(b)
            return
        if m := re.fullmatch(r'/n/(\d{1,20})', path):
            if self.app.limited(self.ip()):
                return self.out('<h1>Слишком много запросов</h1>', 429)
            o = self.app.db.one('SELECT * FROM orders WHERE num=?', m[1])
            if not o or (not o['track'] and o['status'] == 'created'):
                find = '<form class=r action="/find"><input name=num inputmode=numeric required maxlength=20 aria-label="Номер" placeholder="Номер накладной"><button>Показать</button></form>'
                return self.out(f'<p class=e>Накладная № {m[1]} не найдена.</p>' + find, 404)
            return self.out(waybill_html(self.app, o))
        if path == '/admin' or path.startswith('/admin/'):
            s = self.session()
            if not s:
                return self.out('<h1>Вход в админку</h1><form class=r method=post action="/admin/login"><input type=password name=password required autocomplete=current-password placeholder="Пароль"><button>Войти</button></form>')
            if m := re.fullmatch(r'/admin/n/(\d+)', path):
                o = self.app.db.one('SELECT * FROM orders WHERE num=?', m[1])
                if o:
                    return self.out('<p><a href="/admin">← Заказы</a></p>' + waybill_html(self.app, o))
            return self.out(self.admin_page(s))
        self.out('<h1>Не найдено</h1><p><a href="/">На главную</a></p>', 404)

    def admin_page(self, s, msg=''):
        db, bot = self.app.db, self.app.botname
        names = {x['id']: x['name'] for x in db.q('SELECT * FROM staff')}
        orders = ''.join(f'<tr><td><a href="/admin/n/{o["num"]}">{o["num"]}</a><td>{E(o["src"])} → {E(o["dst"])}<td>{E(STATUS_NAMES.get(o["status"],"?"))}<td>{E(names.get(o["staff"],""))}<td class=n>{rub(total(json.loads(o["items"])))}</tr>' for o in db.q('SELECT * FROM orders ORDER BY created DESC LIMIT 200'))
        def state(x):
            if not x['active']: return 'закрыт'
            if x['tg']: return 'подключён'
            return f'ссылка: https://t.me/{E(bot)}?start={x["code"]}' if bot else f'/start {x["code"]}'
        staff = ''.join(f'<tr><td>{E(x["name"])}<td>{state(x)}<td>' + (f'<form method=post action="/admin/off">{s["f"]}<input type=hidden name=id value={x["id"]}><button class=s>Закрыть</button></form>' if x['active'] else '') + '</tr>' for x in db.q('SELECT * FROM staff ORDER BY id'))
        log = ''.join(f'<tr><td>{datetime.fromtimestamp(x["at"]).strftime("%d.%m %H:%M")}<td>{E(x["who"])}<td>{E(x["what"])}</tr>' for x in db.q('SELECT * FROM log ORDER BY at DESC LIMIT 15'))
        return f'''{f"<p class=e>{E(msg)}</p>" if msg else ""}<h1>Заказы</h1>{f"<div class=x><table><tr><th>№<th>Маршрут<th>Статус<th>Сотрудник<th class=n>Сумма</tr>{orders}</table></div>" if orders else "<p>Заказов нет.</p>"}
<h2>Сотрудники</h2><form class=r method=post action="/admin/add">{s["f"]}<input name=name required maxlength=60 placeholder="Имя"><button>Выдать доступ</button></form><div class=x><table>{staff}</table></div>
<h2>Действия</h2><div class=x><table>{log}</table></div><form method=post action="/admin/logout" style="margin-top:24px">{s["f"]}<button class=s>Выйти</button></form>'''

    def do_POST(self):
        app = self.app
        path = urllib.parse.urlsplit(self.path).path

        # --- webapp API ---
        if path == '/webapp/auth':
            d = self.read_json(10000)
            if not d:
                return self.json_out({'error': 'Неверный запрос.'}, 400)
            bot_token = app.cfg.get('BOT_TOKEN', '')
            if not bot_token:
                return self.json_out({'error': 'Бот не настроен.'}, 500)
            user = validate_webapp(d.get('init_data', ''), bot_token)
            if not user:
                return self.json_out({'error': 'Не удалось авторизоваться. Откройте бот заново.'}, 403)
            tg_id = user['id']
            staff = app.db.one('SELECT * FROM staff WHERE tg=? AND active=1', tg_id)
            if not staff:
                return self.json_out({'error': 'Нет доступа. Попросите ссылку у администратора.'}, 403)
            tok = secrets.token_urlsafe(32)
            app.webapp_sessions = {k: v for k, v in app.webapp_sessions.items() if v['until'] > time.time()}
            app.webapp_sessions[tok] = {'until': time.time() + 86400, 'staff_id': staff['id'], 'staff_name': staff['name'],
                                        'tg_id': tg_id, 'is_admin': app.is_admin_tg(tg_id)}
            return self.json_out({'token': tok, 'user': {'name': staff['name'], 'tg_id': tg_id}, 'is_admin': app.is_admin_tg(tg_id),
                                  'service': app.service_name(), 'statuses': STATUSES})

        if path == '/webapp/api/orders' and self.command == 'POST':
            s = self.webapp_auth()
            if not s:
                return self.json_out({'error': 'Не авторизован.'}, 401)
            d = self.read_json(50000)
            if not d:
                return self.json_out({'error': 'Неверные данные.'}, 400)
            try:
                data = {}
                for field in ('src', 'dst', 'dims', 'weight', 'sender', 'recipient', 'items', 'pay', 'client_email'):
                    data[field] = parse(field, str(d.get(field, '')))
            except ValueError as e:
                return self.json_out({'error': str(e)}, 400)
            num = app.create(s['staff_id'], s['staff_name'], data)
            return self.json_out({'num': num, 'ok': True})

        if path == '/webapp/api/track':
            s = self.webapp_auth()
            if not s:
                return self.json_out({'error': 'Не авторизован.'}, 401)
            d = self.read_json(1000)
            if not d:
                return self.json_out({'error': 'Неверные данные.'}, 400)
            try:
                app.attach_track(d.get('num', ''), re.sub(r'\D', '', str(d.get('track', ''))), s['staff_name'])
            except ValueError as e:
                return self.json_out({'error': str(e)}, 400)
            return self.json_out({'ok': True})

        if path == '/webapp/api/status':
            s = self.webapp_auth()
            if not s or not s['is_admin']:
                return self.json_out({'error': 'Только для администратора.'}, 403)
            d = self.read_json()
            if not d:
                return self.json_out({'error': 'Неверные данные.'}, 400)
            try:
                app.set_status(d.get('num', ''), d.get('status', ''), d.get('screenshot', ''), s['staff_name'], d.get('reason', ''))
            except ValueError as e:
                return self.json_out({'error': str(e)}, 400)
            return self.json_out({'ok': True})

        if path == '/webapp/api/photo':
            s = self.webapp_auth()
            if not s:
                return self.json_out({'error': 'Не авторизован.'}, 401)
            d = self.read_json()
            if not d:
                return self.json_out({'error': 'Неверные данные.'}, 400)
            try:
                app.add_photo(d.get('num', ''), d.get('data', ''), d.get('name', 'photo.jpg'), s['staff_name'])
            except ValueError as e:
                return self.json_out({'error': str(e)}, 400)
            return self.json_out({'ok': True})

        if path == '/webapp/api/admin/test-email':
            s = self.webapp_auth()
            if not s or not s.get('is_admin'):
                return self.json_out({'error': 'Только для администратора.'}, 403)
            d = self.read_json(1000)
            if not d:
                return self.json_out({'error': 'Неверные данные.'}, 400)
            gmail_user = app.db.setting('gmail_user') or app.cfg.get('GMAIL_USER')
            gmail_pass = app.db.setting('gmail_password') or app.cfg.get('GMAIL_APP_PASSWORD')
            if not gmail_user or not gmail_pass:
                return self.json_out({'error': 'Сначала сохраните email и пароль приложения.'}, 400)
            try:
                msg = MIMEText(f'Тестовое письмо от {app.service_name()}.\n\nЕсли вы видите это письмо, почта настроена правильно.', 'plain', 'utf-8')
                msg['From'] = gmail_user
                msg['To'] = gmail_user
                msg['Subject'] = f'Тест — {app.service_name()}'
                with smtplib.SMTP_SSL('smtp.gmail.com', 465, timeout=30) as smtp:
                    smtp.login(gmail_user, gmail_pass)
                    smtp.send_message(msg)
            except Exception as e:
                return self.json_out({'error': f'Ошибка: {type(e).__name__} — проверьте пароль приложения.'}, 400)
            return self.json_out({'ok': True})

        if path == '/webapp/api/email':
            s = self.webapp_auth()
            if not s:
                return self.json_out({'error': 'Не авторизован.'}, 401)
            d = self.read_json(1000)
            if not d:
                return self.json_out({'error': 'Неверные данные.'}, 400)
            try:
                app.send_client_email(d.get('num', ''), s['staff_name'])
            except ValueError as e:
                return self.json_out({'error': str(e)}, 400)
            return self.json_out({'ok': True})

        if path == '/webapp/api/client_email':
            s = self.webapp_auth()
            if not s:
                return self.json_out({'error': 'Не авторизован.'}, 401)
            d = self.read_json(1000)
            if not d:
                return self.json_out({'error': 'Неверные данные.'}, 400)
            email = str(d.get('email', '')).strip()
            num = d.get('num', '')
            if email and not re.fullmatch(r'[^@\s]{1,64}@[^@\s]+\.[^@\s]+', email):
                return self.json_out({'error': 'Некорректный email.'}, 400)
            app.db.q('UPDATE orders SET client_email=? WHERE num=?', email or None, num)
            return self.json_out({'ok': True})

        if path == '/webapp/api/seller':
            s = self.webapp_auth()
            if not s or not s.get('is_admin'):
                return self.json_out({'error': 'Только для администратора.'}, 403)
            d = self.read_json(2000)
            if not d:
                return self.json_out({'error': 'Неверные данные.'}, 400)
            for key in ('name', 'legal', 'inn', 'contact'):
                val = str(d.get(key, '')).strip()[:200]
                if val:
                    app.db.set_setting('seller_' + key, val)
            return self.json_out({'ok': True})

        if path == '/webapp/api/settings':
            s = self.webapp_auth()
            if not s or not s.get('is_admin'):
                return self.json_out({'error': 'Только для администратора.'}, 403)
            d = self.read_json(5000)
            if not d:
                return self.json_out({'error': 'Неверные данные.'}, 400)
            if 'service_name' in d:
                n = str(d['service_name']).strip()[:60]
                if len(n) >= 2:
                    app.db.set_setting('service_name', n)
            if 'domain' in d:
                dom = str(d['domain']).strip().lower()
                if dom and re.fullmatch(r'[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+', dom):
                    app.db.set_setting('domain', dom)
                elif not dom:
                    app.db.set_setting('domain', '')
            if 'gmail_user' in d:
                app.db.set_setting('gmail_user', str(d['gmail_user']).strip()[:100])
                app.cfg['GMAIL_USER'] = str(d['gmail_user']).strip()[:100]
            if 'gmail_password' in d:
                app.db.set_setting('gmail_password', str(d['gmail_password']).strip()[:200])
                app.cfg['GMAIL_APP_PASSWORD'] = str(d['gmail_password']).strip()[:200]
            if 'live_mode' in d:
                app.db.set_setting('live_mode', '1' if d['live_mode'] else '0')
            app.log(s['staff_name'], 'обновил настройки')
            return self.json_out({'ok': True})

        if path == '/webapp/api/staff':
            s = self.webapp_auth()
            if not s or not s.get('is_admin'):
                return self.json_out({'error': 'Только для администратора.'}, 403)
            d = self.read_json(2000)
            if not d:
                return self.json_out({'error': 'Неверные данные.'}, 400)
            action = d.get('action', '')
            if action == 'add':
                name = str(d.get('name', '')).strip()[:60]
                if len(name) < 2:
                    return self.json_out({'error': 'Имя от 2 до 60 символов.'}, 400)
                code = secrets.token_urlsafe(18)
                app.db.q('INSERT INTO staff(name,code) VALUES(?,?)', name, code)
                bot_name = app.botname
                link = f'https://t.me/{bot_name}?start={code}' if bot_name else f'/start {code}'
                app.log(s['staff_name'], 'добавил сотрудника: ' + name)
                return self.json_out({'ok': True, 'link': link, 'code': code})
            elif action == 'deactivate':
                sid = d.get('id')
                if sid:
                    app.db.q('UPDATE staff SET active=0,code=NULL WHERE id=?', int(sid))
                    app.log(s['staff_name'], f'закрыл доступ сотруднику #{sid}')
                return self.json_out({'ok': True})
            elif action == 'activate':
                sid = d.get('id')
                if sid:
                    code = secrets.token_urlsafe(18)
                    app.db.q('UPDATE staff SET active=1,code=? WHERE id=?', code, int(sid))
                    bot_name = app.botname
                    link = f'https://t.me/{bot_name}?start={code}' if bot_name else f'/start {code}'
                    app.log(s['staff_name'], f'восстановил доступ сотруднику #{sid}')
                    return self.json_out({'ok': True, 'link': link})
                return self.json_out({'ok': True})
            return self.json_out({'error': 'Неизвестное действие.'}, 400)

        if path == '/webapp/api/admin/support':
            s = self.webapp_auth()
            if not s or not s.get('is_admin'):
                return self.json_out({'error': 'Только для администратора.'}, 403)
            d = self.read_json(3000)
            if not d:
                return self.json_out({'error': 'Неверные данные.'}, 400)
            for key in ('support_email', 'support_phone', 'support_tg', 'support_hours'):
                val = str(d.get(key, '')).strip()[:500]
                self.app.db.set_setting(key, val)
            self.app.log(s['staff_name'], 'обновил настройки поддержки')
            return self.json_out({'ok': True})

        if path == '/webapp/api/admin/content':
            s = self.webapp_auth()
            if not s or not s.get('is_admin'):
                return self.json_out({'error': 'Только для администратора.'}, 403)
            d = self.read_json(5000)
            if not d:
                return self.json_out({'error': 'Неверные данные.'}, 400)
            for key in ('site_description', 'promo_text', 'footer_text'):
                val = str(d.get(key, '')).strip()[:500]
                self.app.db.set_setting(key, val)
            self.app.log(s['staff_name'], 'обновил контент сайта')
            return self.json_out({'ok': True})

        # --- admin web ---
        size = int(self.headers.get('Content-Length') or 0)
        if size > 10000:
            return self.out('<h1>Слишком большой запрос</h1>', 413)
        f = {k: v[0] for k, v in urllib.parse.parse_qs(self.rfile.read(size).decode('utf-8', 'replace')).items()}
        if path == '/admin/login':
            if app.limited('login' + self.ip(), 5):
                return self.out('<h1>Слишком много попыток</h1>', 429)
            h = lambda x: hashlib.sha256(x.encode()).digest()
            if not hmac.compare_digest(h(f.get('password', '')), h(app.cfg['ADMIN_PASSWORD'])):
                return self.out('<p class=e>Неверный пароль.</p><p><a href="/admin">Ещё раз</a></p>', 403)
            sid, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
            app.sessions = {k: v for k, v in app.sessions.items() if v['until'] > time.time()}
            app.sessions[sid] = {'until': time.time() + 43200, 'csrf': csrf, 'f': f'<input type=hidden name=csrf value="{csrf}">'}
            sec = '; Secure' if app.cfg.get('PUBLIC_URL', '').startswith('https') else ''
            return self.go('/admin', [('Set-Cookie', f's={sid}; HttpOnly; SameSite=Strict; Path=/admin; Max-Age=43200{sec}')])
        s = self.session()
        if not s or not hmac.compare_digest(f.get('csrf', '').encode(), s['csrf'].encode()):
            return self.out('<h1>Сессия закончилась</h1><p><a href="/admin">Войти</a></p>', 403)
        if path == '/admin/add' and 2 <= len(f.get('name', '').strip()) <= 60:
            app.db.q('INSERT INTO staff(name,code) VALUES(?,?)', f['name'].strip(), secrets.token_urlsafe(18))
            app.log('Админ', 'выдал доступ: ' + f['name'].strip())
        elif path == '/admin/off':
            app.db.q('UPDATE staff SET active=0,code=NULL WHERE id=?', f.get('id'))
            app.log('Админ', 'закрыл доступ сотруднику № ' + f.get('id', ''))
        elif path == '/admin/logout':
            app.sessions = {k: v for k, v in app.sessions.items() if v is not s}
        self.go('/admin')


def server(app, port):
    bind = '0.0.0.0' if os.environ.get('BIND_ALL') or os.environ.get('PORT') else '127.0.0.1'
    return ThreadingHTTPServer((bind, port), type('H', (Web,), {'app': app}))


if __name__ == '__main__':
    cfg = load_config(os.path.join(HERE, 'config.env'))
    if bad := check_config(cfg):
        sys.exit('Заполните config.env:\n- ' + '\n- '.join(bad))
    app = App(cfg, os.path.join(HERE, 'data.db'))
    if cfg.get('BOT_TOKEN'):
        threading.Thread(target=Bot(app).loop, daemon=True).start()
    else:
        print('BOT_TOKEN не задан, бот выключен.')
    port = int(cfg.get('PORT') or 8080)
    print(f'Сайт: http://localhost:{port}  Админка: http://localhost:{port}/admin  Mini App: http://localhost:{port}/webapp')
    server(app, port).serve_forever()
