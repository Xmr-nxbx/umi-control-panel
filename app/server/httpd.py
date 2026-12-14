"""本地 HTTP 服务：只绑 127.0.0.1，静态文件走白名单，不做任何路径拼接。"""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from app import __version__
from app.fan_defaults import load_fan_defaults
from app.paths import WEB_DIR

MAX_BODY = 64 * 1024
STATIC = {'/': ('index.html', 'text/html; charset=utf-8'),
          '/index.html': ('index.html', 'text/html; charset=utf-8'),
          '/app.js': ('app.js', 'application/javascript; charset=utf-8'),
          '/style.css': ('style.css', 'text/css; charset=utf-8'),
          '/umi.svg': ('umi.svg', 'image/svg+xml'),
          '/favicon.ico': ('umi.ico', 'image/x-icon'),
          '/umi.ico': ('umi.ico', 'image/x-icon'),
          '/manifest.webmanifest': ('manifest.webmanifest', 'application/manifest+json')}
SENSITIVE_KEYS = {'password', 'token', 'secret'}
DEDICATED_ACTIONS = frozenset({
    'TOUCHPAD_TOGGLE_ON', 'TOUCHPAD_TOGGLE_OFF',
    'USB_CHARGER_ON', 'USB_CHARGER_OFF',
    'FAN_BOOST_ON', 'FAN_BOOST_OFF', 'SET_FAN_RESPECTIVE',
    'KEYBOARD_LIGHTBAR_TIMER_ON', 'KEYBOARD_LIGHTBAR_TIMER_OFF',
})

# 面板每 2 秒轮询一次的地址。成功的轮询不记日志——
# 一记就把「最近日志」刷满（600 行只够一分钟），用户真正想看的动作反而被挤掉。
# 出错（非 200）照样记。
QUIET_PATHS = ('/api/state', '/api/history', '/api/logs', '/api/bench',
               '/style.css', '/app.js', '/favicon.ico', '/index.html')


def _scrub(node):
    if isinstance(node, dict):
        return {k: ('***' if k.lower() in SENSITIVE_KEYS else _scrub(v)) for k, v in node.items()}
    if isinstance(node, list):
        return [_scrub(x) for x in node]
    return node


LOOPBACK_HOSTS = ('127.0.0.1', 'localhost', '[::1]', '::1')


def is_local_same_origin(headers):
    """写操作只接受「本机页面发来的、打在本机回环地址上的」请求。

    面板只绑 127.0.0.1，但这挡不住 CSRF：用户浏览器里随便一个网页都能往
    http://127.0.0.1:8747/api/action 发 POST，而那个接口能下发 OEM 硬件命令、
    还能把面板关掉。所以规矩是两条：
      * 带了 Origin/Referer 的，必须与本次请求的 Host 完全一致（浏览器发起的
        跨站请求 Origin 一定是对方站点，直接挡掉）；
      * Host 本身必须是回环地址（挡 DNS rebinding：把域名解析到 127.0.0.1 再打过来）。
    curl、我们自己的工具不发这两个头，照常放行——不影响任何脚本。
    """
    host = (headers.get('Host') or '').strip()
    if host.split(':')[0] not in LOOPBACK_HOSTS:
        return False
    origin = (headers.get('Origin') or headers.get('Referer') or '').strip()
    if not origin:
        return True
    netloc = origin.split('://', 1)[-1].split('/', 1)[0].split('@')[-1]
    return netloc == host


def make_handler(daemon, cfg, on_shutdown):

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'
        server_version = 'UmiControlPanel/' + __version__

        def log_message(self, fmt, *args):
            text = fmt % args
            if ' 200 ' in text and any(p in text for p in QUIET_PATHS):
                return
            daemon.log.info('[http] ' + text)

        # ---- 工具 ----
        def _send(self, code, body, ctype='application/json; charset=utf-8'):
            data = body if isinstance(body, bytes) else json.dumps(
                body, ensure_ascii=False).encode('utf-8')
            self.send_response(code)
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _read_json(self):
            length = int(self.headers.get('Content-Length') or 0)
            if length <= 0:
                return {}
            if length > MAX_BODY:
                # 超长也得把字节读干净：连接是 HTTP/1.1 长连接，留在流里
                # 会被下一个请求当成请求行解析（表现为一串莫名的 400）
                left = length
                while left > 0:
                    chunk = self.rfile.read(min(left, 65536))
                    if not chunk:
                        break
                    left -= len(chunk)
                return {}
            raw = self.rfile.read(length)
            try:
                parsed = json.loads(raw.decode('utf-8'))
                return parsed if isinstance(parsed, dict) else {}
            except (ValueError, UnicodeDecodeError):
                return {}

        # ---- 路由 ----
        def do_GET(self):
            path = self.path.split('?', 1)[0]
            if path in STATIC:
                fname, ctype = STATIC[path]
                try:
                    with open('%s/%s' % (WEB_DIR, fname), 'rb') as f:
                        self._send(200, f.read(), ctype)
                except OSError:
                    self._send(500, {'error': '静态文件缺失：%s' % fname})
                return
            if path == '/api/state':
                self._send(200, daemon.state())
            elif path == '/api/desktop':
                self._send(200, daemon.desktop_preferences())
            elif path == '/api/config':
                self._send(200, _scrub(cfg.data))
            elif path == '/api/logs':
                n = 100
                try:
                    n = min(500, int(self.path.split('n=')[-1]))
                except ValueError:
                    pass
                self._send(200, {'lines': daemon.logs(n)})
            elif path == '/api/hardware':
                self._send(200, {'channels': [c.status() for c in daemon.hw.channels],
                                 'state': daemon.hw.snapshot(),
                                 'caps': daemon.hw.capability_map()})
            elif path == '/api/health':
                # 用户不是开发者：出问题时要能一行字讲清楚现状，所以体检结果直接给面板
                from app.cli import health_rows, health_text    # 延迟导入：cli 也 import 了本模块
                rows = health_rows(cfg, daemon.log, state=daemon.state())
                self._send(200, {'text': health_text(rows),
                                 'rows': [{'name': n, 'ok': o, 'detail': d, 'optional': p}
                                          for n, o, d, p in rows]})
            elif path == '/api/history':
                minutes = None
                try:
                    minutes = min(60.0, float(self.path.split('minutes=')[-1]))
                except ValueError:
                    pass
                self._send(200, daemon.history_view(minutes))
            elif path == '/api/ec/probe':
                self._send(200, daemon.hw.ec.probe())
            elif path == '/api/fan-curve/defaults':
                names = parse_qs(urlsplit(self.path).query).get('name', [])
                result = load_fan_defaults(names[0] if len(names) == 1 else None)
                self._send(200 if result['ok'] else 409, result)
            elif path == '/api/fan-curve':
                # 只读：一轮 92 个地址约 3 秒，通道内部有 10 秒缓存与并发闸，
                # 所以放在 GET 上、由页面按钮触发，不进 2 秒轮询。
                # `?source=mqtt` 走 OEM 服务的 Fan/Table（它内存里的表，不是 EC 实时值），
                # 用来和 EC 直读交叉核对；同样只读，不需要 allow_write。
                if 'source=mqtt' in self.path.split('?', 1)[-1]:
                    self._send(200, daemon.hw.mqtt.fan_curve())
                else:
                    self._send(200, daemon.hw.ec.fan_curve())
            elif path == '/api/mqtt-capture':
                # 抓 Creator Center 点出来的原始报文：只落盘，不发命令、不新建连接
                self._send(200, daemon.hw.mqtt_capture_status())
            elif path == '/api/bench':
                self._send(200, daemon.bench_view())
            elif path == '/api/ping':
                # 守护进程靠这个判活：不光看 HTTP 有没有回，还要看调度节拍多久没走
                self._send(200, {'pong': True, 'tick_age_s': daemon.tick_age_s(),
                                 'uptime_s': daemon.state().get('uptime_s')})
            else:
                self._send(404, {'error': 'not found'})

        def do_POST(self):
            path = self.path.split('?', 1)[0]
            # 先读体再判来源：挡掉的请求也得把字节收干净，否则长连接会错位
            body = self._read_json()
            if not is_local_same_origin(self.headers):
                # 所有会改状态的接口都在 POST 上，宁可挡错也不放行跨站写入
                self._send(403, {'error': '拒绝：写操作只接受本机面板页面发起的请求'})
                return
            if path == '/api/desktop':
                if set(body) != {'osd'} or type(body.get('osd')) is not bool:
                    self._send(400, {'ok': False, 'detail': '只接受 {osd: true/false}，不能带其他字段'})
                    return
                ok, detail = daemon.set_osd_enabled(body['osd'])
                self._send(200 if ok else 409, {'ok': ok, 'detail': detail,
                                               'desktop': daemon.desktop_preferences()})
            elif path == '/api/desktop/preview':
                ok, detail = daemon.preview_osd()
                self._send(200 if ok else 409, {'ok': ok, 'detail': detail})
            elif path == '/api/intent':
                ok, detail = daemon.set_intent(str(body.get('intent', '')))
                self._send(200 if ok else 400, {'ok': ok, 'detail': detail})
            elif path == '/api/sched-profile':
                ok, detail = daemon.set_sched_profile(str(body.get('name', '')))
                self._send(200 if ok else 400, {'ok': ok, 'detail': detail})
            elif path == '/api/mode':
                ok, detail = daemon.set_mode_now(str(body.get('mode', '')))
                self._send(200 if ok else 409, {'ok': ok, 'detail': detail})
            elif path == '/api/tier':
                ok, detail = daemon.set_tier_now(str(body.get('tier', '')))
                self._send(200 if ok else 400, {'ok': ok, 'detail': detail})
            elif path == '/api/action':
                action = str(body.get('action', ''))
                if action in DEDICATED_ACTIONS:
                    self._send(409, {'ok': False, 'detail': '该动作必须走专用接口，以便检查值域与硬件回声'})
                    return
                extra = body.get('extra') if isinstance(body.get('extra'), dict) else None
                ok, detail = daemon.hw.send_action(action, extra)
                self._send(200 if ok else 409, {'ok': ok, 'detail': detail})
            elif path in ('/api/touchpad', '/api/usb-charger', '/api/fan-boost'):
                if type(body.get('on')) is not bool:
                    self._send(400, {'ok': False, 'detail': '只接受 {on: true/false}'})
                    return
                setter = {'/api/touchpad': daemon.hw.set_touchpad,
                          '/api/usb-charger': daemon.hw.set_usb_charger,
                          '/api/fan-boost': daemon.hw.set_fan_boost}[path]
                ok, detail = setter(body['on'])
                self._send(200 if ok else 409, {'ok': ok, 'detail': detail})
            elif path == '/api/fan-respective':
                if type(body.get('enabled')) is not bool:
                    self._send(400, {'ok': False, 'detail': '只接受 {enabled: true/false}'})
                    return
                ok, detail = daemon.hw.set_fan_respective(body['enabled'])
                self._send(200 if ok else 409, {'ok': ok, 'detail': detail})
            elif path == '/api/lighting-timer':
                if type(body.get('seconds')) is not int:
                    self._send(400, {'ok': False, 'detail': '只接受 {seconds: 整数秒}'})
                    return
                ok, detail = daemon.hw.set_lighting_timer(body['seconds'])
                self._send(200 if ok else 409, {'ok': ok, 'detail': detail})
            elif path == '/api/fan-curve':
                # 写曲线只有一条路：OEM 服务的 SET_FAN_SPEED_CURVE_SETTING。
                # 必须带草稿来源表名；写权限、能力、新鲜表名匹配与高温保护
                # 都在 MqttChannel.set_fan_curve 里检查，这里只验证参数并转发。
                duties = body.get('duties')
                expected_name = body.get('expected_name')
                if not isinstance(expected_name, str) or not expected_name.strip():
                    self._send(400, {'ok': False, 'detail': 'expected_name 必须是非空字符串'})
                elif not isinstance(duties, list):
                    self._send(400, {'ok': False, 'detail': 'duties 必须是 16 个数的数组'})
                else:
                    ok, detail = daemon.hw.set_fan_curve(
                        duties, str(body.get('type', 'CPU')), expected_name=expected_name)
                    self._send(200 if ok else 409, {'ok': ok, 'detail': detail})
            elif path == '/api/mqtt-capture':
                if str(body.get('action', 'start')) == 'stop':
                    self._send(200, daemon.hw.stop_mqtt_capture())
                else:
                    self._send(200, daemon.hw.start_mqtt_capture(body.get('minutes', 10)))
            elif path == '/api/tcc':
                # 值域与「先发值再发使能」的顺序都在 MqttChannel.set_tcc_offset 里，
                # 这里只转发；能力没验过时通道会拒绝。
                ok, detail = daemon.hw.set_tcc_offset(body.get('value'), body.get('enabled'))
                self._send(200 if ok else 409, {'ok': ok, 'detail': detail})
            elif path == '/api/fan-switch-speed':
                ok, detail = daemon.hw.set_fan_switch_speed(body.get('ms'), body.get('enabled'))
                self._send(200 if ok else 409, {'ok': ok, 'detail': detail})
            elif path == '/api/keyboard-effect':
                # 值域、7 色块、波浪方向与「背光开关不动」都在 MqttChannel.set_keyboard_effect
                colors = body.get('colors')
                if not isinstance(colors, list):
                    self._send(400, {'ok': False, 'detail': 'colors 必须是 7 组 [R,G,B]'})
                else:
                    ok, detail = daemon.hw.set_keyboard_effect(
                        str(body.get('effect') or ''), body.get('light'), body.get('speed'),
                        colors, direction=body.get('direction'),
                        welcome=bool(body.get('welcome')))
                    self._send(200 if ok else 409, {'ok': ok, 'detail': detail})
            elif path == '/api/power-limits':
                # 这是「临时墙」：边界取自 Fan/Status，越界拒发；OEM 服务可能在几十秒内重算。
                # 三条独立 if，缺哪条就不发哪条，逻辑在 MqttChannel.set_power_limits。
                ok, detail = daemon.hw.set_power_limits(
                    body.get('pl1'), body.get('pl2'), body.get('pl4'))
                if ok:
                    # 人写的是临时墙，底线守护让路 10 分钟
                    daemon.note_manual_power_limits()
                self._send(200 if ok else 409, {'ok': ok, 'detail': detail})
            elif path == '/api/fan-mode':
                ok, detail = daemon.set_fan_mode(str(body.get('flag', '')))
                self._send(200 if ok else 409, {'ok': ok, 'detail': detail})
            elif path == '/api/bench':
                ok, detail = daemon.start_bench(str(body.get('mode', 'current')))
                self._send(200 if ok else 409, {'ok': ok, 'detail': detail})
            elif path == '/api/sleep-guard':
                daemon.cfg.set('scheduler', 'sleep_guard_idle_s', float(body.get('idle_s', 60)))
                daemon.cfg.save()
                self._send(200, {'ok': True})
            elif path == '/api/shutdown':
                self._send(200, {'ok': True, 'detail': '正在退出'})
                threading.Thread(target=on_shutdown, daemon=True).start()
            else:
                self._send(404, {'error': 'not found'})

        def do_OPTIONS(self):
            self._send(405, {'error': 'method not allowed'})

    return Handler


class Server:
    # Windows 的 SO_REUSEADDR 语义和 Unix 相反：它允许第二个进程绑到别人正在监听的
    # 端口上，于是「端口被占自动顺延」永远不触发，两个实例一起收请求。
    # 2026-09-30 实测就是这样：两份面板同时挂在 8747，还互相踢掉对方的 GCUBridge 连接。
    class _Httpd(ThreadingHTTPServer):
        allow_reuse_address = False

    def __init__(self, bind, port, daemon, cfg, on_shutdown):
        self.httpd = self._Httpd((bind, port),
                                 make_handler(daemon, cfg, on_shutdown))
        self.httpd.daemon_threads = True
        self.thread = None
        self.port = port

    def start(self):
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       name='http', daemon=True)
        self.thread.start()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
