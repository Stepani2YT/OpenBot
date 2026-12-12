"""Best-effort Windows shutdown / logoff notification.

``pythonw.exe`` has no console, so Python never receives
``CTRL_SHUTDOWN_EVENT``. Instead, a hidden top-level window listens for
``WM_QUERYENDSESSION``: Windows broadcasts it to every top-level window and
then gives the process a few seconds before terminating it.

The callback runs inside the window procedure and must be quick (we allow it
about three seconds), because Windows waits for the handler to return.
"""

from __future__ import annotations

import ctypes
import logging
import sys
import threading
from ctypes import wintypes

log = logging.getLogger(__name__)

WM_QUERYENDSESSION = 0x0011
WM_ENDSESSION = 0x0016
WM_CLOSE = 0x0010
WM_DESTROY = 0x0002
ENDSESSION_LOGOFF = 0x80000000

_LRESULT = ctypes.c_ssize_t
_WNDPROC = ctypes.WINFUNCTYPE(
    _LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
)


class _WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT),
        ("lpfnWndProc", _WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HANDLE),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HANDLE),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
    ]


_user32: ctypes.WinDLL | None = None
_kernel32: ctypes.WinDLL | None = None
_callback = None
_fired = threading.Event()
_ready = threading.Event()
_hwnd: int | None = None
_wndproc_ref: _WNDPROC | None = None


def _fire(reason: str) -> None:
    """Call the user callback once, even if Windows asks twice."""
    if _fired.is_set():
        return
    _fired.set()
    if _callback is None:
        return
    try:
        _callback(reason)
    except Exception:  # noqa: BLE001 - the process is going away anyway
        log.debug("session-end callback failed", exc_info=True)


def _wndproc(hwnd, msg, wparam, lparam):  # noqa: ANN001 - Win32 signature
    if msg == WM_QUERYENDSESSION:
        logoff = bool(lparam & ENDSESSION_LOGOFF)
        _fire("Завершение сеанса Windows" if logoff else "Windows завершает работу")
        return 1  # allow the shutdown to continue
    if msg == WM_ENDSESSION:
        if wparam:
            _fire("Windows завершает работу")
        return 0
    if msg == WM_CLOSE:
        _user32.DestroyWindow(hwnd)
        return 0
    if msg == WM_DESTROY:
        _user32.PostQuitMessage(0)
        return 0
    return _user32.DefWindowProcW(hwnd, msg, wparam, lparam)


def _api() -> None:
    """Declare signatures so 64-bit handles are not truncated."""
    global _user32, _kernel32
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _user32.DefWindowProcW.argtypes = [
        wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
    ]
    _user32.DefWindowProcW.restype = _LRESULT
    _user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
    ]
    _user32.CreateWindowExW.restype = wintypes.HWND
    _user32.RegisterClassW.argtypes = [ctypes.POINTER(_WNDCLASSW)]
    _user32.RegisterClassW.restype = wintypes.WORD
    _user32.GetMessageW.argtypes = [
        ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT
    ]
    _user32.GetMessageW.restype = wintypes.BOOL
    _user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    _user32.DispatchMessageW.restype = _LRESULT
    _kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    _kernel32.GetModuleHandleW.restype = wintypes.HMODULE


def _run() -> None:
    global _hwnd, _wndproc_ref
    try:
        _api()
        _wndproc_ref = _WNDPROC(_wndproc)

        instance = _kernel32.GetModuleHandleW(None)
        window_class = _WNDCLASSW()
        window_class.lpfnWndProc = _wndproc_ref
        window_class.hInstance = instance
        window_class.lpszClassName = "OpenBotSessionEnd"

        if not _user32.RegisterClassW(ctypes.byref(window_class)):
            log.warning("Could not register the shutdown watcher window class")
            return

        hwnd = _user32.CreateWindowExW(
            0, "OpenBotSessionEnd", "OpenBot", 0,
            0, 0, 0, 0, None, None, instance, None,
        )
        if not hwnd:
            log.warning("Could not create the shutdown watcher window")
            return

        _hwnd = int(hwnd)
        _ready.set()
        log.info("Shutdown watcher is listening (hwnd %s)", _hwnd)

        message = wintypes.MSG()
        while True:
            result = _user32.GetMessageW(ctypes.byref(message), None, 0, 0)
            if result == 0 or result == -1:
                break
            _user32.TranslateMessage(ctypes.byref(message))
            _user32.DispatchMessageW(ctypes.byref(message))
    except Exception as exc:  # noqa: BLE001 - autostart must not depend on this
        log.warning("Shutdown watcher failed: %s", exc)
    finally:
        _ready.set()


def start_session_end_watcher(callback) -> bool:
    """Start listening for Windows shutdown/logoff.

    ``callback(reason)`` is called once. Returns True when the window exists.
    """
    global _callback
    if sys.platform != "win32":
        return False
    _callback = callback
    thread = threading.Thread(target=_run, name="session-end", daemon=True)
    thread.start()
    _ready.wait(5.0)
    return _hwnd is not None
