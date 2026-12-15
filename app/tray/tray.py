"""托盘以原创控制台图标的颜色与状态条数量表达当前调度档位。"""
import ctypes
import ctypes.wintypes as wt
import threading

from app.policy.scheduler import INTENT_NAMES
from app.desktop.appearance import load_icon
from app.desktop.native import signature
from app.tray import fankey

u32 = ctypes.windll.user32
k32 = ctypes.windll.kernel32
s32 = ctypes.windll.shell32          # Shell_NotifyIconW 在 shell32，不在 user32
try:
    wts32 = ctypes.windll.wtsapi32   # 会话锁定/解锁通知在这里
except OSError:
    wts32 = None

# LRESULT/LPARAM 在 x64 上是 64 位。不声明 argtypes 的话 ctypes 按 c_int 传参，
# DefWindowProcW 遇到大 lparam 会抛 OverflowError——异常发生在窗口回调里，
# 只会打到 stderr，表现就是「右键菜单没反应」这种查不出原因的毛病。
LRESULT = ctypes.c_ssize_t
u32.DefWindowProcW.restype = LRESULT
u32.DefWindowProcW.argtypes = [wt.HWND, ctypes.c_uint, wt.WPARAM, wt.LPARAM]
signature(k32, 'GetModuleHandleW', wt.HINSTANCE, wt.LPCWSTR)
signature(u32, 'RegisterClassW', wt.ATOM, ctypes.c_void_p)
signature(u32, 'CreateWindowExW', wt.HWND, wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
          ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
          wt.HWND, wt.HMENU, wt.HINSTANCE, ctypes.c_void_p)
signature(u32, 'CreatePopupMenu', wt.HMENU)
signature(u32, 'AppendMenuW', wt.BOOL, wt.HMENU, wt.UINT, ctypes.c_size_t, wt.LPCWSTR)
signature(u32, 'TrackPopupMenu', wt.UINT, wt.HMENU, wt.UINT, ctypes.c_int, ctypes.c_int,
          ctypes.c_int, wt.HWND, ctypes.c_void_p)
signature(u32, 'DestroyMenu', wt.BOOL, wt.HMENU)
signature(u32, 'SetForegroundWindow', wt.BOOL, wt.HWND)
signature(u32, 'DestroyIcon', wt.BOOL, wt.HICON)
signature(u32, 'GetMessageW', ctypes.c_int, ctypes.c_void_p, wt.HWND, wt.UINT, wt.UINT)
signature(u32, 'TranslateMessage', wt.BOOL, ctypes.c_void_p)
signature(u32, 'DispatchMessageW', LRESULT, ctypes.c_void_p)
signature(s32, 'Shell_NotifyIconW', wt.BOOL, wt.DWORD, ctypes.c_void_p)

NIM_ADD = 0
NIM_MODIFY = 1
NIM_DELETE = 2
NIF_MESSAGE = 1
NIF_ICON = 2
NIF_TIP = 4
WM_USER = 0x0400
WM_LBUTTONDBLCLK = 0x0203
WM_LBUTTONUP = 0x0202
WM_RBUTTONUP = 0x0205
WM_DESTROY = 0x0002
WM_COMMAND = 0x0111
WM_WTSSESSION_CHANGE = 0x02B1      # 会话锁定/解锁：Windows 会主动通知
WTS_SESSION_LOCK = 7
WTS_SESSION_UNLOCK = 8
NOTIFY_FOR_THIS_SESSION = 0
WM_POWERBROADCAST = 0x0218         # 睡眠/唤醒广播：进入睡眠再亮屏时造物者模式会被服务重置
PBT_APMSUSPEND = 0x0004
PBT_APMRESUMESUSPEND = 0x0007
PBT_APMRESUMEAUTOMATIC = 0x0012
PBT_POWERSETTINGCHANGE = 0x8014    # 显示器开关这类「电源设置变了」的通知
# 用户这台机器只设了「关闭屏幕」的时间，根本没有睡眠/休眠：造物者模式是被
# 「屏幕关→开」这一下让 GCUService 重灌掉的，所以必须单独认这个通知。
POWER_SETTING_DISPLAY = (0x6FE69556, 0x704A, 0x47A0,
                         (0x8F, 0x24, 0xC2, 0x8D, 0x93, 0x6F, 0xDA, 0x47))  # GUID_CONSOLE_DISPLAY_STATE
DEVICE_NOTIFY_WINDOW_HANDLE = 0
TPM_RETURNCMD = 0x0100
TPM_RIGHTBUTTON = 0x0002
MF_STRING = 0x0000
MF_SEPARATOR = 0x0010
MF_CHECKED = 0x0008
MF_GRAYED = 0x0001

WM_TRAY = WM_USER + 1
MENU_OPEN = 0x1001
MENU_TURBO = 0x1010
MENU_BALANCE = 0x1011
MENU_OFFICE = 0x1012
MENU_AUTO = 0x1013
MENU_QUIT = 0x1999
MENU_FAN_NORMAL = 0x1020
MENU_FAN_TURBO = 0x1021
MENU_FAN_USER = 0x1023

# 取值必须是 OEM 枚举 MyFanCTLByteFlag 里的名字，别的不下发。
# 只放实体「造物者模式」键真正会到的态（和面板一致）。这个字节就是硬件模式总开关，
# 所以菜单词直接取屏幕提示/网页那一份（fankey），不在这里另写第三套说法。
FAN_ITEMS = ((MENU_FAN_NORMAL, 'Normal_Mode', fankey.FAN_FLAG_TEXT['Normal_Mode'][0]),
             (MENU_FAN_TURBO, 'Turbo_Mode', fankey.FAN_FLAG_TEXT['Turbo_Mode'][0]),
             (MENU_FAN_USER, 'User_Fan_HiMode', fankey.USER_FAN_TEXT[0]))

MENU_DESKTOP = 0x1030
MENU_OSD = 0x1031


class _NOTIFYICONDATA(ctypes.Structure):
    _fields_ = [('cbSize', wt.DWORD), ('hWnd', wt.HWND), ('uID', ctypes.c_uint),
                ('uFlags', ctypes.c_uint), ('uCallbackMessage', ctypes.c_uint),
                ('hIcon', wt.HICON), ('szTip', ctypes.c_wchar * 128),
                ('dwState', ctypes.c_uint), ('dwStateMask', ctypes.c_uint),
                ('szInfo', ctypes.c_wchar * 256), ('uVersion', ctypes.c_uint),
                ('szInfoTitle', ctypes.c_wchar * 64), ('dwInfoFlags', wt.DWORD),
                ('guidItem', ctypes.c_byte * 16), ('hBalloonIcon', wt.HICON)]


class _MSG(ctypes.Structure):
    _fields_ = [('hwnd', wt.HWND), ('message', ctypes.c_uint),
                ('wParam', wt.WPARAM), ('lParam', wt.LPARAM),
                ('time', ctypes.c_uint), ('pt', wt.POINT)]


class _GUID(ctypes.Structure):
    _fields_ = [('Data1', ctypes.c_ulong), ('Data2', ctypes.c_ushort),
                ('Data3', ctypes.c_ushort), ('Data4', ctypes.c_ubyte * 8)]


class _POWERBROADCAST_SETTING(ctypes.Structure):
    """WM_POWERBROADCAST/PBT_POWERSETTINGCHANGE 的 lParam 指向它。"""
    _fields_ = [('PowerSetting', _GUID), ('DataLength', wt.DWORD),
                ('Data', ctypes.c_ubyte * 16)]


DISPLAY_STATE_GUID = _GUID(
    POWER_SETTING_DISPLAY[0], POWER_SETTING_DISPLAY[1], POWER_SETTING_DISPLAY[2],
    (ctypes.c_ubyte * 8)(*POWER_SETTING_DISPLAY[3]))


def same_guid(left, right):
    return (left.Data1, left.Data2, left.Data3, tuple(left.Data4)) == \
           (right.Data1, right.Data2, right.Data3, tuple(right.Data4))


def display_state_of(lparam):
    """把一个 PBT_POWERSETTINGCHANGE 的 lParam 解成「屏幕亮/灭」。

    返回 True=点亮、False=关闭、None=不是显示器那条设置（照旧忽略）。
    这是用户这台机器的真实触发点：没有睡眠，只有关屏，造物者模式是被
    「屏幕关→开」让服务重灌掉的（2026-12-15 实测）。
    """
    if not lparam:
        return None
    try:
        setting = ctypes.cast(ctypes.c_void_p(int(lparam)),
                              ctypes.POINTER(_POWERBROADCAST_SETTING)).contents
    except Exception:                                      # noqa: BLE001
        return None
    if not same_guid(setting.PowerSetting, DISPLAY_STATE_GUID):
        return None
    if setting.DataLength < 1:
        return None
    value = setting.Data[0]
    if value == 0:                                         # GUID_CONSOLE_DISPLAY_STATE_OFF
        return False
    if value in (1, 2):                                    # _ON / _DIM
        return True
    return None


class Tray:
    def __init__(self, cfg, log, on_open, on_intent, on_quit, on_mode, on_fan=None,
                 on_session=None, on_desktop=None, on_osd=None):
        self.cfg = cfg
        self.log = log
        self.on_open = on_open
        self.on_intent = on_intent
        self.on_quit = on_quit
        self.on_mode = on_mode
        self.on_fan = on_fan
        self.on_session = on_session
        self.on_desktop = on_desktop
        self.on_osd = on_osd
        self._icon_key = None
        self._fan = None
        self._intent = None
        self.hwnd = None
        self.icon = None
        self._thread = None
        self._tied = {}
        self.current_tip = ''

    def start(self):
        self._thread = threading.Thread(target=self._run, name='tray', daemon=True)
        self._thread.start()

    def _register_and_create(self):
        WNDCLASS = type('WNDCLASS', (ctypes.Structure,), {'_fields_': [
            ('style', ctypes.c_uint), ('lpfnWndProc', ctypes.c_void_p),
            ('cbClsExtra', ctypes.c_int), ('cbWndExtra', ctypes.c_int),
            ('hInstance', ctypes.c_void_p), ('hIcon', ctypes.c_void_p),
            ('hCursor', ctypes.c_void_p), ('hbrBackground', ctypes.c_void_p),
            ('lpszMenuName', wt.LPCWSTR), ('lpszClassName', wt.LPCWSTR)]})

        @ctypes.WINFUNCTYPE(LRESULT, wt.HWND, ctypes.c_uint,
                            wt.WPARAM, wt.LPARAM)
        def wnd_proc(hwnd, msg, wparam, lparam):
            return self._wnd_proc(hwnd, msg, wparam, lparam)

        self._wnd_proc_ref = wnd_proc
        hinst = k32.GetModuleHandleW(None)
        cls = WNDCLASS(0, ctypes.cast(wnd_proc, ctypes.c_void_p), 0, 0, hinst,
                       None, None, None, None, 'UmiControlPanelTray')
        if not u32.RegisterClassW(ctypes.byref(cls)):
            err = k32.GetLastError()
            if err != 1410:                       # 1410 = 类已注册
                self.log.error('托盘窗口类注册失败 err=%s' % err)
                return False
        self.hwnd = u32.CreateWindowExW(0, 'UmiControlPanelTray', 'Umi Control Panel',
                                        0, 0, 0, 0, 0, None, None, hinst, None)
        if not self.hwnd:
            self.log.error('托盘窗口创建失败')
            return False
        self._register_session_notifications()
        self._register_display_notification()
        self._update_icon('unknown', '正在读取状态')
        if getattr(self, '_added', False):
            self.log.info('[托盘] 已挂载，图标颜色随档位变化（会话解锁事件：%s）' % (
                '已注册' if getattr(self, '_session_on', False) else '不可用，靠空闲推断'))
        else:
            # 图标没挂上也要把消息窗口留着：托盘区只接受正常权限的进程，
            # 但从受限上下文启动时，会话锁定/解锁与睡眠唤醒广播照样送到这个窗口。
            self.log.warn('[托盘] 图标未挂载（本次启动的权限被托盘区拒绝），'
                          '但消息窗口仍在：会话与睡眠唤醒广播照收')
        return True

    def _register_session_notifications(self):
        """注册会话锁定/解锁通知。

        用户报的第二个痛点是「息屏后亮屏时性能模式自动关闭」。这件事 Windows 会
        明确发事件，用不着靠「空闲时间突然变短」去猜；而且注册必须在这个
        消息窗口所属的线程里做——会话事件是发给窗口的，不是发给进程的。
        """
        if wts32 is None or not self.hwnd or getattr(self, '_session_on', False):
            return False
        try:
            wts32.WTSRegisterSessionNotification.restype = wt.BOOL
            wts32.WTSRegisterSessionNotification.argtypes = [wt.HWND, wt.DWORD]
            ok = bool(wts32.WTSRegisterSessionNotification(self.hwnd, NOTIFY_FOR_THIS_SESSION))
        except Exception as exc:                           # noqa: BLE001
            self.log.warn('[托盘] 会话通知注册异常：%r' % (exc,))
            return False
        self._session_on = ok
        if not ok:
            self.log.warn('[托盘] 会话通知注册失败 err=%s，亮屏缓冲退回空闲时间推断'
                          % k32.GetLastError())
        return ok

    def _register_display_notification(self):
        """订阅「显示器开关」这条电源设置。

        用户这台机器只设了关屏时间、没有睡眠/休眠，所以睡眠唤醒广播永远不会来；
        造物者模式是被「屏幕关→开」这一下让 GCUService 重灌掉的。
        注册必须在这个窗口所属的线程里做（通知是发给窗口的）。
        """
        if not self.hwnd or getattr(self, '_display_registered', False):
            return False
        try:
            u32.RegisterPowerSettingNotification.restype = wt.HANDLE
            u32.RegisterPowerSettingNotification.argtypes = [wt.HANDLE, ctypes.c_void_p,
                                                             wt.DWORD]
            handle = u32.RegisterPowerSettingNotification(
                self.hwnd, ctypes.byref(DISPLAY_STATE_GUID), DEVICE_NOTIFY_WINDOW_HANDLE)
        except Exception as exc:                           # noqa: BLE001
            self.log.warn('[托盘] 屏幕开关订阅异常：%r' % (exc,))
            return False
        self._display_handle = handle or None
        self._display_registered = bool(handle)
        if not handle:
            self.log.warn('[托盘] 屏幕开关订阅失败 err=%s，只能靠 EC 轮询发现被重灌' %
                          k32.GetLastError())
        return self._display_registered

    def _make_icon(self, tier):
        if tier not in self._tied:
            self._tied[tier] = load_icon(tier, 32)
        return self._tied[tier]

    def _update_icon(self, tier, label):
        icon = self._make_icon(tier)
        if not icon:
            return
        self.icon = icon
        data = _NOTIFYICONDATA()
        data.cbSize = ctypes.sizeof(data)
        data.hWnd = self.hwnd
        data.uID = 1
        data.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        data.uCallbackMessage = WM_TRAY
        data.hIcon = icon
        tip = 'Umi 控制台 · %s' % label
        data.szTip = tip[:63]
        flag = NIM_ADD if not getattr(self, '_added', False) else NIM_MODIFY
        if not s32.Shell_NotifyIconW(flag, ctypes.byref(data)):
            if not getattr(self, '_icon_fail_logged', False):
                self._icon_fail_logged = True
                self.log.error('[托盘] 图标添加失败：本次进程的权限被托盘区拒绝'
                               '（受限制上下文启动）。消息窗口仍在使用；'
                               '要看到任务栏图标，请从桌面双击 Umi Control Panel.vbs'
                               '或由登录自启拉起。')
            return
        self._added = True
        self.current_tip = tip
        self._icon_key = (tier, label)

    def update_state(self, tier, label, intent=None, fan=None):
        if intent:
            self._intent = intent
        if fan:
            self._fan = fan
        if not self.hwnd:
            return
        if (tier, label) != self._icon_key:
            self._update_icon(tier, label)

    def _fan_matches(self, flag):
        """菜单项和当前风扇字节算不算同一档。

        User_Fan 是一个家族（Mode/HiMode/Level1~5，0x80 位），实体键按出来的
        不一定正好是菜单里写的那一个取值，但它们是同一个低功耗档，勾选要跟着亮。
        """
        cur = self._fan or ''
        if flag.startswith('User_Fan'):
            return cur.startswith('User_Fan')
        return cur == flag

    def _menu(self):
        hmenu = u32.CreatePopupMenu()
        u32.AppendMenuW(hmenu, MF_STRING, MENU_OPEN, '打开控制面板')
        if self.on_desktop:
            u32.AppendMenuW(hmenu, MF_STRING, MENU_DESKTOP, '桌面启动与设置')
        if self.on_osd:
            checked = MF_CHECKED if self.cfg.get('tray', 'osd', default=True) else 0
            u32.AppendMenuW(hmenu, MF_STRING | checked, MENU_OSD, 'Umi 屏幕提示')
        u32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
        for mid, intent in ((MENU_AUTO, 'auto'), (MENU_OFFICE, 'office'),
                            (MENU_BALANCE, 'balance'), (MENU_TURBO, 'turbo')):
            checked = MF_CHECKED if self._intent == intent else 0
            u32.AppendMenuW(hmenu, MF_STRING | checked, mid, INTENT_NAMES[intent])
        u32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
        for mid, flag, text in FAN_ITEMS:
            state = MF_STRING | (MF_CHECKED if self._fan_matches(flag) else 0)
            if self.on_fan is None:
                state |= MF_GRAYED
            u32.AppendMenuW(hmenu, state, mid, text)
        u32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
        u32.AppendMenuW(hmenu, MF_STRING, MENU_QUIT, '退出（还原电源设置）')
        pt = wt.POINT()
        u32.GetCursorPos(ctypes.byref(pt))
        u32.SetForegroundWindow(self.hwnd)
        cmd = u32.TrackPopupMenu(hmenu, TPM_RETURNCMD | TPM_RIGHTBUTTON,
                                 pt.x, pt.y, 0, self.hwnd, None)
        u32.DestroyMenu(hmenu)
        return cmd

    def _session_event(self, kind):
        # 托盘线程里的回调不能把异常抛回消息循环：那样图标会直接消失（历史上真这样坏过）
        if self.on_session is None:
            return
        try:
            self.on_session(kind)
        except Exception as exc:                           # noqa: BLE001
            self.log.warn('[托盘] 会话事件处理异常：%r' % (exc,))

    def _on_command(self, cmd):
        if cmd == MENU_OPEN:
            self.on_open()
        elif cmd == MENU_DESKTOP and self.on_desktop:
            self.on_desktop()
        elif cmd == MENU_OSD and self.on_osd:
            ok, detail = self.on_osd(not self.cfg.get('tray', 'osd', default=True))
            if not ok:
                self.log.error('[OSD] ' + detail)
        elif cmd == MENU_QUIT:
            self.on_quit()
        elif cmd in (MENU_AUTO, MENU_OFFICE, MENU_BALANCE, MENU_TURBO):
            intent = {MENU_AUTO: 'auto', MENU_OFFICE: 'office',
                      MENU_BALANCE: 'balance', MENU_TURBO: 'turbo'}[cmd]
            self._intent = intent
            self.on_intent(intent)
        elif cmd in dict((mid, flag) for mid, flag, _ in FAN_ITEMS):
            flag = dict((mid, flag) for mid, flag, _ in FAN_ITEMS)[cmd]
            if self.on_fan is not None:
                self.on_fan(flag)

    def _wnd_proc(self, hwnd, msg, wparam, lparam):
        if msg == WM_WTSSESSION_CHANGE:
            if wparam == WTS_SESSION_UNLOCK:
                self._session_event('unlock')
            elif wparam == WTS_SESSION_LOCK:
                self._session_event('lock')
            return 0
        if msg == WM_POWERBROADCAST:
            # 睡眠唤醒后 GCUService 会按它自己的 Init 重灌默认档，把造物者模式关掉。
            # 这里只负责把「系统刚醒」这个确定信号转给 daemon，补发 turbo 由它做。
            # 记一行是必要的：真机上有的是 Modern Standby（屏幕灭而系统没挂起），
            # 既可能收到广播、也可能只表现为「节拍没断」，事后要靠这行分辨走了哪条路。
            if wparam in (PBT_APMRESUMEAUTOMATIC, PBT_APMRESUMESUSPEND):
                self.log.info('[托盘] 电源广播：系统唤醒（wparam=0x%02X）' % wparam)
                self._session_event('resume')
                return 1                   # 已处理：允许系统继续后续恢复流程
            elif wparam == PBT_APMSUSPEND:
                self.log.info('[托盘] 电源广播：系统进入睡眠（wparam=0x%02X）' % wparam)
                self._session_event('suspend')
                return 1
            elif wparam == PBT_POWERSETTINGCHANGE:
                state = display_state_of(lparam)
                if state is None:
                    return 0
                self.log.info('[托盘] 屏幕%s（显示器电源设置）' % ('点亮' if state else '关闭'))
                self._session_event('display_on' if state else 'display_off')
                return 1
            return 0
        if msg == WM_TRAY:
            if lparam == WM_LBUTTONUP or lparam == WM_LBUTTONDBLCLK:
                self.on_open()
            elif lparam == WM_RBUTTONUP:
                self._intent = getattr(self, '_intent', None)
                cmd = self._menu()
                if cmd:
                    self._on_command(cmd)
            return 0
        if msg == WM_DESTROY:
            u32.PostQuitMessage(0)
            return 0
        return u32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _run(self):
        # 线程里抛出的异常不会冒泡到主线程，只会打到 stderr——进程隐藏跑的时候
        # 就等于「悄无声息地坏掉」。托盘图标曾经就是这样没了：一行无效代码抛
        # AttributeError，日志里什么都没有。所以这里必须自己兜住并写日志。
        try:
            if not self._register_and_create():
                return
            msg = _MSG()
            while u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                u32.TranslateMessage(ctypes.byref(msg))
                u32.DispatchMessageW(ctypes.byref(msg))
            self.remove()
            if getattr(self, '_session_on', False) and wts32 is not None:
                try:
                    wts32.WTSUnRegisterSessionNotification(self.hwnd)
                except Exception:                           # noqa: BLE001
                    pass
                self._session_on = False
            if getattr(self, '_display_registered', False):
                try:
                    u32.PowerSettingUnregisterNotification(self._display_handle)
                except Exception:                           # noqa: BLE001
                    pass
                self._display_registered = False
        except Exception as exc:                           # noqa: BLE001
            import traceback
            self.log.error('[托盘] 线程异常退出：%r | %s' % (
                exc, traceback.format_exc().replace('\n', ' / ')))

    def remove(self):
        if getattr(self, '_added', False) and self.hwnd:
            data = _NOTIFYICONDATA()
            data.cbSize = ctypes.sizeof(data)
            data.hWnd = self.hwnd
            data.uID = 1
            s32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(data))
            self._added = False
        for handle in self._tied.values():
            if handle:
                u32.DestroyIcon(handle)
        self._tied.clear()
        self._icon_key = None
