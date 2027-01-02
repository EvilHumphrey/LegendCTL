"""Whether Windows uses dark colors, and the color of this app's title bar."""

from __future__ import annotations

import ctypes as c
import winreg
from ctypes import wintypes as w

from zd_app.services.single_copy import own_windows
from zd_app.system_dll import load_system_dll

_PERSONALIZE = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
_USE_IMMERSIVE_DARK_MODE = 20


def windows_is_dark() -> bool:
    """What's picked for apps in Windows' settings. Light when it isn't set."""

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _PERSONALIZE) as key:
            return winreg.QueryValueEx(key, "AppsUseLightTheme")[0] == 0
    except OSError:
        return False


def set_title_bar(dark: bool) -> None:
    """Windows 10 before 2004 doesn't know this, and its title bar stays as it is."""

    try:
        user32, dwmapi = load_system_dll("user32"), load_system_dll("dwmapi")
    except OSError:
        return
    value = w.BOOL(dark)
    dwmapi.DwmSetWindowAttribute.argtypes = [w.HWND, w.DWORD, c.c_void_p, w.DWORD]
    dwmapi.DwmSetWindowAttribute.restype = c.c_long
    for hwnd in own_windows(user32):
        dwmapi.DwmSetWindowAttribute(
            hwnd, _USE_IMMERSIVE_DARK_MODE, c.byref(value), c.sizeof(value)
        )
