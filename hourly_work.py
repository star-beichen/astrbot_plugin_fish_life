"""小鱼生活的时薪班次。世界负责路线和抵达凭证；工资只由生活存档结算。"""
from __future__ import annotations

import asyncio
import copy
import re
import time
import uuid

from astrbot.api import logger


# 地点 id 与小鱼世界一致。所有入口只传地点和分钟，不能自报时薪或开工时间。
# 名称、店名、岗位说明、时薪、图标、开关门、每小时额外消耗饱腹、可用别名。
JOBS = {
    'cinema': ('影院检票', '小电影院', '检票、引座和整理影厅', 36, '🎟️', 10, 23, 6, ('电影院', '影院', '检票')),
    'cafe': ('咖啡店帮工', '街角咖啡', '准备饮品、收桌和招呼客人', 33, '☕', 8, 23, 7, ('咖啡店', '咖啡馆')),
    'bookshop': ('整理书架', '街角书店', '整理书架、给新书贴标签', 30, '📚', 9, 21, 5, ('书店', '书铺')),
    'flower': ('帮花店干活', '花店', '修剪花枝和包花束', 40, '💐', 8, 20, 6, ('花铺',)),
    'street': ('便利店打工', '楼下便利店', '理货、补货和收银', 32, '🏪', 0, 24, 8, ('便利店', '街口', '楼下街口')),
    'market': ('帮摊主搬货', '集市大街', '帮摊主卸货、整理摊位', 36, '🧺', 6, 18, 10, ('集市', '市场', '菜场')),
}


def job_key(text):
    q = str(text or '').strip().lower()
    if q in JOBS:
        return q
    matches = [k for k, j in JOBS.items() if any(t in q for t in (j[0], j[1], *j[-1]))]
    return matches[0] if len(matches) == 1 else ''


def is_work_text(text):
    q = str(text or '').strip()
    # 家里也可以整理自己的书架，不能把普通家务自动变成外出兼职。
    return bool(re.search('打工|兼职|上班|去做小时工|去做钟点工|影院检票|咖啡店帮工|帮摊主搬货|帮花店干活', q))


def result(ok, message, **extras):
    return dict(ok=ok, message=message, **extras)


def active_job(s):
    doing = s.get('doing')
    return doing if isinstance(doing, dict) and doing.get('job_id') in JOBS else None


def shift_progress(doing, now):
    started, until = doing['started'], doing['until']
    minutes = int(doing['work_minutes'])
    done = minutes if now >= until else min(minutes, max(0, int((now - started) // 60)))
    rate = int(doing['hourly_rate'])
    return {'id': doing['activity_id'], 'name': doing['what'], 'place': doing['place'],
            'place_id': doing['job_id'], 'started': started, 'until': until,
            'minutes': minutes, 'rate': rate, 'elapsed_min': done,
            'left_min': minutes - done, 'accrued': done * rate // 60, 'expected': minutes * rate // 60}


class HourlyWork:
    def _schedule_work_boundary(self):
        """按实际到店/结束时间单次唤醒，避免独处轮询休眠、等模型期间延迟发薪。"""
        old = getattr(self, '_work_timer', None)
        if old is not None:
            old.cancel()
        self._work_timer = None
        ticket = self.state.get('work_pending') or {}
        deadline = ticket.get('arrives') or (active_job(self.state) or {}).get('until')
        if not deadline:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        def boundary():
            self._work_timer = None
            try:
                self.work_pulse()
                link = self._work_bridge()
                if link and hasattr(link, 'bridge_sync_now'):
                    link.bridge_sync_now()
            except Exception as exc:
                logger.warning('[fishlife] 打工到点更新失败，保留班次重试：%r', exc)
            finally:
                if self._work_busy(self.state) and not self._work_timer:
                    self._schedule_work_boundary()
        delay = float(deadline) - time.time()
        self._work_timer = loop.call_later(delay + 0.05 if delay > 0 else 30, boundary)

    def _work_services(self):
        """只读当前已启用的插件实例。重载后不缓存失效对象。"""
        try:
            metas = getattr(getattr(self, 'context', None), 'get_all_stars', lambda: [])()
            if not metas:
                from astrbot.core.star.star import star_map
                metas = star_map
            for meta in (metas.values() if isinstance(metas, dict) else metas):
                plugin = getattr(meta, 'star_cls', None)
                if plugin is not None and plugin is not self and not isinstance(plugin, type) and getattr(meta, 'activated', True):
                    yield plugin
        except (ImportError, AttributeError, TypeError):
            return

    def _work_bridge(self):
        return next((p for p in self._work_services() if callable(getattr(p, 'bridge_set_activity', None))
                     and callable(getattr(p, 'bridge_snapshot', None))), None)

    def _work_map(self):
        bridge = self._work_bridge()
        if bridge is None:
            return {}
        try:
            if not hasattr(bridge, 'bridge_work_map'):
                return {'error': '请把世界和世界连通一起更新到 1.6.0。'}
            return bridge.bridge_work_map() or {}
        except Exception as exc:
            logger.warning('[fishlife] 打工路线读取失败：%r', exc)
            return {'error': '暂时读不到世界地图，请稍后再试。'}

    def _work_sleeping(self):
        for p in self._work_services():
            fn = getattr(p, 'emotion_snapshot', None)
            if callable(fn):
                try:
                    status = fn(umo=self._owner_umo_guess()) or {}
                    if status.get('enabled', True) and (status.get('asleep') or status.get('in_nap')):
                        return True
                except Exception:
                    continue
        return False

    @staticmethod
    def _positions(now, city):
        rows = []
        lt = time.localtime(now)
        for key, (name, shop, role, rate, icon, start, end, cost, _) in JOBS.items():
            walking = int((city.get('walk') or {}).get(key, 0))
            always = (start, end) == (0, 24) or not city.get('respect_hours', True)
            opened = always or start <= lt.tm_hour < end
            max_min = 240
            if not always:
                close = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, end, 0, 0, 0, 0, -1))
                max_min = max(0, min(240, int((close - now) // 60) - walking)) if opened else 0
            rows.append({'id': key, 'name': name, 'place': shop, 'role': role, 'rate': rate,
                         'icon': icon, 'hours': '全天' if always else f'{start:02}:00–{end:02}:00',
                         'open': opened, 'max_minutes': max_min, 'walk': walking, 'stamina': cost})
        return rows

    @staticmethod
    def _work_busy(s):
        return bool(s.get('work_pending') or active_job(s))

    def work_status(self, city=None):
        """纯展示，传入地图时不回调桥，避免快照递归。"""
        now, s = time.time(), self.state
        if city is None:
            city = self._work_map()
        current = active_job(s)
        history = s.get('work_history') or []
        today = time.strftime('%Y-%m-%d', time.localtime(now))
        msg = city.get('error') or ('异地先步行到店，路上不计薪。' if city.get('connected') else '独立模式：直接到店上班。')
        if s.get('work_pending') and not city.get('connected'):
            msg = '预约正在等世界连通恢复，核对到店记录后再计薪；也可以取消预约。'
        elif city.get('travel') and not s.get('work_pending'):
            msg = '正在出行，到达后才能上班。'
        return {'enabled': bool(s.get('work_enabled', True)), 'auto': bool(s.get('work_auto', True)),
                'auto_life': self._auto_life_enabled(), 'positions': self._positions(now, city),
                'active': shift_progress(current, now) if current else None,
                'pending': dict(s['work_pending']) if s.get('work_pending') else None,
                'history': [dict(x) for x in reversed(history[-10:])],
                'today': sum(x['amount'] for x in history if time.strftime('%Y-%m-%d', time.localtime(x['at'])) == today),
                'message': msg}

    @staticmethod
    def _work_line(s, now):
        pending = s.get('work_pending')
        if pending:
            return f"已预约{pending['name']}，正在去{pending['place']}，到店前不计薪。"
        doing = active_job(s)
        if doing and doing['until'] > now:
            a = shift_progress(doing, now)
            return (f"在{a['place']}做{a['name']}，{a['rate']} 币/小时，已工作 {a['elapsed_min']} 分钟，"
                    f"还剩 {a['left_min']} 分钟，已计 {a['accrued']} 币，下班才到账。")
        return ''

    def _work_refused(self, s, key):
        for item in s.get('refusals') or []:
            if not isinstance(item, dict):
                continue
            what = str(item.get('what') or '').strip()
            if what == JOBS[key][0] or (is_work_text(what) and job_key(what) in ('', key)):
                return True
        return False

    def _work_start(self, place, minutes, source):
        s = self.state
        now = time.time()
        if not s.get('work_enabled', True) or (source == 'auto' and not s.get('work_auto', True)):
            return result(False, '打工已关闭，可以在生活页的打工窗口开启。')
        if self._auto_life_busy(s, now):
            return result(False, self._work_line(s, now) or '手头还有事，先结束当前活动。')
        if re.search(r'不想|不去|拒绝|不打工|不做|不愿|不接|不去上班', str(place)):
            return result(False, '这次不接班，没有改变位置。')
        if self._work_sleeping():
            return result(False, '还在睡觉，醒来后再去上班。')
        key = job_key(place)
        if not key:
            return result(False, '请选择电影院、咖啡店、书店、花店、便利店或集市。')
        if self._work_refused(s, key):
            return result(False, '之前说过不想做这份工作，改主意后再用 allow_doing 取消拒绝。')
        if not re.fullmatch(r'[0-9]{1,3}(?:\.0+)?', str(minutes)) or not 10 <= int(float(minutes)) <= 240:
            return result(False, '每班请选 10 到 240 个整分钟。')
        mins = int(float(minutes))
        city = self._work_map()
        if city.get('error'):
            return result(False, city['error'])
        if city.get('travel') or city.get('activity'):
            return result(False, '她正在出行或参加活动，请等结束后再开工。')
        row = next(x for x in self._positions(now, city) if x['id'] == key)
        if not row['open']:
            return result(False, f"{row['place']}还没营业，营业时间 {row['hours']}。")
        if row['max_minutes'] < mins:
            return result(False, f"扣除路程后，打烊前还剩 {row['max_minutes']} 分钟，请缩短班次或换一家。")
        ticket = {k: row[k] for k in ('name', 'place', 'icon', 'rate')}
        ticket.update(id='shift-' + uuid.uuid4().hex, place_id=key, minutes=mins, source=source)
        if city.get('connected') and city.get('place_id') != key:
            if source == 'world':
                return result(False, '地点已变，请到对应店铺后再上班。')
            bridge = self._work_bridge()
            travel = bridge.bridge_work_trip(key, ticket['id'], mins) if bridge else None
            if not travel or not travel.get('ok'):
                return result(False, (travel or {}).get('message') or '未能出发，未开始计薪。')
            ticket['arrives'] = float(travel['arrives'])
            s['work_pending'] = ticket
            if not self._persist_state():
                s.pop('work_pending', None)
                bridge.bridge_cancel_work_trip(ticket['id'])
                return result(False, '预约未保存，未开工。')
            return result(True, f"正在步行去{ticket['place']}，约 {travel['minutes']} 分钟后开始{mins}分钟的班次，路上不计薪。",
                          pending=True, id=ticket['id'])
        return self._work_clock_in(ticket, now)

    def _work_clock_in(self, ticket, start):
        s = self.state
        key, mins, rate = ticket['place_id'], ticket['minutes'], ticket['rate']
        before = {k: s.get(k) for k in ('work_pending', 'doing', 'doing_done', 'doing_early_ts', 'doing_note_sig', 'self_location')}
        s.pop('work_pending', None)
        s.update(doing_done=None, doing_early_ts=0.0, doing_note_sig='')
        s['self_location'] = {'kind': '外面', 'quote': '在' + ticket['place'], 'at': start}
        s['doing'] = {'what': ticket['name'], 'job_id': key, 'place_id': key, 'place': ticket['place'],
                      'source': 'fishlife', 'work_source': ticket['source'], 'icon': ticket['icon'],
                      'started': start, 'until': start + mins * 60, 'min_until': start,
                      'work_minutes': mins, 'hourly_rate': rate, 'activity_id': ticket['id'],
                      'earn': rate * mins // 60, 'stamina': JOBS[key][7] * mins // 60}
        if not self._persist_state():
            s.update(before)
            return result(False, '开工状态未能保存，请检查存储空间。')
        self._schedule_work_boundary()
        return result(True, f"{ticket['place']} · {ticket['name']}已上班，{rate} 币/小时，{mins} 分钟预计 {rate * mins // 60} 币。",
                      id=ticket['id'], activity_id=ticket['id'])

    def _work_finish(self, now, expected_id):
        """工资、两桶余额、工时表和销班同一次原子落盘。不可按模型报的时长或金额支付。"""
        s = self.state
        doing = active_job(s)
        if not doing or not expected_id or doing['activity_id'] != expected_id:
            return result(False, '这班已结束或班次已变，请刷新。')
        a = shift_progress(doing, now)
        minutes, amount = a['elapsed_min'], a['accrued']
        at = min(now, a['until'])
        history = s.get('work_history') or []
        if any(x.get('id') == expected_id for x in history):
            s['doing'] = None
            self._persist_state()
            return result(False, '这班已结算，不重复发币。')
        keys = ('doing','doing_note_sig','doing_done','doing_early_ts','coins','fish_self','earn','ledger',
                'satiety','satiety_at','work_history','settled_activities')
        before = {k: copy.deepcopy(s[k]) for k in keys if k in s}
        note = f"打工：{a['name']} · {minutes} 分钟 · 时薪 {a['rate']}"
        if amount:
            self._add_fish(s, amount, 'self', note)
            s['ledger'][-1].update(at=at, activity_id=expected_id)
            s['earn'] = ((s.get('earn') or []) + [{'at': at, 'amount': amount, 'reason': note,
                                                   'activity_id': expected_id}])[-500:]
        cost = JOBS[doing['job_id']][7] * minutes // 60
        if cost:
            s['satiety'] = max(0, self._satiety_now(s) - cost)
            s['satiety_at'] = now
        row = dict(id=expected_id, name=a['name'], place=a['place'], rate=a['rate'],
                   started=a['started'], at=at, minutes=minutes, amount=amount, early=now < a['until'])
        s['work_history'] = (history + [row])[-200:]
        s['settled_activities'] = ((s.get('settled_activities') or []) + [expected_id])[-100:]
        s.update(doing=None, doing_note_sig='', doing_early_ts=0.0,
                 doing_done={'what': a['name'] + f'下班，到账 {amount} 币', 'minutes': minutes, 'at': at})
        if not self._persist_state():
            for k in keys:
                if k not in before:
                    s.pop(k, None)
            s.update(before)
            return result(False, '工资保存失败，已保留班次，稍后重试。')
        self._schedule_work_boundary()
        return result(True, f"{a['name']}下班，实做 {minutes} 分钟，到账 {amount} 币。", settlement=row)

    def work_pulse(self, city=None):
        """由心跳和桥触发，不依赖网页。断连时不凭空判定抵达，重连按原到店时间补结。"""
        s, now = self.state, time.time()
        if not self._work_busy(s):
            return
        self._sync_wallet()
        ticket = s.get('work_pending')
        if ticket:
            if city is None:
                city = self._work_map()
            if not city.get('connected'):
                return
            if (city.get('travel') or {}).get('work_id') == ticket['id']:
                return
            if (city.get('last_work_trip') != ticket['id'] or city.get('place_id') != ticket['place_id']
                    or not s.get('work_enabled', True) or s.get('doing') or city.get('activity')
                    or self._work_refused(s, ticket['place_id'])):
                s.pop('work_pending', None)
                self._persist_state()
                return
            if now < ticket['arrives']:
                return
            if not self._work_clock_in(ticket, ticket['arrives'])['ok']:
                return
        doing = active_job(s)
        if doing and now >= doing['until']:
            return self._work_finish(now, doing['activity_id'])

    def _cancel_work(self, ident):
        ticket = self.state.get('work_pending')
        if not ticket or not ident or ident != ticket['id']:
            return result(False, '预约已变，请刷新。')
        self.state.pop('work_pending', None)
        if not self._persist_state():
            self.state['work_pending'] = ticket
            return result(False, '预约未取消，请重试。')
        bridge = self._work_bridge()
        if bridge and callable(getattr(bridge, 'bridge_cancel_work_trip', None)):
            bridge.bridge_cancel_work_trip(ident)
        return result(True, '已取消预约，未计薪。')

    def work_action(self, action, *, place='', minutes=60, ident='', source='tool', settings=None):
        """网页、聊天、独处、世界共用。开关只能由生活页更新。"""
        s = self.state
        self._tick(s)
        if action == 'start':
            reply = self._work_start(place, minutes, source)
        elif action == 'stop':
            reply = self._work_finish(time.time(), ident)
        elif action == 'cancel':
            reply = self._cancel_work(ident)
        elif action == 'set' and source == 'page':
            updates = {k: settings[k] for k in ('enabled', 'auto') if k in (settings or {})}
            if not updates or not all(isinstance(v, bool) for v in updates.values()):
                return result(False, '开关参数不正确。')
            ticket = s.get('work_pending')
            if ticket and (updates.get('enabled') is False or (updates.get('auto') is False and ticket['source'] == 'auto')):
                canceled = self._cancel_work(ticket['id'])
                if not canceled['ok']:
                    return canceled
            old = {k: s.get('work_' + k, True) for k in updates}
            s.update({'work_' + k: v for k, v in updates.items()})
            if not self._persist_state():
                s.update({'work_' + k: v for k, v in old.items()})
                return result(False, '开关未保存。')
            reply = result(True, '设置已保存。' + ('当前班次照常结算。' if active_job(s) else ''))
        else:
            return result(False, '没有这个打工操作。')
        if reply['ok']:
            self._schedule_work_boundary()
            if source != 'world':
                bridge = self._work_bridge()
                if bridge and hasattr(bridge, 'bridge_sync_now'):
                    try:
                        bridge.bridge_sync_now()
                    except Exception as exc:
                        logger.warning('[fishlife] 班次已保存，等待下一次同步：%r', exc)
        return reply
