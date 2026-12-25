"""Проверка без интернета: Telegram и СДЭК подменяются только внутри этого теста."""
import http.client, os, re, tempfile, threading, unittest, urllib.parse
import app as A

CFG = {'SELLER_NAME': 'Forwardmer', 'ADMIN_PASSWORD': 'test-password', 'CDEK_MODE': 'test', 'PUBLIC_URL': 'http://x', 'BOT_TOKEN': 't'}
OK = {'from': 'Москва', 'to': 'Казань', 'statuses': [{'code': 'CREATED', 'name': 'Создан', 'at': '2026-12-25T10:00:00+0000', 'city': 'Москва'},
      {'code': 'RECEIVED_AT_SHIPMENT_WAREHOUSE', 'name': 'Принят на склад отправителя', 'at': '2026-12-25T12:00:00+0000', 'city': 'Москва'}]}


class T(unittest.TestCase):
    def setUp(self):
        self.a = A.App(dict(CFG), os.path.join(tempfile.mkdtemp(), 'd.db'))
        self.b, self.sent = A.Bot(self.a), []
        self.b.call = lambda m, **p: self.sent.append(p.get('text'))
        def order(t):
            if t == '404': raise A.CdekError('СДЭК не нашёл такой заказ по вашему договору.')
            return dict(OK, to='Сочи') if t == '222' else OK
        self.a.cdek.order = order
        self.s = A.server(self.a, 0)
        threading.Thread(target=self.s.serve_forever, daemon=True).start()

    def tearDown(self):
        self.s.shutdown(); self.s.server_close()

    def say(self, *msgs, chat=1):
        for t in msgs:
            self.b.handle({'message': {'chat': {'id': chat, 'type': 'private'}, 'text': t}})
        return self.sent[-1]

    def req(self, method, path, body=None, cookie=''):
        c = http.client.HTTPConnection('127.0.0.1', self.s.server_port)
        c.request(method, path, urllib.parse.urlencode(body or {}), {'Cookie': cookie})
        r = c.getresponse()
        return r.status, r.read().decode(), r.headers

    def login(self):
        ck = self.req('POST', '/admin/login', {'password': 'test-password'})[2]['Set-Cookie'].split(';')[0]
        return ck, re.search(r'csrf value="([^"]+)', self.req('GET', '/admin', cookie=ck)[1])[1]

    def make(self):
        ck, cs = self.login()
        self.req('POST', '/admin/add', {'csrf': cs, 'name': 'Олег'}, ck)
        self.say('/start ' + self.a.db.one('select code from staff')[0])
        self.say('/new', 'Москва', 'г. Казань', '30 20 15', '1,5', 'Склад', '<b>Анна</b> Петрова', 'Кроссовки, 2, 4 990\nНоски, 1, 100,50', 'cod', 'yes')
        return ck, cs, self.a.db.one('select num from orders')[0]

    def test_flow(self):
        ck, cs, n = self.make()
        self.assertEqual(self.req('GET', '/n/' + n)[0], 404)            # без трека не видно
        self.assertIn('не видит', self.req('GET', '/admin/n/' + n, cookie=ck)[1])
        self.assertIn('не нашёл', self.say('/track', n + ' 404'))
        self.assertIn('не совпадают', self.say(n + ' 222'))
        self.assertEqual(self.req('GET', '/n/' + n)[0], 404)
        self.assertIn('/n/' + n, self.say(n + ' 111'))
        code, page, _ = self.req('GET', '/n/' + n)
        self.assertEqual(code, 200)
        for x in ('Принят на склад', '10 080,50 ₽', 'Тест', '&lt;b&gt;Анна&lt;/b&gt; П.'): self.assertIn(x, page)
        self.assertNotIn('Петрова', page)

    def test_access(self):
        self.assertIn('только для сотрудников', self.say('/new', chat=9))
        self.assertEqual(self.req('POST', '/admin/add', {'name': 'Хакер'})[0], 403)
        ck, cs, n = self.make()
        self.assertEqual(self.req('POST', '/admin/add', {'name': 'Х', 'csrf': 'bad'}, ck)[0], 403)
        self.req('POST', '/admin/off', {'csrf': cs, 'id': 1}, ck)
        self.assertIn('только для сотрудников', self.say('/list'))

    def test_limits_and_input(self):
        self.assertEqual([self.req('POST', '/admin/login', {'password': 'x'})[0] for _ in range(6)], [403] * 5 + [429])
        self.assertEqual([self.req('GET', '/n/1')[0] for _ in range(21)][-1], 429)
        for f, t in (('dims', '30 20'), ('weight', 'abc'), ('items', 'Кроссовки'), ('pay', 'x')):
            with self.assertRaises(ValueError): A.parse(f, t)
        self.assertTrue(A.check_config(dict(CFG, CDEK_MODE='live')))
        self.assertFalse(A.check_config(CFG))


if __name__ == '__main__':
    unittest.main()
