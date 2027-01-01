"""macOS menu bar icon and global hotkeys for Voice Notes. Same interface as tray.py, plus run().

The hotkeys use RegisterEventHotKey, which needs no Accessibility or Input Monitoring permission.
macOS wants both on the main thread, so run() takes the main thread and the app's work runs beside it.
"""
import ctypes
import logging
import threading

import objc
from AppKit import (NSApplication, NSApplicationActivationPolicyAccessory, NSColor, NSControlStateValueOn, NSEvent,
                    NSEventTypeApplicationDefined, NSImage, NSMenu, NSMenuItem, NSStatusBar, NSVariableStatusItemLength)
from Foundation import NSObject
from PyObjCTools import AppHelper

import system

log = logging.getLogger("voice-notes")
TIPS = {"idle": "ready", "recording": "recording...", "busy": "working..."}
CONTROL, OPTION = 0x1000, 0x0800
KEYS = {"n": 45, "r": 15, "d": 2, "t": 17, "m": 46, "q": 12}  # positions on a US keyboard


def _code(s: bytes) -> int:
    return int.from_bytes(s, "big")


class _HotKeyID(ctypes.Structure):
    _fields_ = [("signature", ctypes.c_uint32), ("id", ctypes.c_uint32)]


class _EventType(ctypes.Structure):
    _fields_ = [("cls", ctypes.c_uint32), ("kind", ctypes.c_uint32)]


_HANDLER = ctypes.CFUNCTYPE(ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)


class HotKeys:
    """hotkeys: {"n": callback, ...}, each pressed together with Control+Option."""

    def __init__(self, hotkeys: dict):
        self.callbacks, self.failed = list(hotkeys.values()), []
        self.carbon = c = ctypes.CDLL("/System/Library/Frameworks/Carbon.framework/Carbon")
        P, U, I = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int32
        c.GetEventDispatcherTarget.restype = P
        c.InstallEventHandler.argtypes, c.InstallEventHandler.restype = [P, _HANDLER, ctypes.c_ulong, P, P, P], I
        c.RegisterEventHotKey.argtypes, c.RegisterEventHotKey.restype = [U, U, _HotKeyID, P, U, P], I
        c.GetEventParameter.argtypes, c.GetEventParameter.restype = [P, U, U, P, ctypes.c_ulong, P, P], I
        self._handler = _HANDLER(self._pressed)  # keep a reference or it gets garbage collected
        target = c.GetEventDispatcherTarget()
        kind = _EventType(_code(b"keyb"), 5)  # kEventHotKeyPressed
        if c.InstallEventHandler(target, self._handler, 1, ctypes.byref(kind), None, None):
            self.failed = list(hotkeys)
            return
        for i, key in enumerate(hotkeys):
            ref = ctypes.c_void_p()
            if c.RegisterEventHotKey(KEYS[key], CONTROL | OPTION, _HotKeyID(_code(b"VNot"), i), target, 0, ctypes.byref(ref)):
                self.failed.append(key)  # e.g. another app already uses it

    def _pressed(self, _call, event, _data) -> int:
        try:
            hid = _HotKeyID()
            if self.carbon.GetEventParameter(event, _code(b"----"), _code(b"hkid"), None, ctypes.sizeof(hid), None, ctypes.byref(hid)) == 0:
                self.callbacks[hid.id]()
        except Exception:
            log.exception("hotkey failed")
        return 0


class _Target(NSObject):
    def initWithTray_(self, tray):
        self = objc.super(_Target, self).init()
        self.tray = tray
        return self

    def clicked_(self, item):
        event = str(item.representedObject())
        if event == "dashboard":
            system.open_dashboard()
        else:
            self.tray.on_event(event)


class Tray:
    """on_event receives 'record' | 'recall' | 'diary' | 'type' | 'mode' | 'quit'. Create and run it on the main thread."""

    def __init__(self, on_event, mode: str = "show"):
        self.on_event, self.mode, self.state = on_event, mode, "busy"

    def start(self) -> bool:
        self.app = NSApplication.sharedApplication()
        self.app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)  # menu bar only, no Dock icon
        self.target = _Target.alloc().initWithTray_(self)
        self.item = NSStatusBar.systemStatusBar().statusItemWithLength_(NSVariableStatusItemLength)
        self.image = NSImage.imageWithSystemSymbolName_accessibilityDescription_("mic.fill", "Voice Notes")
        self.image.setTemplate_(True)
        self._refresh()
        return True

    def run(self, work, hotkeys: dict) -> None:
        """Show the icon and listen for hotkeys until work(), running on another thread, returns."""
        self.hotkeys = HotKeys(hotkeys)
        if self.hotkeys.failed:
            log.warning("hotkeys not available: %s", ", ".join(f"Ctrl+Option+{k.upper()}" for k in self.hotkeys.failed))

        def worker():
            try:
                work()
            except BaseException:
                log.exception("the app stopped")
            finally:
                AppHelper.callAfter(self._quit)

        threading.Thread(target=worker, daemon=True).start()
        self.app.run()

    def update(self, state: str, mode: str) -> None:
        self.state, self.mode = state, mode
        AppHelper.callAfter(self._refresh)

    def stop(self) -> None:
        pass  # run() cleans up when work() returns

    # ---- everything below runs on the main thread ----
    def _quit(self) -> None:
        NSStatusBar.systemStatusBar().removeStatusItem_(self.item)
        self.app.stop_(None)
        self.app.postEvent_atStart_(  # stop() only takes effect after one more event
            NSEvent.otherEventWithType_location_modifierFlags_timestamp_windowNumber_context_subtype_data1_data2_(
                NSEventTypeApplicationDefined, (0, 0), 0, 0, 0, None, 0, 0, 0), True)

    def _refresh(self) -> None:
        button = self.item.button()
        button.setImage_(self.image)
        button.setContentTintColor_({"recording": NSColor.systemRedColor(), "busy": NSColor.systemOrangeColor()}.get(self.state))
        button.setToolTip_(f"Voice Notes - {TIPS[self.state]} ({self.mode} mode)")
        self.item.setMenu_(self._menu())

    def _menu(self):
        menu, recording = NSMenu.alloc().init(), self.state == "recording"
        entries = [("Stop recording" if recording else "Start recording", "record")]
        if not recording:
            entries += [("Ask my notes (recall)", "recall"), ("Record a diary entry", "diary")]
        entries += [("Type or paste a note...", "type"), None, ("Silent mode", "mode"), ("Open dashboard", "dashboard"), None, ("Quit", "quit")]
        for entry in entries:
            if entry is None:
                menu.addItem_(NSMenuItem.separatorItem())
                continue
            item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(entry[0], "clicked:", "")
            item.setTarget_(self.target)
            item.setRepresentedObject_(entry[1])
            if entry[1] == "mode" and self.mode == "silent":
                item.setState_(NSControlStateValueOn)
            menu.addItem_(item)
        return menu
