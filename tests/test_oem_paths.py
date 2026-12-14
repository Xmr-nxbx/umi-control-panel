# -*- coding: utf-8 -*-
"""OEM discovery with synthetic registry, environment and filesystem only."""
import ast
import inspect
import io
import ntpath
import os
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import oem_paths

SOURCE = ast.parse(inspect.getsource(oem_paths))
LEGACY = r'OEM\CreatorCenter\UniwillService\MyControlCenter'
NEWER = r'OEM\机械革命控制中心\AiStoneService\MyControlCenter'
ENV = {'ProgramW6432': 'D:/Program Files', 'ProgramFiles': 'E:/Apps',
       'ProgramFiles(x86)': 'F:/Apps (x86)'}
REGISTERED = r'G:\Synthetic Private\机械革命控制中心\AiStoneService'


def forbidden(*args, **kwargs):
    raise AssertionError('unexpected real I/O')


def gcu(root):
    return ntpath.join(root, 'GCUService.exe')


class IsolatedTest(unittest.TestCase):
    def setUp(self):
        self.registry = types.SimpleNamespace(
            HKEY_LOCAL_MACHINE=object(), KEY_READ=0x20019, REG_SZ=1, REG_EXPAND_SZ=2,
            OpenKey=MagicMock(side_effect=forbidden), QueryValueEx=Mock(side_effect=forbidden))
        self.enterContext(patch.dict(sys.modules, {'winreg': self.registry}))
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        for target in ('builtins.open', 'io.open', 'os.path.isfile', 'os.listdir',
                       'os.walk', 'os.scandir', 'subprocess.run', 'subprocess.Popen'):
            self.enterContext(patch(target, side_effect=forbidden))
        self.stdout = self.enterContext(patch('sys.stdout', new=io.StringIO()))
        self.stderr = self.enterContext(patch('sys.stderr', new=io.StringIO()))

    def tearDown(self):
        self.assertEqual(self.stdout.getvalue(), '')
        self.assertEqual(self.stderr.getvalue(), '')


class ImagePathTests(IsolatedTest):
    def test_quoted_unicode_spaces_environment_and_arguments(self):
        env = {'OEM_HOME': REGISTERED, 'ProgramFiles(x86)': 'D:/Apps (x86)'}
        for value, expected in (
                ('"%oem_home%\\GCUBridge.exe" --service "two words"',
                 REGISTERED + r'\GCUBridge.exe'),
                ('"%PROGRAMFILES(X86)%/OEM/GCUBridge.EXE" /service',
                 r'D:\Apps (x86)\OEM\GCUBridge.EXE'),
                ('  "' + REGISTERED + '\\GCUBridge.exe"\t--flag  ',
                 REGISTERED + r'\GCUBridge.exe')):
            with self.subTest(value=value):
                self.assertEqual(oem_paths.parse_service_image_path(value, env), expected)
        self.registry.OpenKey.assert_not_called()

    def test_unquoted_spaces_stop_before_arguments(self):
        for arguments in ('', ' --service', ' /service "two words"',
                          ' --another C:\\Other\\GCUBridge.exe',
                          r' --label "a \"quoted\" word"'):
            value = REGISTERED + r'\GCUBridge.exe' + arguments
            self.assertEqual(oem_paths.parse_service_image_path(value, {}),
                             REGISTERED + r'\GCUBridge.exe')
        self.assertEqual(oem_paths.parse_service_image_path(
            r'%OEM_HOME%\GCUBridge.exe /service', {'oem_home': REGISTERED}),
            REGISTERED + r'\GCUBridge.exe')

    def test_invalid_types_and_malformed_commands(self):
        invalid = (None, True, 1, b'C:\\OEM\\GCUBridge.exe', [], {}, '', ' ',
                   r'C:\OEM\bridge.dll --run GCUBridge.exe',
                   r'C:\OEM\bridge.dll GCUBridge.exe', r'C:\OEM\bridge.cmd GCUBridge.exe',
                   r'C:\OEM\bridge --service GCUBridge.exe',
                   r'C:\OEM\bridge /service GCUBridge.exe',
                   r'C:\OEM\GCUBridge.exe.bak', r'C:\OEM\GCUBridge.exe/flag',
                   r'C:\OEM\GCUBridge.exe" --flag', r'"C:\OEM\GCUBridge.exe',
                   r'"C:\OEM\GCUBridge.exe"--flag',
                   r'C:\OEM\GCUBridge.exe --label "unterminated',
                   r'"C:\OEM\GCUBridge.exe" --label "unterminated',
                   r'C:\OEM\GCUBridge.exe --label "escaped final\"',
                   r'"C:\OEM\bridge.dll" GCUBridge.exe',
                   r'%MISSING%\GCUBridge.exe', r'C:\%MISSING%\GCUBridge.exe',
                   r'C:\OEM\GCUBridge.exe %MISSING%',
                   'C:\\OEM\\GCUBridge.exe\x00', 'C:\\OEM\\GCUBridge.exe\n',
                   'C:\\OEM\\GCUBridge.exe\r --service', 'C:\\O\tEM\\GCUBridge.exe')
        for value in invalid:
            with self.subTest(value=value):
                self.assertIsNone(oem_paths.parse_service_image_path(value, {}))

    def test_relative_network_device_and_ambiguous_dos_paths_rejected(self):
        invalid = (r'GCUBridge.exe', r'OEM\GCUBridge.exe', r'C:GCUBridge.exe',
                   r'\OEM\GCUBridge.exe', '/OEM/GCUBridge.exe',
                   r'\\server\share\GCUBridge.exe', '//server/share/GCUBridge.exe',
                   r'\\?\C:\OEM\GCUBridge.exe', r'\\.\C:\OEM\GCUBridge.exe',
                   r'\??\C:\OEM\GCUBridge.exe', r'\Device\Disk\GCUBridge.exe',
                   r'C:\OEM\..\GCUBridge.exe', r'C:\OEM\.\GCUBridge.exe',
                   r'C:\OEM\\GCUBridge.exe', r'C:\OEM \GCUBridge.exe',
                   r'C:\OEM.\GCUBridge.exe', r'C:\OEM\GCUBridge.exe:stream.exe',
                   r'C:\OEM\*\GCUBridge.exe', r'C:\OEM\?\GCUBridge.exe',
                   r'C:\NUL\GCUBridge.exe', r'C:\COM1\GCUBridge.exe',
                   r'C:\LPT²\GCUBridge.exe', r'C:\CON.txt\GCUBridge.exe',
                   r'file:///C:/OEM/GCUBridge.exe')
        for value in invalid:
            with self.subTest(value=value):
                self.assertIsNone(oem_paths.parse_service_image_path(value, {}))
                self.assertIsNone(oem_paths.parse_service_image_path('"' + value + '"', {}))

    def test_shell_wrappers_and_operators_are_not_followed(self):
        for executable in ('cmd', 'powershell', 'pwsh', 'wscript', 'cscript',
                           'mshta', 'rundll32', 'bash', 'wsl'):
            command = '"' + ntpath.join(r'C:\Windows\System32', executable + '.exe') + '" /c "' + REGISTERED + r'\GCUBridge.exe"'
            self.assertIsNone(oem_paths.parse_service_image_path(command, {}))
        for suffix in (' & other.exe', ' && other.exe', ' | other.exe',
                       ' > out', ' < in', '; other.exe', ' ^arg', ' `arg`'):
            self.assertIsNone(oem_paths.parse_service_image_path(
                REGISTERED + r'\GCUBridge.exe' + suffix, {}))
        for launcher, arguments in (('cmd', '/c'), ('start', ''), ('powershell', '-Command')):
            self.assertIsNone(oem_paths.parse_service_image_path(
                ' '.join((launcher, arguments, REGISTERED + r'\GCUBridge.exe')), {}))

    def test_environment_cannot_introduce_network_or_shell_paths(self):
        for root in (r'\\server\share', r'\\?\C:\OEM', 'relative',
                     'C:\\OEM\n', r'%OTHER%', 'C:\\OEM" & other.exe "'):
            with self.subTest(root=root):
                self.assertIsNone(oem_paths.parse_service_image_path(
                    r'"%ROOT%\GCUBridge.exe" --service', {'ROOT': root}))


class DiscoveryTests(IsolatedTest):
    def candidates(self, image=None, env=None, exists=None):
        return oem_paths.gcu_candidates(environ=ENV if env is None else env,
                                        read_image_path=Mock(return_value=image),
                                        is_file=Mock(side_effect=exists or (lambda path: False)))

    def test_all_bounded_fallback_locations_in_priority_order(self):
        expected = [gcu(ntpath.normpath(ntpath.join(root, layout)))
                    for root in ENV.values() for layout in (LEGACY, NEWER)]
        self.assertEqual(self.candidates(), expected)
        self.assertEqual(len(expected), 6)

    def test_case_insensitive_environment_keys_and_candidate_dedup(self):
        env = {'programw6432': 'D:/Apps', 'PROGRAMFILES': 'd:\\APPS\\',
               'ProgramFiles(x86)': 'D:/apps/'}
        self.assertEqual(self.candidates(env=env),
                         [gcu(ntpath.join(r'D:\Apps', layout)) for layout in (LEGACY, NEWER)])

    def test_no_default_drive_or_untrusted_fallback_roots(self):
        for env in ({}, {'ProgramFiles': ''}, {'ProgramFiles': None},
                    {'ProgramFiles': 'relative'}, {'ProgramFiles': r'\\host\share'},
                    {'ProgramFiles': r'\\?\C:\Apps'}, {'ProgramFiles': '%UNKNOWN%'},
                    {'ProgramFiles': r'C:\Apps\..\Other'}):
            with self.subTest(env=env):
                self.assertEqual(self.candidates(env=env), [])

    def test_fallback_environment_expansion(self):
        self.assertEqual(self.candidates(env={'Base': 'D:/Apps', 'ProgramFiles': '%BASE%'}),
                         [gcu(ntpath.join(r'D:\Apps', layout)) for layout in (LEGACY, NEWER)])

    def test_registered_install_is_authoritative_without_probing_fallbacks(self):
        expected = gcu(ntpath.join(REGISTERED, 'MyControlCenter'))
        checks = Mock(return_value=True)
        read = Mock(return_value='"%OEM_HOME%\\GCUBridge.exe" --service')
        candidates = oem_paths.gcu_candidates(environ={**ENV, 'OEM_HOME': REGISTERED},
                                              read_image_path=read, is_file=checks)
        self.assertEqual(candidates, [expected])
        read.assert_called_once_with()
        checks.assert_called_once_with(expected)

    def test_bridge_already_in_control_center_uses_same_root(self):
        root = ntpath.join(REGISTERED, 'myCONTROLcenter')
        checks = Mock(return_value=True)
        self.assertEqual(self.candidates(root + r'\GCUBridge.exe', exists=checks), [gcu(root)])
        checks.assert_called_once_with(gcu(root))

    def test_missing_invalid_or_unusable_registration_uses_fallbacks(self):
        expected = self.candidates()
        for image in (None, '', 7, r'C:relative.exe', r'C:\OEM\GCUBridge.exe',
                      r'C:\Windows\cmd.exe /c "D:\Other\GCUBridge.exe"'):
            self.assertEqual(self.candidates(image), expected)
        for error in (FileNotFoundError, PermissionError, OSError):
            self.assertEqual(oem_paths.gcu_candidates(environ=ENV,
                read_image_path=Mock(side_effect=error('synthetic private')),
                is_file=Mock(side_effect=forbidden)), expected)
            self.assertEqual(self.candidates(REGISTERED + r'\GCUBridge.exe',
                exists=Mock(side_effect=error('synthetic private'))), expected)

    def test_each_legacy_and_newer_layout_can_be_selected(self):
        candidates = self.candidates()
        for candidate in candidates:
            with self.subTest(candidate=candidate):
                checks = Mock(side_effect=lambda path: path == candidate)
                root = oem_paths.find_oem_root(environ=ENV,
                    read_image_path=Mock(return_value=None), is_file=checks)
                self.assertEqual(root, ntpath.dirname(candidate))
                self.assertEqual([call.args[0] for call in checks.call_args_list],
                                 candidates[:candidates.index(candidate) + 1])

    def test_multiple_fallback_installs_select_first_existing_not_fan_files(self):
        candidates = self.candidates()
        available = {candidates[1], candidates[2], candidates[-1]}
        checks = Mock(side_effect=available.__contains__)
        self.assertEqual(oem_paths.find_oem_root(environ=ENV,
            read_image_path=Mock(return_value=None), is_file=checks), ntpath.dirname(candidates[1]))
        self.assertTrue(all(call.args[0].endswith('GCUService.exe') for call in checks.call_args_list))

    def test_permissions_on_fallback_file_checks_are_unusable(self):
        candidates = self.candidates()
        checks = Mock(side_effect=[PermissionError('synthetic private'), False, True])
        self.assertEqual(oem_paths.find_oem_root(environ=ENV,
            read_image_path=Mock(return_value=None), is_file=checks), ntpath.dirname(candidates[2]))
        self.assertIsNone(oem_paths.find_oem_root(environ=ENV,
            read_image_path=Mock(return_value=None), is_file=Mock(side_effect=OSError)))

    def test_registered_file_disappearing_does_not_switch_installs(self):
        checks = Mock(side_effect=[True, False])
        self.assertIsNone(oem_paths.find_oem_root(environ=ENV,
            read_image_path=Mock(return_value=REGISTERED + r'\GCUBridge.exe'), is_file=checks))
        self.assertEqual(checks.call_count, 2)
        self.assertEqual(checks.call_args_list[0], checks.call_args_list[1])

    def test_programming_errors_are_not_hidden(self):
        for callback in ('read_image_path', 'is_file'):
            deps = {'environ': ENV, 'read_image_path': Mock(return_value=REGISTERED + r'\GCUBridge.exe'),
                    'is_file': Mock(return_value=True)}
            deps[callback] = Mock(side_effect=RuntimeError('test programming error'))
            with self.assertRaises(RuntimeError):
                oem_paths.gcu_candidates(**deps)

    def test_default_adapters_are_lazy_and_replaceable(self):
        with patch.dict(os.environ, {'ProgramFiles': 'D:/Apps'}, clear=True), \
                patch.object(oem_paths, 'read_service_image_path', return_value=None) as read, \
                patch('os.path.isfile', return_value=True) as checks:
            self.assertEqual(oem_paths.find_oem_root(), ntpath.join(r'D:\Apps', LEGACY))
        read.assert_called_once_with()
        checks.assert_called_once_with(gcu(ntpath.join(r'D:\Apps', LEGACY)))

    def test_imports_exclude_config_hardware_and_executable_loading(self):
        imports = set()
        for node in ast.walk(SOURCE):
            if isinstance(node, ast.Import):
                imports.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imports.add(node.module)
        self.assertLessEqual(imports, {'ntpath', 'os', 're', 'winreg'})


class RegistryTests(IsolatedTest):
    def enable_registry(self, value, kind=1):
        self.registry.OpenKey.side_effect = None
        self.registry.QueryValueEx.side_effect = None
        self.registry.QueryValueEx.return_value = (value, kind)

    def test_reads_exact_machine_service_value_with_read_access_and_closes(self):
        for kind in (self.registry.REG_SZ, self.registry.REG_EXPAND_SZ):
            value = r'"%OEM_HOME%\GCUBridge.exe" --service'
            self.enable_registry(value, kind)
            self.assertEqual(oem_paths.read_service_image_path(), value)
            self.registry.OpenKey.assert_called_with(self.registry.HKEY_LOCAL_MACHINE,
                r'SYSTEM\CurrentControlSet\Services\GCUBridge', 0, self.registry.KEY_READ)
            self.registry.QueryValueEx.assert_called_with(
                self.registry.OpenKey.return_value.__enter__.return_value, 'ImagePath')
            self.registry.OpenKey.return_value.__exit__.assert_called_with(None, None, None)

    def test_missing_module_is_normal(self):
        with patch.dict(sys.modules, {'winreg': None}):
            self.assertIsNone(oem_paths.read_service_image_path())

    def test_missing_denied_or_unreadable_key_is_normal(self):
        for error in (FileNotFoundError, PermissionError, OSError):
            self.registry.OpenKey.side_effect = error('synthetic private')
            self.assertIsNone(oem_paths.read_service_image_path())
        self.registry.QueryValueEx.assert_not_called()

    def test_query_failure_closes_handle(self):
        for error in (FileNotFoundError, PermissionError, OSError):
            self.enable_registry('unused')
            self.registry.QueryValueEx.side_effect = error('synthetic private')
            self.assertIsNone(oem_paths.read_service_image_path())
            self.registry.OpenKey.return_value.__exit__.assert_called()

    def test_wrong_registry_types_are_not_coerced(self):
        for value, kind in ((1, 4), (b'path', 3), (['path'], 7), ('path', 7), (None, 1), (1, 1)):
            self.enable_registry(value, kind)
            self.assertIsNone(oem_paths.read_service_image_path())

    def test_unexpected_registry_errors_propagate(self):
        self.registry.OpenKey.side_effect = RuntimeError('test programming error')
        with self.assertRaises(RuntimeError):
            oem_paths.read_service_image_path()


if __name__ == '__main__':
    unittest.main(verbosity=2)
