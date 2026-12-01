import csv
import json
import os
import re
from datetime import date, datetime, timezone
from decimal import Decimal
from collections import Counter
from urllib.parse import urlsplit
from pathlib import Path
from threading import Thread
from uuid import uuid4

import requests
from matplotlib.figure import Figure
from kivy.app import App
from kivy.clock import Clock
from kivy.core.window import Window
from kivy.metrics import dp
from kivy.properties import StringProperty
from kivy.uix.boxlayout import BoxLayout
from kivy.uix.button import Button
from kivy.uix.filechooser import FileChooserListView
from kivy.uix.label import Label
from kivy.uix.popup import Popup
from kivy.uix.scrollview import ScrollView
from kivy.uix.spinner import Spinner
from kivy.uix.tabbedpanel import TabbedPanel, TabbedPanelItem
from kivy.uix.textinput import TextInput

try:
    from kivy_garden.matplotlib.backend_kivyagg import FigureCanvasKivyAgg
except Exception:
    FigureCanvasKivyAgg = None

BASE = Path(__file__).resolve().parent
DB = BASE / 'ledger.json'
INC, EXP = 'Доход', 'Расход'
CATS = {
    INC: ['Продажи', 'Услуги', 'Инвестиции', 'Прочее'],
    EXP: ['Офис', 'Зарплаты', 'Маркетинг', 'Логистика', 'Налоги', 'Прочее']
}
GREEN, RED = (.42, .95, .64, 1), (1, .52, .52, 1)
DARK = (.10, .15, .20, 1)


def now(): return datetime.now(timezone.utc).isoformat(timespec='microseconds')


def rub(n): return f'{Decimal(n) / 100:,.2f}'.replace(',', ' ').replace('.', ',')


def day(r):
    value = r.get('date', r['created'][:10])
    return datetime.strptime(value, '%d.%m.%Y').date().isoformat() if '.' in value else value


def pretty(d): return date.fromisoformat(d).strftime('%d.%m.%Y')


def history(rows):
    return sorted((r for r in rows.values() if not r['deleted']), key=lambda r: (day(r), r['created'], r['id']),
                  reverse=True)


def totals(active): return [sum(r['cents'] for r in active if r['kind'] == k) for k in (INC, EXP)]


def checked(rows):
    if not isinstance(rows, dict): raise ValueError('Неверный формат журнала.')
    for k, r in rows.items():
        if (not isinstance(r, dict) or r.get('id') != k or r.get('kind') not in CATS or
                type(r.get('cents')) is not int or r['cents'] <= 0 or type(r.get('deleted')) is not bool or
                not all(isinstance(r.get(f), str) for f in ('cat', 'note', 'created', 'updated'))):
            raise ValueError('В журнале есть некорректная запись.')
        date.fromisoformat(day(r));
        datetime.fromisoformat(r['updated'])
    return rows


def merged(base, additions):
    out = dict(base)
    for k, r in additions.items():
        if k not in out or r['updated'] > out[k]['updated']: out[k] = r
    return out


def make(kind, cat, note, amount, when, old=None):
    amount = amount.strip().replace(',', '.')
    if not re.fullmatch(r'[0-9]{1,12}(\.[0-9]{1,2})?', amount) or Decimal(amount) <= 0:
        raise ValueError('Введите положительную сумму, например 450,50.')
    if not note.strip(): raise ValueError('Введите описание операции.')
    try:
        d = datetime.strptime(when.strip(), '%d.%m.%Y').date()
    except ValueError:
        raise ValueError('Введите существующую дату в формате ДД.ММ.ГГГГ.') from None
    t = now()
    return dict(id=old['id'] if old else uuid4().hex, created=old['created'] if old else t,
                updated=t, deleted=False, date=d.isoformat(), kind=kind, cat=cat, note=note.strip(),
                cents=int(Decimal(amount) * 100))


def cloud(direction, local, cfg):
    # (Логика Firebase оставлена без изменений, она корректна)
    url, key = cfg
    if not all(cfg): raise ValueError('Укажите адрес базы и Web API Key.')
    if not re.fullmatch(r'https://[\w-]+(?:\.[\w-]+)*\.(?:firebaseio\.com|firebasedatabase\.app)/?', url):
        raise ValueError('Нужен HTTPS-адрес Realtime Database (без пути и .json).')
    try:
        import hashlib
        folder = Path(os.getenv('LOCALAPPDATA') or Path.home()) / 'FinanceTrackerSessions'
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        session = folder / (hashlib.sha256(url.rstrip('/').encode()).hexdigest() + '.json')
        if session.exists():
            token = json.loads(session.read_text(encoding='utf8'))['refresh']
            a = requests.post('https://securetoken.googleapis.com/v1/token', params={'key': key},
                              data={'grant_type': 'refresh_token', 'refresh_token': token}, timeout=15)
            a.raise_for_status();
            result = a.json();
            user = {'localId': result['user_id'], 'idToken': result['id_token']};
            refresh = result['refresh_token']
        else:
            a = requests.post('https://identitytoolkit.googleapis.com/v1/accounts:signUp', params={'key': key},
                              json={'returnSecureToken': True}, timeout=15)
            a.raise_for_status();
            user = a.json();
            refresh = user['refreshToken']
        import tempfile
        with tempfile.NamedTemporaryFile(mode='w', dir=folder, delete=False, encoding='utf8') as f:
            json.dump({'refresh': refresh}, f)
        os.replace(f.name, session)
        endpoint = f"{url.rstrip('/')}/users/{user['localId']}/ledger.json";
        params = {'auth': user['idToken']}
        for _ in range(3):
            g = requests.get(endpoint, params=params, headers={'X-Firebase-ETag': 'true'}, timeout=15);
            g.raise_for_status()
            raw = g.json();
            remote = checked({} if raw is None else raw)
            if direction == 'down': return merged(local, remote)
            data = merged(remote, local)
            if data == remote: return None
            p = requests.put(endpoint, params=params, headers={'if-match': g.headers['ETag']}, json=data, timeout=15)
            if p.status_code != 412: p.raise_for_status(); return None
        raise ValueError('Данные изменились параллельно. Повторите отправку.')
    except requests.RequestException as e:
        resp = e.response
        if resp is None:
            host = urlsplit(getattr(e.request, 'url', '') or '').hostname or 'Firebase'
            if isinstance(e, requests.exceptions.SSLError):
                reason = 'Не удалось проверить сертификат HTTPS.'
            elif isinstance(e, requests.exceptions.ProxyError):
                reason = 'Не удалось подключиться через прокси.'
            elif isinstance(e, requests.exceptions.Timeout):
                reason = 'Истекло время ожидания ответа.'
            else:
                reason = 'Не удалось установить соединение. Проверьте адрес, DNS и доступ к сети.'
            raise ValueError(f'{host}: {reason}') from None
        detail = ''
        try:
            err = resp.json().get('error', '');
            detail = err.get('message', '') if isinstance(err, dict) else str(err)
        except (ValueError, AttributeError):
            pass
        detail = re.sub(r'AIza[\w-]+', '[ключ скрыт]', detail)[:180]
        stage = 'Вход' if 'identitytoolkit.googleapis.com' in resp.url else (
            'Обновление входа' if 'securetoken.googleapis.com' in resp.url else 'Обмен с базой')
        raise ValueError(f'{stage}: Firebase {resp.status_code}\n{detail or "Сервер не прислал описание."}') from None


def import_rows(path, original):
    def signature(r):
        return day(r), r['kind'], r['cat'], r['note'], r['cents']

    counts = Counter(signature(r) for r in history(original))
    result = dict(original)
    with path.open(encoding='utf-8-sig', newline='') as f:
        reader = csv.DictReader(f, delimiter=';', strict=True)
        fields = ['Дата', 'Тип', 'Категория', 'Описание', 'Сумма, руб.']
        if reader.fieldnames != fields:
            raise ValueError(f'Нужен CSV в формате кнопки «Экспорт CSV». Ожидаемые заголовки: {";".join(fields)}')
        for row in reader:
            try:
                if None in row or None in row.values(): raise ValueError('Неверное число полей.')
                d, k, c, n, v = (row[x].strip() for x in fields)
                if k not in CATS or not c: raise ValueError('Проверьте тип и категорию.')
                if n.startswith(("'=", "'+", "'-", "'@")): n = n[1:]
                r = make(k, c, n, v.replace(' ', '').replace(chr(160), ''), d)
            except ValueError as e:
                raise ValueError(f'Строка {reader.line_num}: {e}') from None
            sig = signature(r)
            if counts[sig]:
                counts[sig] -= 1
            else:
                result[r['id']] = r
    return result


def graph(active):
    a, b = totals(active)
    fig = Figure(figsize=(9, 4.1), dpi=115, layout='constrained')
    pie, bar = fig.subplots(1, 2)
    colors = ['#14864e', '#cf3545']
    names = ['Доходы', 'Расходы']
    pie.set_title('Доли в общем обороте')
    bar.set_title('Суммы за всё время')
    items = [(v, c, n) for v, c, n in zip((a, b), colors, names) if v]
    if items:
        wedges, *_ = pie.pie([v for v, c, n in items], colors=[c for v, c, n in items], startangle=90)
        pie.legend(wedges, [f'{n}: {v / (a + b):.1%}'.replace('.', ',') for v, c, n in items], loc='lower center',
                   bbox_to_anchor=(.5, -.15), frameon=False)
    else:
        pie.text(.5, .5, 'Нет операций', transform=pie.transAxes, ha='center')
        pie.axis('off')
    bars = bar.bar(names, [a / 100, b / 100], color=colors, width=.58)
    bar.set_ylabel('Рубли')
    bar.set_ylim(0, max(1, max(a, b) / 100 * 1.22))
    bar.set_axisbelow(True)
    bar.grid(axis='y', alpha=.2)
    bar.bar_label(bars, labels=[rub(a), rub(b)], padding=3)
    return fig


def box(vertical=True, **kw): return BoxLayout(orientation='vertical' if vertical else 'horizontal', spacing=dp(6),
                                               **kw)


def fixed(h): return dict(size_hint_y=None, height=dp(h))


def btn(text, fn, **kw):
    b = Button(text=text, **kw);
    b.bind(on_release=lambda *_: fn());
    return b


def field(text='', hint='', **kw): return TextInput(text=text, hint_text=hint, multiline=False, **fixed(42), **kw)


def notify(text):
    msg = Label(text=text, halign='center');
    msg.bind(size=lambda w, s: setattr(w, 'text_size', (s[0] - dp(24), None)))
    p = Popup(title='Бизнес-трекер', size_hint=(.82, .43))
    body = box()
    body.add_widget(msg)
    body.add_widget(btn('Закрыть', p.dismiss, **fixed(40)))
    p.content = body
    p.open()


class Line(Button):
    record_id = StringProperty('')

    def on_release(self): App.get_running_app().editor(self.record_id)


class BusinessTracker(App):
    title = 'Бизнес-трекер · Журнал операций'

    def build(self):
        Window.clearcolor = (.055, .08, .11, 1)
        self.rows = {}
        self.read_error = None
        try:
            if DB.exists():
                data = json.loads(DB.read_text(encoding='utf-8-sig'))
                self.rows = checked((data['ledger'] if 'ledger' in data else data)['rows'])
        except (ValueError, TypeError, KeyError, OSError) as e:
            self.read_error = f'Журнал не прочитан. Исходный файл не изменён.\n{e}'

        root = box(padding=dp(10))
        self.summary = Label(font_size='19sp', **fixed(44))
        root.add_widget(self.summary)

        tools = box(False, **fixed(44))
        root.add_widget(tools)
        tools.add_widget(btn('+ Добавить операцию', self.editor))
        tools.add_widget(btn('Экспорт CSV', self.export))
        tools.add_widget(btn('Импорт CSV', self.import_csv))

        self.tabs = TabbedPanel(do_default_tab=False, tab_width=dp(121), tab_height=dp(43))
        root.add_widget(self.tabs)

        page = self.page('История')
        first = self.tabs.tab_list[0]
        self.count = Label(**fixed(28))
        page.add_widget(self.count)
        self.rv = ScrollView(do_scroll_x=False)
        self.lines = box(size_hint_y=None)
        self.lines.bind(minimum_height=self.lines.setter('height'))
        self.rv.add_widget(self.lines)
        page.add_widget(self.rv)

        self.analytics = self.page('Аналитика')
        self.plot_tab = self.tabs.tab_list[0]
        self.dirty = True
        self.plot_tab.bind(state=lambda w, s: self.paint() if s == 'down' else None)

        self.inputs = {}
        self.cloud_page('up')
        self.cloud_page('down')

        Clock.schedule_once(lambda dt: self.tabs.switch_to(first), 0)
        self.refresh()
        return root

    def on_start(self):
        if self.read_error:
            self.root.disabled = True
            notify(self.read_error)

    def page(self, name):
        tab = TabbedPanelItem(text=name)
        body = box(padding=dp(8))
        tab.add_widget(body)
        self.tabs.add_widget(tab)
        return body

    # === ИСПРАВЛЕННЫЙ МЕТОД PAINT ===
    def paint(self):
        if not self.dirty:
            return
        self.analytics.clear_widgets()
        if FigureCanvasKivyAgg is None:
            self.analytics.add_widget(
                Label(text="Графики недоступны: выполните 'pip install kivy-garden.matplotlib'", halign='center'))
        else:
            fig = graph(history(self.rows))
            self.analytics.add_widget(FigureCanvasKivyAgg(fig))
        self.dirty = False

    # =================================

    def refresh(self):
        active = history(self.rows)
        a, b = totals(active)
        self.summary.text = f'Баланс: {rub(a - b)} руб.   |   +{rub(a)}   /   −{rub(b)}'
        self.count.text = f'Операций: {len(active)}   ·   Новые даты сверху' if active else 'История пуста. Нажмите «Добавить операцию».'
        self.lines.clear_widgets()
        for r in active:
            sign = '+' if r['kind'] == INC else '−'
            text = f"{pretty(day(r))}   ·   {r['kind']}   ·   {r['cat']}   ·   {sign}{rub(r['cents'])} руб.\n{r['note']}"
            self.lines.add_widget(
                Line(record_id=r['id'], text=text, color=GREEN if r['kind'] == INC else RED, background_normal='',
                     background_color=DARK, **fixed(60)))
        self.rv.scroll_y = 1
        self.dirty = True
        if self.tabs.current_tab is self.plot_tab:
            self.paint()

    def commit(self, data):
        tmp = DB.with_suffix('.tmp')
        tmp.write_text(json.dumps({'ledger': {'rows': data}}, ensure_ascii=False), encoding='utf-8')
        tmp.replace(DB)
        self.rows = data
        self.refresh()

    def editor(self, uid=None):
        r = self.rows.get(uid)
        p = Popup(title='Редактировать операцию' if r else 'Новая операция', size_hint=(.85, .87))
        body = box(padding=dp(8))
        p.content = body
        kind = Spinner(text=r['kind'] if r else EXP, values=(INC, EXP))
        cat = Spinner(text=r['cat'] if r else CATS[EXP][0], values=CATS[kind.text])
        line = box(False, **fixed(42))
        line.add_widget(kind)
        line.add_widget(cat)
        body.add_widget(line)

        def switch(w, k):
            cat.values = CATS[k]
            cat.text = cat.values[0]

        kind.bind(text=switch)

        note = field(r['note'] if r else '', 'Например: бумага для офиса')
        amount = field(rub(r['cents']).replace(' ', '') if r else '', 'Например: 450,50')
        when = field(pretty(day(r)) if r else pretty(date.today().isoformat()))

        for title, w in [('Дата · ДД.ММ.ГГГГ', when), ('Описание', note), ('Сумма · рубли', amount)]:
            body.add_widget(Label(text=title, **fixed(24)))
            body.add_widget(w)

        body.add_widget(Label())
        actions = box(False, **fixed(44))
        body.add_widget(actions)

        def save():
            try:
                row = make(kind.text, cat.text, note.text, amount.text, when.text, r)
                self.commit({**self.rows, row['id']: row})
                p.dismiss()
            except (OSError, ValueError) as e:
                notify(str(e))

        actions.add_widget(btn('Сохранить', save))
        actions.add_widget(btn('Отмена', p.dismiss))

        if r:
            def confirm():
                q = Popup(title='Удалить эту операцию?', size_hint=(.75, .32))
                buttons = box(False)
                q.content = buttons

                def erase():
                    try:
                        self.commit({**self.rows, uid: dict(r, deleted=True, updated=now())})
                        q.dismiss()
                        p.dismiss()
                    except OSError as e:
                        notify(str(e))

                buttons.add_widget(btn('Удалить', erase))
                buttons.add_widget(btn('Отмена', q.dismiss))
                q.open()

            actions.add_widget(btn('Удалить', confirm))
        p.open()

    def import_csv(self):
        chooser = FileChooserListView(path=str(BASE), filters=['*.csv', '*.CSV'])
        body = box()
        body.add_widget(chooser)
        actions = box(False, **fixed(44))
        body.add_widget(actions)
        popup = Popup(title='Выберите CSV-файл', content=body, size_hint=(.92, .88))

        def load():
            if not chooser.selection:
                return notify('Сначала выберите файл.')
            try:
                data = import_rows(Path(chooser.selection[0]), self.rows)
                count = len(data) - len(self.rows)
                if count:
                    self.commit(data)
            except (OSError, ValueError, csv.Error) as e:
                return notify(str(e))
            popup.dismiss()
            notify(f'Добавлено операций: {count}. Совпадающие записи пропущены.')

        actions.add_widget(btn('Импортировать', load))
        actions.add_widget(btn('Отмена', popup.dismiss))
        popup.open()

    def export(self):
        target = BASE / 'operations.csv'
        try:
            with target.open('w', encoding='utf-8-sig', newline='') as f:
                w = csv.writer(f, delimiter=';')
                w.writerow(['Дата', 'Тип', 'Категория', 'Описание', 'Сумма, руб.'])
                for r in history(self.rows):
                    note = r['note']
                    note = "'" + note if note.lstrip().startswith(('=', '+', '-', '@')) else note
                    w.writerow([pretty(day(r)), r['kind'], r['cat'], note, rub(r['cents']).replace(' ', '')])
            notify(f'Экспортировано операций: {len(history(self.rows))}\n{target}')
        except OSError as e:
            notify(str(e))

    def cloud_page(self, d):
        up = d == 'up'
        body = self.page('В облако' if up else 'Из облака')
        body.add_widget(
            Label(text='Отправка локальных изменений в Firebase' if up else 'Загрузка изменений из Firebase в журнал',
                  **fixed(44)))
        names = ('FB_URL', 'FB_KEY')
        controls = []
        for k, h in zip(names, ('HTTPS-адрес Realtime Database', 'Web API Key')):
            w = field(os.getenv(k, ''), h)
            controls.append(w)
            body.add_widget(w)
        self.inputs[d] = controls
        if not up:
            for first, second in zip(self.inputs['up'], controls):
                first.bind(text=lambda w, t, peer=second: setattr(peer, 'text', t) if peer.text != t else None)
                second.bind(text=lambda w, t, peer=first: setattr(peer, 'text', t) if peer.text != t else None)
        body.add_widget(Label(text='Записи объединяются по ID. При конфликте сохраняется более позднее изменение.',
                              text_size=(dp(320), None), halign='center'))
        body.add_widget(
            btn('Отправить в облако' if up else 'Загрузить из облака', lambda: self.exchange(d), **fixed(46)))

    def exchange(self, d):
        fields = self.inputs[d]
        cfg = [w.text.strip() for w in fields]
        self.root.disabled = True
        current = dict(self.rows)
        self.summary.text = 'Обмен с Firebase…'

        def finish(data, msg):
            self.root.disabled = False
            try:
                if data is not None:
                    self.commit(data)
                else:
                    self.refresh()
            except OSError as e:
                msg = f'Не удалось сохранить журнал: {e}'
                self.refresh()
            notify(msg)

        def worker():
            try:
                data = cloud(d, current, cfg)
                msg = 'Изменения отправлены в облако.' if d == 'up' else 'Локальная история обновлена.'
            except ValueError as e:
                data, msg = None, str(e)
            except Exception:
                data, msg = None, 'Неожиданный ответ Firebase. Журнал не изменён.'
            Clock.schedule_once(lambda dt: finish(data, msg))

        Thread(target=worker, daemon=True).start()


if __name__ == '__main__':
    BusinessTracker().run()
