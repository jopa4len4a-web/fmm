"""Forwardmer: бот для сотрудников, накладная для покупателя, админка.
Статусы доставки берутся только из СДЭК. Нужен Python 3.10+, библиотеки не нужны."""
import hashlib, hmac, html, json, os, re, secrets, sqlite3, sys, threading, time
import urllib.error, urllib.parse, urllib.request
from datetime import datetime
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
CDEK_HOSTS = {'test': 'https://api.edu.cdek.ru/v2', 'live': 'https://api.cdek.ru/v2'}
TRACK_URL = 'https://www.cdek.ru/ru/tracking?order_id='
PAY = {'cod': 'Наложенный платёж: оплата при получении в СДЭК', 'pre': 'Предоплата продавцу'}


def load_config(path):
    cfg = {}
    if os.path.exists(path):
        for line in open(path, encoding='utf-8'):
            if '=' in line and not line.lstrip().startswith('#'):
                k, v = line.split('=', 1)
                cfg[k.strip()] = v.strip()
    for k in ('SELLER_NAME', 'SELLER_LEGAL', 'SELLER_INN', 'SELLER_CONTACT',
              'BOT_TOKEN', 'ADMIN_PASSWORD', 'ADMIN_TG_ID',
              'CDEK_MODE', 'CDEK_ID', 'CDEK_SECRET', 'PUBLIC_URL', 'PORT'):
        if k in os.environ:
            cfg[k] = os.environ[k]
    cfg.setdefault('CDEK_MODE', 'test')
    cfg.setdefault('PUBLIC_URL', 'http://localhost:8080')
    cfg.setdefault('PORT', '8080')
    return cfg


def check_config(c):
    """Список причин, по которым запускаться нельзя."""
    bad = []
    if len(c.get('ADMIN_PASSWORD', '')) < 10:
        bad.append('ADMIN_PASSWORD: нужен пароль не короче 10 символов')
    if c.get('CDEK_MODE') not in CDEK_HOSTS:
        bad.append('CDEK_MODE: укажите test или live')
    if c.get('CDEK_MODE') == 'live':
        for k in ('SELLER_NAME', 'SELLER_LEGAL', 'SELLER_INN', 'SELLER_CONTACT', 'CDEK_ID', 'CDEK_SECRET'):
            if not c.get(k):
                bad.append(k + ': обязательно для настоящих заказов')
        if not c.get('PUBLIC_URL', '').startswith('https://'):
            bad.append('PUBLIC_URL: для настоящих заказов нужен https')
    return bad


# ---------- база ----------
class DB:
    def __init__(self, path):
        self.c = sqlite3.connect(path, check_same_thread=False)
        self.c.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self.c.executescript('''
        create table if not exists staff(id integer primary key, name text not null, code text unique, tg integer unique, active integer not null default 1);
        create table if not exists orders(num text primary key, staff integer not null, created real not null, src text, dst text, dims text, weight real,
          sender text, recipient text, items text, pay text, track text unique, cdek text, synced real);
        create table if not exists log(at real, who text, what text);
        create table if not exists settings(key text primary key, val text not null);''')

    def q(self, sql, *a):
        with self.lock, self.c:
            return self.c.execute(sql, a).fetchall()

    def one(self, sql, *a):
        r = self.q(sql, *a)
        return r[0] if r else None

    def setting(self, key, default=''):
        r = self.one('select val from settings where key=?', key)
        return r['val'] if r else default

    def set_setting(self, key, val):
        self.q('insert or replace into settings(key,val) values(?,?)', key, val)


# ---------- СДЭК ----------
class CdekError(Exception):
    pass


def http_json(url, data=None, headers=None, timeout=20):
    req = urllib.request.Request(url, data=data, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


class Cdek:
    def __init__(self, cfg):
        self.base = CDEK_HOSTS[cfg['CDEK_MODE']]
        self.id, self.secret = cfg.get('CDEK_ID'), cfg.get('CDEK_SECRET')
        self.token, self.until, self.lock = None, 0, threading.Lock()

    def auth(self):
        with self.lock:
            if time.time() > self.until:
                body = urllib.parse.urlencode({'grant_type': 'client_credentials', 'client_id': self.id, 'client_secret': self.secret}).encode()
                r = http_json(self.base + '/oauth/token', body)
                self.token, self.until = r['access_token'], time.time() + r.get('expires_in', 3600) - 60
            return self.token

    def order(self, track):
        """Заказ по номеру СДЭК. СДЭК отдаёт только заказы вашего договора."""
        if not (self.id and self.secret):
            raise CdekError('Не заданы ключи СДЭК в config.env.')
        try:
            r = http_json(self.base + '/orders?' + urllib.parse.urlencode({'cdek_number': track}), headers={'Authorization': 'Bearer ' + self.auth()})
        except urllib.error.HTTPError as e:
            if e.code in (400, 404):
                raise CdekError('СДЭК не нашёл такой заказ по вашему договору.')
            raise CdekError(f'СДЭК ответил ошибкой {e.code}. Попробуйте позже.')
        except (OSError, ValueError, KeyError):
            raise CdekError('Нет связи со СДЭК. Попробуйте позже.')
        e = r.get('entity') or {}
        st = [{'code': s.get('code', ''), 'name': s.get('name', ''), 'at': s.get('date_time', ''), 'city': s.get('city', '')}
              for s in e.get('statuses') or [] if not s.get('deleted')]
        st.sort(key=lambda s: s['at'])
        if str(e.get('cdek_number', '')) != track or not st:
            raise CdekError('СДЭК не нашёл такой заказ по вашему договору.')
        if st[-1]['code'] == 'INVALID':
            raise CdekError('В СДЭК этот заказ оформлен с ошибкой.')
        return {'statuses': st, 'from': (e.get('from_location') or {}).get('city', ''), 'to': (e.get('to_location') or {}).get('city', '')}


def norm(city):
    return re.sub(r'[^а-яa-z0-9]', '', re.sub(r'^\s*(г\.|город)\s*', '', city.lower()).replace('ё', 'е'))


# ---------- приложение ----------
class App:
    def __init__(self, cfg, db_path):
        self.cfg, self.db, self.cdek = cfg, DB(db_path), Cdek(cfg)
        self.test = cfg['CDEK_MODE'] == 'test'
        self.sessions, self.hits, self.chats, self.botname = {}, {}, {}, ''

    def log(self, who, what):
        self.db.q('insert into log values(?,?,?)', time.time(), who, what)

    def create(self, staff, d):
        while True:
            num = str(secrets.randbelow(9 * 10**9) + 10**9)
            if not self.db.one('select 1 from orders where num=?', num):
                break
        self.db.q('insert into orders(num,staff,created,src,dst,dims,weight,sender,recipient,items,pay) values(?,?,?,?,?,?,?,?,?,?,?)',
                  num, staff['id'], time.time(), d['src'], d['dst'], d['dims'], d['weight'], d['sender'], d['recipient'], json.dumps(d['items'], ensure_ascii=False), d['pay'])
        self.log(staff['name'], 'создал заказ ' + num)
        return num

    def attach(self, o, track, who):
        if o['track']:
            raise CdekError('У заказа уже есть трек-номер ' + o['track'] + '.')
        if self.db.one('select 1 from orders where track=?', track):
            raise CdekError('Этот трек-номер уже привязан к другому заказу.')
        data = self.cdek.order(track)
        if norm(data['to']) != norm(o['dst']):
            raise CdekError(f'Города не совпадают: в заказе {o["dst"]}, в СДЭК {data["to"] or "не указан"}.')
        self.db.q('update orders set track=?,cdek=?,synced=? where num=?', track, json.dumps(data, ensure_ascii=False), time.time(), o['num'])
        self.log(who, f'привязал трек {track} к заказу {o["num"]}')

    def sync(self, o):
        try:
            self.db.q('update orders set cdek=?,synced=? where num=?', json.dumps(self.cdek.order(o['track']), ensure_ascii=False), time.time(), o['num'])
        except CdekError as e:
            print('СДЭК', o['num'], e)

    def sync_loop(self):
        while True:
            for o in self.db.q('select * from orders where track is not null and synced<?', time.time() - 1800):
                if json.loads(o['cdek'])['statuses'][-1]['code'] not in ('DELIVERED', 'NOT_DELIVERED'):
                    self.sync(o)
            time.sleep(60)

    def limited(self, ip, n=20):
        now = time.time()
        if len(self.hits) > 5000:
            self.hits.clear()
        h = self.hits[ip] = [t for t in self.hits.get(ip, []) if now - t < 60] + [now]
        return len(h) > n


# ---------- бот ----------
STEPS = [('src', 'Откуда? Напишите город отправки.'), ('dst', 'Куда? Город получателя, как в СДЭК.'),
         ('dims', 'Размеры в сантиметрах: длина, ширина, высота. Например: 30 20 15'), ('weight', 'Вес в килограммах. Например: 1,5'),
         ('sender', 'Отправитель: имя или название.'), ('recipient', 'Получатель: имя и фамилия.'),
         ('items', 'Товары, каждый с новой строки: название, количество, цена за штуку.\nНапример:\nКроссовки, 1, 4990'),
         ('pay', 'Как оплачивается заказ?')]


def parse(field, t):
    """Возвращает значение или бросает ValueError с понятным текстом."""
    t = t.strip()
    if field in ('dims', 'weight'):
        n = [float(x.replace(',', '.')) for x in re.findall(r'\d+(?:[.,]\d+)?', t)]
        if field == 'dims':
            if len(n) != 3 or not all(0 < x <= 300 for x in n):
                raise ValueError('Нужны три числа до 300. Например: 30 20 15')
            return ' × '.join(f'{x:g}'.replace('.', ',') for x in n) + ' см'
        if len(n) != 1 or not 0 < n[0] <= 200:
            raise ValueError('Нужно одно число, до 200 кг. Например: 1,5')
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
    if not 2 <= len(t) <= 100:
        raise ValueError('Нужно от 2 до 100 символов.')
    return t


def total(items):
    return sum(q * p for _, q, p in items)


def rub(x):
    s = f'{x:,.2f}'.replace(',', ' ').replace('.', ',')
    return (s[:-3] if s.endswith(',00') else s) + ' ₽'


HELP = 'Команды:\n/new — новый заказ\n/track — привязать трек-номер СДЭК\n/list — мои заказы\n/cancel — отменить ввод\n\nАдмин: /name /domain /seller'

SELLER_FIELDS = [
    ('seller_name', 'Название магазина', 'SELLER_NAME'),
    ('seller_legal', 'Юрлицо (ООО/ИП)', 'SELLER_LEGAL'),
    ('seller_inn', 'ИНН', 'SELLER_INN'),
    ('seller_contact', 'Телефон или email', 'SELLER_CONTACT'),
]


class Bot:
    def __init__(self, app):
        self.app, self.url = app, f'https://api.telegram.org/bot{app.cfg["BOT_TOKEN"]}/'

    def call(self, method, **p):
        return http_json(self.url + method, json.dumps(p).encode(), {'Content-Type': 'application/json'}, 65)['result']

    def send(self, chat, text, keys=None):
        p = {'chat_id': chat, 'text': text}
        if keys:
            p['reply_markup'] = {'inline_keyboard': [[{'text': t, 'callback_data': d}] for t, d in keys]}
        self.call('sendMessage', **p)

    def ask(self, chat, st):
        f, text = STEPS[st['i']]
        self.send(chat, text, [('Наложенный платёж', 'cod'), ('Предоплата', 'pre')] if f == 'pay' else None)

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
        if text.startswith('/start ') and not db.one('select 1 from staff where tg=?', chat):
            s = db.one('select * from staff where code=? and tg is null and active=1', text[7:].strip())
            if s:
                db.q('update staff set tg=?,code=null where id=?', chat, s['id'])
                app.log(s['name'], 'подключился к боту')
                return self.send(chat, f'{s["name"]}, доступ открыт.\n\n{HELP}')
        s = db.one('select * from staff where tg=? and active=1', chat)
        if not s:
            return self.send(chat, 'Бот только для сотрудников. Попросите у администратора ссылку для входа.')
        st = app.chats.get(chat)
        if text == '/cancel':
            app.chats.pop(chat, None)
            return self.send(chat, 'Ввод отменён.')
        admin_id = int(app.cfg['ADMIN_TG_ID']) if app.cfg.get('ADMIN_TG_ID', '').isdigit() else None
        if text in ('/name', '/domain', '/seller') and chat != admin_id:
            return self.send(chat, 'Эта команда доступна только администратору.')
        if text == '/seller':
            cur = '\n'.join(f'  {label}: {db.setting(key) or app.cfg.get(env, "не задано")}' for key, label, env in SELLER_FIELDS)
            app.chats[chat] = {'seller_step': 0}
            key, label, env = SELLER_FIELDS[0]
            val = db.setting(key) or app.cfg.get(env, '')
            return self.send(chat, f'Текущие данные продавца:\n{cur}\n\nВведите {label} (сейчас: {val or "не задано"}).\n/skip — оставить как есть, /cancel — отменить.')
        if text == '/name':
            app.chats[chat] = {'rename': 1}
            return self.send(chat, 'Напишите новое название сервиса (от 2 до 60 символов).')
        if text.startswith('/name '):
            if chat != admin_id:
                return self.send(chat, 'Эта команда доступна только администратору.')
            n = text[6:].strip()
            if 2 <= len(n) <= 60:
                db.set_setting('service_name', n)
                app.log(s['name'], 'сменил название на ' + n)
                return self.send(chat, f'Название изменено на «{n}».')
            return self.send(chat, 'Название должно быть от 2 до 60 символов.')
        if text == '/domain':
            app.chats[chat] = {'domain': 1}
            return self.send(chat, 'Напишите доменное имя, например: delivery.example.com')
        if text.startswith('/domain '):
            d = text[8:].strip().lower()
            if re.fullmatch(r'[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+', d):
                db.set_setting('domain', d)
                app.log(s['name'], 'привязал домен ' + d)
                return self.send(chat, f'Домен «{d}» сохранён.\n\nЧтобы он заработал:\n1. Добавьте CNAME-запись {d} → адрес вашего сервера\n2. Впишите PUBLIC_URL=https://{d} в config.env\n3. Перезапустите сервер\n4. Настройте HTTPS (например, через Caddy или nginx + Let\'s Encrypt)')
            return self.send(chat, 'Это не похоже на доменное имя. Пример: delivery.example.com')
        if st and 'rename' in st:
            if chat != admin_id:
                app.chats.pop(chat, None)
                return self.send(chat, 'Эта команда доступна только администратору.')
            n = text.strip()
            if 2 <= len(n) <= 60:
                db.set_setting('service_name', n)
                app.log(s['name'], 'сменил название на ' + n)
                app.chats.pop(chat, None)
                return self.send(chat, f'Название изменено на «{n}».')
            return self.send(chat, 'Название должно быть от 2 до 60 символов.')
        if st and 'domain' in st:
            if chat != admin_id:
                app.chats.pop(chat, None)
                return self.send(chat, 'Эта команда доступна только администратору.')
            d = text.strip().lower()
            if re.fullmatch(r'[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+', d):
                db.set_setting('domain', d)
                app.log(s['name'], 'привязал домен ' + d)
                app.chats.pop(chat, None)
                return self.send(chat, f'Домен «{d}» сохранён.\n\nЧтобы он заработал:\n1. Добавьте CNAME-запись {d} → адрес вашего сервера\n2. Впишите PUBLIC_URL=https://{d} в config.env\n3. Перезапустите сервер\n4. Настройте HTTPS (например, через Caddy или nginx + Let\'s Encrypt)')
            return self.send(chat, 'Это не похоже на доменное имя. Пример: delivery.example.com')
        if st and 'seller_step' in st:
            if chat != admin_id:
                app.chats.pop(chat, None)
                return self.send(chat, 'Эта команда доступна только администратору.')
            step = st['seller_step']
            if text != '/skip':
                val = text.strip()
                if len(val) > 100:
                    return self.send(chat, 'Слишком длинное значение (макс. 100 символов).')
                key, label, _ = SELLER_FIELDS[step]
                db.set_setting(key, val)
                app.log(s['name'], f'изменил {label} на {val}')
            step += 1
            if step >= len(SELLER_FIELDS):
                app.chats.pop(chat, None)
                cur = '\n'.join(f'  {label}: {db.setting(key) or app.cfg.get(env, "не задано")}' for key, label, env in SELLER_FIELDS)
                return self.send(chat, f'Данные продавца сохранены.\n{cur}')
            st['seller_step'] = step
            key, label, env = SELLER_FIELDS[step]
            val = db.setting(key) or app.cfg.get(env, '')
            return self.send(chat, f'Введите {label} (сейчас: {val or "не задано"}).\n/skip — оставить как есть, /cancel — отменить.')
        if text == '/new':
            st = app.chats[chat] = {'i': 0, 'd': {}}
            return self.ask(chat, st)
        if text == '/list':
            rows = db.q('select * from orders where staff=? order by created desc limit 10', s['id'])
            return self.send(chat, '\n'.join(f'{o["num"]}: {o["src"]} → {o["dst"]}, {last(o)}' for o in rows) or 'Заказов пока нет. Начните с /new')
        if text == '/track':
            app.chats[chat] = {'track': 1}
            return self.send(chat, 'Напишите через пробел номер заказа и трек-номер СДЭК.')
        if st and 'track' in st:
            a = text.split()
            o = len(a) == 2 and a[1].isdigit() and db.one('select * from orders where num=? and staff=?', a[0], s['id'])
            if not o:
                return self.send(chat, 'Не нашёл такой заказ среди ваших. Пример: 1234567890 10101010101')
            try:
                app.attach(o, a[1], s['name'])
            except CdekError as e:
                return self.send(chat, str(e))
            app.chats.pop(chat, None)
            return self.send(chat, f'Трек-номер проверен в СДЭК. Накладная для покупателя:\n{app.cfg["PUBLIC_URL"]}/n/{o["num"]}')
        if st and st['i'] < len(STEPS):
            f = STEPS[st['i']][0]
            try:
                st['d'][f] = parse(f, text)
            except ValueError as e:
                return self.send(chat, str(e))
            st['i'] += 1
            if st['i'] < len(STEPS):
                return self.ask(chat, st)
            d = st['d']
            items = '\n'.join(f'{n}, {q} шт., {rub(p)}' for n, q, p in d['items'])
            return self.send(chat, f'Проверьте заказ:\n{d["src"]} → {d["dst"]}\n{d["dims"]}, {d["weight"]:g} кг\nОтправитель: {d["sender"]}\nПолучатель: {d["recipient"]}\n{items}\nИтого: {rub(total(d["items"]))}\n{PAY[d["pay"]]}',
                             [('Создать', 'yes'), ('Отменить', '/cancel')])
        if st and text == 'yes':
            app.chats.pop(chat, None)
            num = app.create(s, st['d'])
            return self.send(chat, f'Заказ {num} создан.\n\nПокупатель увидит накладную, когда вы оформите посылку в СДЭК и привяжете трек-номер командой /track.')
        self.send(chat, HELP)

    def loop(self):
        off = 0
        while True:
            try:
                if not self.app.botname:
                    self.app.botname = self.call('getMe')['username']
                for u in self.call('getUpdates', offset=off, timeout=50):
                    off = u['update_id'] + 1
                    try:
                        self.handle(u)
                    except Exception as e:  # одно сообщение не должно остановить бота
                        print('Бот:', type(e).__name__)
            except Exception as e:  # текст ошибки может содержать токен
                print('Telegram недоступен:', type(e).__name__)
                time.sleep(5)


def last(o):
    return json.loads(o['cdek'])['statuses'][-1]['name'] if o['cdek'] else 'ждёт трек-номер'


# ---------- сайт ----------
E = lambda s: html.escape(str(s))
CSS = '''*{box-sizing:border-box;min-width:0}body{margin:0;background:#f3efe6;color:#1d2440;font:16px/1.5 "Segoe UI",Roboto,Arial,sans-serif}
.w{width:min(820px,100% - 32px);margin:auto}header{background:#24326b;color:#fff}header .w{display:flex;justify-content:space-between;align-items:center;gap:16px;min-height:62px}header a{color:#fff;text-decoration:none;font-weight:700;font-size:20px}
main{padding:32px 0 56px}h1{font-size:clamp(26px,5vw,38px);line-height:1.1;margin:0 0 12px}h2{font-size:18px;margin:26px 0 8px}
input,button,select{font:inherit;min-height:48px;border-radius:6px;border:1.5px solid #b9b4a6;padding:0 14px;background:#fff;color:inherit;max-width:100%}button{background:#e2572b;border-color:#e2572b;color:#fff;font-weight:700;cursor:pointer}button.s{background:#fff;color:#1d2440;border-color:#b9b4a6;font-weight:400;min-height:40px}
form.r{display:flex;gap:10px;flex-wrap:wrap}form.r input{flex:1 1 220px}
.p{background:#fff;border:1.5px solid #1d2440;padding:clamp(18px,4vw,34px);position:relative}.top{display:flex;justify-content:space-between;gap:16px;flex-wrap:wrap;border-bottom:1.5px solid #1d2440;padding-bottom:16px}.top b{font-size:22px}
.g{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:14px 24px;margin-top:18px}.g small,.m{color:#5d6278;font-size:14px}.g small{display:block}
table{width:100%;border-collapse:collapse}td,th{padding:8px 6px;border-bottom:1px solid #d9d4c7;text-align:left;vertical-align:top;overflow-wrap:anywhere}td.n,th.n{text-align:right;white-space:nowrap}.x{overflow-x:auto}.x td,.x th{overflow-wrap:normal}
ol{list-style:none;margin:0;padding:0}li{padding:8px 0 8px 24px;position:relative;border-left:2px solid #24326b;margin-left:6px}li::before{content:"";position:absolute;left:-7px;top:14px;width:12px;height:12px;border-radius:50%;background:#24326b}li:first-child{font-weight:700}li:first-child::before{background:#e2572b}li small{display:block;color:#5d6278;font-weight:400}
.t{background:#ffd84d;color:#1d2440;text-align:center;padding:8px;font-weight:700}.e{background:#fbe3dc;padding:12px 16px;border-radius:6px}a{color:#24326b}
@media print{header,.t+header,form{display:none}body{background:#fff}}'''


def when(iso):
    try:
        return datetime.fromisoformat(re.sub(r'([+-]\d\d)(\d\d)$', r'\1:\2', iso)).strftime('%d.%m.%Y %H:%M')
    except ValueError:
        return iso


def mask(name):
    a = name.split()
    return ' '.join([a[0]] + [x[0] + '.' for x in a[1:]])


def waybill(app, o):
    c, items = app.cfg, json.loads(o['items'])
    cd = json.loads(o['cdek']) if o['cdek'] else None
    rows = ''.join(f'<tr><td>{E(n)}</td><td class=n>{q}</td><td class=n>{rub(p)}</td></tr>' for n, q, p in items)
    if cd:
        st = '<ol>' + ''.join(f'<li>{E(s["name"])}<small>{E(when(s["at"]))} {E(s["city"])}</small></li>' for s in reversed(cd['statuses'])) + '</ol>'
        st += f'<p class=m>Данные СДЭК на {datetime.fromtimestamp(o["synced"]).strftime("%d.%m.%Y %H:%M")}.</p>'
        tr = E(o['track']) if app.test else f'<a href="{TRACK_URL}{E(o["track"])}" rel=noreferrer>{E(o["track"])}</a>'
        tr += '' if app.test else '<br><span class=m>Нажмите, чтобы проверить на сайте СДЭК</span>'
    else:
        st, tr = '<p>Посылка ещё не оформлена в СДЭК. Покупатель эту накладную пока не видит.</p>', 'ещё нет'
    cell = lambda k, v: f'<div><small>{k}</small>{v}</div>'
    return f'''<div class=p><div class=top><div><small class=m>Накладная</small><br><b>№ {E(o["num"])}</b></div><div><small class=m>Трек-номер СДЭК</small><br>{tr}</div></div>
<div class=g>{cell("Откуда", E(o["src"]))}{cell("Куда", E(o["dst"]))}{cell("Отправитель", E(o["sender"]))}{cell("Получатель", E(mask(o["recipient"])))}{cell("Размер", E(o["dims"]))}{cell("Вес", f"{o['weight']:g} кг".replace(".", ","))}{cell("Создана", datetime.fromtimestamp(o["created"]).strftime("%d.%m.%Y"))}{cell("Оплата", PAY[o["pay"]])}</div>
<h2>Товары</h2><table><tr><th>Название<th class=n>Кол-во<th class=n>За штуку</tr>{rows}<tr><td colspan=2><b>Итого</b></td><td class=n><b>{rub(total(items))}</b></td></tr></table>
<h2>Доставка</h2>{st}
<h2>Продавец</h2><p>{E(db.setting("seller_legal") or c.get("SELLER_LEGAL") or db.setting("seller_name") or c.get("SELLER_NAME", ""))}{", ИНН " + E(db.setting("seller_inn") or c.get("SELLER_INN", "")) if (db.setting("seller_inn") or c.get("SELLER_INN")) else ""}<br>{E(db.setting("seller_contact") or c.get("SELLER_CONTACT", ""))}</p>
<p class=m>Перевозит СДЭК. На этом сайте нет оплаты: не вводите данные карты по ссылкам из сообщений.</p></div>'''


class Web(BaseHTTPRequestHandler):
    app = None

    def log_message(self, *a):
        pass

    def out(self, body, code=200, head=()):
        name = E(self.app.db.setting('service_name') or self.app.cfg.get('SELLER_NAME') or 'Магазин')
        ban = '<div class=t>Тест. Это не настоящий заказ</div>' if self.app.test else ''
        b = f'<!DOCTYPE html><html lang=ru><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1"><meta name=robots content=noindex><title>{name}</title><style>{CSS}</style>{ban}<header><div class=w><a href="/">{name}</a></div></header><main class=w>{body}</main></html>'.encode()
        self.send_response(code)
        for k, v in [('Content-Type', 'text/html; charset=utf-8'), ('Content-Length', str(len(b))), ('Cache-Control', 'no-store'), ('X-Frame-Options', 'DENY'), ('X-Content-Type-Options', 'nosniff'), ('Referrer-Policy', 'same-origin'),
                     ('Content-Security-Policy', "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'"), *head]:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(b)

    def ip(self):
        # сервер слушает только localhost, поэтому заголовок может поставить лишь свой прокси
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

    def serve_frontend(self):
        fp = os.path.join(HERE, 'demo', 'index.html')
        if not os.path.exists(fp):
            return self.out('<h1>Фронтенд не найден</h1><p>Положите demo/index.html рядом с app.py.</p>', 404)
        b = open(fp, 'rb').read()
        self.send_response(200)
        for k, v in [('Content-Type', 'text/html; charset=utf-8'), ('Content-Length', str(len(b))), ('Cache-Control', 'no-store')]:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        u = urllib.parse.urlsplit(self.path)
        path, qs = u.path, urllib.parse.parse_qs(u.query)
        if path == '/' or path == '/index.html':
            return self.serve_frontend()
        if path == '/find':
            n = re.sub(r'\D', '', qs.get('num', [''])[0])
            return self.go('/n/' + n if n else '/')
        if m := re.fullmatch(r'/api/waybill/(\d{1,20})', path):
            if self.app.limited(self.ip()):
                return self.json_out({'error': 'Слишком много запросов. Попробуйте через минуту.'}, 429)
            o = self.app.db.one('select * from orders where num=? and track is not null', m[1])
            if not o:
                return self.json_out({'error': 'Накладная не найдена. Она появляется после оформления в СДЭК.'}, 404)
            items = json.loads(o['items'])
            db = self.app.db
            c = self.app.cfg
            return self.json_out({
                'num': o['num'], 'src': o['src'], 'dst': o['dst'],
                'sender': o['sender'], 'recipient': mask(o['recipient']),
                'dims': o['dims'], 'weight': o['weight'],
                'created': datetime.fromtimestamp(o['created']).strftime('%d.%m.%Y'),
                'pay': PAY[o['pay']], 'track': o['track'],
                'items': [{'name': i['name'], 'qty': i['qty'], 'price': i['price']} for i in items],
                'total': total(items),
                'statuses': json.loads(o['cdek']) if o.get('cdek') else [],
                'seller': {
                    'name': db.setting('seller_legal') or c.get('SELLER_LEGAL') or db.setting('seller_name') or c.get('SELLER_NAME', ''),
                    'inn': db.setting('seller_inn') or c.get('SELLER_INN', ''),
                    'contact': db.setting('seller_contact') or c.get('SELLER_CONTACT', ''),
                },
                'service': db.setting('service_name') or c.get('SELLER_NAME', 'Магазин'),
                'test': self.app.test,
            })
        if m := re.fullmatch(r'/api/settings', path):
            db = self.app.db
            c = self.app.cfg
            return self.json_out({
                'name': db.setting('service_name') or c.get('SELLER_NAME', 'Магазин'),
                'test': self.app.test,
            })
        if m := re.fullmatch(r'/n/(\d{1,20})', path):
            if self.app.limited(self.ip()):
                return self.out('<h1>Слишком много запросов</h1><p>Попробуйте через минуту.</p>', 429)
            o = self.app.db.one('select * from orders where num=? and track is not null', m[1])
            if not o:
                find = '<form class=r action="/find"><input name=num inputmode=numeric required maxlength=20 aria-label="Номер накладной" placeholder="Номер накладной"><button>Показать</button></form>'
                return self.out(f'<p class=e>Накладная № {m[1]} не найдена.</p>' + find, 404)
            return self.out(waybill(self.app, o))
        if path == '/admin' or path.startswith('/admin/'):
            s = self.session()
            if not s:
                return self.out('<h1>Вход в админку</h1><form class=r method=post action="/admin/login"><input type=password name=password required autocomplete=current-password aria-label="Пароль" placeholder="Пароль"><button>Войти</button></form>')
            if m := re.fullmatch(r'/admin/n/(\d+)', path):
                o = self.app.db.one('select * from orders where num=?', m[1])
                if o:
                    f = '' if o['track'] else f'<form class=r method=post action="/admin/track" style="margin-bottom:20px">{s["f"]}<input type=hidden name=num value={o["num"]}><input name=track inputmode=numeric required aria-label="Трек-номер СДЭК" placeholder="Трек-номер СДЭК"><button>Проверить и привязать</button></form>'
                    return self.out('<p><a href="/admin">← Все заказы</a></p>' + f + waybill(self.app, o))
            return self.out(self.admin(s))
        self.out('<h1>Страница не найдена</h1><p><a href="/">На главную</a></p>', 404)

    def admin(self, s, msg=''):
        db, bot = self.app.db, self.app.botname
        names = {x['id']: x['name'] for x in db.q('select * from staff')}
        orders = ''.join(f'<tr><td><a href="/admin/n/{o["num"]}">{o["num"]}</a><td>{E(o["src"])} → {E(o["dst"])}<td>{E(last(o))}<td>{E(names.get(o["staff"], ""))}<td class=n>{rub(total(json.loads(o["items"])))}</tr>' for o in db.q('select * from orders order by created desc limit 200'))
        def state(x):
            if not x['active']: return 'доступ закрыт'
            if x['tg']: return 'подключён'
            return f'ссылка для входа: https://t.me/{E(bot)}?start={x["code"]}' if bot else f'отправить боту: /start {x["code"]}'
        staff = ''.join(f'<tr><td>{E(x["name"])}<td>{state(x)}<td>' + (f'<form method=post action="/admin/off">{s["f"]}<input type=hidden name=id value={x["id"]}><button class=s>Закрыть доступ</button></form>' if x['active'] else '') + '</tr>' for x in db.q('select * from staff order by id'))
        log = ''.join(f'<tr><td>{datetime.fromtimestamp(x["at"]).strftime("%d.%m %H:%M")}<td>{E(x["who"])}<td>{E(x["what"])}</tr>' for x in db.q('select * from log order by at desc limit 15'))
        return f'''{f"<p class=e>{E(msg)}</p>" if msg else ""}<h1>Заказы</h1>{f"<div class=x><table><tr><th>Номер<th>Маршрут<th>Статус<th>Сотрудник<th class=n>Сумма</tr>{orders}</table></div>" if orders else "<p>Заказов пока нет. Их создают сотрудники в боте.</p>"}
<h2>Сотрудники</h2><form class=r method=post action="/admin/add">{s["f"]}<input name=name required maxlength=60 aria-label="Имя сотрудника" placeholder="Имя сотрудника"><button>Выдать доступ</button></form><div class=x><table>{staff}</table></div>
<h2>Последние действия</h2><div class=x><table>{log}</table></div><form method=post action="/admin/logout" style="margin-top:24px">{s["f"]}<button class=s>Выйти</button></form>'''

    def do_POST(self):
        app = self.app
        size = int(self.headers.get('Content-Length') or 0)
        if size > 10000:
            return self.out('<h1>Слишком большой запрос</h1>', 413)
        f = {k: v[0] for k, v in urllib.parse.parse_qs(self.rfile.read(size).decode('utf-8', 'replace')).items()}
        if self.path == '/admin/login':
            if app.limited('login' + self.ip(), 5):
                return self.out('<h1>Слишком много попыток</h1><p>Попробуйте через минуту.</p>', 429)
            h = lambda x: hashlib.sha256(x.encode()).digest()
            if not hmac.compare_digest(h(f.get('password', '')), h(app.cfg['ADMIN_PASSWORD'])):
                return self.out('<p class=e>Неверный пароль.</p><p><a href="/admin">Попробовать ещё раз</a></p>', 403)
            sid, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
            app.sessions = {k: v for k, v in app.sessions.items() if v['until'] > time.time()}
            app.sessions[sid] = {'until': time.time() + 43200, 'csrf': csrf, 'f': f'<input type=hidden name=csrf value="{csrf}">'}
            sec = '; Secure' if app.cfg.get('PUBLIC_URL', '').startswith('https') else ''
            return self.go('/admin', [('Set-Cookie', f's={sid}; HttpOnly; SameSite=Strict; Path=/admin; Max-Age=43200{sec}')])
        s = self.session()
        if not s or not hmac.compare_digest(f.get('csrf', '').encode(), s['csrf'].encode()):
            return self.out('<h1>Сессия закончилась</h1><p><a href="/admin">Войти снова</a></p>', 403)
        if self.path == '/admin/add' and 2 <= len(f.get('name', '').strip()) <= 60:
            app.db.q('insert into staff(name,code) values(?,?)', f['name'].strip(), secrets.token_urlsafe(18))
            app.log('Админ', 'выдал доступ: ' + f['name'].strip())
        elif self.path == '/admin/off':
            app.db.q('update staff set active=0,code=null where id=?', f.get('id'))
            app.log('Админ', 'закрыл доступ сотруднику № ' + f.get('id', ''))
        elif self.path == '/admin/track':
            o = app.db.one('select * from orders where num=?', f.get('num', ''))
            t = re.sub(r'\D', '', f.get('track', ''))
            try:
                if o:
                    app.attach(o, t, 'Админ')
                    return self.go('/admin/n/' + o['num'])
            except CdekError as e:
                return self.out(self.admin(s, str(e)))
        elif self.path == '/admin/logout':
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
    threading.Thread(target=app.sync_loop, daemon=True).start()
    if cfg.get('BOT_TOKEN'):
        threading.Thread(target=Bot(app).loop, daemon=True).start()
    else:
        print('BOT_TOKEN не задан, бот выключен.')
    port = int(cfg.get('PORT') or 8080)
    print(f'Сайт: http://localhost:{port}  Админка: http://localhost:{port}/admin')
    server(app, port).serve_forever()
