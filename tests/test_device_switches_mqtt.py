# -*- coding: utf-8 -*-
"""设备开关、强冷、分风扇与灯效休眠的离线安全测试。

    runtime\\python.exe tests\\test_device_switches_mqtt.py
"""
import io
import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.act.channels import mqtt_gcu                                  # noqa: E402
from app.act.channels.base import (CAP_FAN_BOOST, CAP_FAN_RESPECTIVE_WRITE,  # noqa: E402
                                   CAP_LIGHTING_TIMER_WRITE, CAP_TOUCHPAD_WRITE,
                                   CAP_USB_CHARGER_WRITE)
from app.act.channels.ec_gpd import EcChannel, FAN_KEY                # noqa: E402
from app.act.channels.mqtt_gcu import MqttChannel                     # noqa: E402
from app.act.hardware import Hardware                                 # noqa: E402
from app.server.httpd import make_handler                             # noqa: E402

CASES = []
NEW_CAPS = (CAP_TOUCHPAD_WRITE, CAP_USB_CHARGER_WRITE, CAP_FAN_BOOST,
            CAP_FAN_RESPECTIVE_WRITE, CAP_LIGHTING_TIMER_WRITE)


def case(name):
    def deco(fn):
        CASES.append((name, fn))
        return fn
    return deco


class FakeCfg:
    def __init__(self, allow_write=True):
        self.allow_write = allow_write

    def get(self, *keys, default=None):
        if keys == ('hardware', 'mqtt'):
            return {'enabled': True, 'client_id': 'x', 'username': 'x'}
        if keys == ('hardware', 'ec', 'allow_write'):
            return self.allow_write
        return default


class FakeLog:
    def info(self, *args):
        pass

    def warn(self, *args):
        pass

    def error(self, *args):
        pass


def channel(allow_write=True, verified=()):
    ch = MqttChannel(FakeCfg(allow_write), FakeLog())
    ch.alive = True
    for cap in verified:
        ch.caps[cap] = 'verified'
    return ch


def ingest(ch, topic, data):
    ch._ingest(topic, json.dumps(data).encode('utf-8'))


def sent(ch, action):
    for topic, payload in list(ch._outq.queue):
        data = json.loads(payload)
        if data.get('Action') == action:
            return topic, data
    return None, None


@case('五项能力初始都不许写，allow_write 也不能越过能力闸')
def _():
    ch = channel()
    assert all(ch.caps[cap] == 'unsupported' for cap in NEW_CAPS), ch.caps
    ingest(ch, 'Setting/Status', {'UsbCharger': 'USB_CHARGER_OFF'})
    ok, detail = ch.set_usb_charger(True)
    assert not ok and '可逆验证' in detail, detail
    assert sent(ch, 'USB_CHARGER_ON') == (None, None)


@case('连接后只点亮真机通过的四项，触摸板保留失败证据并继续锁定')
def _():
    ch = channel()

    class Sock:
        def settimeout(self, value):
            pass

    class Client:
        def __init__(self, *args):
            self.sock = Sock()

        def connect(self, timeout):
            ch._stop.set()

        def subscribe(self, topics):
            pass

        def publish(self, topic, payload):
            pass

        def close(self):
            pass

    with patch.object(mqtt_gcu, 'MqttClient', Client):
        ch._session()
    for cap in (CAP_USB_CHARGER_WRITE, CAP_FAN_BOOST,
                CAP_FAN_RESPECTIVE_WRITE, CAP_LIGHTING_TIMER_WRITE):
        assert ch.caps[cap] == 'verified', (cap, ch.caps[cap])
    assert ch.caps[CAP_TOUCHPAD_WRITE] == 'unknown', ch.caps
    assert '0x07AE' in ch.detail['device_switches_reason'], ch.detail


@case('开关状态只认 OEM 的 ON/OFF 尾词，缺字段和未知值都不猜')
def _():
    ch = channel()
    assert ch.touchpad_state() is None
    for raw, want in (('TOUCHPAD_TOGGLE_ON', True), ('TOUCHPAD_TOGGLE_OFF', False),
                      ('TOUCHPAD_TOGGLE_MAYBE', None), ('None', None), (None, None)):
        ingest(ch, 'Setting/Status', {'TouchpadToggle': raw})
        assert ch.touchpad_state() is want, (raw, ch.touchpad_state())
    ingest(ch, 'Fan/Status', {'FanBoostEnable': '1', 'FanBoostBtnSupport': True})
    assert ch.fan_boost_state() == (True, True)
    ingest(ch, 'Fan/Status', {'FanBoostEnable': '0', 'FanBoostBtnSupport': False})
    assert ch.fan_boost_state() == (False, False)


@case('USB 与触摸板：同值幂等不发，未知状态拒发，变化才入队')
def _():
    ch = channel(verified=(CAP_USB_CHARGER_WRITE, CAP_TOUCHPAD_WRITE))
    for field, prefix, state_name, setter, cap in (
            ('UsbCharger', 'USB_CHARGER', 'usb_charger_state', 'set_usb_charger',
             CAP_USB_CHARGER_WRITE),
            ('TouchpadToggle', 'TOUCHPAD_TOGGLE', 'touchpad_state', 'set_touchpad',
             CAP_TOUCHPAD_WRITE)):
        ingest(ch, 'Setting/Status', {field: prefix + '_ON'})
        ok, _ = getattr(ch, setter)(True)
        assert ok and sent(ch, prefix + '_ON') == (None, None), field
        ok, _ = getattr(ch, setter)(False)
        topic, data = sent(ch, prefix + '_OFF')
        assert ok and topic == 'Setting/Control' and data['Action'] == prefix + '_OFF', field
        while not ch._outq.empty():
            ch._outq.get_nowait()
        ch.caps[cap] = 'verified'
        ingest(ch, 'Setting/Status', {})
        ok, detail = getattr(ch, setter)(False)
        assert not ok and '拒绝下发' in detail, (field, detail)
        assert ch._outq.empty(), field


@case('强冷必须有支持标志和当前状态，同值不重复发')
def _():
    ch = channel(verified=(CAP_FAN_BOOST,))
    ingest(ch, 'Fan/Status', {'FanBoostEnable': '0', 'FanBoostBtnSupport': False})
    ok, detail = ch.set_fan_boost(True)
    assert not ok and '不支持' in detail, detail
    ingest(ch, 'Fan/Status', {'FanBoostEnable': '0', 'FanBoostBtnSupport': True})
    ok, _ = ch.set_fan_boost(False)
    assert ok and sent(ch, 'FAN_BOOST_OFF') == (None, None)
    ok, _ = ch.set_fan_boost(True)
    topic, data = sent(ch, 'FAN_BOOST_ON')
    assert ok and topic == 'Fan/Control' and data['Action'] == 'FAN_BOOST_ON', data
    ingest(ch, 'Fan/Status', {'FanBoostBtnSupport': True})
    ok, detail = ch.set_fan_boost(True)
    assert not ok and 'FanBoostEnable' in detail, detail


@case('灯效休眠只收官方秒数档位，0 用 OFF，10800 用 Mins=10800')
def _():
    ch = channel(verified=(CAP_LIGHTING_TIMER_WRITE,))
    ingest(ch, 'Setting/Status', {'CloseTimer': '0'})
    for invalid in (1, 11, 10801, 'abc', None):
        ok, detail = ch.set_lighting_timer(invalid)
        assert not ok, (invalid, detail)
    assert ch._outq.empty()
    ok, _ = ch.set_lighting_timer(0)
    assert ok and ch._outq.empty()
    ok, _ = ch.set_lighting_timer(10800)
    topic, data = sent(ch, 'KEYBOARD_LIGHTBAR_TIMER_ON')
    assert ok and topic == 'Setting/Control' and data['Mins'] == 10800, data
    while not ch._outq.empty():
        ch._outq.get_nowait()
    ingest(ch, 'Setting/Status', {'CloseTimer': 10800})
    ok, _ = ch.set_lighting_timer(0)
    topic, data = sent(ch, 'KEYBOARD_LIGHTBAR_TIMER_OFF')
    assert ok and topic == 'Setting/Control' and 'Mins' not in data, data
    ingest(ch, 'Setting/Status', {})
    ok, detail = ch.set_lighting_timer(10)
    assert not ok and 'CloseTimer' in detail, detail


def curve(name='M3T1', respective=True, stale=False, ok=True):
    return {'ok': ok, 'name': name, 'stale': stale,
            'fan_control_respective': respective, 'reason': 'no table'}


@case('分风扇：新鲜表名 + 高温保护检查 + 回读一致，缺一项都不发')
def _():
    ch = channel(verified=(CAP_FAN_RESPECTIVE_WRITE,))
    for current, protect, phrase in (
            (curve(stale=True), '0', 'stale'),
            (curve(name=''), '0', '名字'),
            (curve(), '1', '高温保护'),
            (curve(ok=False), '0', '拿不到')):
        ch.fan_curve = lambda wait_s=2.0, current=current: current
        ch._status_fresh = lambda wait_s=0, protect=protect: {'FAN_SafetyProtect': protect}
        ok, detail = ch.set_fan_respective(False)
        assert not ok and phrase in detail, (current, protect, detail)
        assert sent(ch, 'SET_FAN_CONTROL_RESPECTIVE') == (None, None)
    responses = iter((curve(), curve(respective=False)))
    ch.fan_curve = lambda wait_s=2.0: next(responses)
    ch._status_fresh = lambda wait_s=0: {'FAN_SafetyProtect': '0'}
    ok, detail = ch.set_fan_respective(False)
    topic, data = sent(ch, 'SET_FAN_CONTROL_RESPECTIVE')
    assert ok and '回读一致' in detail, detail
    assert topic == 'Fan/Control' and data['Name'] == 'M3T1', data
    assert data['FanControlRespective'] is False, data


@case('分风扇同值是幂等：不查高温保护，也不重复下发')
def _():
    ch = channel(verified=(CAP_FAN_RESPECTIVE_WRITE,))
    ch.fan_curve = lambda wait_s=2.0: curve(respective=True)
    ch._status_fresh = lambda wait_s=0: (_ for _ in ()).throw(AssertionError('不应查询状态'))
    ok, detail = ch.set_fan_respective(True)
    assert ok and '不用动' in detail, detail
    assert ch._outq.empty()


class FakeEcEcho:
    def __init__(self):
        self.external = []
        self.fan_key = []

    def expect_external_change(self, *args):
        self.external.append(args)

    def expect_fan_key_change(self, **kwargs):
        self.fan_key.append(kwargs)


class EchoChannel:
    alive = True

    def __init__(self):
        self.usb = False
        self.boost = False
        self.ok = True

    def usb_charger_state(self):
        return self.usb

    def set_usb_charger(self, on):
        return self.ok, 'usb'

    def fan_boost_state(self):
        return self.boost, True

    def set_fan_boost(self, on):
        return self.ok, 'boost'


def echo_hardware():
    hw = Hardware.__new__(Hardware)
    hw.channels = [EchoChannel()]
    hw.ec = FakeEcEcho()
    return hw


@case('USB 只有真实变化且下发成功才登记 EC 回声，幂等和失败都不登记')
def _():
    hw = echo_hardware()
    ok, _ = hw.set_usb_charger(True)
    assert ok and len(hw.ec.external) == 1, hw.ec.external
    hw.channels[0].usb = True
    ok, _ = hw.set_usb_charger(True)
    assert ok and len(hw.ec.external) == 1, hw.ec.external
    hw.channels[0].usb = False
    hw.channels[0].ok = False
    ok, _ = hw.set_usb_charger(True)
    assert not ok and len(hw.ec.external) == 1, hw.ec.external


@case('强冷只有真实变化且下发成功才登记实体键回声')
def _():
    hw = echo_hardware()
    ok, _ = hw.set_fan_boost(True)
    assert ok and len(hw.ec.fan_key) == 1, hw.ec.fan_key
    hw.channels[0].boost = True
    ok, _ = hw.set_fan_boost(True)
    assert ok and len(hw.ec.fan_key) == 1, hw.ec.fan_key
    hw.channels[0].boost = False
    hw.channels[0].ok = False
    ok, _ = hw.set_fan_boost(True)
    assert not ok and len(hw.ec.fan_key) == 1, hw.ec.fan_key


@case('EC 推导先摘掉强冷 bit6：0x50/0x40/0xE0 仍是性能/自适应/省电')
def _():
    for raw, want in ((0x50, 'perf'), (0x40, 'auto'), (0xE0, 'eco')):
        ch = EcChannel.__new__(EcChannel)
        ch.values = {'fan': {FAN_KEY: raw}}
        ch.map = {'enums': {'MyFanCTLByteFlag': {
            'Normal_Mode': 0x00, 'Turbo_Mode': 0x10,
            'FanBoost_Mode': 0x40, 'User_Fan_HiMode': 0xA0}}}
        ch._derive()
        assert ch.derived['fan_boost'] is True, raw
        assert ch.derived['hw_mode'] == want, (raw, ch.derived)


class FakeHttpHw:
    def __init__(self):
        self.calls = []

    def send_action(self, action, extra=None):
        self.calls.append(('action', action, extra))
        return True, 'ok'

    def set_touchpad(self, on):
        self.calls.append(('touchpad', on))
        return True, 'ok'

    def set_usb_charger(self, on):
        self.calls.append(('usb', on))
        return True, 'ok'

    def set_fan_boost(self, on):
        self.calls.append(('boost', on))
        return True, 'ok'

    def set_fan_respective(self, enabled):
        self.calls.append(('respective', enabled))
        return True, 'ok'

    def set_lighting_timer(self, seconds):
        self.calls.append(('timer', seconds))
        return True, 'ok'


def post(path, body, hw):
    raw = json.dumps(body).encode('utf-8')
    handler_type = make_handler(SimpleNamespace(hw=hw), None, None)
    handler = handler_type.__new__(handler_type)
    handler.path = path
    handler.headers = {'Host': '127.0.0.1:8747', 'Origin': 'http://127.0.0.1:8747',
                       'Content-Length': str(len(raw))}
    handler.rfile = io.BytesIO(raw)
    responses = []
    handler._send = lambda code, payload: responses.append((code, payload))
    handler.do_POST()
    assert len(responses) == 1, responses
    return responses[0]


@case('专用 HTTP 接口严格拒绝数字/字符串冒充布尔值和秒数')
def _():
    hw = FakeHttpHw()
    for path, body in (('/api/touchpad', {'on': 1}), ('/api/usb-charger', {'on': 'true'}),
                       ('/api/fan-boost', {}), ('/api/fan-respective', {'enabled': 0}),
                       ('/api/lighting-timer', {'seconds': True}),
                       ('/api/lighting-timer', {'seconds': 10.0}),
                       ('/api/lighting-timer', {'seconds': '10'})):
        code, payload = post(path, body, hw)
        assert code == 400 and payload['ok'] is False, (path, body, code, payload)
    assert not hw.calls, hw.calls


@case('通用 /api/action 不能绕过专用接口的值域与回声处理')
def _():
    hw = FakeHttpHw()
    actions = ('TOUCHPAD_TOGGLE_ON', 'TOUCHPAD_TOGGLE_OFF', 'USB_CHARGER_ON',
               'USB_CHARGER_OFF', 'FAN_BOOST_ON', 'FAN_BOOST_OFF', 'SET_FAN_RESPECTIVE',
               'KEYBOARD_LIGHTBAR_TIMER_ON', 'KEYBOARD_LIGHTBAR_TIMER_OFF')
    for action in actions:
        code, payload = post('/api/action', {'action': action}, hw)
        assert code == 409 and '专用接口' in payload['detail'], (action, code, payload)
    assert not hw.calls, hw.calls
    for path, body, expected in (
            ('/api/touchpad', {'on': True}, ('touchpad', True)),
            ('/api/usb-charger', {'on': False}, ('usb', False)),
            ('/api/fan-boost', {'on': True}, ('boost', True)),
            ('/api/fan-respective', {'enabled': False}, ('respective', False)),
            ('/api/lighting-timer', {'seconds': 10}, ('timer', 10))):
        code, payload = post(path, body, hw)
        assert code == 200 and payload['ok'] is True, (path, code, payload)
        assert hw.calls[-1] == expected, (path, hw.calls)


def main():
    bad = 0
    for name, fn in CASES:
        try:
            fn()
            print('  ok  %s' % name)
        except AssertionError as exc:
            bad += 1
            print('  FAIL %s -> %r' % (name, exc))
        except Exception as exc:
            bad += 1
            print('  ERR  %s -> %s: %s' % (name, type(exc).__name__, exc))
    print('%d/%d 通过' % (len(CASES) - bad, len(CASES)))
    return 1 if bad else 0


if __name__ == '__main__':
    sys.exit(main())
