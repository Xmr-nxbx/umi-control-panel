import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.desktop.controller import (DesktopController, STARTUP_NAME, autostart_command,
                                    set_autostart, autostart_status)
from app.logx import Log


class DesktopControllerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='umi 空间 ')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / 'data').mkdir()
        self.controller = DesktopController(self.root)

    def test_port_is_project_relative_and_bounded(self):
        port = self.root / 'data' / 'port'
        for text, expected in [('8799', 8799), ('0', 8747), ('65536', 8747), ('bad', 8747)]:
            port.write_text(text)
            self.assertEqual(self.controller.port(), expected)

    def test_no_system_proxy_for_local_api(self):
        from urllib.request import ProxyHandler
        self.assertFalse(any(isinstance(h, ProxyHandler) for h in self.controller._http.handlers))

    def test_osd_only_calls_preference_endpoint(self):
        with patch.object(self.controller, 'request', return_value={'ok': True}) as request:
            self.controller.set_osd(False)
            request.assert_called_once_with('/api/desktop', {'osd': False})

    def test_preview_never_changes_mode(self):
        with patch.object(self.controller, 'request', return_value={'ok': True}) as request:
            self.controller.preview_osd()
            request.assert_called_once_with('/api/desktop/preview', {})

    def test_start_hidden_absolute_paths(self):
        (self.root / 'runtime').mkdir()
        (self.root / 'runtime' / 'UmiPanel.exe').touch()
        with patch.object(self.controller, 'snapshot', return_value={'online': False}), \
                patch('app.desktop.controller.subprocess.Popen') as popen:
            self.controller.start()
        args, kw = popen.call_args
        self.assertEqual(args[0], [str(self.root / 'runtime' / 'UmiPanel.exe'),
                                  str(self.root / 'main.py'), '--supervise', '--no-browser'])
        self.assertEqual(kw['creationflags'], 0x08000000)
        self.assertEqual(kw['cwd'], str(self.root))
        self.assertEqual(kw['stdin'], subprocess.DEVNULL)
        self.assertEqual(kw['stderr'], subprocess.DEVNULL)
        self.assertNotIn('shell', kw)

    def test_no_duplicate_start(self):
        with patch.object(self.controller, 'snapshot', return_value={'online': True}), \
                patch('app.desktop.controller.subprocess.Popen') as popen:
            self.controller.start()
            popen.assert_not_called()

    def test_no_repeat_pending_start(self):
        self.controller._starting = MagicMock()
        self.controller._starting.poll.return_value = None
        with patch.object(self.controller, 'snapshot', return_value={'online': False}), \
                patch('app.desktop.controller.subprocess.Popen') as popen:
            self.controller.start()
            popen.assert_not_called()

    def test_missing_runtime_does_not_download(self):
        with patch.object(self.controller, 'snapshot', return_value={'online': False}), \
                patch('app.desktop.controller.subprocess.Popen') as popen:
            with self.assertRaisesRegex(RuntimeError, '运行时'):
                self.controller.start()
            popen.assert_not_called()

    def test_snapshot_does_not_open_config_or_connect_hardware(self):
        state = {'meta': {'version': 'test'}, 'tier': 'eco', 'tier_label': '省电', 'tick_age_s': 1}
        with patch('app.desktop.controller.autostart_status', return_value={'enabled': False}), \
                patch.object(self.controller, 'request', return_value=state) as request:
            result = self.controller.snapshot()
        self.assertTrue(result['online'])
        self.assertIsNone(result['osd'])
        request.assert_called_once_with('/api/state')

    def test_snapshot_new_backend_reads_osd_only(self):
        state = {'meta': {'version': 'test', 'desktop_preferences': True}, 'tier': 'bal'}
        with patch('app.desktop.controller.autostart_status', return_value={}), \
                patch.object(self.controller, 'request', side_effect=[state, {'osd': False, 'available': True}]) as request:
            result = self.controller.snapshot()
        self.assertFalse(result['osd'])
        self.assertEqual([c.args for c in request.call_args_list], [('/api/state',), ('/api/desktop',)])

    def test_unavailable_osd_can_save_preference_but_not_preview(self):
        state = {'meta': {'version': 'test', 'desktop_preferences': True}}
        with patch('app.desktop.controller.autostart_status', return_value={}), \
                patch.object(self.controller, 'request', side_effect=[state, {'osd': True, 'available': False}]):
            result = self.controller.snapshot()
        self.assertTrue(result['online'])
        self.assertTrue(result['osd'])
        self.assertFalse(result['osd_available'])
        self.assertIn('暂不能预览', result['error'])

    def test_failed_ack_is_not_reported_as_success(self):
        for result in ({}, {'ok': False}, {'ok': False, 'detail': '拒绝'}):
            with patch.object(self.controller, 'request', return_value=result):
                with self.assertRaises(RuntimeError):
                    self.controller.set_osd(False)
                with self.assertRaises(RuntimeError):
                    self.controller.preview_osd()

    def test_nonobject_success_body_rejected(self):
        with patch.object(self.controller._http, 'open') as open_request:
            open_request.return_value.__enter__.return_value.read.return_value = b'[]'
            with self.assertRaisesRegex(ValueError, '响应格式'):
                self.controller.request('/api/desktop')
            self.assertEqual(open_request.call_args.kwargs['timeout'], 5)

    def test_nonobject_http_error_body_has_safe_message(self):
        from urllib.error import HTTPError
        error = HTTPError('http://127.0.0.1:8747/api/desktop', 500, 'Error', {}, io.BytesIO(b'[]'))
        with patch.object(self.controller._http, 'open', side_effect=error):
            with self.assertRaisesRegex(RuntimeError, 'HTTP 500'):
                self.controller.request('/api/desktop')

    def test_missing_service_no_autostart_or_hardware(self):
        with patch('app.desktop.controller.autostart_status', return_value={}), \
                patch.object(self.controller, 'request', side_effect=OSError('offline')), \
                patch('app.desktop.controller.subprocess.Popen') as popen:
            self.assertFalse(self.controller.snapshot()['online'])
            popen.assert_not_called()

    def test_open_panel_requires_connection(self):
        with patch.object(self.controller, 'snapshot', return_value={'online': False}), \
                patch('app.desktop.controller.webbrowser.open') as browser:
            with self.assertRaises(RuntimeError):
                self.controller.open_panel()
            browser.assert_not_called()

    def test_autostart_command_quotes_movable_path(self):
        command = autostart_command(str(self.root))
        self.assertIn('"' + str(self.root / 'Umi Control Panel.vbs') + '"', command)
        self.assertTrue(command.endswith('/background'))
        self.assertNotIn('main.py', command)

    def test_autostart_only_writes_own_hkcu_value(self):
        import winreg
        with patch.object(winreg, 'CreateKeyEx') as create, patch.object(winreg, 'SetValueEx') as write:
            set_autostart(True, str(self.root))
            self.assertEqual(create.call_args.args[0], winreg.HKEY_CURRENT_USER)
            self.assertEqual(write.call_args.args[1], 'UmiControlPanel')
            self.assertEqual(write.call_args.args[-1], autostart_command(str(self.root)))
        with patch.object(winreg, 'CreateKeyEx'), patch.object(winreg, 'DeleteValue') as delete:
            set_autostart(False, str(self.root))
            self.assertEqual(delete.call_args.args[1], 'UmiControlPanel')

    def test_legacy_autostart_can_be_detected_without_leaking_command(self):
        import winreg
        with patch.object(winreg, 'OpenKey'), patch.object(winreg, 'QueryValueEx', return_value=('old console command', 1)):
            self.assertEqual(autostart_status(str(self.root)), {'enabled': True, 'current': False})

    def test_autostart_falls_back_to_startup_folder_when_registry_denied(self):
        """受限制令牌写不进 HKCU Run（实测 WinError 5）：退到「启动」文件夹脚本。"""
        import winreg
        folder = self.root / 'Startup'
        folder.mkdir()
        path = folder / STARTUP_NAME
        with patch('app.desktop.controller.startup_dir', return_value=folder), \
                patch.object(winreg, 'CreateKeyEx', side_effect=PermissionError(13, 'denied')), \
                patch.object(winreg, 'OpenKey', side_effect=FileNotFoundError):
            self.assertEqual(set_autostart(True, str(self.root)), 'startup')
            text = path.read_text(encoding='utf-16')
            self.assertIn(str(self.root), text)
            self.assertIn('/background', text)
            self.assertIn('wscript.exe', text)
            self.assertEqual(autostart_status(str(self.root)), {'enabled': True, 'current': True})
            self.assertEqual(autostart_status(str(self.root) + '-搬走'), {'enabled': False, 'current': False})
            set_autostart(False, str(self.root))
            self.assertFalse(path.exists())
            self.assertEqual(autostart_status(str(self.root)), {'enabled': False, 'current': False})

    def test_autostart_registry_win_keeps_single_mechanism(self):
        """注册表写得进去时只用注册表：不能在「启动」文件夹再留一份，登录时会启两次。"""
        import winreg
        folder = self.root / 'Startup'
        folder.mkdir()
        with patch('app.desktop.controller.startup_dir', return_value=folder), \
                patch.object(winreg, 'CreateKeyEx'), \
                patch.object(winreg, 'SetValueEx'):
            self.assertEqual(set_autostart(True, str(self.root)), 'registry')
        self.assertFalse((folder / STARTUP_NAME).exists())

    def test_log_survives_closed_or_missing_console(self):
        with patch('app.logx.data_path', return_value=str(self.root / 'log.txt')):
            log = Log()
        try:
            with patch('builtins.print', side_effect=OSError('no console')):
                log.info('still written')
            self.assertIn('still written', (self.root / 'log.txt').read_text())
        finally:
            log.close()

    def test_runtime_info_checks_project_runtime_files(self):
        self.assertFalse(self.controller.runtime_info()['ready'])
        (self.root / 'runtime').mkdir()
        for name in ('python.exe', 'UmiPanel.exe', 'OcTool.exe'):
            (self.root / 'runtime' / name).touch()
        self.assertTrue(self.controller.runtime_info()['ready'])

    def test_install_runtime_is_idempotent_when_ready(self):
        with patch.object(self.controller, 'runtime_info',
                          return_value={'ready': True}), \
                patch('app.desktop.controller.subprocess.run') as run:
            message = self.controller.install_runtime()
        run.assert_not_called()
        self.assertIn('无需安装', message)

    def test_install_runtime_runs_hidden_setup_and_rechecks(self):
        (self.root / 'runtime').mkdir()
        (self.root / 'runtime' / 'python.exe').touch()
        with patch.object(self.controller, 'runtime_info',
                          side_effect=[{'ready': False}, {'ready': True}]), \
                patch('app.desktop.controller.subprocess.run') as run:
            run.return_value.returncode = 0
            run.return_value.stdout = run.return_value.stderr = ''
            message = self.controller.install_runtime()
        args, kw = run.call_args
        self.assertEqual(args[0], [str(self.root / 'runtime' / 'python.exe'),
                                  str(self.root / 'tools' / 'setup_runtime.py')])
        self.assertEqual(kw['creationflags'], 0x08000000)
        self.assertEqual(kw['timeout'], 900)
        self.assertNotIn('shell', kw)
        self.assertIn('runtime 目录', message)

    def test_install_runtime_surfaces_failure(self):
        (self.root / 'runtime').mkdir()
        (self.root / 'runtime' / 'python.exe').touch()
        with patch.object(self.controller, 'runtime_info',
                          return_value={'ready': False}), \
                patch('app.desktop.controller.subprocess.run') as run:
            run.return_value.returncode = 1
            run.return_value.stdout = '下载失败'
            run.return_value.stderr = ''
            with self.assertRaisesRegex(RuntimeError, '下载失败'):
                self.controller.install_runtime()

    def test_stop_service_uses_local_shutdown_api(self):
        with patch.object(self.controller, 'snapshot', return_value={'online': True}), \
                patch.object(self.controller, 'request', return_value={'ok': True}) as request:
            message = self.controller.stop_service()
        request.assert_called_once_with('/api/shutdown', {})
        self.assertIn('电源设置', message)

    def test_stop_service_refuses_when_offline(self):
        with patch.object(self.controller, 'snapshot', return_value={'online': False}), \
                patch.object(self.controller, 'request') as request:
            with self.assertRaises(RuntimeError):
                self.controller.stop_service()
            request.assert_not_called()

    def test_debug_script_uses_fixed_allowlisted_batch_in_visible_console(self):
        (self.root / 'scripts').mkdir()
        target = self.root / 'scripts' / '面板状态.bat'
        target.touch()
        with patch('app.desktop.controller.subprocess.Popen') as popen:
            message = self.controller.run_debug_script('panel-state')
        args, kw = popen.call_args
        self.assertEqual(args[0][1:3], ['/d', '/c'])
        self.assertEqual(args[0][3], 'call')
        self.assertEqual(args[0][4], str(target))
        self.assertEqual(kw['creationflags'], 0x10)
        self.assertEqual(kw['cwd'], str(self.root))
        self.assertNotIn('shell', kw)
        self.assertIn('面板状态', message)

    def test_debug_script_rejects_unknown_or_missing_script(self):
        with patch('app.desktop.controller.subprocess.Popen') as popen:
            with self.assertRaises(ValueError):
                self.controller.run_debug_script('& calc')
            with self.assertRaisesRegex(RuntimeError, '缺少脚本'):
                self.controller.run_debug_script('panel-state')
            popen.assert_not_called()

    def test_debug_script_allowlist_matches_generated_batches(self):
        from app.desktop.controller import DEBUG_SCRIPTS
        self.assertEqual(len(DEBUG_SCRIPTS), len({item[0] for item in DEBUG_SCRIPTS}))
        self.assertEqual({item[3] for item in DEBUG_SCRIPTS}, {'', 'stop', 'write'})
        repo = Path(__file__).resolve().parents[1]
        for _, _, filename, _ in DEBUG_SCRIPTS:
            self.assertTrue((repo / 'scripts' / filename).is_file(), filename)


class NativeLayoutTests(unittest.TestCase):
    def test_drawitemstruct_matches_windows_abi(self):
        import ctypes
        from app.desktop.native import DrawItem
        pointer = ctypes.sizeof(ctypes.c_void_p)
        self.assertEqual(DrawItem.action.offset, 12)
        self.assertEqual(DrawItem.state.offset, 16)
        self.assertEqual(DrawItem.hwnd.offset, 24 if pointer == 8 else 20)
        self.assertEqual(DrawItem.dc.offset, 32 if pointer == 8 else 24)
        self.assertEqual(ctypes.sizeof(DrawItem), 64 if pointer == 8 else 48)


if __name__ == '__main__':
    unittest.main()
