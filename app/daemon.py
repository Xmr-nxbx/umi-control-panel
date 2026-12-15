"""守护主体：1 秒节拍把「遥测 → 决策 → 执行」串起来，并守住外部改动。"""
import threading
import time

from app import __version__
from app.act.channels.base import BATTERY_MODE_LABELS, CAP_LABELS, MODE_LABELS
from app.act.hardware import Hardware
from app.act.power import PowerExecutor, active_scheme, floor_targets
from app.bench import (Bench, best_of_each_tier, build_coremark, coremark_missing,
                       power_verdict, save_record, set_baseline)
from app.config import SCHED_PROFILES, SCHEME_LABELS, SCHEMES
from app.history import History
from app.paths import install_fingerprint
from app.policy.scheduler import TIER_LABELS, Scheduler
from app.sense.clock import ClockSense
from app.sense.gpu import GpuSense
from app.sense.system import SystemSense
from app.sense.thermal import Thermal
from app.tray import fankey

APPLY_COOLDOWN_S = 3.0
REASSERT_S = 120.0
BENCH_SETTLE_S = 5.0
BENCH_COOLDOWN_S = 8.0
# 守护线程每 1 秒一拍；超过这个间隔说明系统刚睡过一觉，当作唤醒处理。
WAKE_GAP_S = 15.0
# 一档大概要多久（两次 zstd + CoreMark + 短任务 + 稳定/降温），只用来估剩余时间。
# 估错了没关系：ETA 是按「已用时间 ÷ 已完成比例」现场反推的，这个数只当保底。
BENCH_TIER_EST_S = 38.0
COMPARE_TIERS = ('eco', 'bal', 'mid', 'perf')


class Daemon:
    def __init__(self, cfg, log, record_history=True):
        """record_history=False 给一次性自检用：
        --one-shot / --health 也会构造一个 Daemon 走两拍，但那是另一个进程，
        不该去写常驻实例正在维护的 data/history.json。"""
        self.cfg = cfg
        self.log = log
        self.sense = SystemSense()
        self.thermal = Thermal()
        self.clock = ClockSense()
        self.gpu = GpuSense()
        self.power = PowerExecutor(log)
        self.hw = Hardware(cfg, log)
        self.sched = Scheduler(cfg['scheduler'], cfg['apps'])
        self.history = History(log) if record_history else None
        self._apply_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._last_apply_ts = 0.0
        self._last_applied_tier = None
        self._external_hits = 0
        self.wanted_hw_mode = None
        self._last_fan_ts = 0.0
        self._fan_lock_log_ts = 0.0
        self._last_pl_floor_ts = 0.0
        self._pl_floor_log_ts = 0.0
        self._pl_floor_hits = 0
        self._pl_floor_hold_until = 0.0
        # 始终保持在造物者模式（OEM 硬件档 turbo）：睡眠唤醒后强制补发、
        # 平时观察到被服务打回 office 也补发。字段单独放，避免和调度档位互相踩。
        self._creator_reassert_after = 0.0
        self._creator_wake_reason = ''
        self._last_creator_send_ts = 0.0
        self._creator_log_ts = 0.0
        self._creator_hits = 0
        self._logged_tier = None
        self.started_at = time.time()
        self._last_tick_ts = self.started_at
        self.snap = {'cpu_pct': None, 'gpu_pct': None, 'cpu_temp': None}
        self.capabilities = self.power.probe()
        self.capabilities['cpu_name'] = self.clock.cpu_name
        self.capabilities['cpu_base_mhz'] = self.clock.base_mhz
        self.bench = {'running': False, 'mode': None, 'tier': None, 'label': None,
                      'step': '', 'pct': 0, 'results': [], 'error': None,
                      'started_at': None, 'finished_at': None}
        # cli 挂入可延迟初始化的 OSD；初始化失败或桌面环境不可用时仍为 None。
        # 只有「人动手」的路径会调 _osd：自适应自己换档弹提示是打扰，不是反馈。
        self.osd = None
        self._osd_lock = threading.RLock()

    # ---------- 生命周期 ----------
    def start(self):
        self.power.capture_baseline(['balanced', 'high_perf'])
        if self.history:
            self.log.info('[历史] 接上了上次运行的 %d 个采样点' % self.history.load())
        self.hw.start()
        self._thread = threading.Thread(target=self._run, name='daemon', daemon=True)
        self._thread.start()
        self.log.info('[启动] 调度=%s 意图=%s 活动方案=%s EPP支持=%s 频率采集=%s' % (
            '开' if self.cfg.get('scheduler', 'enabled') else '关',
            self.cfg.get('intent'), self.capabilities.get('active_scheme', '')[:8],
            self.capabilities.get('epp_supported'),
            '可用' if self.clock.available else '不可用'))

    def stop(self, restore=None):
        self._stop.set()
        self.hw.stop()
        if self.history:
            self.history.close()
        if restore is None:
            restore = bool(self.cfg.get('power', 'restore_on_exit', default=True))
        if restore:
            self.power.restore(self.cfg['tiers'])
        self.thermal.close()
        self.clock.close()
        self.log.info('[停止] 已退出')

    def _run(self):
        while not self._stop.is_set():
            began = time.time()
            try:
                self.tick()
                self._last_tick_ts = time.time()
            except Exception as exc:                       # noqa: BLE001
                self.log.error('节拍异常：%r' % (exc,))
            wait = max(0.05, 1.0 - (time.time() - began))
            if self._stop.wait(wait):
                return

    def tick_age_s(self):
        """调度节拍距今多久没走。守护进程用它区分「活着」和「只是没死」。"""
        return round(max(0.0, time.time() - self._last_tick_ts), 1)

    # ---------- 单拍 ----------
    def tick(self):
        now = time.time()
        gap = now - self._last_tick_ts
        if self._last_applied_tier is not None and gap > WAKE_GAP_S:
            # --no-tray 或托盘没收到电源广播时的兜底：节拍被睡眠掐断过就是刚醒。
            self._handle_resume(now, '节拍中断 %.0f 秒' % gap)
        snap = self.sense.tick()
        temp, zones = self.thermal.read()
        snap['cpu_temp'] = temp
        snap['thermal_zones'] = zones
        snap['cpu_mhz'] = self.clock.read()
        # nvidia-smi 是子进程，每秒起一个本身就是负载来源——测量工具不该给被测机器加负载
        g = self.gpu.read(min_interval=5.0) or {}
        snap['gpu_pct'] = g.get('util_pct')
        snap['gpu'] = g
        self.snap = snap

        if self.bench.get('running'):
            self._bench_tick(snap, now)
            return

        intent = self.cfg.get('intent') or 'auto'
        if not self.cfg.get('scheduler', 'enabled', default=True) and intent == 'auto':
            intent = 'balance'
        decision = self.sched.decide(snap, now, intent)
        tier = decision['effective']

        self._watchdog(now)
        tier = decision['effective']
        if self._last_applied_tier != tier or self._needs_reassert(now):
            self._apply(tier, now)
        self._log_tier_change(decision, tier, snap, now)

        self._hardware_follow(tier, snap, now)
        self._fan_follow(tier, now)
        self._pl_floor(tier, now)
        self._state_store(snap, decision, tier, now)

    def _log_tier_change(self, decision, tier, snap, now):
        """档位一旦真的变了就记一行带传感器的原因。

        之前只有 [执行] 行、看不到「为什么切」，用户报「一直在切档」时无从判断。
        """
        if tier == getattr(self, '_logged_tier', None):
            return
        prev = getattr(self, '_logged_tier', None)
        self._logged_tier = tier
        if prev is None:
            return
        self.log.info('[档位] %s → %s：%s（CPU=%s%% GPU=%s%% 温度=%s°C 空闲=%ss%s）' % (
            TIER_LABELS.get(prev, prev), TIER_LABELS.get(tier, tier), decision['reason'],
            round(snap.get('cpu_pct') or 0), round(snap.get('gpu_pct') or 0),
            snap.get('cpu_temp'), round(snap.get('idle_s') or 0),
            '，温度保护中' if decision['throttle'] else ''))

    def _bench_tick(self, snap, now):
        """跑分期间冻结调度与看门狗，否则测量结果就是调度器自己的噪声。"""
        tier = self.bench.get('tier') or self.sched.tier
        self._state_store(snap, {'reason': '跑分中（锁定 %s 档）' % TIER_LABELS.get(tier, tier),
                                 'throttle': self.sched.throttle,
                                 'dwell_left': 0.0, 'resume_left': 0.0}, tier, now)

    def _needs_reassert(self, now):
        """每隔一阵复核一次电源设置：别的软件改了就补写。

        power.apply 内部会跳过已经一致的项，值没变时既不写注册表也不产生日志，
        所以这不是「反复折腾电源」，只是自愈。
        """
        return (self._last_applied_tier is not None
                and now - self._last_apply_ts > REASSERT_S)

    def _apply(self, tier, now):
        profile = dict(self.cfg['tiers'].get(tier) or self.cfg['tiers']['bal'])
        if self.sched.throttle:
            # 温度保护：把频率上限压到 85%（约 1.96GHz），先降温再说性能
            for key in ('max_ac', 'max_dc', 'max'):
                if profile.get(key) is not None:
                    profile[key] = min(int(profile[key]), 85)
        with self._apply_lock:
            result = self.power.apply(tier, profile)
            self._last_apply_ts = time.time()
            self._last_applied_tier = tier
        return result

    def _watchdog(self, now):
        """外部（别的软件/系统）把方案改了 → 抢回来，但要避开自己刚写完的窗口。"""
        if not self.cfg.get('power', 'watchdog_external_change', default=True):
            return
        if now - self._last_apply_ts < APPLY_COOLDOWN_S:
            return
        expected = SCHEMES.get((self.cfg['tiers'].get(self._last_applied_tier) or {}).get('scheme'))
        got = active_scheme()
        if expected and got and got != expected:
            with self._apply_lock:
                self._external_hits += 1
                self.log.warn('[看门狗] 方案被外部改为 %s，重贴 %s 档' % (
                    got[:8], self._last_applied_tier))
                self.power.apply(self._last_applied_tier,
                                 self.cfg['tiers'][self._last_applied_tier])
                self._last_apply_ts = time.time()

    def _hardware_follow(self, tier, snap, now):
        """硬件档位跟随：进出 perf/eco 边界时同步 EC，并拦住息屏自动掉档。"""
        hw = self.hw
        caps = hw.capability_map()
        can_write = caps.get('mode.write', {}).get('state') == 'verified'
        sync = bool(self.cfg.get('hardware', 'sync_ec_mode')) and can_write
        mapping = self.cfg.get('hardware', 'ec_mode_map', default={}) or {}
        if sync:
            want = mapping.get(tier)
            if want and want != self.wanted_hw_mode:
                ok, detail = hw.set_mode(want, reason='调度档位=%s' % tier)
                if ok:
                    self.wanted_hw_mode = want
                elif now - self._last_apply_ts < 1:
                    self.log.warn('[硬件] 同步失败：%s' % detail)
        state = hw.snapshot()
        if state.get('mode') and self.wanted_hw_mode:
            hw.guard_sleep_downshift(state['mode'], snap.get('idle_s') or 0.0,
                                     self.wanted_hw_mode)
        self._keep_creator_mode(now, state)

    def _keep_creator_mode(self, now, state=None):
        """始终保持在造物者模式（GCUBridge 的 OEM turbo 硬件档）。

        用户实测：电脑睡眠后一激活屏幕，Creator Center 的造物者模式就会自动关闭，
        服务把 OEM 档位重灌回 Office，PL1 落到 10W，整机卡到没法用。
        这里做两件事：
          1) 唤醒事件（电源广播 / 解锁 / 节拍中断）到点后强制补发 turbo，
             哪怕缓存读数还停在睡眠前的 turbo；
          2) 平时只要观察到 OEM 档位不是 turbo 也补发。
        两次补发之间留冷却（默认 60 秒），盖住档位命令约 24~26 秒的生效延迟，
        避免看着旧读数反复下发。
        """
        if not self.cfg.get('hardware', 'keep_creator_mode', default=True):
            return False
        caps = self.hw.capability_map()
        if caps.get('mode.write', {}).get('state') != 'verified':
            return False
        if state is None:
            state = self.hw.snapshot()
        cooldown = float(self.cfg.get('hardware', 'creator_mode_cooldown_s',
                                       default=60.0) or 60.0)
        last = getattr(self, '_last_creator_send_ts', 0.0)
        due = getattr(self, '_creator_reassert_after', 0.0)
        if due:
            if now < due:
                return False
            # 睡眠唤醒是确定事件，不受平时冷却限制：哪怕睡前刚补发过，
            # 醒来也要再确认一次，避免被服务的唤醒重灌盖回 Office。
            why = '唤醒后保持造物者模式（%s）' % (getattr(self, '_creator_wake_reason', '')
                                              or '系统唤醒')
        else:
            if last and now - last < cooldown:
                return False
            mode = state.get('mode')
            if mode in ('office', 'balance'):
                why = '检测到造物者模式被关闭（OEM 档位=%s）' % mode
            elif mode in (None, 'unknown') and state.get('hw_mode') == 'eco':
                why = '检测到造物者模式被关闭（EC 档位=省电）'
            else:
                return False
        ok, detail = self.hw.set_mode('turbo', reason=why)
        if ok:
            self._last_creator_send_ts = now
            self._creator_reassert_after = 0.0
            self._creator_hits = getattr(self, '_creator_hits', 0) + 1
            self.log.info('[造物者] %s，已重发开启指令（第 %d 次）：%s' % (
                why, self._creator_hits, detail))
            if hasattr(self.hw, 'refresh_status'):
                self.hw.refresh_status()
        elif due:
            # 发送失败（服务暂时没连上等）别每拍都重试，10 秒后再来；任务本身保留。
            self._creator_reassert_after = now + 10.0
            if now - getattr(self, '_creator_log_ts', 0.0) >= 60:
                self._creator_log_ts = now
                self.log.warn('[造物者] 补发开启指令失败：%s' % detail)
        return ok

    def _arm_creator_reassert(self, now, why):
        """叫醒/解锁后安排一次造物者模式补发，并压住服务重灌档位造成的假按键提示。"""
        delay = max(0.0, float(self.cfg.get('hardware', 'creator_mode_wake_delay_s',
                                            default=5.0) or 0.0))
        due = now + delay
        cur = getattr(self, '_creator_reassert_after', 0.0)
        self._creator_reassert_after = min(cur, due) if cur else due
        self._creator_wake_reason = why
        if hasattr(self.hw, 'expect_wake_reset'):
            try:
                self.hw.expect_wake_reset()
            except Exception as exc:                       # noqa: BLE001
                self.log.warn('[造物者] 唤醒回声窗口设置失败（忽略）：%r' % (exc,))
        if hasattr(self.hw, 'refresh_status'):
            try:
                self.hw.refresh_status()
            except Exception as exc:                       # noqa: BLE001
                self.log.warn('[造物者] 刷新 OEM 状态失败（忽略）：%r' % (exc,))
        return due

    def _handle_resume(self, now, why):
        """系统刚从睡眠/息屏中回来：续上亮屏缓冲，并安排恢复造物者模式。"""
        buf = float(self.cfg.get('scheduler', 'resume_buffer_s', default=15.0))
        self.sched.resume_until = max(self.sched.resume_until, now + buf)
        self._arm_creator_reassert(now, why)
        self.log.info('[会话] %s：接下来 %.0f 秒不掉档，并准备恢复造物者模式' % (why, buf))
        return True

    def _fan_follow(self, tier, now):
        """风扇模式跟随档位：省电/均衡/流畅用自动，性能档加强散热。

        只写语义已确认的那个字节，取值只允许 OEM 枚举里的名字；
        带冷却窗口，避免档位抖动时反复改硬件。
        """
        if not self.cfg.get('hardware', 'ec', 'fan_follow_tier', default=False):
            return
        if self.hw.capability_map().get('fan.mode', {}).get('state') != 'verified':
            return
        mapping = self.cfg.get('hardware', 'ec', 'fan_map', default={}) or {}
        want = mapping.get(tier)
        if not want or want not in self.hw.fan_modes():
            return
        snap = self.hw.snapshot()
        if snap.get('fan_ctl_byte') is None:
            return                    # 还没读到当前值就别动硬件，盲写会覆盖用户的选择
        # 用户自己按出来的自定义曲线（0x80 位）永远不自动覆盖；
        # 刚按过键的优先窗口内也只读不写。上一版没有这两条，实测到按键/重启后
        # 面板会在 0 秒内把用户的自定义曲线写回自动档。
        left = self.hw.ec.fan_lock_left(now)
        owned = self.hw.ec.fan_user_owned() or bool(
            (snap.get('fan_mode_flag') or '').startswith('User_Fan'))
        if left or owned:
            if now - self._fan_lock_log_ts >= 60:
                self._fan_lock_log_ts = now
                who = (self.hw.ec.status().get('detail') or {}).get('fan_lock_by')
                self.log.info('[风扇] %s，面板不自动跟随%s' % (
                    '%s优先' % who if who else '用户自定义曲线优先',
                    '（窗口还剩 %.0f 秒）' % left if left else ''))
            return
        cooldown = float(self.cfg.get('hardware', 'ec', 'fan_cooldown_s', default=20.0))
        if now - self._last_fan_ts < cooldown:
            return
        if snap.get('fan_mode_flag') == want:
            return
        self._last_fan_ts = now
        ok, detail = self.hw.set_fan_mode(want, who=None)
        if ok:
            self.log.info('[风扇] 跟随%s档 → %s（%s）' % (
                TIER_LABELS.get(tier, tier), want, detail))
        else:
            self.log.warn('[风扇] 跟随失败：%s' % detail)

    def _pl_floor(self, tier, now):
        """PL1 底线守护：OEM 服务空闲/电源切换/启动后会把 PL1 压回 10 W（甚至 0 W）。

        实测 2026-12-01 22:51 压到 0 W 后挂了 63 分钟，机器卡到没法用。
        这里只做一件事：当前档不是省电、也没在温度保护里时，把低于底线的 PL1
        通过唯一受支持的 SET_OPERATING_MODE_DETAIL 补回去（约 2 秒生效）。
        eco 不抢是故意的：那是调度器或用户主动选的省电，守护不该把它顶掉。
        """
        floor = int(self.cfg.get('power', 'pl1_floor_w', default=0) or 0)
        if floor <= 0 or tier == 'eco' or self.sched.throttle:
            return
        if now < self._pl_floor_hold_until:
            return
        cooldown = float(self.cfg.get('power', 'pl_floor_cooldown_s', default=30.0))
        if now - self._last_pl_floor_ts < cooldown:
            return
        if not self.cfg.get('hardware', 'ec', 'allow_write', default=False):
            return
        # 底线值先夹进 OEM 自己报的范围：越界写会被护栏拒掉，守护就永远补不回去
        lim = self.hw.pl_limits() or {}
        floor = self._floor_bound(floor, lim, 'pl1')
        if floor is None:
            if now - self._pl_floor_log_ts >= 300:
                self._pl_floor_log_ts = now
                self.log.warn('[功耗] 拿不到 OEM 报的 PL1 边界，底线守护暂不发')
            return
        pl2_cfg = int(self.cfg.get('power', 'pl2_floor_w', default=0) or 0)
        pl2_floor = self._floor_bound(pl2_cfg or floor, lim, 'pl2') or 0
        if pl2_floor and floor > pl2_floor:
            # 本机 PL2 上限可能比 PL1 低（有的固件报 60）；PL1 跟着降到同一水平，
            # 否则发出去的是 PL1>PL2 的墙，OLS/服务端行为都不确定
            floor = pl2_floor
        state = self.hw.snapshot()
        plan = floor_targets(state.get('pl1_setting'), state.get('pl2_setting'),
                             state.get('pl4_setting'), floor, pl2_floor)
        if plan is None:
            # EC 没报到就退到 MQTT 的读数（EC 直读要管理员，MQTT 通道不一定需要）
            plan = floor_targets(state.get('pl1'), state.get('pl2'), None,
                                 floor, pl2_floor)
        if not plan:
            return
        # 守不住下限的通道就别带 PL2/PL4，免得整条命令被护栏拒掉
        if 'PL2' in plan and lim.get('pl2_max') is None:
            plan.pop('PL2')
        if 'PL4' in plan and lim.get('pl4_max') is None:
            plan.pop('PL4')
        self._last_pl_floor_ts = now
        ok, detail = self.hw.set_power_limits(
            pl1=plan.get('PL1'), pl2=plan.get('PL2'), pl4=plan.get('PL4'))
        cur1 = state.get('pl1_setting')
        if cur1 is None:
            cur1 = state.get('pl1')
        if ok:
            self._pl_floor_hits += 1
            if now - self._pl_floor_log_ts >= 300:
                self._pl_floor_log_ts = now
                self.log.info('[功耗] PL1=%sW 低于底线 %dW，已补回（第 %d 次）：%s' % (
                    cur1, floor, self._pl_floor_hits, detail))
        elif now - self._pl_floor_log_ts >= 60:
            self._pl_floor_log_ts = now
            self.log.warn('[功耗] 补 PL1 失败：%s' % detail)

    @staticmethod
    def _floor_bound(value, lim, prefix):
        """把底线夹进 OEM 报的范围；上限都不知道就返回 None（不盲写）。"""
        hi = lim.get(prefix + '_max')
        if hi is None:
            return None
        lo = lim.get(prefix + '_min')
        if lo is not None:
            value = max(value, lo)
        return min(value, hi)

    def note_manual_power_limits(self, hold_s=600.0):
        """人在面板上手写临时功耗墙时让路：别让底线守护立刻把人设的值盖回去。"""
        self._pl_floor_hold_until = time.time() + float(hold_s)

    # ---------- 对外状态 ----------
    def _state_store(self, snap, decision, tier, now):
        self._state = {
            'ts': now,
            'uptime_s': round(now - self.started_at),
            'tick_age_s': round(now - self._last_tick_ts, 1),
            'intent': self.cfg.get('intent'),
            'sched_profile': self.cfg.get('scheduler', 'profile'),
            'tier': tier,
            'tier_label': TIER_LABELS.get(tier),
            'reason': decision['reason'],
            'pending': decision.get('pending'),
            'throttle': decision['throttle'],
            'dwell_left': round(decision['dwell_left'], 1),
            'resume_left': round(decision['resume_left'], 1),
            'scheme': SCHEME_LABELS.get(
                (self.cfg['tiers'].get(tier) or {}).get('scheme'), '?'),
            'applied': self.power.applied,
            'sensor': {
                'cpu_pct': snap.get('cpu_pct'),
                'gpu_pct': snap.get('gpu_pct'),
                'cpu_temp': snap.get('cpu_temp'),
                'cpu_mhz': snap.get('cpu_mhz'),
                'gpu': snap.get('gpu'),
                'mem': snap.get('mem'),
                'disk': snap.get('disk'),
                'power': snap.get('power'),
                'idle_s': round(snap.get('idle_s') or 0.0, 1),
                'foreground': snap.get('foreground'),
            },
            'hardware': self.hw.snapshot(),
            'fan_modes': self.hw.fan_modes(),
            'capabilities': self.hw.capability_map(),
            'channels': [c.status() for c in self.hw.channels],
            'power_caps': self.capabilities,
            'external_hits': self._external_hits,
            'guard_hits': self.hw.guard_hits,
            'admin': self.is_admin(),
            'bench': {k: self.bench.get(k) for k in
                      ('running', 'mode', 'tier', 'label', 'step', 'pct', 'error')},
            'meta': {'version': __version__,
                     'install_id': install_fingerprint(),
                     'fan_curve_expected_name': True,
                     'desktop_preferences': True,
                     'cap_labels': CAP_LABELS, 'mode_labels': MODE_LABELS,
                     'tier_labels': TIER_LABELS,
                     'battery_mode_labels': BATTERY_MODE_LABELS,
                     'fan_mode_words': fankey.mode_words(),
                     'sched_profiles': {k: {'label': v['label'], 'desc': v['desc']}
                                        for k, v in SCHED_PROFILES.items()}},
        }
        if self.history:
            self.history.record(self._state, tier, decision.get('throttle'), now)

    def state(self):
        # 偏好不等下一拍；不要把新值塞进已经交给其他调用者的快照。
        state = dict(getattr(self, '_state', {}))
        state['meta'] = dict(state.get('meta') or {}, desktop_preferences=True)
        state['desktop'] = self.desktop_preferences()
        return state

    def history_view(self, minutes=None):
        return self.history.view(minutes) if self.history else {'samples': [], 'marks': []}

    def is_admin(self):
        from app.sense.system import is_admin
        return is_admin()

    # ---------- 桌面偏好（不接触硬件与调度） ----------
    def desktop_preferences(self):
        with self._osd_lock:
            return {'osd': bool(self.cfg.get('tray', 'osd', default=True)),
                    'available': self.osd is not None}

    def set_osd_enabled(self, enabled):
        if type(enabled) is not bool:
            return False, 'osd 必须是布尔值'
        with self._osd_lock:
            # Always OSD -> Config. Release Config before any UI/action callback;
            # intent/profile saves also use it and must not commit a pending rollback.
            with self.cfg.lock:
                old = self.cfg.get('tray', 'osd', default=True)
                self.cfg.set('tray', 'osd', enabled)
                try:
                    self.cfg.save()
                except OSError as exc:
                    self.cfg.set('tray', 'osd', old)
                    self.log.warn('[OSD] 保存偏好失败：%r' % (exc,))
                    return False, '保存 Umi 屏幕提示设置失败，已保留原设置'
            if not enabled and self.osd is not None:
                try:
                    self.osd.hide()
                except Exception as exc:                   # noqa: BLE001
                    self.log.warn('[OSD] 隐藏提示失败（忽略）：%r' % (exc,))
                    return True, '已保存关闭设置；当前提示未能立即隐藏，后续不再显示'
            return True, '已保存：Umi 屏幕提示%s' % ('开启' if enabled else '关闭')

    def preview_osd(self):
        with self._osd_lock:
            if not self.desktop_preferences()['osd']:
                return False, '请先开启 Umi 屏幕提示'
            if self.osd is None:
                return False, 'OSD 初始化失败或桌面环境不可用，暂不能预览'
            try:
                shown = self.osd.show('性能模式 · 预览', '仅预览样式，不会切换性能或写入硬件', tier='perf')
                if shown is False:
                    return False, 'OSD 未能显示预览，请检查桌面会话或稍后重试'
            except Exception as exc:                       # noqa: BLE001
                self.log.warn('[OSD] 预览失败：%r' % (exc,))
                return False, 'OSD 预览失败，请检查桌面会话或稍后重试'
            return True, '已请求预览；仅预览样式，不会切换性能或写入硬件'

    # ---------- 面板动作 ----------
    def _osd(self, title, sub=''):
        """每次读取当前偏好；开关只管提示，不是实体键或硬件动作的门禁。"""
        with self._osd_lock:
            if not self.desktop_preferences()['osd'] or self.osd is None:
                return
            try:
                self.osd.show(title, sub)
            except Exception as exc:                       # noqa: BLE001
                self.log.warn('[OSD] 弹提示失败（忽略）：%r' % (exc,))

    def on_fan_key(self, old, new):
        """观察到档位字节变了：只提示，不再跟着改控制意图。

        `0x0751` 是 GCUService 的**输出**（按键、MQTT 档位命令、电源切换、开机都会写它），
        不是「有人按键」的唯一证据。2026-12-06 的日志里服务空闲后自己降到 office，
        面板却把这次回写当成按键，把意图锁成省电，eco 档再把最大处理器状态压到 85%
        （约 1.96 GHz）——人回来时电脑卡得没法用。
        现在控制意图只由面板按钮修改；硬件档变化照实提示，档位显示也不撒谎。
        """
        flag = self.hw.ec.fan_flag_name(new)
        self.log.info('[硬件] 观察到档位字节 %s → %s（意图保持 %s）'
                      % (old, flag, self.cfg.get('intent')))
        self._osd(*fankey.fan_text(flag))

    def set_sched_profile(self, name):
        """调度性格：安静 / 标准 / 性能。给用户的「一个按钮」，
        而不是让他去理解 cpu_perf=60 这种数字。"""
        if name not in SCHED_PROFILES:
            return False, '未知性格：%s（可用：%s）' % (name, '/'.join(SCHED_PROFILES))
        self.cfg.set_profile(name)
        self.cfg.save()
        self.sched.p = dict(self.cfg['scheduler'])
        self.log.info('[面板] 调度性格 → %s（%s）' % (
            name, SCHED_PROFILES[name]['label']))
        self._osd(*fankey.profile_text(SCHED_PROFILES[name]['label'],
                                       SCHED_PROFILES[name]['desc']))
        return True, SCHED_PROFILES[name]['desc']

    def set_intent(self, intent, announce=True):
        if intent not in ('auto', 'office', 'balance', 'turbo'):
            return False, '未知意图'
        self.cfg.set('intent', intent)
        self.cfg.save()
        now = time.time()
        if intent == 'auto':
            self.sched.reason = '切回自适应'
            self.wanted_hw_mode = None
        else:
            self.sched.set_tier({'office': 'eco', 'balance': 'bal', 'turbo': 'perf'}[intent],
                                '手动指定（意图=%s）' % intent, now, forced=True)
            self._apply(self.sched.tier, now)
        self.log.info('[面板] 意图设为 %s' % intent)
        if announce:
            self._osd(*fankey.intent_text(intent))
        return True, 'ok'

    def note_session(self, kind):
        """会话解锁 = 人回到电脑前。这是 Windows 给的确定信号。

        用户报的第二个痛点是「息屏后亮屏时性能模式自动关闭」。以前只能靠
        「空闲 ≥5 秒突然变成 <0.6 秒」推断有人回来了，会漏、会晚；解锁事件
        一到位就直接续上缓冲窗口，档位不会在用户动手前掉下去。

        `display_on` 是这台机器真正的触发点：它只设了关屏时间、没有睡眠/休眠，
        所以睡眠广播永远不来，造物者模式是「屏幕关→开」那一下被 GCUService
        重灌掉的（2026-12-15 21:48 实测：EC 16→160、PL1 75→10，两秒后补回 75）。
        """
        now = time.time()
        if kind in ('unlock', 'resume', 'display_on'):
            return self._handle_resume(now, {'unlock': '解锁', 'resume': '睡眠唤醒',
                                             'display_on': '屏幕点亮'}[kind])
        self.log.info('[会话] %s：接下来档位只按负载和温度走' % (
            {'lock': '锁定', 'suspend': '系统休眠', 'display_off': '屏幕关闭'}.get(kind, kind)))
        return False

    def set_mode_now(self, mode):
        """直接下发硬件档位（不改编排意图）。

        这条路必须弹提示：它是**人动手**点的按钮，而且约 24 秒后才真的生效。
        上一版一个字都不弹，用户 2026-09-30 实测「点了两次没有弹窗」，
        只能靠重复点确认；自动跟随那条路（调度档位 / 息屏拦截）不传 on_applied，照旧不弹。
        """
        ok, detail = self.hw.set_mode(mode, reason='面板手动',
                                      on_applied=lambda: self.on_mode_applied(mode))
        if ok:
            self.wanted_hw_mode = mode
            # 人手动点过档位就重置造物者补发计时，避免和这条还没生效的命令打架。
            self._last_creator_send_ts = time.time()
            self._creator_reassert_after = 0.0
            self._osd(*fankey.mode_send_text(mode))
            # 网页上的 toast 也说一句延迟：用户点完可能只看浏览器，不在屏幕前等那条 OSD
            return True, '%s（约 %d 秒后生效，期间别重复点）' % (detail, fankey.MODE_DELAY_S)
        return False, detail

    def on_mode_applied(self, mode):
        """EC 的档位字节被服务写回来了 —— 这才是生效的那一刻（实测延迟 24~26 秒）。"""
        self.log.info('[硬件] %s 已生效（服务写回档位字节）' % MODE_LABELS.get(mode, mode))
        self._osd(*fankey.mode_applied_text(mode))

    def set_fan_mode(self, flag):
        """直接写 EC 风扇模式（自动/强冷/加速）。"""
        ok, detail = self.hw.set_fan_mode(flag)
        if ok:
            self._osd(*fankey.fan_text(flag))
        return ok, detail

    def fan_modes(self):
        return self.hw.fan_modes()

    def set_tier_now(self, tier):
        if tier not in self.cfg['tiers']:
            return False, '未知档位'
        self.sched.set_tier(tier, '面板锁定档位', time.time(), forced=True)
        self._apply(tier, time.time())
        self._osd('%s模式' % TIER_LABELS.get(tier, tier), '已锁定，不再自动切换')
        return True, 'ok'

    def logs(self, n=100):
        return self.log.tail(n)

    # ---------- 跑分 ----------
    def start_bench(self, mode='current'):
        """mode: current=只测当前档位；compare=逐档测一遍并给出对比表。"""
        if self.bench.get('running'):
            return False, '跑分正在进行中'
        if mode == 'compare':
            tiers = [t for t in COMPARE_TIERS if t in self.cfg['tiers']]
        else:
            mode = 'current'
            tiers = [self.sched.tier]
        self.bench = {
            'running': True, 'mode': mode, 'tiers': tiers, 'tier': tiers[0],
            'label': TIER_LABELS.get(tiers[0], tiers[0]), 'step': '准备中…', 'pct': 0,
            'phase': '准备中…', 'index': 0, 'intra': 0, 'eta_s': None, 'elapsed_s': 0,
            'results': [], 'error': None, 'started_at': time.time(), 'finished_at': None,
            'restore_tier': self.sched.tier, 'restore_intent': self.cfg.get('intent'),
        }
        threading.Thread(target=self._bench_run, name='bench', daemon=True).start()
        self.log.info('[跑分] 开始（%s，档位 %s）' % (mode, '→'.join(tiers)))
        return True, 'ok'

    def _bench_progress(self, phase, intra):
        """bench 的回调：只记「这一档走到第几步」，条子由 _bench_ticker 按时间刷。"""
        self.bench['phase'] = phase
        self.bench['intra'] = max(self.bench.get('intra') or 0, int(intra))

    def _bench_ticker(self, halt):
        """每 0.5 秒刷一次进度和剩余时间。

        为什么不让 bench 自己报：一步卡住的话，按步骤算的条子就一动不动，
        用户分不清是在跑还是死了。这里取两个来源的大值——
        步骤进度（准，但会停）和 已用时间÷预估总时长（粗，但一定在走），
        所以条子永远往前，剩余秒数则按已用时间现场反推，越跑越准。
        """
        n = max(1, len(self.bench.get('tiers') or []))
        est_total = n * BENCH_TIER_EST_S
        t0 = time.time()
        while not halt.wait(0.5):
            elapsed = time.time() - t0
            frac = ((self.bench.get('index') or 0)
                    + (self.bench.get('intra') or 0) / 100.0) / n
            frac = max(frac, min(0.95, elapsed / est_total))
            eta = int(elapsed * (1.0 - frac) / frac) if frac > 0.02 else int(est_total)
            self.bench.update({
                'pct': min(99, int(frac * 100)),
                'eta_s': eta,
                'elapsed_s': int(elapsed),
                'step': '%s（第 %d/%d 档）· %s' % (
                    self.bench.get('label') or '', (self.bench.get('index') or 0) + 1, n,
                    self.bench.get('phase') or ''),
            })

    def _bench_run(self):
        thermal, clock = Thermal(), ClockSense()
        bench = Bench(log=self.log, thermal=thermal, clock=clock)
        results = []
        run_id = int(self.bench.get('started_at') or time.time())
        halt = threading.Event()
        threading.Thread(target=self._bench_ticker, args=(halt,),
                         name='bench-ticker', daemon=True).start()
        try:
            if coremark_missing():
                # 第一次跑分会顺手把 CoreMark 编出来（要本机有 gcc/clang）。
                # 编不出来就算了：CoreMark 是加分项，缺了分数照样按剩下的项算。
                self._bench_progress('第一次跑分，编译 CoreMark…', 1)
                ok, detail = build_coremark(self.log)
                self.log.info('[跑分] CoreMark %s：%s' % ('就绪' if ok else '不可用', detail))
            n = len(self.bench['tiers'])
            for i, tier in enumerate(self.bench['tiers']):
                label = TIER_LABELS.get(tier, tier)
                profile = dict(self.cfg['tiers'].get(tier) or {})
                self.bench.update({'tier': tier, 'label': label, 'index': i, 'intra': 0})
                self._bench_progress('应用中…', 2)
                self.sched.set_tier(tier, '跑分锁定（%s）' % label, time.time(), forced=True)
                self._apply(tier, time.time())
                self._bench_progress('等散热稳定 %ds…' % BENCH_SETTLE_S, 6)
                time.sleep(BENCH_SETTLE_S)
                record = bench.run(
                    label=label, tier=tier,
                    extra={'run_id': run_id,
                           'profile': {k: profile.get(k) for k in
                                       ('scheme', 'min_ac', 'max_ac', 'boost', 'cool', 'epp')},
                           'throttled': self.sched.throttle},
                    progress=self._bench_progress)
                save_record(record)
                results.append(record)
                self.bench['results'] = list(results)
                if i + 1 < n:
                    self._bench_progress('测完，降温 %ds…' % BENCH_COOLDOWN_S, 97)
                    time.sleep(BENCH_COOLDOWN_S)
            if self.bench['mode'] == 'compare':
                anchor = next((r for r in results if r.get('tier') == 'bal'), results[0])
                set_baseline(anchor)
                self.log.info('[跑分] 基准设为 %s 档：全核 %s MB/s，单核 %s MB/s，CoreMark %s'
                              % (anchor.get('label'), anchor.get('all_mb_s'),
                                 anchor.get('core_mb_s'), anchor.get('coremark') or '未测'))
        except Exception as exc:                            # noqa: BLE001
            self.bench['error'] = repr(exc)
            self.log.error('[跑分] 失败：%r' % (exc,))
        finally:
            halt.set()
            thermal.close()
            clock.close()
            self._bench_restore()
            self.bench.update({'running': False, 'step': '完成', 'phase': '完成',
                               'pct': 100, 'eta_s': 0, 'intra': 100,
                               'finished_at': time.time()})
            self.log.info('[跑分] 结束，已回到 %s 档' % TIER_LABELS.get(
                self.bench.get('restore_tier'), self.bench.get('restore_tier')))

    def _bench_restore(self):
        tier = self.bench.get('restore_tier') or 'bal'
        self.sched.set_tier(tier, '跑分结束恢复', time.time(), forced=True)
        self._apply(tier, time.time())

    def bench_view(self):
        view = best_of_each_tier()
        view['job'] = self.bench
        view['verdict'] = power_verdict()
        return view
