# -*- coding: utf-8 -*-
"""始终保持在造物者模式（OEM turbo 硬件档）的用例。

    runtime\\python.exe tests\\test_keep_creator_mode.py

覆盖用户反馈的「睡眠后一激活屏幕造物者模式就自动关闭」：
  * 托盘把睡眠唤醒广播转成 on_session('resume')；
  * 唤醒后到点强制补发 turbo，哪怕旧读数还写着 turbo；
  * 平时观察到 OEM 档位被服务打回 office 也会补发，且有冷却避免重复下发；
  * 配置关掉或通道未验证时不许写。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.config import Config, DEFAULTS                                   # noqa: E402
from app.daemon import Daemon                                            # noqa: E402
from app.tray.tray import (PBT_APMRESUMEAUTOMATIC, PBT_APMRESUMESUSPEND,  # noqa: E402
                           PBT_APMSUSPEND, Tray, WM_POWERBROADCAST)

CASES = []


def case(name):
    def deco(fn):
        CASES.append((name, fn))
        return fn
    return deco


class FakeLog:
    def __init__(self):
        self.lines = []

    def info(self, t):
        self.lines.append(('info', t))

    def warn(self, t):
        self.lines.append(('warn', t))

    def error(self, t):
        self.lines.append(('error', t))


class StubHw:
    def __init__(self, mode='office', cap='verified', hw_mode=None):
        self.mode = mode
        self.hw_mode = hw_mode
        self.cap = cap
        self.calls = []
        self.refreshed = 0
        self.wake_reset = 0
        self.ok = True
        self.next_mode = 'turbo'

    def capability_map(self):
        return {'mode.write': {'state': self.cap}}

    def snapshot(self):
        return {'mode': self.mode, 'hw_mode': self.hw_mode}

    def set_mode(self, mode, reason='', on_applied=None):
        self.calls.append((mode, reason))
        if not self.ok:
            return False, 'GCUBridge 未连接'
        self.mode = mode
        return True, 'mqtt: ok'

    def refresh_status(self):
        self.refreshed += 1
        return True

    def expect_wake_reset(self, seconds=None):
        self.wake_reset += 1


class StubSched:
    def __init__(self):
        self.resume_until = 0.0


def make_daemon(data=None, hw=None):
    d = Daemon.__new__(Daemon)
    d.cfg = Config(data or {})
    d.log = FakeLog()
    d.hw = hw or StubHw()
    d.sched = StubSched()
    d._creator_reassert_after = 0.0
    d._creator_wake_reason = ''
    d._last_creator_send_ts = 0.0
    d._creator_log_ts = 0.0
    d._creator_hits = 0
    return d


@case('托盘把睡眠唤醒广播转成 on_session(resume)，进入睡眠转 suspend')
def t_power_broadcast():
    got = []
    t = Tray(None, FakeLog(), lambda: None, lambda i: None, lambda: None,
             lambda m: None, on_session=got.append)
    assert t._wnd_proc(1, WM_POWERBROADCAST, PBT_APMRESUMEAUTOMATIC, 0) == 1
    assert t._wnd_proc(1, WM_POWERBROADCAST, PBT_APMRESUMESUSPEND, 0) == 1
    assert got == ['resume', 'resume'], got
    t._wnd_proc(1, WM_POWERBROADCAST, PBT_APMSUSPEND, 0)
    assert got[-1] == 'suspend', got
    t._wnd_proc(1, WM_POWERBROADCAST, 0x9999, 0)
    assert len(got) == 3, got
    assert WM_POWERBROADCAST == 0x0218
    assert (PBT_APMRESUMEAUTOMATIC, PBT_APMRESUMESUSPEND, PBT_APMSUSPEND) == (0x12, 7, 4)


@case('默认开启始终造物者模式，且冷却足以盖住档位命令的生效延迟')
def t_defaults():
    hw = DEFAULTS['hardware']
    assert hw['keep_creator_mode'] is True
    assert hw['creator_mode_cooldown_s'] >= 45.0, hw['creator_mode_cooldown_s']
    assert hw['creator_mode_wake_delay_s'] >= 0.0


@case('睡眠唤醒后到点强制补发 turbo，哪怕旧读数还写着 turbo')
def t_wake_forces_turbo():
    d = make_daemon({'hardware': {'keep_creator_mode': True}},
                    StubHw(mode='turbo'))
    d._arm_creator_reassert(1000.0, '睡眠唤醒')
    assert d._creator_reassert_after == 1005.0, d._creator_reassert_after
    assert d.hw.wake_reset == 1 and d.hw.refreshed == 1
    assert d._keep_creator_mode(1001.0, {'mode': 'turbo'}) is False
    assert d.hw.calls == []
    assert d._keep_creator_mode(1005.0, {'mode': 'turbo'}) is True
    assert d.hw.calls and d.hw.calls[0][0] == 'turbo', d.hw.calls
    assert d._creator_reassert_after == 0.0


@case('冷却期内看到旧读数 office 不重复下发，冷却过后才补发')
def t_cooldown_blocks_duplicates():
    d = make_daemon({}, StubHw(mode='office'))
    assert d._keep_creator_mode(1000.0, {'mode': 'office'}) is True
    assert len(d.hw.calls) == 1
    assert d._keep_creator_mode(1010.0, {'mode': 'office'}) is False
    assert len(d.hw.calls) == 1, d.hw.calls
    assert d._keep_creator_mode(1061.0, {'mode': 'office'}) is True
    assert len(d.hw.calls) == 2, d.hw.calls
    assert [c[0] for c in d.hw.calls] == ['turbo', 'turbo']


@case('唤醒补发不被平时冷却挡住（睡前刚发过也要在醒来后确认）')
def t_wake_beats_cooldown():
    d = make_daemon({}, StubHw(mode='office'))
    assert d._keep_creator_mode(1000.0, {'mode': 'office'}) is True
    d._arm_creator_reassert(1010.0, '睡眠唤醒')
    assert d._keep_creator_mode(1015.0, {'mode': 'mode-stale'}) is True
    assert len(d.hw.calls) == 2, d.hw.calls


@case('平时观察到造物者模式被关闭（office 或 EC 省电档）就补发')
def t_observed_off_reasserts():
    d = make_daemon({}, StubHw(mode='office'))
    assert d._keep_creator_mode(1000.0, {'mode': 'office'}) is True
    d2 = make_daemon({}, StubHw(mode='unknown', hw_mode='eco'))
    assert d2._keep_creator_mode(1000.0, {'mode': 'unknown', 'hw_mode': 'eco'}) is True
    d3 = make_daemon({}, StubHw(mode='turbo', hw_mode='perf'))
    assert d3._keep_creator_mode(1000.0, {'mode': 'turbo', 'hw_mode': 'perf'}) is False
    assert d3.hw.calls == []


@case('关掉开关或通道未验证时一律不写')
def t_guard_gates():
    d = make_daemon({'hardware': {'keep_creator_mode': False}},
                    StubHw(mode='office'))
    assert d._keep_creator_mode(1000.0, {'mode': 'office'}) is False
    assert d.hw.calls == []
    d2 = make_daemon({}, StubHw(mode='office', cap='unsupported'))
    assert d2._keep_creator_mode(1000.0, {'mode': 'office'}) is False
    assert d2.hw.calls == []


@case('note_session unlock/resume 都安排补发并续上亮屏缓冲；锁定不补发')
def t_note_session():
    d = make_daemon({}, StubHw(mode='office'))
    assert d.note_session('resume') is True
    assert d._creator_reassert_after > 0
    assert d.sched.resume_until > 0
    assert d.hw.wake_reset == 1 and d.hw.refreshed == 1
    d2 = make_daemon({}, StubHw(mode='office'))
    assert d2.note_session('unlock') is True
    assert d2._creator_reassert_after > 0
    d3 = make_daemon({}, StubHw(mode='office'))
    assert d3.note_session('lock') is False
    assert d3._creator_reassert_after == 0.0


@case('屏幕点亮事件按唤醒处理（本机没有睡眠，只有关屏）')
def t_display_on_resume():
    d = make_daemon({}, StubHw(mode='office'))
    assert d.note_session('display_on') is True
    assert d._creator_reassert_after > 0
    assert d.hw.wake_reset == 1 and d.hw.refreshed == 1
    d2 = make_daemon({}, StubHw(mode='office'))
    assert d2.note_session('display_off') is False
    assert d2._creator_reassert_after == 0.0
    assert d2.hw.wake_reset == 0


@case('唤醒补发失败会保留任务，稍后重试而不是丢掉')
def t_failed_wake_retries():
    hw = StubHw(mode='office')
    hw.ok = False
    d = make_daemon({}, hw)
    d._arm_creator_reassert(1000.0, '睡眠唤醒')
    assert d._keep_creator_mode(1005.0, {'mode': 'office'}) is False
    assert d._creator_reassert_after == 1015.0
    hw.ok = True
    assert d._keep_creator_mode(1015.0, {'mode': 'office'}) is True
    assert d.hw.calls[-1][0] == 'turbo'


def main():
    bad = 0
    for name, fn in CASES:
        try:
            fn()
            print('  OK   %s' % name)
        except AssertionError as e:
            bad += 1
            print('  FAIL %s —— %s' % (name, e))
    print('%d/%d 通过' % (len(CASES) - bad, len(CASES)))
    return 1 if bad else 0


if __name__ == '__main__':
    sys.exit(main())
