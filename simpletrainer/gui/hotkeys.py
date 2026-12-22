"""Global keys during a ride (Windows), on a background thread with its own message loop.

Two modes:
- Any keyboard: Ctrl+Alt+<key> via RegisterHotKey. Works from any window, never touches
  normal typing.
- Dedicated remote keyboard: Raw Input (RIDEV_INPUTSINK) tells which keyboard sent each key,
  so the remote's plain keys act from any window and the main keyboard is ignored. Windows
  can't stop those keys from also reaching the window in front (tested: a key blocked with a
  low-level hook never reaches Raw Input, so block-and-replay is impossible).
Inside the app window plain keys are handled by the window itself, so both modes stand back
when the app is in front.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as W
import logging
import os
import threading

log = logging.getLogger("simpletrainer")

VK = {"Space": 0x20, "PgUp": 0x21, "Prior": 0x21, "PgDown": 0x22, "Next": 0x22, "End": 0x23,
      "Home": 0x24, "Left": 0x25, "Up": 0x26, "Right": 0x27, "Down": 0x28, "Enter": 0x0D,
      "Return": 0x0D, "Add": 0x6B, "Subtract": 0x6D, "Multiply": 0x6A, "Divide": 0x6F,
      "Decimal": 0x6E, "+": 0xBB, "=": 0xBB, "-": 0xBD, "_": 0xBD, "[": 0xDB, "]": 0xDD,
      ",": 0xBC, ".": 0xBE, "MediaPlay": 0xB3, "MediaNext": 0xB0, "MediaPrev": 0xB1,
      "VolumeUp": 0xAF, "VolumeDown": 0xAE}
VK.update({chr(c): c for c in range(0x41, 0x5B)})
VK.update({str(d): 0x30 + d for d in range(10)})
VK.update({f"Num{d}": 0x60 + d for d in range(10)})
VK.update({f"F{n}": 0x6F + n for n in range(1, 25)})

WM_HOTKEY, WM_INPUT, WM_APP = 0x0312, 0x00FF, 0x8000
MOD_ALT, MOD_CONTROL, MOD_NOREPEAT = 0x1, 0x2, 0x4000
RIDEV_INPUTSINK, RIDEV_REMOVE, RIM_TYPEKEYBOARD, RIDI_DEVICENAME = 0x100, 0x1, 1, 0x20000007

if os.name == "nt":
    u32, k32 = ctypes.windll.user32, ctypes.windll.kernel32
    LRESULT = ctypes.c_ssize_t
    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, W.HWND, W.UINT, W.WPARAM, W.LPARAM)
    u32.DefWindowProcW.argtypes = [W.HWND, W.UINT, W.WPARAM, W.LPARAM]
    u32.DefWindowProcW.restype = LRESULT
    u32.CreateWindowExW.restype = W.HWND
    u32.CreateWindowExW.argtypes = [W.DWORD, W.LPCWSTR, W.LPCWSTR, W.DWORD, ctypes.c_int,
                                    ctypes.c_int, ctypes.c_int, ctypes.c_int, W.HWND, W.HMENU,
                                    W.HINSTANCE, W.LPVOID]
    u32.GetRawInputData.argtypes = [W.HANDLE, W.UINT, W.LPVOID, ctypes.POINTER(W.UINT), W.UINT]
    u32.GetRawInputDeviceInfoW.argtypes = [W.HANDLE, W.UINT, W.LPVOID, ctypes.POINTER(W.UINT)]
    u32.PostMessageW.argtypes = [W.HWND, W.UINT, W.WPARAM, W.LPARAM]
    k32.GetModuleHandleW.restype = W.HMODULE

    class WNDCLASS(ctypes.Structure):
        _fields_ = [("style", W.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                    ("cbWndExtra", ctypes.c_int), ("hInstance", W.HINSTANCE), ("hIcon", W.HICON),
                    ("hCursor", W.HANDLE), ("hbrBackground", W.HBRUSH),
                    ("lpszMenuName", W.LPCWSTR), ("lpszClassName", W.LPCWSTR)]

    class RAWINPUTDEVICE(ctypes.Structure):
        _fields_ = [("usUsagePage", W.USHORT), ("usUsage", W.USHORT), ("dwFlags", W.DWORD),
                    ("hwndTarget", W.HWND)]

    class RAWINPUTDEVICELIST(ctypes.Structure):
        _fields_ = [("hDevice", W.HANDLE), ("dwType", W.DWORD)]

    class RAWINPUTHEADER(ctypes.Structure):
        _fields_ = [("dwType", W.DWORD), ("dwSize", W.DWORD), ("hDevice", W.HANDLE),
                    ("wParam", W.WPARAM)]

    class RAWKEYBOARD(ctypes.Structure):
        _fields_ = [("MakeCode", W.USHORT), ("Flags", W.USHORT), ("Reserved", W.USHORT),
                    ("VKey", W.USHORT), ("Message", W.UINT), ("ExtraInformation", W.ULONG)]

    class RAWINPUT(ctypes.Structure):
        _fields_ = [("header", RAWINPUTHEADER), ("keyboard", RAWKEYBOARD)]


def _device_name(h) -> str:
    n = W.UINT(0)
    u32.GetRawInputDeviceInfoW(h, RIDI_DEVICENAME, None, ctypes.byref(n))
    buf = ctypes.create_unicode_buffer(n.value + 1)
    u32.GetRawInputDeviceInfoW(h, RIDI_DEVICENAME, buf, ctypes.byref(n))
    return buf.value


def _friendly(path: str) -> str:
    """Product name from the HID driver, else VID/PID from the device path."""
    try:
        hid = ctypes.windll.hid
        h = k32.CreateFileW(path, 0, 3, None, 3, 0, None)
        if h not in (-1, 0, None) and h != W.HANDLE(-1).value:
            buf = ctypes.create_unicode_buffer(128)
            ok = hid.HidD_GetProductString(W.HANDLE(h), buf, ctypes.sizeof(buf))
            k32.CloseHandle(W.HANDLE(h))
            if ok and buf.value.strip():
                return buf.value.strip()
    except Exception:
        pass
    up = path.upper()
    vid = up.split("VID_")[1][:4] if "VID_" in up else (up.split("VID&")[1][:8] if "VID&" in up else "?")
    pid = up.split("PID_")[1][:4] if "PID_" in up else (up.split("PID&")[1][:4] if "PID&" in up else "?")
    kind = "Bluetooth" if "BTH" in up or "{00001124" in up else "USB" if "USB" in up or "HID#VID" in up else "keyboard"
    return f"{kind} keyboard VID {vid} PID {pid}"


class Hotkeys:
    def __init__(self, settings):
        if os.name != "nt":
            raise RuntimeError("global keys need Windows")
        self.on_action = None
        self._active = False
        self._hwnd = None
        self._ready = threading.Event()
        self._names: dict = {}
        self.configure(settings)
        self._thread = threading.Thread(target=self._run, name="hotkeys", daemon=True)
        self._thread.start()
        self._ready.wait(5)

    # ------------------------------------------------------------------ public (GUI thread)
    def configure(self, settings):
        self.enabled = bool(settings["global_hotkeys"])
        self.remote = (settings["remote"] or {}).get("device")
        self.vk_to_action = {}
        for act, keys in settings["keys"].items():
            for k in keys:
                vk = VK.get(k) or VK.get(k.upper() if len(k) == 1 else k)
                if vk:
                    self.vk_to_action.setdefault(vk, act)
        if self._hwnd:
            self._post(1 if self._active else 0)

    def activate(self, on: bool):
        """Keys are live only during a ride."""
        self._active = on
        if self._hwnd:
            self._post(1 if on else 0)

    def list_keyboards(self) -> list[dict]:
        n = W.UINT(0)
        u32.GetRawInputDeviceList(None, ctypes.byref(n), ctypes.sizeof(RAWINPUTDEVICELIST))
        arr = (RAWINPUTDEVICELIST * n.value)()
        u32.GetRawInputDeviceList(arr, ctypes.byref(n), ctypes.sizeof(RAWINPUTDEVICELIST))
        out, seen = [], set()
        for d in arr:
            if d.dwType != RIM_TYPEKEYBOARD:
                continue
            path = _device_name(d.hDevice)
            if not path or path in seen or "RDP_KBD" in path.upper():
                continue
            seen.add(path)
            out.append({"device": path, "name": _friendly(path)})
        count: dict = {}
        for d in out:                         # same product name twice: number them
            count[d["name"]] = count.get(d["name"], 0) + 1
            if sum(1 for x in out if x["name"] == d["name"]) > 1:
                d["name"] = f"{d['name']} ({count[d['name']]})"
        return out

    def close(self):
        if self._hwnd:
            u32.PostMessageW(self._hwnd, 0x0010, 0, 0)     # WM_CLOSE

    # ------------------------------------------------------------------ thread
    def _post(self, on):
        u32.PostMessageW(self._hwnd, WM_APP, on, 0)

    def _fire(self, act):
        if self.on_action and act:
            try:
                self.on_action(act)
            except Exception:
                log.exception("hotkey action")

    def _we_are_in_front(self):
        pid = W.DWORD()
        u32.GetWindowThreadProcessId(u32.GetForegroundWindow(), ctypes.byref(pid))
        return pid.value == os.getpid()

    def _apply(self, on):
        hwnd = self._hwnd
        for i in range(1, 200):
            u32.UnregisterHotKey(hwnd, i)
        rid = RAWINPUTDEVICE(1, 6, RIDEV_REMOVE, None)
        u32.RegisterRawInputDevices(ctypes.byref(rid), 1, ctypes.sizeof(rid))
        self._ids = {}
        if not (on and self.enabled):
            return
        if self.remote:
            rid = RAWINPUTDEVICE(1, 6, RIDEV_INPUTSINK, hwnd)
            if not u32.RegisterRawInputDevices(ctypes.byref(rid), 1, ctypes.sizeof(rid)):
                log.warning("raw input registration failed")
        else:
            for i, (vk, act) in enumerate(self.vk_to_action.items(), 1):
                if u32.RegisterHotKey(hwnd, i, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, vk):
                    self._ids[i] = act
                else:
                    log.info("Ctrl+Alt+vk %#x is taken by another program", vk)

    def _wndproc(self, hwnd, msg, wp, lp):
        if msg == WM_APP:
            self._apply(bool(wp))
            return 0
        if msg == WM_HOTKEY:
            if not self._we_are_in_front():
                self._fire(self._ids.get(wp))
            return 0
        if msg == WM_INPUT:
            self._raw(lp)
        elif msg == 0x0010:   # WM_CLOSE
            self._apply(False)
            u32.DestroyWindow(hwnd)
            u32.PostQuitMessage(0)
            return 0
        return u32.DefWindowProcW(hwnd, msg, wp, lp)

    def _raw(self, lp):
        size = W.UINT(0)
        u32.GetRawInputData(W.HANDLE(lp), 0x10000003, None, ctypes.byref(size),
                            ctypes.sizeof(RAWINPUTHEADER))
        buf = ctypes.create_string_buffer(max(size.value, ctypes.sizeof(RAWINPUT)))
        if u32.GetRawInputData(W.HANDLE(lp), 0x10000003, buf, ctypes.byref(size),
                               ctypes.sizeof(RAWINPUTHEADER)) <= 0:
            return
        ri = RAWINPUT.from_buffer_copy(buf.raw[:ctypes.sizeof(RAWINPUT)])
        if ri.header.dwType != RIM_TYPEKEYBOARD or not ri.header.hDevice:
            return
        if ri.keyboard.Flags & 1:            # key up
            return
        h = ri.header.hDevice
        name = self._names.get(h)
        if name is None:
            name = self._names[h] = _device_name(h)
        if name != self.remote or self._we_are_in_front():
            return
        self._fire(self.vk_to_action.get(ri.keyboard.VKey))

    def _run(self):
        self._wp = WNDPROC(self._wndproc)
        hinst = k32.GetModuleHandleW(None)
        wc = WNDCLASS()
        wc.lpfnWndProc, wc.hInstance, wc.lpszClassName = self._wp, hinst, "SimpleTrainerHotkeys"
        u32.RegisterClassW(ctypes.byref(wc))
        self._hwnd = u32.CreateWindowExW(0, "SimpleTrainerHotkeys", "", 0, 0, 0, 0, 0, W.HWND(-3),
                                         None, hinst, None)
        self._ready.set()
        msg = W.MSG()
        while u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            u32.TranslateMessage(ctypes.byref(msg))
            u32.DispatchMessageW(ctypes.byref(msg))
