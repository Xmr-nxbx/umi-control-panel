# -*- coding: utf-8 -*-
"""Read-only OEM discovery without loading OEM code, configuration or hardware."""
import ntpath
import os
import re

_SERVICE_KEY = r'SYSTEM\CurrentControlSet\Services\GCUBridge'
_LAYOUTS = (
    ('OEM', 'CreatorCenter', 'UniwillService', 'MyControlCenter'),
    ('OEM', '机械革命控制中心', 'AiStoneService', 'MyControlCenter'),
)
_INDIRECT_EXECUTABLES = {
    'cmd.exe', 'command.exe', 'powershell.exe', 'powershell_ise.exe', 'pwsh.exe',
    'wscript.exe', 'cscript.exe', 'mshta.exe', 'rundll32.exe', 'regsvr32.exe',
    'sh.exe', 'bash.exe', 'dash.exe', 'zsh.exe', 'wsl.exe', 'env.exe',
}


def _environment(environ):
    return {key.casefold(): value for key, value in
            (os.environ if environ is None else environ).items()}


def _expand(value, environ):
    # Windows service values use %NAME%, including on non-Windows test hosts.
    return re.sub(r'%([^%]+)%', lambda match: environ.get(
        match.group(1).casefold(), match.group(0)), value)


def _local_path(value):
    """Accept only fully qualified DOS paths, not network/device/ADS paths."""
    if not isinstance(value, str) or not re.match(r'^[a-zA-Z]:[\\/]', value):
        return None
    value = value.replace('/', '\\')
    if re.search(r'[<>:"|?*%\x00-\x1f]', value[2:]):
        return None
    parts = value[3:].split('\\') if len(value) > 3 else []
    for part in parts:
        if not part or part in ('.', '..') or part.endswith((' ', '.')):
            return None
        stem = part.split('.')[0].rstrip(' ').casefold()
        if stem in {'con', 'prn', 'aux', 'nul', 'clock$', 'conin$', 'conout$'} or re.fullmatch(
                r'(com|lpt)[1-9¹²³]', stem):
            return None
    return ntpath.normpath(value)


def _balanced_quotes(value):
    quoted = False
    slashes = 0
    for char in value:
        if char == '"' and slashes % 2 == 0:
            quoted = not quoted
        slashes = slashes + 1 if char == '\\' else 0
    return not quoted


def parse_service_image_path(image_path, environ=None):
    """Return a direct local executable path without interpreting shell commands."""
    if not isinstance(image_path, str):
        return None
    command = _expand(image_path, _environment(environ))
    if any(ord(char) < 32 and char != '\t' for char in command) or any(
            char in command for char in '&|<>^`;\n'):
        return None
    command = command.strip(' \t')
    if command.startswith('"'):
        end = command.find('"', 1)
        if end < 0:
            return None
        executable, arguments = command[1:end], command[end + 1:]
    else:
        # A script/library's executable argument must not be mistaken for its path.
        end = re.search(r'\.(?:exe|com|bat|cmd|dll|ps1|vbs|js)(?=\s|$)', command, re.IGNORECASE)
        if end is None:
            return None
        executable, arguments = command[:end.end()], command[end.end():]
        if re.search(r'\s[-/]', executable):
            return None
    if arguments and arguments[0] not in ' \t':
        return None
    if not _balanced_quotes(arguments) or '%' in arguments:
        return None
    executable = _local_path(executable)
    if executable is None or not executable.casefold().endswith('.exe'):
        return None
    if ntpath.basename(executable).casefold() in _INDIRECT_EXECUTABLES:
        return None
    return executable


def read_service_image_path():
    """Read only the GCUBridge ImagePath string; unavailable registry is normal."""
    try:
        import winreg
    except ImportError:
        return None
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _SERVICE_KEY, 0,
                            winreg.KEY_READ) as key:
            value, kind = winreg.QueryValueEx(key, 'ImagePath')
    except OSError:
        return None
    if kind not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) or not isinstance(value, str):
        return None
    return value


def _is_file(path, is_file):
    try:
        return is_file(path)
    except OSError:
        return False


def gcu_candidates(*, environ=None, read_image_path=None, is_file=None):
    """Use the registered GCUService exclusively, or bounded fallback paths."""
    env = _environment(environ)
    read_image_path = read_service_image_path if read_image_path is None else read_image_path
    is_file = os.path.isfile if is_file is None else is_file
    try:
        image_path = read_image_path()
    except OSError:
        image_path = None
    executable = parse_service_image_path(image_path, env)
    if executable:
        parent = ntpath.dirname(executable)
        root = parent if ntpath.basename(parent).casefold() == 'mycontrolcenter' else ntpath.join(
            parent, 'MyControlCenter')
        candidate = ntpath.join(root, 'GCUService.exe')
        if _is_file(candidate, is_file):
            return [candidate]

    candidates = []
    seen = set()
    for key in ('programw6432', 'programfiles', 'programfiles(x86)'):
        value = env.get(key)
        if not isinstance(value, str):
            continue
        value = _expand(value, env)
        root = _local_path(value[:3] + value[3:].rstrip('\\/'))
        if root is None:
            continue
        for layout in _LAYOUTS:
            candidate = ntpath.join(root, *layout, 'GCUService.exe')
            folded = candidate.casefold()
            if folded not in seen:
                seen.add(folded)
                candidates.append(candidate)
    return candidates


def find_oem_root(*, environ=None, read_image_path=None, is_file=None):
    """Select the first existing GCUService install, independent of fan tables."""
    is_file = os.path.isfile if is_file is None else is_file
    for candidate in gcu_candidates(environ=environ, read_image_path=read_image_path,
                                    is_file=is_file):
        if _is_file(candidate, is_file):
            return ntpath.dirname(candidate)
    return None
