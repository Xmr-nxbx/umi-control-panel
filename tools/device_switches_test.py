# -*- coding: utf-8 -*-
"""五个移植开关的首次可逆验证（2026-11-07 批次，默认只读预演）。

    runtime\\python.exe tools\\device_switches_test.py            # 只读，打印基线
    runtime\\python.exe tools\\stop_panel.py
    runtime\\python.exe tools\\device_switches_test.py --write    # 真下发，逐项还原
    runtime\\python.exe tools\\restart_panel.py

验证对象（契约全部取自同系机型反编译 + 本机字符串确认，见
notes/creator-center-features.md 第 7 节）：
  1. USB 关机充电  USB_CHARGER_ON/OFF        EC 0x0767 bit4（开=置位）
  2. 灯效休眠定时器 KEYBOARD_LIGHTBAR_TIMER_ON/OFF  服务侧秒数，回读 CloseTimer
     （验证用 10800 秒=3 小时，不会在验证期间真的熄灯）
  3. CPU/GPU 分风扇 SET_FAN_CONTROL_RESPECTIVE  EC 0x07C5 bit7；高温保护置位拒发
  4. 风扇强冷      FAN_BOOST_ON/OFF          EC 0x0751 bit6；风扇会满转几秒，很吵
  5. 触摸板        TOUCHPAD_TOGGLE_ON/OFF    EC 0x07AE bit6（关=置位）；
     关闭的几秒里触摸板会真的失灵，请把手放在键盘/鼠标上

每项都是「基线 → 翻转 → MQTT 回读 + EC 直读 → 还原 → 再回读」，
任何一步失败 finally 里必还原，还原失败立即停止后续测试。真下发前必须停面板：
同 clientId 会互踢，而且运行中的面板会把强冷写 0x0751 当成实体键，弹假提示并下按键优先锁。

安全边界：
  * 命令形状取自 app/act/channels/gcu_actions.json 白名单，脚本不另存一份；
  * 只发这五种命令 + GETSTATUS / GET_FAN_SPEED_CURVE_SETTING 两种只读问；
  * EC 只读不写（IOCTL_GPD_ACPI_ECREAD）；
  * 身份从 data\\mqtt_identity.json 读（已 gitignore），口令不打印。
"""
import argparse
import ctypes
import ctypes.wintypes as wt
import json
import os
import socket
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app.act.channels.mqtt_gcu import MqttClient   # noqa: E402
from app.config import Config                      # noqa: E402
from app.paths import local_mqtt_endpoint          # noqa: E402

DEVICE = r'\\.\ACPIDriver'
IOCTL_ECREAD = 0x9C40A488
INVALID_HANDLE = ctypes.c_void_p(-1).value
ASK_SETTING = ('Setting/Control', {'Action': 'GETSTATUS'})
ASK_FAN = ('Fan/Control', {'Action': 'GETSTATUS'})
ASK_TABLE = ('Fan/Control', {'Action': 'GET_FAN_SPEED_CURVE_SETTING'})
WAIT_S = 12.0


def ec_read(addr):
    """单次只读 EC，独立核对服务有没有真落 EC（本脚本 EC 写 0 次）。"""
    k32 = ctypes.windll.kernel32
    k32.CreateFileW.restype = wt.HANDLE
    k32.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p,
                                wt.DWORD, wt.DWORD, wt.HANDLE]
    k32.DeviceIoControl.restype = wt.BOOL
    k32.DeviceIoControl.argtypes = [wt.HANDLE, wt.DWORD, ctypes.c_void_p, wt.DWORD,
                                    ctypes.c_void_p, wt.DWORD,
                                    ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
    handle = k32.CreateFileW(DEVICE, 0x80000000 | 0x40000000, 3, None, 3, 0, None)
    if handle == INVALID_HANDLE or handle is None:
        raise OSError('打不开 %s（错误 %d）' % (DEVICE, ctypes.get_last_error()))
    try:
        inbuf = ctypes.c_uint32(addr)
        outbuf = ctypes.c_uint32(0)
        returned = wt.DWORD(0)
        ok = k32.DeviceIoControl(handle, IOCTL_ECREAD, ctypes.byref(inbuf), 4,
                                 ctypes.byref(outbuf), 4, ctypes.byref(returned), None)
        if not ok:
            raise OSError('ECREAD 0x%X 失败（错误 %d）' % (addr, ctypes.get_last_error()))
        return outbuf.value & 0xFF
    finally:
        k32.CloseHandle(handle)


def load_actions():
    path = os.path.join(ROOT, 'app', 'act', 'channels', 'gcu_actions.json')
    spec = json.load(open(path, encoding='utf-8'))
    out = {}
    for name, item in spec['actions'].items():
        obj = {item.get('field', 'Action'): item.get('value', name)}
        obj.update(item.get('args') or {})
        out[name] = (spec['topics'][item['topic']], obj)
    return out


def roundtrip(ident, messages, want_topics, wait_s=3.0, attempts=3):
    """短连接：发一组 (topic, obj)，收齐 want_topics 各一帧就断开。返回 {topic: payload}。"""
    last_err = None
    for _ in range(attempts):
        cli = MqttClient(ident['host'], ident['port'], ident['client_id'],
                         ident['username'], ident['password'])
        got = {}
        try:
            cli.connect(timeout=2.5)
            if want_topics:
                cli.subscribe(list(want_topics))
            cli.sock.settimeout(0.4)
            for topic, obj in messages:
                cli.publish(topic, json.dumps(obj, ensure_ascii=False))
            if not want_topics:
                return {}
            end = time.time() + wait_s
            while time.time() < end and len(got) < len(set(want_topics)):
                try:
                    code, body = cli.read_packet()
                except socket.timeout:
                    continue
                if code & 0xF0 != 0x30 or len(body) < 2:
                    continue
                tlen = int.from_bytes(body[:2], 'big')
                topic = body[2:2 + tlen].decode('utf-8', 'replace')
                if topic not in want_topics:
                    continue
                try:
                    data = json.loads(body[2 + tlen:].decode('utf-8', 'replace') or '{}')
                except ValueError:
                    continue
                if isinstance(data, dict) and data:
                    got[topic] = data
            if got:
                return got
        except (OSError, ConnectionError) as exc:      # noqa: PERF203
            last_err = exc
            time.sleep(0.8)
        finally:
            cli.close()
    raise ConnectionError('连 broker 三次都没拿到 %s：%r' % (sorted(want_topics), last_err))


def wait_for(ident, ask, topic, predicate, timeout=WAIT_S):
    """反复问，直到 topic 的报文满足谓词。返回 (是否等到, 最后一帧)。"""
    end = time.time() + timeout
    last = {}
    while time.time() < end:
        got = roundtrip(ident, [ask], [topic])
        last = got.get(topic) or {}
        if predicate(last):
            return True, last
        time.sleep(0.8)
    return False, last


def switch_on(payload, key, token='ON'):
    text = str(payload.get(key) or '')
    if '_' not in text:
        return None
    return text.rsplit('_', 1)[-1] == token


def num(payload, key):
    try:
        return int(str(payload[key]))
    except (KeyError, TypeError, ValueError):
        return None


class Verify:
    def __init__(self, ident, actions, write):
        self.ident = ident
        self.actions = actions
        self.write = write
        self.results = []

    def send(self, action, extra=None):
        topic, obj = self.actions[action]
        obj = dict(obj)
        if extra:
            obj.update(extra)
        return roundtrip(self.ident, [(topic, obj)], [])

    def record(self, name, ok, note=''):
        self.results.append((name, ok, note))
        print('%s %s%s' % ('PASS' if ok else 'FAIL', name, ('：' + note) if note else ''))

    # ---------- 1. USB 关机充电 ----------
    def usb_charger(self):
        got = roundtrip(self.ident, [ASK_SETTING], ['Setting/Status'])
        base = switch_on(got['Setting/Status'], 'UsbCharger')
        ec0 = ec_read(0x0767)
        print('基线：UsbCharger=%s，EC 0x0767=0x%02X（bit4=%d）' % (base, ec0, (ec0 >> 4) & 1))
        if base is None:
            self.record('USB 关机充电', False, 'Setting/Status 没报 UsbCharger')
            return False
        if not self.write:
            return True
        want = not base
        action = 'USB_CHARGER_ON' if want else 'USB_CHARGER_OFF'
        try:
            self.send(action)
            ok, st = wait_for(self.ident, ASK_SETTING, 'Setting/Status',
                              lambda s: switch_on(s, 'UsbCharger') is want)
            ec1 = ec_read(0x0767)
            print('翻转后：UsbCharger=%s，EC 0x0767=0x%02X（bit4=%d，期望 %d）'
                  % (switch_on(st, 'UsbCharger'), ec1, (ec1 >> 4) & 1, int(want)))
            if not ok or ((ec1 >> 4) & 1) != int(want):
                self.record('USB 关机充电', False, 'MQTT 或 EC 没跟上')
                return False
            return True
        finally:
            if self.write:
                back = 'USB_CHARGER_ON' if base else 'USB_CHARGER_OFF'
                self.send(back)
                ok, st = wait_for(self.ident, ASK_SETTING, 'Setting/Status',
                                  lambda s: switch_on(s, 'UsbCharger') is base)
                ec2 = ec_read(0x0767)
                restored = ok and ((ec2 >> 4) & 1) == int(base)
                print('还原后：UsbCharger=%s，EC 0x0767=0x%02X' % (switch_on(st, 'UsbCharger'), ec2))
                self.record('USB 关机充电', restored, '已还原' if restored else '没还原，请手动检查')

    # ---------- 2. 灯效休眠定时器 ----------
    def lighting_timer(self):
        got = roundtrip(self.ident, [ASK_SETTING], ['Setting/Status'])
        base = num(got['Setting/Status'], 'CloseTimer')
        print('基线：CloseTimer=%s 秒' % base)
        if base is None:
            self.record('灯效休眠定时器', False, 'Setting/Status 没报 CloseTimer')
            return False
        if not self.write:
            return True
        try:
            self.send('KEYBOARD_LIGHTBAR_TIMER_ON', {'Mins': 10800})
            ok, st = wait_for(self.ident, ASK_SETTING, 'Setting/Status',
                              lambda s: num(s, 'CloseTimer') == 10800)
            print('下发 10800 秒后：CloseTimer=%s' % num(st, 'CloseTimer'))
            if not ok:
                self.record('灯效休眠定时器', False, 'CloseTimer 没回读成 10800')
                return False
            return True
        finally:
            if self.write:
                if base == 0:
                    self.send('KEYBOARD_LIGHTBAR_TIMER_OFF')
                else:
                    self.send('KEYBOARD_LIGHTBAR_TIMER_ON', {'Mins': base})
                ok, st = wait_for(self.ident, ASK_SETTING, 'Setting/Status',
                                  lambda s: num(s, 'CloseTimer') == base)
                print('还原后：CloseTimer=%s' % num(st, 'CloseTimer'))
                self.record('灯效休眠定时器', ok, '已还原' if ok else '没还原，请手动检查')

    # ---------- 3. CPU/GPU 分风扇 ----------
    def fan_respective(self):
        got = roundtrip(self.ident, [ASK_TABLE, ASK_FAN], ['Fan/Table', 'Fan/Status'])
        table, fan = got.get('Fan/Table') or {}, got.get('Fan/Status') or {}
        base = table.get('FanControlRespective')
        name = table.get('Name')
        protect = num(fan, 'FAN_SafetyProtect')
        ec0 = ec_read(0x07C5)
        print('基线：表名=%s FanControlRespective=%s 高温保护=%s，EC 0x07C5=0x%02X（bit7=%d）'
              % (name, base, protect, ec0, (ec0 >> 7) & 1))
        if not isinstance(base, bool) or not name:
            self.record('CPU/GPU 分风扇', False, 'Fan/Table 没报名字或标志')
            return False
        if protect != 0:
            self.record('CPU/GPU 分风扇', False, '高温保护置位，服务会忽略命令，拒发')
            return False
        if not self.write:
            return True
        want = not base
        try:
            self.send('SET_FAN_RESPECTIVE', {'Name': name, 'FanControlRespective': want})
            ok, st = wait_for(self.ident, ASK_TABLE, 'Fan/Table',
                              lambda s: s.get('FanControlRespective') is want)
            ec1 = ec_read(0x07C5)
            print('翻转后：FanControlRespective=%s，EC 0x07C5=0x%02X（bit7=%d，期望 %d）'
                  % (st.get('FanControlRespective'), ec1, (ec1 >> 7) & 1, int(want)))
            if not ok or ((ec1 >> 7) & 1) != int(want):
                self.record('CPU/GPU 分风扇', False, 'Fan/Table 或 EC 没跟上')
                return False
            return True
        finally:
            if self.write:
                self.send('SET_FAN_RESPECTIVE', {'Name': name, 'FanControlRespective': base})
                ok, st = wait_for(self.ident, ASK_TABLE, 'Fan/Table',
                                  lambda s: s.get('FanControlRespective') is base)
                ec2 = ec_read(0x07C5)
                restored = ok and ((ec2 >> 7) & 1) == int(base)
                print('还原后：FanControlRespective=%s，EC 0x07C5=0x%02X'
                      % (st.get('FanControlRespective'), ec2))
                self.record('CPU/GPU 分风扇', restored, '已还原' if restored else '没还原，请手动检查')

    # ---------- 4. 风扇强冷 ----------
    def fan_boost(self):
        got = roundtrip(self.ident, [ASK_FAN], ['Fan/Status'])
        fan = got['Fan/Status']
        base = num(fan, 'FanBoostEnable')
        support = fan.get('FanBoostBtnSupport')
        ec0 = ec_read(0x0751)
        print('基线：FanBoostEnable=%s 支持=%s，EC 0x0751=0x%02X（bit6=%d）'
              % (base, support, ec0, (ec0 >> 6) & 1))
        if base is None or support is not True:
            self.record('风扇强冷', False, 'Fan/Status 没报 FanBoostEnable/支持标志')
            return False
        if not self.write:
            return True
        want = 1 - base
        try:
            self.send('FAN_BOOST_ON' if want else 'FAN_BOOST_OFF')
            ok, st = wait_for(self.ident, ASK_FAN, 'Fan/Status',
                              lambda s: num(s, 'FanBoostEnable') == want)
            ec1 = ec_read(0x0751)
            print('翻转后：FanBoostEnable=%s，EC 0x0751=0x%02X（bit6=%d，期望 %d）'
                  % (num(st, 'FanBoostEnable'), ec1, (ec1 >> 6) & 1, want))
            if not ok or ((ec1 >> 6) & 1) != want:
                self.record('风扇强冷', False, 'Fan/Status 或 EC 没跟上')
                return False
            print('保持 8 秒，风扇应该明显加速（很吵，正常）。')
            time.sleep(8)
            return True
        finally:
            if self.write:
                self.send('FAN_BOOST_ON' if base else 'FAN_BOOST_OFF')
                ok, st = wait_for(self.ident, ASK_FAN, 'Fan/Status',
                                  lambda s: num(s, 'FanBoostEnable') == base)
                ec2 = ec_read(0x0751)
                restored = ok and ((ec2 >> 6) & 1) == base
                print('还原后：FanBoostEnable=%s，EC 0x0751=0x%02X' % (num(st, 'FanBoostEnable'), ec2))
                self.record('风扇强冷', restored, '已还原' if restored else '没还原，请手动检查')

    # ---------- 5. 触摸板 ----------
    def touchpad(self):
        got = roundtrip(self.ident, [ASK_SETTING], ['Setting/Status'])
        base = switch_on(got['Setting/Status'], 'TouchpadToggle')
        ec0 = ec_read(0x07AE)
        print('基线：TouchpadToggle=%s，EC 0x07AE=0x%02X（bit6=%d，1=关）'
              % (base, ec0, (ec0 >> 6) & 1))
        if base is None:
            self.record('触摸板', False, 'Setting/Status 没报 TouchpadToggle')
            return False
        if not self.write:
            return True
        want = not base
        try:
            self.send('TOUCHPAD_TOGGLE_ON' if want else 'TOUCHPAD_TOGGLE_OFF')
            ok, st = wait_for(self.ident, ASK_SETTING, 'Setting/Status',
                              lambda s: switch_on(s, 'TouchpadToggle') is want)
            ec1 = ec_read(0x07AE)
            print('翻转后：TouchpadToggle=%s，EC 0x07AE=0x%02X（bit6=%d，期望 %d）'
                  % (switch_on(st, 'TouchpadToggle'), ec1, (ec1 >> 6) & 1, int(not want)))
            if not ok or ((ec1 >> 6) & 1) != int(not want):
                self.record('触摸板', False, 'MQTT 或 EC 没跟上')
                return False
            print('保持 6 秒：请摸一下触摸板，它应该%s。' % ('能动' if want else '不动'))
            time.sleep(6)
            return True
        finally:
            if self.write:
                self.send('TOUCHPAD_TOGGLE_ON' if base else 'TOUCHPAD_TOGGLE_OFF')
                ok, st = wait_for(self.ident, ASK_SETTING, 'Setting/Status',
                                  lambda s: switch_on(s, 'TouchpadToggle') is base)
                ec2 = ec_read(0x07AE)
                restored = ok and ((ec2 >> 6) & 1) == int(not base)
                print('还原后：TouchpadToggle=%s，EC 0x07AE=0x%02X' % (switch_on(st, 'TouchpadToggle'), ec2))
                self.record('触摸板', restored, '已还原' if restored else '没还原，请立即手动开回！')


def main(argv=None):
    ap = argparse.ArgumentParser(description='五个移植开关的首次可逆验证')
    ap.add_argument('--write', action='store_true', help='真的下发（默认只读）')
    ap.add_argument('--only', choices=['usb', 'timer', 'respective', 'boost', 'touchpad'],
                    help='只跑其中一项（默认全跑）')
    args = ap.parse_args(argv)

    cfg, err, _ = Config.load()
    if err:
        print('配置读取失败：%s' % err)
        return 2
    mqtt_cfg = cfg.get('hardware', 'mqtt', default={}) or {}
    ident = {k: mqtt_cfg.get(k) for k in ('client_id', 'username', 'password')}
    if not all(ident.values()):
        print('没有 broker 身份（data\\mqtt_identity.json），无法继续。')
        return 2
    try:
        ident['host'], ident['port'] = local_mqtt_endpoint(mqtt_cfg)
    except ValueError as exc:
        print('端口配置无效：%s' % exc)
        return 2

    print('五个移植开关可逆验证  %s（%s）' % (
        time.strftime('%Y-%m-%d %H:%M:%S'), '真下发' if args.write else '只读预演'))
    print('broker %s:%s，身份 %s（口令不打印）。'
          % (ident['host'], ident['port'], ident['client_id']))
    if args.write:
        print('真下发前必须已经停掉面板；验证结束后用 tools\\restart_panel.py 恢复。')
    v = Verify(ident, load_actions(), args.write)
    tests = [('usb', v.usb_charger), ('timer', v.lighting_timer),
             ('respective', v.fan_respective), ('boost', v.fan_boost),
             ('touchpad', v.touchpad)]
    for key, fn in tests:
        if args.only and key != args.only:
            continue
        print('\n== %s ==' % key)
        result_start = len(v.results)
        try:
            ok = fn()
            if not ok or not all(item[1] for item in v.results[result_start:]):
                break
        except Exception as exc:                            # noqa: BLE001
            print('异常：%r' % (exc,))
            v.record(key, False, '异常中断（finally 已尝试还原）')
            break
    print('\n== 汇总 ==')
    for name, ok, note in v.results:
        print('  %s %s %s' % ('PASS' if ok else 'FAIL', name, note))
    if not args.write:
        print('只读预演结束。要真下发请加 --write。')
        return 0
    return 0 if v.results and all(ok for _, ok, _ in v.results) else 3


if __name__ == '__main__':
    sys.exit(main())