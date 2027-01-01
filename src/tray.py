"""Windows system-tray icon for Voice Notes (macOS: tray_mac.py). Pure ctypes (no extra packages, ~0 MB).

Left-click = start/stop recording. Right-click = menu. Icon colour: blue idle, red recording, amber working.
"""
import ctypes
import threading
from ctypes import wintypes

import system

WM_NULL, WM_DESTROY, WM_CLOSE = 0x0, 0x2, 0x10
WM_LBUTTONUP, WM_RBUTTONUP = 0x202, 0x205
WM_TRAY, WM_REFRESH = 0x8001, 0x8002
NIM_ADD, NIM_MODIFY = 0, 1
NIM_DELETE = 2
NIF_MESSAGE, NIF_ICON, NIF_TIP = 1, 2, 4
MF_STRING, MF_SEPARATOR, MF_CHECKED = 0, 0x800, 0x8
TPM_RIGHTBUTTON, TPM_NONOTIFY, TPM_RETURNCMD = 0x2, 0x80, 0x100
COLORS = {"idle": (59, 130, 246), "recording": (239, 68, 68), "busy": (245, 158, 11)}
TIPS = {"idle": "click to record", "recording": "recording... click to stop", "busy": "working..."}

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
user32 = ctypes.WinDLL("user32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)


class WNDCLASS(ctypes.Structure):
    _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR)]


class GUID(ctypes.Structure):
    _fields_ = [("a", wintypes.DWORD), ("b", wintypes.WORD), ("c", wintypes.WORD), ("d", wintypes.BYTE * 8)]


class NID(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("hWnd", wintypes.HWND), ("uID", wintypes.UINT),
                ("uFlags", wintypes.UINT), ("uCallbackMessage", wintypes.UINT), ("hIcon", wintypes.HICON),
                ("szTip", wintypes.WCHAR * 128), ("dwState", wintypes.DWORD), ("dwStateMask", wintypes.DWORD),
                ("szInfo", wintypes.WCHAR * 256), ("uVersion", wintypes.UINT), ("szInfoTitle", wintypes.WCHAR * 64),
                ("dwInfoFlags", wintypes.DWORD), ("guidItem", GUID), ("hBalloonIcon", wintypes.HICON)]


class ICONINFO(ctypes.Structure):
    _fields_ = [("fIcon", wintypes.BOOL), ("xHotspot", wintypes.DWORD), ("yHotspot", wintypes.DWORD),
                ("hbmMask", wintypes.HBITMAP), ("hbmColor", wintypes.HBITMAP)]


def _sig(fn, restype, *argtypes):
    fn.restype, fn.argtypes = restype, list(argtypes)


H, U, W, L = wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
_sig(user32.DefWindowProcW, LRESULT, H, U, W, L)
_sig(user32.RegisterClassW, wintypes.ATOM, ctypes.POINTER(WNDCLASS))
_sig(user32.CreateWindowExW, H, wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
     ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, H, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p)
_sig(user32.GetMessageW, ctypes.c_int, ctypes.POINTER(wintypes.MSG), H, U, U)
_sig(user32.TranslateMessage, wintypes.BOOL, ctypes.POINTER(wintypes.MSG))
_sig(user32.DispatchMessageW, LRESULT, ctypes.POINTER(wintypes.MSG))
_sig(user32.PostMessageW, wintypes.BOOL, H, U, W, L)
_sig(user32.PostQuitMessage, None, ctypes.c_int)
_sig(user32.DestroyWindow, wintypes.BOOL, H)
_sig(user32.RegisterWindowMessageW, U, wintypes.LPCWSTR)
_sig(user32.CreatePopupMenu, wintypes.HMENU)
_sig(user32.AppendMenuW, wintypes.BOOL, wintypes.HMENU, U, ctypes.c_size_t, wintypes.LPCWSTR)
_sig(user32.TrackPopupMenu, ctypes.c_int, wintypes.HMENU, U, ctypes.c_int, ctypes.c_int, ctypes.c_int, H, ctypes.c_void_p)
_sig(user32.DestroyMenu, wintypes.BOOL, wintypes.HMENU)
_sig(user32.GetCursorPos, wintypes.BOOL, ctypes.POINTER(wintypes.POINT))
_sig(user32.SetForegroundWindow, wintypes.BOOL, H)
_sig(user32.CreateIconIndirect, wintypes.HICON, ctypes.POINTER(ICONINFO))
_sig(shell32.Shell_NotifyIconW, wintypes.BOOL, wintypes.DWORD, ctypes.POINTER(NID))
_sig(gdi32.CreateBitmap, wintypes.HBITMAP, ctypes.c_int, ctypes.c_int, U, U, ctypes.c_void_p)
_sig(gdi32.DeleteObject, wintypes.BOOL, wintypes.HANDLE)
_sig(kernel32.GetModuleHandleW, wintypes.HINSTANCE, wintypes.LPCWSTR)


def _make_icon(rgb) -> int:
    """32x32 coloured disc with a white microphone."""
    n = 32
    px, mask = bytearray(n * n * 4), bytearray(n * 4)
    for y in range(n):
        for x in range(n):
            dx, dy = x - 15.5, y - 15.5
            r = (dx * dx + dy * dy) ** 0.5
            if r > 15:
                mask[y * 4 + x // 8] |= 0x80 >> (x % 8)  # transparent
                continue
            seg_y = min(max(y, 11), 14)  # capsule = thick vertical segment
            capsule = (dx * dx + (y - seg_y) ** 2) ** 0.5 <= 4
            holder = y >= 14 and 6 <= (dx * dx + (y - 14) ** 2) ** 0.5 <= 7.6
            stand = (abs(dx) <= 1 and 20 <= y <= 24) or (abs(dx) <= 4.5 and 24 <= y <= 25)
            b, g, rr = (255, 255, 255) if (capsule or holder or stand) else (rgb[2], rgb[1], rgb[0])
            px[(y * n + x) * 4:(y * n + x) * 4 + 4] = bytes((b, g, rr, 255))
    info = ICONINFO(True, 0, 0, gdi32.CreateBitmap(n, n, 1, 1, bytes(mask)), gdi32.CreateBitmap(n, n, 1, 32, bytes(px)))
    icon = user32.CreateIconIndirect(ctypes.byref(info))
    gdi32.DeleteObject(info.hbmMask)
    gdi32.DeleteObject(info.hbmColor)
    return icon


class Tray:
    """on_event receives 'record' | 'recall' | 'type' | 'mode' | 'quit'."""

    def __init__(self, on_event, mode: str = "show"):
        self.on_event, self.mode, self.state, self.hwnd = on_event, mode, "busy", None
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> bool:
        self._thread.start()
        return self._ready.wait(5) and bool(self.hwnd) and self.ok

    def update(self, state: str, mode: str) -> None:
        self.state, self.mode = state, mode
        if self.hwnd:
            user32.PostMessageW(self.hwnd, WM_REFRESH, 0, 0)

    def stop(self) -> None:
        if self.hwnd:
            user32.PostMessageW(self.hwnd, WM_CLOSE, 0, 0)
            self._thread.join(2)

    # ---- everything below runs on the tray thread ----
    def _notify(self, action: int) -> None:
        nid = NID()
        nid.cbSize = ctypes.sizeof(NID)
        nid.hWnd, nid.uID = self.hwnd, 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_TRAY
        nid.hIcon = self.icons[self.state]
        nid.szTip = f"Voice Notes - {TIPS[self.state]} ({self.mode} mode)"
        self.ok = bool(shell32.Shell_NotifyIconW(action, ctypes.byref(nid)))

    def _run(self) -> None:
        self.ok = False
        self._taskbar_created = user32.RegisterWindowMessageW("TaskbarCreated")  # explorer restarted
        self._proc = WNDPROC(self._wndproc)  # keep a reference or it gets garbage collected
        hinst = kernel32.GetModuleHandleW(None)
        wc = WNDCLASS()
        wc.lpfnWndProc, wc.hInstance, wc.lpszClassName = self._proc, hinst, "VoiceNotesTray"
        user32.RegisterClassW(ctypes.byref(wc))
        self.icons = {s: _make_icon(c) for s, c in COLORS.items()}
        self.hwnd = user32.CreateWindowExW(0, "VoiceNotesTray", "Voice Notes", 0, 0, 0, 0, 0, None, None, hinst, None)
        self._notify(NIM_ADD)
        self._ready.set()
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

    def _wndproc(self, hwnd, msg, wp, lp):
        if msg == WM_TRAY:
            if (lp & 0xFFFF) == WM_LBUTTONUP:
                self.on_event("record")
            elif (lp & 0xFFFF) == WM_RBUTTONUP:
                self._menu()
            return 0
        if msg == WM_REFRESH:
            self._notify(NIM_MODIFY)
            return 0
        if msg == self._taskbar_created:
            self._notify(NIM_ADD)
            return 0
        if msg == WM_CLOSE:
            self._notify(NIM_DELETE)
            user32.DestroyWindow(hwnd)
            return 0
        if msg == WM_DESTROY:
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wp, lp)

    def _menu(self) -> None:
        menu = user32.CreatePopupMenu()
        recording = self.state == "recording"
        user32.AppendMenuW(menu, MF_STRING, 1, "Stop recording" if recording else "Start recording")
        if not recording:
            user32.AppendMenuW(menu, MF_STRING, 2, "Ask my notes (recall)")
        user32.AppendMenuW(menu, MF_STRING, 6, "Type or paste a note...")
        user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
        user32.AppendMenuW(menu, MF_STRING | (MF_CHECKED if self.mode == "silent" else 0), 3, "Silent mode")
        user32.AppendMenuW(menu, MF_STRING, 4, "Open dashboard")
        user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
        user32.AppendMenuW(menu, MF_STRING, 5, "Quit")
        pt = wintypes.POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        user32.SetForegroundWindow(self.hwnd)  # required or the menu never closes on outside click
        cmd = user32.TrackPopupMenu(menu, TPM_RETURNCMD | TPM_NONOTIFY | TPM_RIGHTBUTTON, pt.x, pt.y, 0, self.hwnd, None)
        user32.PostMessageW(self.hwnd, WM_NULL, 0, 0)
        user32.DestroyMenu(menu)
        if cmd == 4:
            system.open_dashboard()
        elif cmd:
            self.on_event({1: "record", 2: "recall", 3: "mode", 5: "quit", 6: "type"}[cmd])
