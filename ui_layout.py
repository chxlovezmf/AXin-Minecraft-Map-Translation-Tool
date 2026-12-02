"""Fit CustomTkinter windows to the usable area of their current monitor."""

import ctypes
import math
import sys
from ctypes import wintypes
import tkinter as tk

import customtkinter as ctk


class VerticalOptionsFrame(ctk.CTkScrollableFrame):
    """Keep the vertical viewport and its canvas window in the same coordinates."""
    def __init__(self, *args, **kwargs):
        self._syncing_canvas = False
        super().__init__(*args, **kwargs)
        self.bind("<Configure>", self._sync_scrollregion, add="+")
        self._parent_canvas.bind("<Map>", self._sync_scrollregion, add="+")

    def _fit_frame_dimensions_to_canvas(self, event):
        super()._fit_frame_dimensions_to_canvas(event)
        self._sync_scrollregion()

    def _sync_scrollregion(self, _event=None):
        if self._syncing_canvas:
            return
        canvas = self._parent_canvas
        width = canvas.winfo_width()
        if width > 1:
            self._syncing_canvas = True
            try:
                canvas.itemconfigure(self._create_window_id, width=width)
                # Canvas window geometry is applied on redraw, after Configure.
                # Flush that layout before publishing its scroll region.
                canvas.update_idletasks()
                width = canvas.winfo_width()
                canvas.itemconfigure(self._create_window_id, width=width)
                canvas.configure(scrollregion=(0, 0, width, self.winfo_reqheight()))
            finally:
                self._syncing_canvas = False


def _menu_bounds(menu):
    # Windows draws native menus outside Tk's window tree: winfo reports 1x1.
    if sys.platform == "win32":
        bounds = []
        user32 = ctypes.windll.user32
        callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        user32.EnumThreadWindows.argtypes = [wintypes.DWORD, callback_type, wintypes.LPARAM]
        user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]

        @callback_type
        def visit(hwnd, _data):
            name = ctypes.create_unicode_buffer(64)
            user32.GetClassNameW(hwnd, name, len(name))
            if name.value == "#32768" and user32.IsWindowVisible(hwnd):
                rect = wintypes.RECT()
                if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                    bounds.append((rect.left, rect.top, rect.right, rect.bottom))
            return True

        user32.EnumThreadWindows(ctypes.windll.kernel32.GetCurrentThreadId(), visit, 0)
        return bounds[0] if len(bounds) == 1 else None
    if menu.winfo_viewable():
        x, y = menu.winfo_rootx(), menu.winfo_rooty()
        return x, y, x + menu.winfo_width(), y + menu.winfo_height()
    return None


class MenuEntryTooltip:
    """A small, non-interactive tip for an existing native dropdown entry."""
    def __init__(self, menu, label, text):
        self.menu, self.label, self.text = menu, label, text
        self.window = None
        self._after_id = None
        original_post = menu.post

        def post(*args, **kwargs):
            try:
                return original_post(*args, **kwargs)
            finally:
                if sys.platform == "win32":
                    self.hide()

        menu.post = post
        menu.bind("<<MenuSelect>>", self._select, add="+")
        for event in ("<Leave>", "<Unmap>", "<Destroy>"):
            menu.bind(event, self.hide, add="+")

    def _hovered(self):
        index = self.menu.index("active")
        bounds = _menu_bounds(self.menu)
        if index is None or bounds is None:
            return False
        left, top, right, bottom = bounds
        x, y = self.menu.winfo_pointerxy()
        return (left <= x < right and top <= y < bottom
                and self.menu.index(f"@{y - top}") == index
                and self.menu.entrycget(index, "label").strip() == self.label)

    def _select(self, _event=None):
        self.hide()
        if self._hovered():
            self._after_id = self.menu.after(350, self._show)

    def _show(self):
        self._after_id = None
        if not self._hovered():
            return
        self.window = tip = tk.Toplevel(self.menu, takefocus=False)
        tip.withdraw()
        tip.overrideredirect(True)
        tip.attributes("-topmost", True)
        ctk.CTkLabel(tip, text=self.text, wraplength=300, justify="left",
                     font=("Microsoft YaHei", 11), corner_radius=0,
                     fg_color=("#FFFFFF", "#202125"), text_color=("#20212A", "#F0F1F4"),
                     padx=10, pady=8).pack()
        tip.update_idletasks()
        left, top, right, bottom, *_ = _work_area(self.menu, tip)
        width, height = tip.winfo_reqwidth(), tip.winfo_reqheight()
        menu_left, menu_top, menu_right, _ = _menu_bounds(self.menu)
        x = menu_right + 8
        if x + width > right:
            x = menu_left - width - 8
        y = menu_top + self.menu.yposition(self.menu.index("active"))
        tip.geometry(f"+{max(left, min(x, right - width))}+{max(top, min(y, bottom - height))}")
        tip.deiconify()

    def hide(self, _event=None):
        if self._after_id is not None:
            self.menu.after_cancel(self._after_id)
            self._after_id = None
        if self.window is not None:
            self.window.destroy()
            self.window = None


def _work_area(anchor, window):
    """Return physical work-area bounds and window decoration sizes."""
    if sys.platform == "win32":
        class MonitorInfo(ctypes.Structure):
            _fields_ = [("size", wintypes.DWORD), ("monitor", wintypes.RECT),
                        ("work", wintypes.RECT), ("flags", wintypes.DWORD)]

        user32 = ctypes.windll.user32
        user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        user32.GetAncestor.restype = wintypes.HWND
        user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
        user32.MonitorFromWindow.restype = wintypes.HMONITOR
        user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MonitorInfo)]
        user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        hwnd = user32.GetAncestor(window.winfo_id(), 2)
        monitor = user32.MonitorFromWindow(user32.GetAncestor(anchor.winfo_id(), 2), 2)
        info = MonitorInfo()
        info.size = ctypes.sizeof(info)
        outer, inner = wintypes.RECT(), wintypes.RECT()
        if (user32.GetMonitorInfoW(monitor, ctypes.byref(info))
                and user32.GetWindowRect(hwnd, ctypes.byref(outer))
                and user32.GetClientRect(hwnd, ctypes.byref(inner))):
            work = info.work
            return (work.left, work.top, work.right, work.bottom,
                    outer.right - outer.left - inner.right,
                    outer.bottom - outer.top - inner.bottom)
    return 0, 0, anchor.winfo_screenwidth(), anchor.winfo_screenheight(), 16, 48


def fit_window(window, width, height, *, parent=None, minimum=None):
    """Set logical content dimensions and a monitor-relative physical position."""
    window.update_idletasks()
    anchor = parent or window
    left, top, right, bottom, border_width, border_height = _work_area(anchor, window)
    scale = window._get_window_scaling()
    padding = 8
    max_width = max(1, math.floor((right - left - border_width - 2 * padding) / scale))
    max_height = max(1, math.floor((bottom - top - border_height - 2 * padding) / scale))
    width, height = min(width, max_width), min(height, max_height)
    if minimum is not None:
        window.minsize(min(minimum[0], width), min(minimum[1], height))
    outer_width, outer_height = round(width * scale) + border_width, round(height * scale) + border_height
    if parent is None:
        x = (left + right - outer_width) // 2
        y = (top + bottom - outer_height) // 2
    else:
        x = parent.winfo_rootx() + (parent.winfo_width() - outer_width) // 2
        y = parent.winfo_rooty() + (parent.winfo_height() - outer_height) // 2
    x = max(left + padding, min(x, right - padding - outer_width))
    y = max(top + padding, min(y, bottom - padding - outer_height))
    window.geometry(f"{width}x{height}+{x}+{y}")
