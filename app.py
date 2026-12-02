#!/usr/bin/env python3
"""Minecraft 地图翻译可视化工具 - GUI 主程序"""

import os
import json
from copy import deepcopy
from pathlib import Path
from queue import Empty, Queue
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Optional

import customtkinter as ctk

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from models import ScanResult, TextEntry, apply_translation_changes
from translation_context import build_contexts
from translation_reviews import restore_reviews, save_reviews, save_run_report
from ui_layout import fit_window, VerticalOptionsFrame, MenuEntryTooltip
from workbench_assets import FONT, lucide, map_thumbnail
from nbt_walker import scan_map
from writer import (
    export_json, export_csv, import_json, import_csv,
    apply_translations_from_dict, generate_replacement_guide
)
from writeback_executor import CONFLICTS, EXECUTABLE_STATES, execute_task, inspect_task
from writeback_task import create_task, list_pending_tasks, prepare_task, restart_task
from translation_project import (
    Project, extract_candidates, merge_candidates,
    load_project, save_project, project_json, generate_profile,
)
import qa
from translation_modes import MODES, mode_from_settings, mode_options
from translation_estimate import (
    prepare_trial, run_trial, format_report, validate_pricing, combine_run_stats,
    DEFAULT_PRICE_TEMPLATES, PRICE_SOURCES, BILLING_PERIODS, default_billing,
    pricing_description, format_actual_costs, format_cost,
)
from translator import (
    batch_translate, DEFAULT_ENGINE, ENGINES, is_engine_configured, get_engine_config, set_engine_config,
    LANGUAGES, lang_label, lang_code,
    get_openai_profiles, get_openai_profile, get_active_openai, get_active_openai_name,
    set_active_openai, add_openai_profile, delete_openai_profile,
    test_openai_connection, test_deepl_connection, get_deepl_usage, deepl_endpoint, DEEPL_FREE_URL, DEEPL_PRO_URL, get_last_translation_error,
    get_ui_settings, set_ui_settings, _openai_chat_completion,
)

ctk.set_default_color_theme("blue")

# Workbench surfaces share the same light/dark tokens across windows.
APP_BG = ("#F0EFF8", "#101223")
SURFACE = ("#FFFFFF", "#191C33")
SURFACE_ALT = ("#F3F1FA", "#222641")
HEADER_BG = ("#E9E6F5", "#14172C")
BORDER = ("#DBD7EC", "#36395A")
TEXT = ("#241E3B", "#F1EEFF")
MUTED = ("#625B78", "#B7B3CF")
PRIMARY = "#6346D1"
PRIMARY_HOVER = "#5438BD"
ACCENT = "#7759DC"
ACCENT_HOVER = "#6349C5"
SUCCESS = "#3A8E66"
SUCCESS_HOVER = "#2D774E"
DANGER = "#B94E66"
DANGER_HOVER = "#9F4057"
ROW_EVEN = ("#F8F6FC", "#1D2038")
ROW_ODD = ("#FFFFFF", "#191C33")
ROW_SEL = ("#E6DEFA", "#383373")
ROW_TRANSLATED = ("#27664D", "#A4DBC4")
OPTION_COLORS = dict(fg_color=SURFACE_ALT, text_color=TEXT, button_color=BORDER,
                     button_hover_color=ROW_SEL, dropdown_fg_color=SURFACE,
                     dropdown_text_color=TEXT, dropdown_hover_color=ROW_SEL)
# Defaults for the existing dialogs and editor, in addition to workbench widgets.
for _widget, _style in {
    "CTkButton": dict(fg_color=PRIMARY, hover_color=PRIMARY_HOVER, corner_radius=8),
    "CTkCheckBox": dict(fg_color=PRIMARY, hover_color=PRIMARY_HOVER, border_color=BORDER, text_color=TEXT),
    "CTkRadioButton": dict(fg_color=PRIMARY, hover_color=PRIMARY_HOVER, border_color=BORDER, text_color=TEXT),
    "CTkProgressBar": dict(progress_color=PRIMARY, fg_color=BORDER),
    "CTkEntry": dict(fg_color=SURFACE_ALT, border_color=BORDER, text_color=TEXT, placeholder_text_color=MUTED),
    "CTkTextbox": dict(fg_color=SURFACE_ALT, border_color=BORDER, text_color=TEXT),
    "CTkToplevel": dict(fg_color=APP_BG),
    "CTkFrame": dict(fg_color=SURFACE, top_fg_color=SURFACE_ALT, border_color=BORDER),
    "CTkLabel": dict(text_color=TEXT),
    "CTkFont": dict(family=FONT),
}.items():
    ctk.ThemeManager.theme[_widget].update(_style)

APPEARANCE_MODES = {"浅色": "light", "深色": "dark", "跟随系统": "system"}
PAGE_SIZE = 250
LIST_MIN = 405
EDITOR_MIN = 310

TYPE_NAMES = {
    'sign': '告示与悬浮文字', 'text_display': '告示与悬浮文字',
    'command': '对话与标题', 'title': '对话与标题',
    'book': '书籍', 'book_title': '书籍',
    'entity_name': '名称', 'item_name': '名称', 'level_name': '名称',
    'item_lore': '物品描述', 'command_item': '命令物品',
    'scoreboard': '其他', 'unknown': '其他',
}
TYPE_GROUPS = sorted(set(TYPE_NAMES.values()))


def _entry_preview(text: str, limit: int = 40) -> str:
    """Keep grouped multi-line text readable in the one-line table cell."""
    compact = (text or '').replace('\r\n', '\n').replace('\r', '\n').replace('\n', ' / ')
    return compact[:limit] + ("..." if len(compact) > limit else "")


def _entry_row_values(entry: TextEntry, number: int) -> tuple:
    """Create the same table values for initial display and later edits."""
    return (number, _entry_preview(entry.original_text), _entry_preview(entry.translation),
            TYPE_NAMES.get(entry.text_type, '其他'),
            f"[{entry.block_x},{entry.block_y},{entry.block_z}]",
            os.path.basename(entry.source_file),
            {"draft": "初稿", "edited": "已修改", "confirmed": "已确认", "locked": "已锁定"}.get(
                entry.translation_state, "初稿") if entry.is_translated else "待翻译")



class TranslationTool(ctk.CTk):
    def __init__(self):
        appearance = get_ui_settings().get("appearance_mode", "light")
        if appearance not in APPEARANCE_MODES.values():
            appearance = "light"
        ctk.set_appearance_mode(appearance)
        super().__init__()
        self._appearance_preference = appearance
        self.title("画世界 · 地图翻译工作台")
        self.configure(fg_color=APP_BG)

        self.scan_result: Optional[ScanResult] = None
        self.project: Optional[Project] = None
        self._entries: list[TextEntry] = []
        self._entry_numbers: dict[int, int] = {}
        self._filtered_entries: list[TextEntry] = []
        self._page_index = 0
        self._visible_entries: dict[str, TextEntry] = {}
        self._filter_key = None
        self._batch_stats = {}
        self._selected_entry: Optional[TextEntry] = None
        self._is_scanning = False
        self._is_batch_translating = False
        self._after_ids: list[str] = []
        self._running = True
        self._cancel_event = threading.Event()
        self._writeback_dialog = None
        self._batch_dialog = None
        self._data_dialog = None
        self._editor_hidden = False
        self._compact_editor = False
        self._editor_width = 332
        self._pane_scale = None
        self._sash_pending = False

        self._setup_ui()
        self._apply_ttk_theme()
        fit_window(self, 1390, 795, minimum=(760, 530))
        self.split.bind("<Configure>", self._layout_panes)
        self.after_idle(self._layout_panes)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _after(self, ms, func, *args):
        """Track after() IDs for cleanup on close."""
        aid = self.after(ms, func, *args)
        self._after_ids.append(aid)
        return aid

    def _setup_ui(self):
        self._workbench_prefs = {}
        self._map_icon_path = None
        self._nav_active = None
        self._nav_buttons = {}
        self._summary_text = tk.StringVar(self, value="尚未开始翻译")

        self.status_frame = ctk.CTkFrame(self, fg_color=HEADER_BG, corner_radius=0, height=38)
        self.status_frame.pack(side="bottom", fill="x")
        self.status_frame.pack_propagate(False)
        self.status_label = ctk.CTkLabel(self.status_frame, text="就绪",
                                         font=(FONT, 11), text_color=MUTED, anchor="w")
        self.status_label.pack(side="left", fill="x", expand=True, padx=14)
        self._scan_progress = ctk.CTkProgressBar(self.status_frame, width=106, height=6)
        self._scan_progress.set(0)
        self.editor_toggle = ctk.CTkButton(
            self.status_frame, text="隐藏侧栏", image=lucide("panel-right", 15), width=94,
            height=26, fg_color=SURFACE, hover_color=ROW_SEL, text_color=TEXT,
            command=self._toggle_editor, font=(FONT, 11))
        self.editor_toggle.pack(side="right", padx=(6, 12))

        self.content_frame = ctk.CTkFrame(self, fg_color="transparent")
        self.content_frame.pack(fill="both", expand=True)
        self._build_navigation()
        self.split = tk.PanedWindow(self.content_frame, orient="horizontal", bd=0,
                                    sashwidth=8, sashpad=0, opaqueresize=False,
                                    background=self._apply_appearance_mode(APP_BG))
        self.split.pack(side="left", fill="both", expand=True, padx=(12, 12), pady=(12, 10))
        self.split.bind("<ButtonRelease-1>", lambda _event: self.after_idle(self._remember_editor_width),
                        add="+")

        self.left_frame = ctk.CTkFrame(self.split, fg_color=APP_BG, bg_color=APP_BG)
        self.split.add(self.left_frame, stretch="always")
        self._build_workspace()
        self.list_card = ctk.CTkFrame(self.left_frame, fg_color=SURFACE, corner_radius=12,
                                      border_width=1, border_color=BORDER)
        self.list_card.pack(fill="both", expand=True)
        self._build_filters()
        self.table_frame = ctk.CTkFrame(self.list_card, fg_color=SURFACE, corner_radius=0)
        self.table_frame.pack(fill="both", expand=True, padx=9, pady=(0, 8))
        self._build_table()
        self._build_pager()

        self.right_frame = ctk.CTkFrame(self.split, width=self._editor_width, fg_color=SURFACE,
                                        bg_color=APP_BG,
                                        corner_radius=12, border_width=1, border_color=BORDER)
        self.split.add(self.right_frame, stretch="never")
        self.right_frame.pack_propagate(False)
        self._inspector_switch = ctk.CTkSegmentedButton(
            self.right_frame, values=["翻译设置", "人工校对"], command=self._show_inspector,
            fg_color=SURFACE_ALT, unselected_color=SURFACE_ALT, unselected_hover_color=ROW_SEL,
            selected_color=ROW_SEL, selected_hover_color=ROW_SEL, text_color=TEXT,
            height=30, font=(FONT, 12, "bold"), dynamic_resizing=False)
        self._inspector_switch.pack(fill="x", padx=10, pady=(10, 8))
        self._settings_frame = VerticalOptionsFrame(self.right_frame, fg_color="transparent",
                                                    scrollbar_button_color=BORDER)
        self.editor_frame = VerticalOptionsFrame(self.right_frame, fg_color="transparent",
                                                scrollbar_button_color=BORDER)
        self._build_translation_controls()
        self._show_editor(None)
        self._show_inspector("翻译设置")
        self._select_navigation("workspace")

    def _workbench_button(self, parent, text, command, *, icon=None, primary=False, **options):
        style = dict(height=34, corner_radius=8, font=(FONT, 12),
                     fg_color=PRIMARY if primary else SURFACE_ALT,
                     hover_color=PRIMARY_HOVER if primary else ROW_SEL,
                     text_color="#FFFFFF" if primary else TEXT,
                     border_width=0 if primary else 1, border_color=BORDER)
        if icon:
            style["image"] = lucide(icon, 16, ("#FFFFFF", "#FFFFFF")) if primary else lucide(icon, 16)
        style.update(options)
        return ctk.CTkButton(parent, text=text, command=command, **style)

    def _build_navigation(self):
        self._navigation = ctk.CTkFrame(self.content_frame, width=156, corner_radius=0, fg_color=HEADER_BG)
        self._navigation.pack(side="left", fill="y")
        self._navigation.pack_propagate(False)
        self._nav_brand = ctk.CTkLabel(self._navigation, text="画世界", image=lucide("map", 24),
                                       compound="left", text_color=TEXT, font=(FONT, 16, "bold"))
        self._nav_brand.pack(fill="x", padx=7, pady=(17, 17))
        for key, label, short, icon, command in (
                ("workspace", "翻译工作台", "工作台", "layout-dashboard", self._focus_workspace),
                ("map", "选择地图", "地图", "folder-open", self._browse_directory),
                ("review", "人工校对", "校对", "book-open", self._focus_review),
                ("translate", "翻译选项", "翻译", "settings-2", self._on_batch_click),
                ("data", "本地数据", "数据", "database", self._open_data_manager)):
            btn = self._workbench_button(self._navigation, label,
                lambda k=key, fn=command: self._navigate(k, fn), icon=icon,
                anchor="w", fg_color="transparent", border_width=0, height=40, width=10)
            btn.pack(fill="x", padx=8, pady=3)
            self._nav_buttons[key] = (btn, label, short)
        self.data_btn = self._nav_buttons["data"][0]
        self._theme_menu = ctk.CTkOptionMenu(self._navigation, values=list(APPEARANCE_MODES),
                                            width=72, font=(FONT, 11),
                                            command=self._change_appearance, **OPTION_COLORS)
        self._theme_menu.set(next(label for label, mode in APPEARANCE_MODES.items()
                                  if mode == self._appearance_preference))
        self._theme_menu.pack(side="bottom", fill="x", padx=8, pady=(2, 12))
        ctk.CTkLabel(self._navigation, text=" 外观", image=lucide("palette", 15), compound="left",
                     font=(FONT, 11), text_color=MUTED).pack(side="bottom", fill="x", padx=8)
        self._compact_nav = False
        self.bind("<Configure>", self._resize_navigation, add="+")

    def _resize_navigation(self, event):
        if event.widget is not self:
            return
        compact = event.width < 960 * ctk.ScalingTracker.get_widget_scaling(self)
        if compact == self._compact_nav:
            return
        self._compact_nav = compact
        self._navigation.configure(width=82 if compact else 156)
        self._nav_brand.configure(text="" if compact else "画世界")
        for button, label, short in self._nav_buttons.values():
            # Keep the action readable in the narrow rail.
            button.configure(text=short if compact else label, compound="top" if compact else "left")

    def _select_navigation(self, key):
        if key == self._nav_active:
            return
        self._nav_active = key
        for name, (button, _, _) in self._nav_buttons.items():
            button.configure(fg_color=ROW_SEL if name == key else "transparent")

    def _navigate(self, key, command):
        self._select_navigation(key)
        command()

    def _focus_workspace(self):
        if self._compact_editor and str(self.left_frame) not in set(map(str, self.split.panes())):
            self._toggle_editor()
        self.tree.focus_set()

    def _focus_review(self):
        if not self._editor_visible():
            self._toggle_editor()
        self._show_inspector("人工校对")
        if self._selected_entry is not None:
            self.trans_text.focus_set()

    def _build_workspace(self):
        header = ctk.CTkFrame(self.left_frame, fg_color="transparent")
        header.pack(fill="x", pady=(0, 9))
        ctk.CTkLabel(header, text="  翻译工作台", image=lucide("map", 27), compound="left",
                     font=(FONT, 24, "bold"), text_color=TEXT, anchor="w").pack(side="left")
        self.header_badge = ctk.CTkLabel(header, text="未载入", font=(FONT, 11, "bold"),
                                         text_color=MUTED, fg_color=SURFACE_ALT, corner_radius=7, width=76)
        self.header_badge.pack(side="right", padx=(8, 1))
        self.dir_var = ctk.StringVar()
        self.dir_var.trace_add("write", lambda *_: self._refresh_map_card())

        flow = ctk.CTkFrame(self.left_frame, fg_color="transparent")
        flow.pack(fill="x", pady=(0, 8))
        flow.grid_columnconfigure((0, 1, 2, 3), weight=1, uniform="steps")
        self.browse_btn = self._workbench_button(flow, "选择地图", self._browse_directory,
            icon="folder-open", width=30)
        self.scan_btn = self._workbench_button(flow, "扫描文本", self._start_scan, icon="scan-text", width=30)
        self.batch_btn = self._workbench_button(flow, "翻译选项", self._on_batch_click,
            icon="settings-2", width=30, primary=True)
        self.apply_btn = self._workbench_button(flow, "安全回写", self._start_apply,
            icon="arrow-right-left", width=30)
        for col, button in enumerate((self.browse_btn, self.scan_btn, self.batch_btn, self.apply_btn)):
            button.grid(row=0, column=col, sticky="ew", padx=(0, 5 if col < 3 else 0))

        self.map_card = ctk.CTkFrame(self.left_frame, fg_color=SURFACE, corner_radius=12,
                                     border_width=1, border_color=BORDER)
        self.map_card.pack(fill="x", pady=(0, 9))
        self.map_icon = ctk.CTkLabel(self.map_card, text="", width=102, height=68,
                                     corner_radius=9, fg_color=SURFACE_ALT,
                                     image=lucide("map", 36))
        self.map_icon.pack(side="left", padx=(10, 12), pady=9)
        self.project_btn = self._workbench_button(self.map_card, "翻译项目", self._open_project_dialog,
            width=80, state="disabled")
        self.project_btn.pack(side="right", padx=10)
        map_copy = ctk.CTkFrame(self.map_card, fg_color="transparent")
        map_copy.pack(side="left", fill="both", expand=True, pady=12)
        self.map_title = ctk.CTkLabel(map_copy, text="尚未选择地图", anchor="w",
                                     font=(FONT, 16, "bold"), text_color=TEXT)
        self.map_title.pack(fill="x")
        self.header_meta = ctk.CTkLabel(map_copy, text="选择存档后扫描文本", anchor="w",
                                       font=(FONT, 11), text_color=MUTED)
        self.header_meta.pack(fill="x")

        self._trans_progress = 0
        self._trans_display = 0
        self._trans_total = 0
        self._trans_preview = ""
        self._trans_start = 0.0
        self._trans_engine = DEFAULT_ENGINE

    def _refresh_map_card(self):
        path = self.dir_var.get().strip() or getattr(self.scan_result, "map_path", "")
        result = self.scan_result
        same = result is not None and (
            not path or not getattr(result, "map_path", None)
            or os.path.normcase(os.path.normpath(path)) == os.path.normcase(os.path.normpath(result.map_path)))
        name = result.map_name if same else (Path(path).name if path else "尚未选择地图")
        self.map_title.configure(text=_entry_preview(name, 37))
        if same:
            summary = f"{result.total_count:,} 条文本  ·  已译 {result.translated_count:,}"
            if result.skipped_chunks:
                summary += f"  ·  跳过 {len(result.skipped_chunks)} 区块"
        else:
            summary = "待扫描" if path else "选择存档后扫描文本"
        self.header_meta.configure(text=summary)
        if path != self._map_icon_path:
            self._map_icon_path = path
            icon = map_thumbnail(path)
            self.map_icon.configure(image=ctk.CTkImage(icon, size=(102, 68)) if icon is not None
                                    else lucide("map", 36))

    def _build_translation_controls(self):
        base = self._settings_frame
        settings = ctk.CTkFrame(base, fg_color=SURFACE_ALT, corner_radius=10)
        settings.pack(fill="x", pady=(0, 8))
        prefs = get_ui_settings()
        engine = prefs.get("engine")
        engine = engine if isinstance(engine, str) and engine in ENGINES else DEFAULT_ENGINE
        labels = {key: info["label"] for key, info in ENGINES.items()}
        self._quick_engine = ctk.CTkOptionMenu(settings, values=list(labels.values()),
            command=lambda label: self._choose_workbench_engine(next(k for k, v in labels.items() if v == label)),
            height=31, font=(FONT, 12), **OPTION_COLORS)
        ctk.CTkLabel(settings, text="翻译引擎", font=(FONT, 12, "bold"), text_color=TEXT).pack(
            anchor="w", padx=12, pady=(9, 1))
        self._quick_engine.pack(fill="x", padx=12, pady=(0, 6))
        self._quick_engine.set(labels[engine])
        self._quick_profile_frame = ctk.CTkFrame(settings, fg_color="transparent")
        self._quick_profile_frame.pack(fill="x", padx=12, pady=(0, 5))
        self._quick_profile = ctk.CTkOptionMenu(self._quick_profile_frame, values=["（无配置）"],
            command=self._choose_workbench_profile, height=29, font=(FONT, 11), **OPTION_COLORS)
        self._quick_profile.pack(side="left", fill="x", expand=True)
        self._quick_configure = self._workbench_button(self._quick_profile_frame, "配置",
            self._configure_workbench_engine, height=29, width=52)
        self._quick_configure.pack(side="right", padx=(6, 0))
        self._quick_model = ctk.CTkLabel(settings, text="", anchor="w", text_color=MUTED, font=(FONT, 11))
        self._quick_model.pack(fill="x", padx=12, pady=(0, 1))
        ctk.CTkLabel(settings, text="翻译模式", font=(FONT, 12, "bold"), text_color=TEXT).pack(
            anchor="w", padx=12)
        self._quick_mode = ctk.CTkSegmentedButton(settings, values=list(MODES.values()),
            command=lambda value: self._workbench_prefs.update(translation_mode=next(
                key for key, label in MODES.items() if label == value)),
            height=30, font=(FONT, 11), dynamic_resizing=False, text_color=TEXT,
            fg_color=BORDER, unselected_color=SURFACE, unselected_hover_color=ROW_SEL,
            selected_color=ROW_SEL, selected_hover_color=ROW_SEL)
        self._quick_mode.pack(fill="x", padx=12, pady=(1, 9))
        self._quick_mode.set(MODES[mode_from_settings(prefs)])
        self._refresh_workbench_profile()

        monitor = ctk.CTkFrame(base, fg_color=SURFACE_ALT, corner_radius=10)
        monitor.pack(fill="x", pady=(0, 9))
        ctk.CTkLabel(monitor, text="  翻译进度", image=lucide("chart-no-axes-column", 17),
                     compound="left", font=(FONT, 14, "bold"), text_color=TEXT).pack(
            anchor="w", padx=12, pady=(9, 3))
        self.progress_bar = ctk.CTkProgressBar(monitor, height=8, corner_radius=4,
                                              fg_color=BORDER, progress_color=PRIMARY)
        self.progress_bar.pack(fill="x", padx=12, pady=(5, 7))
        self.progress_bar.set(0)
        self.workbench_progress_label = ctk.CTkLabel(monitor, textvariable=self._summary_text,
            font=(FONT, 11), anchor="w", justify="left", text_color=MUTED)
        self.workbench_progress_label.pack(fill="x", padx=12, pady=(0, 8))
        self.bottom_frame = ctk.CTkFrame(base, fg_color="transparent")
        self.bottom_frame.pack(fill="x")
        self.bottom_frame.grid_columnconfigure((0, 1), weight=1, uniform="actions")
        self.quick_start_btn = self._workbench_button(self.bottom_frame, "开始翻译…", self._on_batch_click,
            icon="play", primary=True, width=55, state="disabled")
        self.quick_start_btn.grid(row=0, column=0, sticky="ew", padx=(0, 4))
        self.export_json_btn = self._workbench_button(self.bottom_frame, "导出译文", self._export_json,
            icon="download", state="disabled", width=55)
        self.export_json_btn.grid(row=0, column=1, sticky="ew", padx=(4, 0))
        self._workbench_button(base, "更多操作", self._toggle_more_actions, icon="ellipsis",
                               height=29, width=90).pack(fill="x", pady=(6, 0))
        self._more_actions = ctk.CTkFrame(base, fg_color="transparent")
        self.import_btn = self._workbench_button(self._more_actions, "导入译文", self._import_translations,
                                                 icon="upload", state="disabled")
        self.export_csv_btn = self._workbench_button(self._more_actions, "导出 CSV", self._export_csv,
                                                     state="disabled")
        self.guide_btn = self._workbench_button(self._more_actions, "生成替换指南", self._generate_guide,
                                                state="disabled")
        map_path_btn = self._workbench_button(self._more_actions, "输入地图位置", self._enter_map_path)
        for button in (self.import_btn, self.export_csv_btn, self.guide_btn, map_path_btn):
            button.pack(fill="x", pady=(4, 0))

    def _toggle_more_actions(self):
        if self._more_actions.winfo_manager():
            self._more_actions.pack_forget()
        else:
            self._more_actions.pack(fill="x")

    def _show_inspector(self, section):
        self._inspector_switch.set(section)
        self._select_navigation("review" if section == "人工校对" else "workspace")
        self._settings_frame.pack_forget()
        self.editor_frame.pack_forget()
        frame = self.editor_frame if section == "人工校对" else self._settings_frame
        frame.pack(fill="both", expand=True, padx=(8, 5), pady=(0, 8))

    def _choose_workbench_engine(self, engine):
        self._workbench_prefs["engine"] = engine
        self._refresh_workbench_profile()

    def _choose_workbench_profile(self, profile):
        self._workbench_prefs["openai_profile"] = profile
        self._refresh_workbench_profile()

    def _refresh_workbench_profile(self):
        prefs = self._translation_ui_settings()
        engine = prefs.get("engine", DEFAULT_ENGINE)
        engine = engine if isinstance(engine, str) and engine in ENGINES else DEFAULT_ENGINE
        self._quick_engine.set(ENGINES[engine]["label"])
        mode = mode_from_settings(prefs)
        self._quick_mode.set(MODES[mode])
        if engine == "DeepL":
            self._quick_profile.pack_forget()
            self._quick_model.configure(text="DeepL 官方 API")
        else:
            profiles = get_openai_profiles()
            selected = prefs.get("openai_profile")
            selected = selected if selected in profiles else get_active_openai_name()
            self._quick_profile.configure(values=profiles or ["（无配置）"])
            self._quick_profile.set(selected or "（无配置）")
            if not self._quick_profile.winfo_manager():
                self._quick_profile.pack(side="left", fill="x", expand=True, before=self._quick_configure)
            model = get_openai_profile(selected).get("model", "") if selected else ""
            self._quick_model.configure(text=_entry_preview(model or "请配置模型", 30))

    def _translation_ui_settings(self):
        return {**get_ui_settings(), **self._workbench_prefs}

    def _configure_workbench_engine(self):
        if self._is_batch_translating:
            self._on_batch_click()
            return
        engine = self._translation_ui_settings().get("engine", DEFAULT_ENGINE)
        dialog = DeepLConfigDialog(self) if engine == "DeepL" else ProfileManagerDialog(self)
        self.wait_window(dialog)
        if engine != "DeepL" and get_active_openai_name():
            self._workbench_prefs["openai_profile"] = get_active_openai_name()
        self._refresh_workbench_profile()

    def _layout_panes(self, event=None):
        scale = ctk.ScalingTracker.get_widget_scaling(self)
        width = event.width if event is not None else self.split.winfo_width()
        if width <= 1:
            return
        if scale != self._pane_scale:
            self._pane_scale = scale
            self.split.configure(sashwidth=round(8 * scale))
            self._apply_ttk_theme()
        fits = width >= round((LIST_MIN + EDITOR_MIN + 8) * scale)
        show_left = fits or not self._compact_editor
        show_editor = not self._editor_hidden if fits else self._compact_editor
        panes = {str(pane) for pane in self.split.panes()}
        if show_left and str(self.left_frame) not in panes:
            options = {"before": self.right_frame} if self._editor_visible() else {}
            self.split.add(self.left_frame, stretch="always", **options)
        elif not show_left and str(self.left_frame) in panes:
            self.split.forget(self.left_frame)
        if show_editor and not self._editor_visible():
            self.split.add(self.right_frame, minsize=round(EDITOR_MIN * scale), stretch="never")
        elif not show_editor and self._editor_visible():
            self.split.forget(self.right_frame)
        if show_left:
            self.split.paneconfigure(self.left_frame, minsize=round(LIST_MIN * scale) if fits else 0)
        if show_editor:
            self.split.paneconfigure(self.right_frame, minsize=round(EDITOR_MIN * scale) if fits else 0)
        self.editor_toggle.configure(text=("隐藏侧栏" if show_editor else "显示侧栏") if fits
                                     else ("返回列表" if show_editor else "显示侧栏"))
        if fits and show_editor and not self._sash_pending:
            self._sash_pending = True
            self.after_idle(self._place_sash)

    def _editor_visible(self):
        return str(self.right_frame) in {str(pane) for pane in self.split.panes()}

    def _remember_editor_width(self, _event=None):
        if len(self.split.panes()) == 2:
            self._editor_width = max(EDITOR_MIN, self.right_frame.winfo_width() / ctk.ScalingTracker.get_widget_scaling(self))

    def _place_sash(self):
        self._sash_pending = False
        if len(self.split.panes()) != 2:
            return
        scale = ctk.ScalingTracker.get_widget_scaling(self)
        width = self.split.winfo_width()
        x = width - round((self._editor_width + 8) * scale)
        x = max(round(LIST_MIN * scale), min(x, width - round((EDITOR_MIN + 8) * scale)))
        self.split.sash_place(0, x, 0)

    def _toggle_editor(self):
        if self.split.winfo_width() >= round((LIST_MIN + EDITOR_MIN + 8) * ctk.ScalingTracker.get_widget_scaling(self)):
            self._editor_hidden = self._editor_visible()
        else:
            self._compact_editor = not self._editor_visible()
        self._layout_panes()

    def _build_filters(self):
        self.filter_frame = ctk.CTkFrame(self.list_card, height=84,
                                         fg_color="transparent")
        self.filter_frame.pack(fill="x", padx=12, pady=(8, 2))
        self.filter_frame.pack_propagate(False)

        title_row = ctk.CTkFrame(self.filter_frame, fg_color="transparent", height=34)
        title_row.pack(fill="x")
        title_row.pack_propagate(False)
        ctk.CTkLabel(title_row, text="文本列表",
                     font=(FONT, 15, "bold"), text_color=TEXT).pack(
                         side="left", padx=(2, 0))
        self.count_label = ctk.CTkLabel(
            title_row, text="等待扫描", font=(FONT, 10, "bold"),
            text_color=MUTED, fg_color=SURFACE_ALT, corner_radius=7,
            padx=9, pady=4)
        self.count_label.pack(side="right", padx=2)

        controls = ctk.CTkFrame(self.filter_frame, fg_color="transparent", height=38)
        controls.pack(fill="x", pady=(5, 0))
        controls.pack_propagate(False)
        ctk.CTkLabel(controls, text="搜索", font=(FONT, 10), text_color=MUTED).pack(
            side="left", padx=(2, 6))
        self.search_entry = ctk.CTkEntry(controls, width=115,
                                         placeholder_text="搜索原文或译文",
                                         border_width=1, border_color=BORDER,
                                         fg_color=SURFACE_ALT, height=34,
                                         corner_radius=8)
        self.search_entry.pack(side="left", fill="x", expand=True, padx=(0, 7), pady=1)
        self._search_debounce_id = None
        self.search_entry.bind("<KeyRelease>", self._on_search_key)
        self.search_entry.configure(placeholder_text_color=MUTED, font=(FONT, 12))

        ctk.CTkLabel(controls, text="类型", font=(FONT, 10),
                     text_color=MUTED).pack(side="left", padx=(3, 4))
        self.type_filter = ctk.CTkOptionMenu(controls, width=108, height=34,
                                              corner_radius=8,
                                              values=["全部"] + TYPE_GROUPS, **OPTION_COLORS,
                                              command=lambda v: self._apply_filters())
        self.type_filter.pack(side="left", padx=(0, 8), pady=1)
        self.type_filter.set("全部")

        ctk.CTkLabel(controls, text="状态", font=(FONT, 10),
                     text_color=MUTED).pack(side="left", padx=(2, 4))
        self.trans_filter = ctk.CTkOptionMenu(controls, width=92, height=34,
                                               corner_radius=8,
                                               values=["全部", "已翻译", "未翻译", "翻译失败", "质检异常",
                                                       "英文残留", "版面问题", "术语问题"], **OPTION_COLORS,
                                               command=lambda v: self._apply_filters())
        self.trans_filter.pack(side="left", padx=(0, 1), pady=1)
        self.trans_filter.set("全部")

    # ─── Directory ──────────────────────────

    def _browse_directory(self):
        path = filedialog.askdirectory(title="选择 Minecraft 地图存档目录")
        if path:
            self.dir_var.set(path)

    def _enter_map_path(self):
        dialog = ctk.CTkInputDialog(title="地图位置", text="输入或粘贴存档文件夹")
        path = dialog.get_input()
        if path and path.strip():
            self.dir_var.set(path.strip())

    def _open_data_manager(self):
        if self._data_dialog is not None and self._data_dialog.winfo_exists():
            self._data_dialog.lift()
            return
        from data_manager import LocalDataDialog
        self._data_dialog = LocalDataDialog(self)

    def _on_search_key(self, event):
        if self._search_debounce_id:
            self.after_cancel(self._search_debounce_id)
        self._search_debounce_id = self.after(300, self._apply_filters)

    # ─── Scan ───────────────────────────────

    def _start_scan(self):
        if self._is_batch_translating or self._is_scanning:
            return
        map_path = self.dir_var.get().strip()
        if not map_path:
            messagebox.showwarning("提示", "请先选择地图目录")
            return
        if not os.path.isdir(map_path):
            messagebox.showerror("错误", "目录不存在")
            return
        if not os.path.isdir(os.path.join(map_path, 'region')):
            has_mca = any(f.endswith('.mca')
                          for _, _, files in os.walk(map_path) for f in files)
            if not has_mca:
                messagebox.showerror("未找到地图数据",
                                     "该目录下未找到 .mca 区域文件\n"
                                     "请确认选择了正确的 Minecraft 存档文件夹")
                return

        self._is_scanning = True
        self._refresh_batch_dialog()
        self.apply_btn.configure(state="disabled")
        self.scan_btn.configure(state="disabled", text="扫描中...")
        self.status_label.configure(text="正在扫描...")
        self.header_meta.configure(text="正在扫描…")
        self._set_workspace_badge("扫描中", ACCENT)
        if hasattr(self, "_scan_progress"):
            self._scan_progress.pack(side="right", padx=(4, 10))
        getattr(self, "_scan_progress", self.progress_bar).set(0)
        threading.Thread(target=self._scan_worker, args=(map_path,), daemon=True).start()

    def _scan_worker(self, map_path):
        try:
            result = scan_map(map_path, progress_callback=self._update_progress)
            restore_reviews(result)
            try:
                scan_project = load_project(map_path)
            except (OSError, ValueError):
                scan_project = None
            for i, problems in qa.check_batch(
                [e.original_text for e in result.entries], [e.translation for e in result.entries],
                [e.text_type for e in result.entries], scan_project):
                result.entries[i].quality_issues = problems if result.entries[i].translation else []
            self._after(0, self._scan_complete, result)
        except Exception as e:
            self._after(0, self._scan_error, str(e))

    def _update_progress(self, message, progress):
        self._after(0, lambda: self.status_label.configure(text=message))
        if progress is not None:
            self._after(0, lambda: getattr(self, "_scan_progress", self.progress_bar).set(progress))

    def _scan_complete(self, result):
        self.scan_result = result
        self._entries = result.entries
        self._entry_numbers = {id(entry): i for i, entry in enumerate(self._entries, 1)}
        self._page_index = 0
        self._selected_entry = None
        self._show_editor(None)
        self._is_scanning = False
        project_loaded = self._ensure_project(result)
        self._apply_filters()
        self._update_buttons()
        self.scan_btn.configure(state="normal", text="重新扫描", image=lucide("refresh-cw", 16))
        status = f"扫描完成！共 {len(self._entries)} 条文本 ({result.scan_time_ms/1000:.1f} 秒)"
        if self.project is not None:
            label = "已载入项目" if project_loaded else "项目草稿（未保存）"
            status += f" · {label}：术语 {len(self.project.glossary)} 条"
        cjk_entries = sum(
            1 for entry in self._entries
            if any('\u4e00' <= ch <= '\u9fff' for ch in (entry.original_text or ''))
        )
        if self._entries and cjk_entries >= len(self._entries) * 0.5:
            status += " · 原文多为中文，建议在英文原版地图上配置项目"
        if result.skipped_chunks:
            status += f"；跳过 {len(result.skipped_chunks)} 个损坏区块"
            self._set_workspace_badge("部分区块损坏", DANGER)
        else:
            self._set_workspace_badge("地图已载入", SUCCESS)
        self.status_label.configure(text=status)
        if hasattr(self, "_scan_progress"):
            self._scan_progress.pack_forget()
            self._map_icon_path = None
            self.progress_bar.set(0)
            self._summary_text.set("尚未开始翻译")
        else:
            self.progress_bar.set(1.0)
        self._refresh_header_meta()
        if result.skipped_chunks:
            details = "\n".join(result.skipped_chunks[:20])
            if len(result.skipped_chunks) > 20:
                details += f"\n……其余 {len(result.skipped_chunks) - 20} 个区块已省略"
            messagebox.showwarning(
                "扫描完成，但有区块损坏",
                "其余区块已正常扫描。以下区块无法读取或解析，翻译工具已跳过：\n\n"
                + details,
            )

    def _scan_error(self, error_msg):
        self._is_scanning = False
        self._update_buttons()
        self.scan_btn.configure(state="normal", text="重新扫描", image=lucide("refresh-cw", 16))
        self.status_label.configure(text="扫描失败")
        self.header_meta.configure(text="检查存档路径或地图区域文件")
        self._set_workspace_badge("扫描失败", DANGER)
        if hasattr(self, "_scan_progress"):
            self._scan_progress.pack_forget()
        else:
            self.progress_bar.set(0)
        messagebox.showerror("扫描失败", error_msg)

    # ─── Translation project ─────────────────
    def _ensure_project(self, result):
        """Load saved settings or prepare an in-memory draft for this map."""
        try:
            project = load_project(result.map_path)
        except (OSError, ValueError) as exc:
            self.project = None
            self.project_btn.configure(state="disabled")
            messagebox.showwarning("翻译项目无法读取", f"已保留原配置，请检查项目文件：\n{exc}")
            return False
        project_loaded = project is not None
        if project is None:
            project = Project(map_name=result.map_name)
            merge_candidates(project, extract_candidates(result.entries))
        self.project = project
        self.project_btn.configure(state="normal")
        return project_loaded

    def _on_project_saved(self, project):
        self.project = project
        self.project_btn.configure(state="normal")
        self.status_label.configure(
            text=f"翻译项目已保存：术语 {len(project.glossary)} 条，"
                 f"人物 {len(project.characters)} 条，风格 {project.preset}")

    def _open_project_dialog(self):
        if not self.scan_result:
            messagebox.showinfo("提示", "请先扫描地图，再配置翻译项目。")
            return
        dlg = ProjectDialog(self, self.project, self.scan_result.entries,
                            self.scan_result.map_path)
        self.wait_window(dlg)
        if dlg.result:
            self._on_project_saved(dlg.result)

    def _set_workspace_badge(self, text, color):
        self.header_badge.configure(text=f"● {text}", text_color=color)

    def _refresh_header_meta(self):
        self._refresh_map_card()

    # ─── Theme and paged table ─────

    def _change_appearance(self, label):
        self._appearance_preference = APPEARANCE_MODES[label]
        ctk.set_appearance_mode(self._appearance_preference)
        set_ui_settings({"appearance_mode": self._appearance_preference})

    def _set_appearance_mode(self, mode_string):
        super()._set_appearance_mode(mode_string)
        if hasattr(self, "tree"):
            self._apply_ttk_theme()

    def _apply_ttk_theme(self):
        mode = int(ctk.get_appearance_mode() == "Dark")
        surface, field, border = SURFACE[mode], SURFACE_ALT[mode], BORDER[mode]
        text, selected = TEXT[mode], ROW_SEL[mode]
        scale = ctk.ScalingTracker.get_widget_scaling(self)
        style = ttk.Style(self)
        if style.theme_use() != "clam" and "clam" in style.theme_names():
            style.theme_use("clam")
        style.configure("App.Treeview", background=surface, fieldbackground=surface,
                        foreground=text, rowheight=round(30 * scale), borderwidth=1,
                        bordercolor=border, lightcolor=border, darkcolor=border,
                        relief="flat", font=(FONT, -round(13 * scale)))
        style.configure("App.Treeview.Heading", font=(FONT, -round(13 * scale), "bold"),
                        background=field, foreground=text, relief="flat", bordercolor=border,
                        lightcolor=border, darkcolor=border, padding=(round(8 * scale), round(7 * scale)))
        style.map("App.Treeview", background=[("selected", selected)], foreground=[("selected", text)])
        style.map("App.Treeview.Heading", background=[("active", selected)])
        for axis in ("Horizontal", "Vertical"):
            name = f"App.{axis}.TScrollbar"
            style.configure(name, background=border, troughcolor=surface, bordercolor=surface,
                            lightcolor=border, darkcolor=border, arrowcolor=text)
            style.map(name, background=[("active", selected)])
        style.configure("App.TCombobox", background=field, fieldbackground=field, foreground=text,
                        bordercolor=border, lightcolor=border, darkcolor=border, arrowcolor=text,
                        selectbackground=selected, selectforeground=text,
                        font=(FONT, -round(13 * scale)))
        style.map("App.TCombobox", fieldbackground=[("disabled", surface), ("readonly", field)],
                  foreground=[("disabled", MUTED[mode]), ("readonly", text)],
                  background=[("active", selected), ("readonly", field)],
                  bordercolor=[("focus", PRIMARY)])
        for option, value in (("background", field), ("foreground", text),
                              ("selectBackground", selected), ("selectForeground", text)):
            self.option_add(f"*TCombobox*Listbox.{option}", value)
        dialog = self._writeback_dialog
        if dialog is not None and dialog.winfo_exists():
            popup = f"{dialog.task_picker}.popdown.f.l"
            if self.tk.call("winfo", "exists", popup):
                self.tk.call(popup, "configure", "-background", field, "-foreground", text,
                             "-selectbackground", selected, "-selectforeground", text)
        self.split.configure(background=APP_BG[mode])
        self.tree.tag_configure("even", background=ROW_EVEN[mode])
        self.tree.tag_configure("odd", background=ROW_ODD[mode])
        self.tree.tag_configure("translated", foreground=ROW_TRANSLATED[mode])

    def _build_table(self):
        """Render at most one page in the native Treeview."""
        self.tree = ttk.Treeview(
            self.table_frame, style="App.Treeview",
            columns=("number", "orig", "translation", "type", "coords", "file", "status"),
            displaycolumns=("number", "type", "orig", "translation", "status", "coords", "file"),
            show="headings",
            selectmode="browse",
        )
        headings = [("number", "#"), ("orig", "原文"), ("translation", "译文"), ("type", "类型"), ("coords", "坐标"),
                    ("file", "文件"), ("status", "状态")]
        scale = ctk.ScalingTracker.get_widget_scaling(self)
        widths = [round(w * scale) for w in (40, 205, 165, 92, 104, 110, 72)]
        saved_widths = get_ui_settings().get("table_widths", {})
        if not isinstance(saved_widths, dict):
            saved_widths = {}
        anchors = ["center", "w", "w", "center", "center", "center", "center"]
        for (col, text), w, a in zip(headings, widths, anchors):
            self.tree.heading(col, text=text)
            saved = saved_widths.get(col, w)
            self.tree.column(col, width=max(44, min(1200, saved)) if type(saved) is int else w,
                             minwidth=44, anchor=a, stretch=(col == "orig"))
        self.tree.bind("<ButtonRelease-1>", self._save_column_widths, add="+")
        self.tree.bind("<Double-1>", self._show_cell_text, add="+")
        self.tree.bind("<<TreeviewSelect>>", self._on_tree_select)

        hsb = ttk.Scrollbar(self.table_frame, orient="horizontal", command=self.tree.xview,
                            style="App.Horizontal.TScrollbar")
        vsb = ttk.Scrollbar(self.table_frame, orient="vertical", command=self.tree.yview,
                            style="App.Vertical.TScrollbar")
        self.tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        hsb.pack(side="bottom", fill="x")
        vsb.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)

    def _save_column_widths(self, _event=None):
        widths = {column: self.tree.column(column, "width") for column in self.tree["columns"]}
        if widths != get_ui_settings().get("table_widths"):
            set_ui_settings({"table_widths": widths})

    def _show_cell_text(self, event):
        iid = self.tree.identify_row(event.y)
        entry = self._visible_entries.get(iid)
        if entry is not None:
            messagebox.showinfo("文本详情", f"{entry.source_file}\n{entry.field_path}\n\n"
                f"{entry.original_text}\n\n{entry.translation}\n\n"
                + "\n".join(entry.quality_issues) + (f"\n失败类型：{entry.failure_kind}" if entry.failure_kind else ""))

    def _build_pager(self):
        row = ctk.CTkFrame(self.list_card, fg_color="transparent")
        row.pack(fill="x", padx=12, pady=(0, 10))
        options = dict(width=62, height=27, fg_color=SURFACE_ALT, hover_color=ROW_SEL,
                       text_color=TEXT, border_width=1, border_color=BORDER)
        self.prev_btn = ctk.CTkButton(row, text="上一页", command=lambda: self._turn_page(-1),
                                     state="disabled", **options)
        self.prev_btn.pack(side="left")
        self.next_btn = ctk.CTkButton(row, text="下一页", command=lambda: self._turn_page(1),
                                     state="disabled", **options)
        self.next_btn.pack(side="right")
        self.page_label = ctk.CTkLabel(row, text="第 0 / 0 页 · 匹配 0 条", text_color=MUTED)
        self.page_label.pack(side="left", fill="x", expand=True, padx=4)

    def _turn_page(self, step):
        self._page_index += step
        self._render_page()

    def _update_count_label(self):
        """Show translation progress: 已译 X / 共 Y (and 显示 Z when filtered)."""
        total = len(self._entries)
        if not total:
            self.count_label.configure(text="等待扫描")
            self._refresh_header_meta()
            return
        translated = sum(1 for e in self._entries if e.is_translated)
        shown = len(self._filtered_entries)
        if shown == total:
            self.count_label.configure(text=f"已译 {translated} / {total}")
        else:
            self.count_label.configure(text=f"已译 {translated} / {total} · 匹配 {shown}")
        self._refresh_header_meta()

    def _sync_tree(self):
        """Update the current page and overall counts after a data change."""
        self._render_page()
        self._update_count_label()

    def _render_page(self):
        total = len(self._filtered_entries)
        pages = (total + PAGE_SIZE - 1) // PAGE_SIZE
        self._page_index = max(0, min(self._page_index, pages - 1))
        start = self._page_index * PAGE_SIZE
        children = self.tree.get_children()
        if children:
            self.tree.delete(*children)
        self._visible_entries.clear()
        for entry in self._filtered_entries[start:start + PAGE_SIZE]:
            number = self._entry_numbers[id(entry)]
            iid = str(number - 1)
            self._visible_entries[iid] = entry
            stripe = "even" if number % 2 else "odd"
            tags = (stripe, "translated") if entry.is_translated else (stripe,)
            self.tree.insert("", "end", iid=iid, tags=tags, values=_entry_row_values(entry, number))
        selected = self._entry_numbers.get(id(self._selected_entry))
        iid = str(selected - 1) if selected is not None else None
        self.tree.yview_moveto(0)
        if iid in self._visible_entries:
            self.tree.selection_set(iid)
            self.tree.focus(iid)
            self.tree.see(iid)
        self.page_label.configure(text=f"第 {self._page_index + 1 if pages else 0} / {pages} 页 · 匹配 {total:,} 条")
        self.prev_btn.configure(state="normal" if self._page_index > 0 else "disabled")
        self.next_btn.configure(state="normal" if self._page_index + 1 < pages else "disabled")

    def _on_tree_select(self, _event=None):
        sel = self.tree.selection()
        if not sel:
            return
        entry = self._visible_entries.get(sel[0])
        if entry is None or entry is self._selected_entry:
            return
        self._selected_entry = entry
        self._show_editor(entry)

    def _highlight_row(self, entry, selected):
        # Treeview selection is handled natively; nothing to do here.
        pass

    def _refresh_entry_row(self, entry):
        """Update a single row's status cell after a translation change."""
        if not hasattr(self, 'tree'):
            return
        if self._filter_key and (self._filter_key[0] or self._filter_key[2] != "全部"):
            self._apply_filters()
            return
        number = self._entry_numbers.get(id(entry))
        if number is None:
            return
        iid = str(number - 1)
        if self.tree.exists(iid):
            tags = list(self.tree.item(iid, "tags"))
            if entry.is_translated and "translated" not in tags:
                tags.append("translated")
            elif not entry.is_translated and "translated" in tags:
                tags.remove("translated")
            self.tree.item(iid, tags=tuple(tags),
                           values=_entry_row_values(entry, self._entry_numbers[id(entry)]))
        self._update_count_label()

    # ─── Filters ────────────────────────────

    def _apply_filters(self):
        self._filter_text = self.search_entry.get().strip().lower()
        self._filter_type = self.type_filter.get()
        self._filter_translated = self.trans_filter.get()
        filter_key = self._filter_text, self._filter_type, self._filter_translated
        if filter_key != self._filter_key:
            self._page_index = 0
            self._filter_key = filter_key

        if not self._entries:
            self._filtered_entries = []
            self._sync_tree()
            TranslationTool._refresh_batch_dialog(self)
            return

        filtered = self._entries[:]
        if self._filter_type != "全部":
            filtered = [e for e in filtered
                        if TYPE_NAMES.get(e.text_type, '其他') == self._filter_type]
        if self._filter_translated == "已翻译":
            filtered = [e for e in filtered if e.is_translated]
        elif self._filter_translated == "未翻译":
            filtered = [e for e in filtered if not e.is_translated]
        elif self._filter_translated == "翻译失败":
            filtered = [e for e in filtered if e.failure_kind]
        elif self._filter_translated in ("质检异常", "英文残留", "版面问题", "术语问题"):
            categories = {"英文残留": {"english"}, "版面问题": {"layout", "lines", "other"},
                          "术语问题": {"term"}}
            wanted = categories.get(self._filter_translated)
            filtered = [e for e in filtered if e.quality_issues and
                        (wanted is None or any(qa.issue_category(p) in wanted for p in e.quality_issues))]
        if self._filter_text:
            filtered = [e for e in filtered
                        if self._filter_text in e.original_text.lower()
                        or self._filter_text in e.translation.lower()]

        self._filtered_entries = filtered
        self._sync_tree()
        TranslationTool._refresh_batch_dialog(self)

    # ─── Editor ─────────────────────────────

    def _show_editor(self, entry):
        for w in self.editor_frame.winfo_children():
            w.destroy()
        if entry is None:
            ctk.CTkLabel(self.editor_frame, text="选中一条文本后即可校对",
                         font=(FONT, 11), text_color=MUTED).pack(expand=True, pady=50)
            return

        et = {'sign': '告示牌', 'entity_name': '命名牌 / CustomName',
              'command': '命令方块', 'title': '屏幕标题 / Title',
              'book': '书与笔',
              'item_lore': '物品描述 / Lore', 'command_item': '命令物品 / Command Item',
              'item_name': '物品名称 / Item Name', 'book_title': '书名 / Book Title',
              'scoreboard': '计分板', 'level_name': '世界名称',
              'text_display': '悬浮文字 / Text Display'}
        header = ctk.CTkFrame(self.editor_frame, fg_color="transparent")
        header.pack(fill="x", padx=2, pady=(0, 9))
        ctk.CTkLabel(
            header, text=et.get(entry.text_type, entry.text_type),
            font=(FONT, 10, "bold"), text_color=PRIMARY,
            fg_color=SURFACE_ALT, corner_radius=7, padx=9, pady=5).pack(side="left")
        state_text = _entry_row_values(entry, 0)[-1]
        state_color = SUCCESS if entry.is_translated else MUTED
        ctk.CTkLabel(
            header, text=f"● {state_text}", font=(FONT, 10),
            text_color=state_color).pack(side="right", padx=4)

        original_card = ctk.CTkFrame(
            self.editor_frame, fg_color=SURFACE_ALT, corner_radius=9,
            border_width=1, border_color=BORDER)
        original_card.pack(fill="x", padx=2, pady=(0, 10))
        ctk.CTkLabel(original_card, text="原文", font=(FONT, 10, "bold"),
                     text_color=MUTED, anchor="w").pack(anchor="w", padx=11, pady=(9, 3))
        ctk.CTkLabel(original_card, text=entry.original_text,
                     font=(FONT, 12), text_color=TEXT, anchor="w",
                     wraplength=310, justify="left").pack(
                         anchor="w", fill="x", padx=11, pady=(0, 11))

        meta_card = ctk.CTkFrame(
            self.editor_frame, fg_color="transparent", corner_radius=8,
            border_width=1, border_color=BORDER)
        meta_card.pack(fill="x", padx=2, pady=(0, 12))
        ctk.CTkLabel(meta_card, text=f"地图坐标  {entry.block_x}, {entry.block_y}, {entry.block_z}",
                     font=(FONT, 10), text_color=MUTED).pack(anchor="w", padx=10, pady=4)

        translation_header = ctk.CTkFrame(self.editor_frame, fg_color="transparent")
        translation_header.pack(fill="x", padx=3, pady=(0, 3))
        ctk.CTkLabel(translation_header, text="译文",
                     font=(FONT, 12, "bold"),
                     text_color=TEXT, anchor="w").pack(side="left")
        translation_tip = (
            "多行告示牌请保留换行，应用时按原行写回"
            if getattr(entry, 'related_field_paths', None)
            else ""
        )
        ctk.CTkLabel(translation_header, text=translation_tip,
                     font=(FONT, 9), text_color=MUTED,
                     anchor="e").pack(side="right")
        self.trans_text = ctk.CTkTextbox(self.editor_frame, height=104,
                                         font=(FONT, 12),
                                         border_width=1, border_color=BORDER,
                                         fg_color=SURFACE_ALT,
                                         corner_radius=8, wrap="word")
        self.trans_text.pack(fill="x", padx=2, pady=(3, 8))
        self.trans_text.insert("1.0", entry.translation)
        locked = entry.translation_state == "locked"
        editing = "disabled" if locked or self._is_batch_translating else "normal"
        if locked:
            self.trans_text.configure(state="disabled")

        btn_frame = ctk.CTkFrame(self.editor_frame, fg_color="transparent")
        btn_frame.pack(fill="x", padx=1, pady=(3, 12))
        ctk.CTkButton(btn_frame, text="保存译文",
                       command=self._save_translation, width=98, height=34, state=editing,
                       corner_radius=8,
                       fg_color=PRIMARY, hover_color=PRIMARY_HOVER).pack(side="left", padx=2)
        ctk.CTkButton(btn_frame, text="复制原文",
                       command=lambda: self.clipboard_append(entry.original_text),
                       width=92, height=34, corner_radius=8,
                       fg_color=SURFACE_ALT, hover_color=BORDER,
                       border_width=1, border_color=BORDER,
                       text_color=TEXT).pack(side="left", padx=2)
        ctk.CTkButton(btn_frame, text="清空",
                       command=self._clear_translation, width=66, height=34, state=editing,
                       corner_radius=8,
                       fg_color="transparent", hover_color=SURFACE_ALT,
                       border_width=1, border_color=BORDER,
                       text_color=MUTED).pack(side="left", padx=2)
        review_bar = ctk.CTkFrame(self.editor_frame, fg_color="transparent")
        review_bar.pack(fill="x", padx=1, pady=(0, 12))
        ctk.CTkButton(review_bar, text="确认译文", width=96,
                      state="disabled" if self._is_batch_translating else "normal",
                      command=lambda: self._save_translation("confirmed")).pack(side="left", padx=2)
        ctk.CTkButton(review_bar, text="解除锁定" if locked else "确认并锁定", width=100,
                      state="disabled" if self._is_batch_translating else "normal",
                      command=self._unlock_translation if locked else
                      lambda: self._save_translation("locked")).pack(side="left", padx=2)

    def _commit_review(self, text, state, pending=None, *, unlock=False):
        entry = self._selected_entry
        if entry is None or self._is_batch_translating or self._is_scanning:
            return
        changes = [(entry, text, state, pending)]
        previous = entry.quality_issues, entry.failure_kind
        entry.quality_issues = qa.check(entry.original_text, text, entry.text_type, self.project) if text else []
        entry.failure_kind = ""
        try:
            save_reviews(self.scan_result.map_path, changes, allow_unlock=unlock)
        except Exception as exc:
            entry.quality_issues, entry.failure_kind = previous
            messagebox.showerror("保存译文失败", str(exc))
            return
        apply_translation_changes(changes)
        self._refresh_entry_row(entry)
        self._show_editor(entry)
        self.status_label.configure(text=f"已保存 · {_entry_row_values(entry, 0)[-1]}")
        self._update_buttons()

    def _save_translation(self, state="edited"):
        entry = self._selected_entry
        if entry is None or (entry.translation_state == "locked" and state != "confirmed"):
            return
        text = self.trans_text.get("1.0", "end-1c").strip()
        if state in ("confirmed", "locked") and not text:
            messagebox.showinfo("提示", "请先填写译文")
            return
        if entry.translation_state == "locked":
            self._commit_review(entry.translation, "locked")
        else:
            self._commit_review(text, state if text else "draft")

    def _unlock_translation(self):
        entry = self._selected_entry
        if entry is not None and entry.translation_state == "locked":
            self._commit_review(entry.translation, "confirmed", entry.unconfirmed_import, unlock=True)

    def _clear_translation(self):
        if self._selected_entry is not None and self._selected_entry.translation_state != "locked":
            self._commit_review("", "draft")

    # ─── Batch translate ─────────────────────

    def _on_batch_click(self):
        """Keep the main entry available for opening translation options."""
        self._start_batch_translate()

    def _cancel_batch_translate(self):
        if self._is_batch_translating:
            self._cancel_event.set()
            self.status_label.configure(text="正在取消，等待当前请求结束；已完成译文会保留")
            self._refresh_batch_dialog()

    def _batch_targets(self, scope):
        if scope == "filtered":
            targets = [e for e in self._filtered_entries if not e.is_translated]
        elif scope == "problems":
            targets = [e for e in self._filtered_entries if e.failure_kind or e.quality_issues]
        elif scope == "untranslated":
            targets = [e for e in self._entries if not e.is_translated]
        else:
            targets = list(self._entries)
        locked = sum(getattr(e, "translation_state", "draft") == "locked" for e in targets)
        return [e for e in targets if getattr(e, "translation_state", "draft") != "locked"
                and e.original_text.strip()], locked

    def _refresh_batch_dialog(self):
        dialog = getattr(self, "_batch_dialog", None)
        if dialog is not None and dialog.winfo_exists():
            dialog._refresh_availability()
        summary = getattr(self, "_summary_text", None)
        if summary is not None:
            enabled = self._is_batch_translating or (
                self.scan_result is not None and not self._is_scanning and any(
                    e.translation_state != "locked" and e.original_text.strip() for e in self._entries))
            self.quick_start_btn.configure(state="normal" if enabled else "disabled",
                text="翻译选项" if self._is_batch_translating else "开始翻译…")
            if self._is_batch_translating:
                summary.set("正在翻译…")

    def _start_batch_translate(self):
        current = getattr(self, "_batch_dialog", None)
        if current is not None and current.winfo_exists():
            current.lift()
            current.focus_set()
            return

        dialog = BatchTranslateDialog(self, total=len(self._entries),
                                       untranslated=sum(not e.is_translated for e in self._entries))
        self._batch_dialog = dialog
        try:
            self.wait_window(dialog)
        finally:
            self._batch_dialog = None
        if not dialog.result:
            return
        if self._is_batch_translating or self._is_scanning or not self.scan_result:
            return

        if hasattr(self, "_workbench_prefs"):
            self._workbench_prefs.clear()
            self._refresh_workbench_profile()
        scope = dialog.result["scope"]
        engine = dialog.result["engine"]
        source = dialog.result.get("source", "auto")
        target = dialog.result.get("target", "zh-CN")

        if engine == "OpenAI 兼容":
            profile = dialog.result.get("openai_profile")
            if not profile:
                if not get_openai_profiles():
                    messagebox.showinfo("提示", "还没有大模型配置。\n请先新建一套（API Key / 接口地址 / 模型）。")
                    manager = ProfileManagerDialog(self)
                    self.wait_window(manager)
                    profile = get_active_openai_name()
                    if not profile:
                        return
                else:
                    messagebox.showinfo("提示", "请先在配置下拉中选择要使用的大模型配置。")
                    return
            set_active_openai(profile)  # make selected profile active for this batch
        elif engine == "DeepL" and not is_engine_configured(engine):
            cred_dialog = DeepLConfigDialog(self)
            self.wait_window(cred_dialog)
            if not cred_dialog.result:
                return

        self._trans_engine_label = ENGINES.get(engine, {}).get("label", engine)
        self._trans_engine = engine
        if scope in {"filtered", "problems"}:
            self._apply_filters()
        targets, locked = TranslationTool._batch_targets(self, scope)

        if not targets:
            messagebox.showinfo("提示", f"没有需要翻译的条目，已跳过 {locked} 条锁定译文。" if locked
                                else "没有需要翻译的条目")
            return

        # Guard: if most target "original" texts are already Chinese, the map was
        # previously translated and scanned again — re-translating Chinese as
        # English source would corrupt it. Warn before proceeding.
        def _has_cjk(s):
            return any('一' <= ch <= '鿿' for ch in s)

        cn_targets = sum(1 for e in targets if _has_cjk(e.original_text))
        if cn_targets > 0 and cn_targets >= len(targets) * 0.5:
            if not messagebox.askyesno("检测到中文原文",
                                       f"即将翻译的 {len(targets)} 条中，有 {cn_targets} 条的“原文”已是中文。\n"
                                       "这通常说明地图已翻译过并重新扫描，再次翻译会把中文当英文处理，可能导致乱翻译。\n\n"
                                       "建议：先恢复地图为英文原版，或只翻译确实未翻译的条目。\n\n是否仍要继续？"):
                return

        overwrite_note = "未锁定的已有译文可能被覆盖。\n" if scope in {"all", "problems"} else ""
        if scope == "problems":
            overwrite_note += "问题重译会绕过旧缓存，可能产生 API 费用。\n"
        if locked:
            overwrite_note += f"跳过 {locked} 条锁定译文。\n"
        if not messagebox.askyesno("确认批量翻译",
                                    f"将对 {len(targets)} 条文本进行机器翻译\n"
                                    f"语言: {lang_label(source)} → {lang_label(target)}\n"
                                    f"{overwrite_note}是否继续？"):
            return

        self._is_batch_translating = True
        self._cancel_event.clear()
        self.batch_btn.configure(state="normal", text="翻译选项", fg_color=PRIMARY, hover_color=PRIMARY_HOVER)
        self._set_workspace_badge("翻译中", PRIMARY)
        self.status_label.configure(text=f"正在翻译 0/{len(targets)} ({self._trans_engine_label})...")
        self.progress_bar.set(0)
        self.progress_bar.configure(mode="indeterminate")
        self.progress_bar.start()

        self._trans_progress = 0
        self._trans_display = 0
        self._trans_total = len(targets)
        self._trans_preview = ""
        self._trans_start = time.time()
        self._trans_error = ""
        self._review_only_issues = dialog.result.get("review_only_issues", False)
        self._low_cost = dialog.result.get("low_cost", False)
        self._translation_mode = dialog.result.get("mode")
        self._trial_requested = dialog.result.get("cost_trial", False)
        self._trial_prices = dialog.result.get("prices")
        self._trial_only = False
        self._trial_report = None
        self.scan_btn.configure(state="disabled")
        self.apply_btn.configure(state="disabled")
        self.import_btn.configure(state="disabled")

        # Start recurring UI refresh timer (~100ms interval)
        self._pull_trans_progress()

        texts = [e.original_text for e in targets]
        text_types = [e.text_type for e in targets]
        review = bool(dialog.result.get("review", True))
        threading.Thread(
            target=self._batch_worker,
            args=(targets, texts, source, target, text_types,
                  scope == "problems" or dialog.result.get('ignore_cache', False), None, review),
            daemon=True,
        ).start()

    def _pull_trans_progress(self):
        """Recurring progress monitor — fires every ~100ms during translation."""
        if not self._is_batch_translating:
            return
        if self._cancel_event.is_set():
            self.progress_bar.stop()
            self.status_label.configure(text="正在取消，等待当前请求结束；已完成译文会保留")
            self._after(100, self._pull_trans_progress)
            return
        self._trans_display = self._trans_progress
        if self._trans_display and self.progress_bar.cget("mode") == "indeterminate":
            self.progress_bar.stop()
            self.progress_bar.configure(mode="determinate")
        elapsed = time.time() - self._trans_start
        pct = self._trans_display / self._trans_total if self._trans_total else 0
        self.status_label.configure(
            text=f"翻译 {self._trans_display}/{self._trans_total} ({elapsed:.0f}s, {self._trans_engine_label}) {self._trans_preview}")
        if self._trans_display:
            self.progress_bar.set(pct)
            summary = getattr(self, "_summary_text", None)
            if summary is not None:
                summary.set(f"正在翻译  {pct:.0%}\n{self._trans_display:,} / {self._trans_total:,} 个位置")
        self._after(100, self._pull_trans_progress)

    def _ask_batch_step(self, title, text):
        """Ask on the UI thread while the worker remains cancellable."""
        decision, ready = [], threading.Event()

        def ask():
            try:
                decision.append(False if self._cancel_event.is_set() else
                                messagebox.askyesno(title, text, parent=self))
            finally:
                ready.set()

        self._after(0, ask)
        while not ready.wait(0.1):
            if self._cancel_event.is_set():
                return False
        return bool(decision and decision[0] and not self._cancel_event.is_set())

    def _batch_worker(self, targets, texts, source='auto', target='zh-CN',
                      text_types=None, ignore_cache=False, contexts=None,
                      review=True):
        def pc(current, total, preview):
            self._trans_progress = current
            self._trans_preview = preview

        translations = None
        map_path = getattr(getattr(self, 'scan_result', None), 'map_path', None)
        try:
            project = getattr(self, "project", None)
            self._batch_stats = {}
            if contexts is None and project is not None and self._trans_engine == "OpenAI 兼容":
                contexts = build_contexts(self._entries, targets)
            reuse = None
            request_profile = None
            trial_stats = {}
            if getattr(self, "_trial_requested", False):
                self._trial_only = True
                trial = prepare_trial(texts, source=source, target=target, engine=self._trans_engine,
                                      text_types=text_types, contexts=contexts, project=project,
                                      review=review, mode=getattr(self, "_translation_mode", None),
                                      review_only_issues=getattr(self, "_review_only_issues", False),
                                      low_cost=getattr(self, "_low_cost", False), ignore_cache=ignore_cache,
                                      cancel_event=self._cancel_event, map_path=map_path)
                request_profile = trial["plan"].get("profile")
                translations = list(trial["plan"]["results"])
                prices = getattr(self, "_trial_prices", None)
                price_note = pricing_description(prices)
                approved = not trial["missing"] or self._ask_batch_step(
                    "确认成本试译",
                    f"文本位置 {trial['positions']:,}；独立翻译键 {trial['unique']:,}\n"
                    f"本地缓存命中 {trial['cache_unique']:,} 键 / {trial['cache_positions']:,} 位置\n"
                    f"待请求 {trial['missing']:,} 键；本次分层抽样 {trial['sample_count']} 键。\n"
                    f"试译初翻预计 {trial.get('trial_draft_requests', '未知')} 次请求，精翻和重试另计。\n\n"
                    "试译会发送这些文本并可能产生 API 费用；金额在返回 usage 前未知，"
                    "实际按接口计费，精翻及重试也可能增加费用。\n" + price_note +
                    "\n试译结果会保留，正式翻译会复用。是否开始试译？")
                if approved and not self._cancel_event.is_set():
                    outcome = run_trial(trial, cancel_event=self._cancel_event,
                                        progress_callback=pc, prices=prices)
                    translations, reuse = outcome["translations"], outcome["reuse"]
                    trial_stats = outcome.get("stats", {})
                    self._batch_stats = dict(trial_stats)
                    self._trial_report = outcome["report"]
                    trial_changes = [(entry, value, "draft", None) for entry, value in zip(targets, translations)
                                     if value and entry.translation_state != "locked"]
                    if trial_changes:
                        save_reviews(self.scan_result.map_path, trial_changes)
                        self._after(0, apply_translation_changes, trial_changes)
                    if not self._cancel_event.is_set() and self._trial_report["complete"]:
                        self._trial_only = not self._ask_batch_step(
                            "成本试算结果", format_report(self._trial_report) +
                            "\n\n已保留试译成果。是否继续正式翻译剩余文本？")
            if not getattr(self, "_trial_only", False):
                self._batch_stats = {}
                translations = batch_translate(texts, source=source, target=target,
                                           engine=self._trans_engine,
                                           progress_callback=pc,
                                           cancel_event=self._cancel_event,
                                           text_types=text_types,
                                           ignore_cache=ignore_cache,
                                           project=project,
                                           contexts=contexts,
                                           review=review,
                                           review_only_issues=getattr(self, "_review_only_issues", False),
                                           low_cost=getattr(self, "_low_cost", False),
                                           stats=self._batch_stats,
                                           mode=getattr(self, "_translation_mode", None),
                                           _reuse=reuse, _profile=request_profile,
                                           map_path=map_path)
                self._batch_stats = combine_run_stats(trial_stats, self._batch_stats)
                if reuse:
                    reused_positions = sum(len(trial["plan"]["unique"][key]) for key in reuse)
                    self._batch_stats["trial_reused_positions"] = reused_positions
                    self._batch_stats["local_cache_positions"] = max(0,
                        self._batch_stats.get("local_cache_positions", 0) - reused_positions)
            self._trans_error = get_last_translation_error()
        except Exception as exc:
            project = getattr(self, "project", None)
            if translations is None:
                translations = [None] * len(texts)
            self._trans_error = f"翻译任务异常：{type(exc).__name__}"
        if self._batch_stats:
            self._batch_stats["billing_actual"] = format_actual_costs(
                self._batch_stats, getattr(self, "_trial_prices", None))
        if getattr(self, "_trial_report", None) is not None:
            self._batch_stats["cost_estimate"] = self._trial_report
        self._trans_qa = []
        if project is not None:
            for index, problems in qa.check_batch(texts, translations, text_types, project, target=target):
                if getattr(self, "_trial_only", False) and not translations[index]:
                    continue
                entry = targets[index] if index < len(targets) else None
                number = self._entry_numbers.get(id(entry), index + 1) if entry else index + 1
                self._trans_qa.append((number, problems))
        failures = self._batch_stats.get("failures", {})
        problems_by_index = {i: problems for i, problems in qa.check_batch(
            texts, translations, text_types, project, target=target) if translations[i]}
        if self._batch_stats:
            counts = {}
            for problems in problems_by_index.values():
                for category in {qa.issue_category(p) for p in problems}:
                    counts[category] = counts.get(category, 0) + 1
            self._batch_stats["quality_warning_positions"] = len(problems_by_index)
            self._batch_stats["quality_counts"] = counts
        for index, entry in enumerate(targets):
            if getattr(self, "_trial_only", False) and not translations[index]:
                continue
            if hasattr(entry, "quality_issues"):
                entry.quality_issues = problems_by_index.get(index, entry.quality_issues if not translations[index] else [])
                entry.failure_kind = failures.get(index, "" if translations[index] else "unknown")
        elapsed = time.time() - self._trans_start
        changes = [(entry, text, "draft", None) for entry, text in zip(targets, translations)
                   if text and entry.translation_state != "locked"]
        if changes:
            try:
                save_reviews(self.scan_result.map_path, changes)
            except Exception as exc:
                self._trans_error = f"译文未保存：{exc}"
                changes = []
        if self._batch_stats:
            try:
                changed_ids = {id(e) for e, *_ in changes}
                save_reviews(self.scan_result.map_path,
                             [(e, e.translation, e.translation_state, e.unconfirmed_import)
                              for e in targets if id(e) not in changed_ids])
                save_run_report(self._batch_stats)
            except Exception as exc:
                self._trans_error += f" 统计记录保存失败：{type(exc).__name__}"
        success = len(changes)
        fail = len(translations) - success
        cancelled = self._cancel_event.is_set()
        self._after(0, self._batch_complete, success, fail, elapsed, cancelled, changes)

    def _batch_complete(self, success, fail, elapsed=0.0, cancelled=False, changes=()):
        selected = self._selected_entry
        unsaved = None
        if selected is not None:
            current = self.trans_text.get("1.0", "end-1c")
            if current != selected.translation:
                unsaved = current
        apply_translation_changes(changes)
        self._is_batch_translating = False
        self.batch_btn.configure(state="normal", text="翻译选项",
                                 fg_color=PRIMARY, hover_color=PRIMARY_HOVER)
        self.scan_btn.configure(state="normal")
        self.progress_bar.stop()
        self.progress_bar.configure(mode="determinate")
        self.progress_bar.set(self._trans_progress / self._trans_total if self._trans_total else 0)
        self._apply_filters()
        if selected is not None:
            self._show_editor(selected)
            if unsaved is not None and selected.translation_state != "locked":
                self.trans_text.delete("1.0", "end")
                self.trans_text.insert("1.0", unsaved)
        self._update_buttons()
        if getattr(self, "_trial_only", False):
            self.status_label.configure(text=f"试算已结束，已保留 {success} 个位置的译文；正式翻译未开始")
            self._set_workspace_badge("地图已载入", SUCCESS)
            if not cancelled and getattr(self, "_trial_report", None):
                message = format_report(self._trial_report)
                actual = getattr(self, "_batch_stats", {}).get("billing_actual")
                if actual:
                    message += "\n实际任务费用估算（截至停止）：" + format_cost(actual["actual_task"])
                if self._trans_error:
                    message += "\n\n" + self._trans_error
                messagebox.showinfo("试算已结束", message, parent=self)
            return
        if cancelled:
            msg = f"翻译已取消，已完成 {success} 条。用时 {elapsed:.0f} 秒"
        elif success == 0:
            msg = f"未获得有效译文，待翻译 {fail} 条。"
        else:
            msg = f"批量翻译完成！成功 {success} 条" + (f"，{fail} 条失败" if fail else "")
            msg += f"。用时 {elapsed:.0f} 秒"
        self.status_label.configure(text=msg)
        stats = getattr(self, "_batch_stats", {})
        summary = getattr(self, "_summary_text", None)
        if summary is not None:
            detail = [f"成功 {success:,}  ·  失败 {fail:,}", f"用时 {elapsed:.1f} 秒"]
            if stats:
                detail.extend(f"{label}  {stats[key]:,}" for key, label in
                              (("unique", "独立条目"), ("requests", "API 请求"),
                               ("billed_characters", "计费字符"), ("quality_warning_positions", "质检异常"))
                              if isinstance(stats.get(key), int))
            summary.set(("已取消" if cancelled else "翻译结束") + "\n" + "\n".join(detail))
        if stats:
            def value(key):
                result = stats.get(key)
                return str(result) if result is not None else "未知"
            msg += (f"\n位置 {value('positions')} · 独立条目 {value('unique')} · 本地缓存位置 {value('local_cache_positions')}"
                    f"\nAPI 请求 {value('requests')} · 重试 {value('retries')}")
            if stats.get("engine") == "DeepL":
                billed = value('billed_characters')
                if stats.get("billed_characters") is not None and not stats.get("billed_characters_complete"):
                    billed += "（仅已返回部分，其余未知）"
                msg += (f"\n计费字符 {billed}"
                        "\nToken：不适用（DeepL 按字符计费）"
                        "\n费用：未知（未获取账户费率及账单）"
                        f"\n用时 {value('elapsed_seconds')} 秒")
            else:
                msg += (f"\n输入 Token {value('input_tokens')} · 输出 Token {value('output_tokens')}"
                        f"\n服务端缓存 Token {value('server_cached_tokens')} · 推理 Token {value('reasoning_tokens')}"
                        f"\nusage 响应 {value('usage_responses')} · 用时 {value('elapsed_seconds')} 秒"
                        f"\nusage 完整：{'是' if stats.get('usage_complete') else '否，Token 仅汇总已返回记录'}")
            msg += (f"\n质检异常 {value('quality_warning_positions')} · {stats.get('quality_counts', {})}"
                    f"\n失败分类 {stats.get('failure_counts', {})}")
        billing = stats.get("billing_actual")
        if billing and stats.get("engine") != "DeepL":
            msg += "\n试译费用（实际 usage）：" + format_cost(billing["trial"])
            forecast = getattr(self, "_trial_report", None)
            if forecast and forecast.get("billing"):
                msg += "\n试算时预计剩余费用：" + format_cost(forecast["billing"]["remaining"])
                msg += "\n试算时预计总费用：" + format_cost(forecast["billing"]["total"])
            msg += "\n实际任务费用估算（含试译）：" + format_cost(billing["actual_task"])
            msg += "\n仅按已返回 usage 和所选价格估算，以服务商账单为准。"
        if fail and self._trans_error and not cancelled:
            msg += f"\n\n原因：{self._trans_error}\n已有译文未清空。修正配置或网络后选择“未翻译”重试。"
        qa_report = getattr(self, "_trans_qa", None) or []
        if qa_report and not cancelled:
            first_number, first_issues = qa_report[0]
            msg += (f"\n\n质检：{len(qa_report)} 条需要检查。"
                    f"例如第 {first_number} 条：{first_issues[0]}")
        if cancelled:
            self._set_workspace_badge("翻译已取消", MUTED)
        else:
            self._set_workspace_badge("地图已载入" if success else "翻译失败",
                                      SUCCESS if success else DANGER)
        if not cancelled:
            if success == 0:
                messagebox.showwarning("翻译失败", msg)
            else:
                messagebox.showinfo("批量翻译完成", msg)

    # ─── Export / Import ─────────────────────

    def _export_json(self):
        if not self.scan_result:
            return
        path = filedialog.asksaveasfilename(title="保存翻译文件", defaultextension=".json",
                                             filetypes=[("JSON files", "*.json")],
                                             initialfile=f"{self.scan_result.map_name}_文本翻译.json")
        if not path:
            return
        try:
            export_json(self.scan_result, path)
            messagebox.showinfo("导出成功", f"翻译已导出到:\n{path}")
        except Exception as e:
            messagebox.showerror("导出失败", str(e))

    def _export_csv(self):
        if not self.scan_result:
            return
        path = filedialog.asksaveasfilename(title="保存翻译 CSV", defaultextension=".csv",
                                             filetypes=[("CSV files", "*.csv")],
                                             initialfile=f"{self.scan_result.map_name}_文本翻译.csv")
        if not path:
            return
        try:
            export_csv(self.scan_result, path)
            messagebox.showinfo("导出成功", f"翻译已导出到:\n{path}")
        except Exception as e:
            messagebox.showerror("导出失败", str(e))

    def _import_translations(self):
        if self._is_batch_translating or self._is_scanning:
            return
        if not self.scan_result:
            return
        path = filedialog.askopenfilename(title="导入翻译文件",
                                           filetypes=[("JSON/CSV", "*.json *.csv")])
        if not path:
            return
        try:
            entries = import_csv(path) if path.endswith('.csv') else import_json(path)
            selected = self._selected_entry
            previous = (selected.translation, selected.translation_state, selected.unconfirmed_import) if selected else None
            n = apply_translations_from_dict(entries, self.scan_result, save=save_reviews)
            issues = dict(qa.check_batch([e.original_text for e in self._entries],
                [e.translation for e in self._entries], [e.text_type for e in self._entries], self.project))
            for index, entry in enumerate(self._entries):
                entry.quality_issues = issues.get(index, []) if entry.translation else []
            self._apply_filters()
            if selected and previous != (selected.translation, selected.translation_state, selected.unconfirmed_import):
                self._show_editor(selected)
            self._update_buttons()
            t = self.scan_result.translated_count
            self.status_label.configure(text=f"导入完成！匹配 {n} 条，共 {t}/{self.scan_result.total_count} 条已翻译")
            self._set_workspace_badge("译文已导入", SUCCESS if n else MUTED)
            messagebox.showinfo("导入成功", f"匹配到 {n}/{len(entries)} 条翻译\n共 {t}/{self.scan_result.total_count} 条已翻译")
        except Exception as e:
            messagebox.showerror("导入失败", str(e))

    # ─── Apply ───────────────────────────────

    def _start_apply(self):
        if self._is_scanning or self._is_batch_translating:
            return
        if self._writeback_dialog is not None and self._writeback_dialog.winfo_exists():
            self._writeback_dialog.lift()
            return
        self._writeback_dialog = WritebackDialog(self, self.scan_result)

    # ─── Guide ──────────────────────────────

    def _generate_guide(self):
        if not self.scan_result:
            return
        path = filedialog.asksaveasfilename(title="保存替换指南", defaultextension=".html",
                                             filetypes=[("HTML files", "*.html")],
                                             initialfile=f"{self.scan_result.map_name}_替换指南.html")
        if not path:
            return
        try:
            generate_replacement_guide(self.scan_result, path)
            messagebox.showinfo("生成成功", f"替换指南已生成:\n{path}")
        except Exception as e:
            messagebox.showerror("生成失败", str(e))

    # ─── Buttons ────────────────────────────

    def _update_buttons(self):
        has_data = self.scan_result and len(self._entries) > 0
        s = "normal" if has_data else "disabled"
        self.export_json_btn.configure(state=s)
        self.export_csv_btn.configure(state=s)
        self.import_btn.configure(state=s)
        self.guide_btn.configure(state=s)
        self.batch_btn.configure(state="normal")
        self.apply_btn.configure(state="disabled" if self._is_scanning else "normal")
        if self._is_batch_translating:
            self.apply_btn.configure(state="disabled")
            self.import_btn.configure(state="disabled")
        self._refresh_batch_dialog()

    # ─── Close ──────────────────────────────

    def _on_close(self):
        """Clean shutdown — cancel pending after() callbacks, then destroy."""
        if self._writeback_dialog is not None and self._writeback_dialog.winfo_exists() and self._writeback_dialog.busy:
            self._writeback_dialog.request_close()
            return
        if self._is_scanning or self._is_batch_translating:
            if not messagebox.askokcancel("确认退出", "正在处理中，确定要退出吗？"):
                return
        self._running = False
        for aid in self._after_ids:
            try:
                self.after_cancel(aid)
            except Exception:
                pass
        self._after_ids.clear()
        self.destroy()


class WritebackDialog(ctk.CTkToplevel):
    STATUS = {
        'ready': '待写入', 'already_target': '已是目标值', 'changed': '内容冲突',
        'not_found': '定位失败', 'ambiguous': '定位冲突', 'protected': '受保护',
        'unsupported': '不支持', 'skipped': '跳过', 'pending': '待处理',
        'not_checked': '未复查', 'written': '已写入并验收', 'failed': '失败',
    }
    TASK_STATE = {
        'created': '未复制', 'copying': '复制未完成', 'preflighting': '预检未完成',
        'planned': '待回写', 'applying': '回写未确认', 'paused': '已暂停',
        'partial': '部分完成', 'apply_failed': '回写未完成', 'failed': '准备失败',
        'unreadable': '任务不可读', 'applied': '已完成',
    }

    def __init__(self, parent, scan):
        super().__init__(parent)
        self.title('安全回写')
        self.configure(fg_color=APP_BG)
        self.transient(parent)
        self.grab_set()
        self.protocol('WM_DELETE_WINDOW', self.request_close)
        self.scan = scan
        self.busy = False
        self.cancel = threading.Event()
        self.events = Queue()
        self.tasks = []
        self.task = None
        self.rows = {}
        self.copy_path = None
        self._cancellable = False
        self._action = None

        panel = ctk.CTkFrame(self, fg_color='transparent')
        panel.pack(fill='both', expand=True, padx=18, pady=16)
        ctk.CTkLabel(panel, text='安全回写', text_color=TEXT,
                     font=(FONT, 18, 'bold')).pack(anchor='w')
        picker = ctk.CTkFrame(panel, fg_color='transparent')
        picker.pack(fill='x', pady=(8, 8))
        self.task_picker = ttk.Combobox(picker, state='disabled', width=32, style='App.TCombobox')
        self.task_picker.pack(side='left', fill='x', expand=True, padx=(0, 8))
        self.task_picker.bind('<<ComboboxSelected>>', self._select_task)
        self.resume_btn = ctk.CTkButton(picker, text='继续任务', width=86,
                                       command=self._resume_selected)
        self.resume_btn.pack(side='left', padx=(0, 6))
        self.restart_btn = ctk.CTkButton(picker, text='重新开始', width=86,
                                         command=self._restart_selected)
        self.restart_btn.pack(side='left', padx=(0, 6))
        self.new_btn = ctk.CTkButton(picker, text='新建回写任务', width=116, command=self._new_task)
        self.new_btn.pack(side='left')
        self.summary = ctk.CTkLabel(panel, text='', text_color=TEXT, anchor='w',
                                    justify='left', wraplength=700)
        self.summary.pack(fill='x', pady=(0, 6))

        table = ctk.CTkFrame(panel, fg_color=SURFACE, corner_radius=6)
        table.pack(fill='both', expand=True)
        self.tree = ttk.Treeview(table, style='App.Treeview', show='headings', selectmode='browse',
                                 columns=('status', 'original', 'translation', 'reason'))
        for column, label, width in (('status', '状态', 114), ('original', '原文', 170),
                                     ('translation', '译文', 170), ('reason', '原因', 250)):
            self.tree.heading(column, text=label)
            self.tree.column(column, width=width, minwidth=75, stretch=column != 'status')
        self.tree.bind('<<TreeviewSelect>>', self._show_detail)
        self.tree.pack(side='left', fill='both', expand=True)
        scrollbar = ttk.Scrollbar(table, orient='vertical', command=self.tree.yview,
                                  style='App.Vertical.TScrollbar')
        scrollbar.pack(side='right', fill='y')
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.detail = ctk.CTkLabel(panel, text='', text_color=MUTED, anchor='w',
                                   justify='left', wraplength=700)
        self.detail.pack(fill='x', pady=(5, 3))
        self.progress = ctk.CTkProgressBar(panel, progress_color=PRIMARY)
        self.progress.pack(fill='x', pady=(1, 4))
        self.progress.set(0)
        self.status = ctk.CTkLabel(panel, text='', text_color=MUTED, anchor='w',
                                   justify='left', wraplength=700)
        self.status.pack(fill='x')

        actions = ctk.CTkFrame(panel, fg_color='transparent')
        actions.pack(fill='x', pady=(8, 0))
        self.close_btn = ctk.CTkButton(actions, text='关闭', width=84, command=self.request_close)
        self.close_btn.pack(side='right', padx=(8, 0))
        self.action_btn = ctk.CTkButton(actions, text='确认回写', command=self._run_action)
        self.action_btn.pack(side='right')
        self.open_btn = ctk.CTkButton(actions, text='打开汉化地图目录', command=self._open_copy)
        self.open_btn.pack(side='left')
        fit_window(self, 930, 620, parent=parent, minimum=(770, 535))
        self._run('正在查找未完成任务…', list_pending_tasks, self._show_tasks)

    def _run(self, message, work, on_result, *, cancellable=False):
        self.busy = True
        self._cancellable = cancellable
        self.cancel.clear()
        self._action = None
        self.copy_path = None
        self.status.configure(text=message)
        self.progress.configure(mode='indeterminate')
        self.progress.start()
        self._update_controls()

        def worker():
            try:
                self.events.put(('done', work()))
            except Exception as exc:
                self.events.put(('error', str(exc)))

        threading.Thread(target=worker, daemon=True).start()
        self.after(50, self._poll, on_result)

    def _poll(self, on_result):
        while True:
            try:
                kind, payload = self.events.get_nowait()
            except Empty:
                self.after(50, self._poll, on_result)
                return
            if kind == 'progress':
                message, fraction = payload
                if not self.cancel.is_set():
                    self.status.configure(text=message)
                if fraction is not None:
                    self.progress.stop()
                    self.progress.configure(mode='determinate')
                    self.progress.set(fraction)
                continue
            if kind == 'task':
                self.task, source = payload
                self._remember_task(state='created', source=source, copy_path=None, error=None)
                continue
            self.progress.stop()
            self.progress.configure(mode='determinate')
            if not self._cancellable:
                self.progress.set(0)
            self.busy = False
            self._cancellable = False
            if kind == 'done':
                on_result(payload)
            else:
                if self.task is not None and any(item['task'] == self.task and item['state'] == 'created'
                                                 for item in self.tasks):
                    self._remember_task(state='failed', error=payload)
                self.status.configure(text=payload)
            self._update_controls()
            return

    def _selected(self):
        index = self.task_picker.current()
        return self.tasks[index] if 0 <= index < len(self.tasks) else None

    def _update_controls(self):
        selected = self._selected()
        can_resume = selected is not None and selected['state'] in EXECUTABLE_STATES
        can_restart = selected is not None and selected['state'] != 'unreadable'
        can_create = self.scan is not None and self.scan.translated_count > 0
        self.task_picker.configure(state='readonly' if self.tasks and not self.busy else 'disabled')
        for widget, enabled in ((self.resume_btn, can_resume), (self.restart_btn, can_restart),
                                (self.new_btn, can_create), (self.action_btn, self._action is not None),
                                (self.open_btn, self.copy_path is not None)):
            widget.configure(state='normal' if enabled and not self.busy else 'disabled')
        self.close_btn.configure(text='安全取消' if self._cancellable else '关闭',
                                 state='normal' if not self.busy or
                                 (self._cancellable and not self.cancel.is_set()) else 'disabled')

    def _fill_picker(self, selected_index):
        self.task_picker.configure(values=[
            f"{Path(item['source']).name or item['task'].task_id[:8]} · "
            f"{self.TASK_STATE.get(item['state'], item['state'])} · {item['task'].task_id[:8]}"
            for item in self.tasks])
        if self.tasks:
            self.task_picker.current(selected_index)

    def _remember_task(self, **fields):
        for index, item in enumerate(self.tasks):
            if item['task'] == self.task:
                item.update(fields)
                break
        else:
            index = 0
            self.tasks.insert(0, dict(task=self.task, **fields))
        self._fill_picker(index)

    def _show_tasks(self, tasks):
        self.tasks = tasks
        self._fill_picker(0)
        if tasks:
            self._select_task()
        else:
            self.task_picker.set('没有未完成的任务')
            self.status.configure(text='选择「新建回写任务」' if
                                  self.scan is not None and self.scan.translated_count else
                                  '扫描地图并填写或导入译文后，即可新建任务。')

    def _select_task(self, _event=None):
        item = self._selected()
        if item is None:
            return
        self.task, self.copy_path, self._action = None, None, None
        self._populate([])
        self.summary.configure(text=item['copy_path'] or item['source'])
        if item['error']:
            message = item['error']
        elif item['state'] in EXECUTABLE_STATES:
            message = '继续前会从副本重新读取条目。'
        else:
            message = '此任务尚未完成准备或提交确认，请重新开始并生成新的工作副本。'
        self.status.configure(text=message)
        self._update_controls()

    def _new_task(self):
        if self.scan is not None and self.scan.translated_count:
            self._prepare(Path(self.scan.map_path), lambda: create_task(self.scan))

    def _restart_selected(self):
        item = self._selected()
        if item is not None:
            self._prepare(Path(item['source']), lambda: restart_task(item['task']))

    def _prepare(self, source, make_task):
        source = source.absolute()
        output_parent = filedialog.askdirectory(parent=self, title='选择汉化地图输出位置',
                                                initialdir=str(source.parent), mustexist=True)
        if not output_parent:
            return
        output = Path(output_parent) / f'{source.name}_汉化'
        if not messagebox.askyesno('确认复制', f'请先关闭游戏中的原地图。\n\n'
                                   f'将在所选位置创建「{output.name}」。如已存在，会另建编号目录。',
                                   parent=self):
            return
        self._populate([])
        self.task = None
        self.summary.configure(text=str(output))

        def work():
            task = make_task()
            self.events.put(('task', (task, str(source))))
            preview = prepare_task(task, output, confirmed_closed=True,
                                   progress_callback=lambda msg: self.events.put(('progress', (msg, None))))
            return task, preview

        self._run('正在复制并校验地图…', work, self._show_preview)

    def _resume_selected(self):
        item = self._selected()
        if item is not None:
            self._resume(item['task'])

    def _resume(self, task):
        self._run('正在读取工作副本并重新检查…', lambda: (task, inspect_task(task)), self._show_preview)

    def _populate(self, rows):
        self.tree.delete(*self.tree.get_children())
        self.rows = {row['entry_id']: row for row in rows}
        self.detail.configure(text='')
        for row in sorted(rows, key=lambda item: item['status'] in ('ready', 'already_target', 'written')):
            self.tree.insert('', 'end', iid=row['entry_id'],
                             values=(self.STATUS.get(row['status'], row['status']),
                                     _entry_preview(row['original_text'], 100),
                                     _entry_preview(row['translation'], 100),
                                     _entry_preview(row['reason'], 125)))

    def _show_detail(self, _event=None):
        selection = self.tree.selection()
        row = self.rows.get(selection[0]) if selection else None
        self.detail.configure(text=(f"{row['source_file']} · {row['field_path']}\n"
                                    f"{_entry_preview(row['reason'], 180)}") if row else '')

    def _show_preview(self, payload):
        self.task, preview = payload
        if preview.get('state') == 'planned':
            self._remember_task(state='planned', copy_path=preview['copy_path'])
        rows = preview['entries']
        ready = sum(row['status'] == 'ready' for row in rows)
        already = sum(row['status'] == 'already_target' for row in rows)
        conflicts = sum(row['status'] in CONFLICTS for row in rows)
        skipped = len(rows) - ready - already - conflicts
        self._populate(rows)
        self.summary.configure(text=f"{preview['copy_path']}\n待写入 {ready} · 已是目标值 {already}"
                                    f" · 冲突 {conflicts} · 其他跳过 {skipped}")
        self.action_btn.configure(text='确认回写' if ready else '确认验收')
        self._action = self._execute if ready or already else None
        self.status.configure(text='请关闭游戏中的工作副本，确认后开始。' if self._action else
                              '没有可安全写入或验收的条目。')

    def _run_action(self):
        if self._action is not None:
            self._action()

    def _execute(self):
        task = self.task

        def progress(done, total, relative):
            self.events.put(('progress', (f'已处理 {done}/{total} 个文件 · {relative}', done / total)))

        self._run('正在复查并回写工作副本…',
                  lambda: execute_task(task, cancel_requested=self.cancel.is_set,
                                       progress_callback=progress),
                  self._show_result, cancellable=True)

    def _show_result(self, result):
        self._remember_task(state=result['state'], copy_path=result['copy_path'], error=result['stopped'])
        rows = []
        for item in result['entries']:
            status = item['recheck_status']
            if item['verification_status'] == 'verified':
                status = 'written' if item['write_status'] == 'replaced' else 'already_target'
            elif item['verification_status'] in ('failed', 'blocked') or status == 'unsupported':
                status = 'failed'
            elif status == 'not_checked':
                status = item['preflight_status']
            rows.append({**self.rows[item['entry_id']], **item, 'status': status})
        self._populate(rows)
        self.summary.configure(text=f"{result['copy_path']}\n写入并验收 {result['applied']}"
                                    f" · 已是目标值 {result['already_target']} · 冲突 {result['conflicts']}"
                                    f" · 失败 {result['failed']} · 跳过 {result['skipped']}"
                                    f" · 待处理 {result['pending']}")
        if result['stopped']:
            self.status.configure(text=f"已停止。{result['stopped']}。请保留工作副本和备份。")
        elif result['cancelled']:
            self.status.configure(text='已安全暂停。继续时会重新检查工作副本。')
        else:
            self.progress.set(1)
            self.status.configure(text='本次处理完成。')
            if result['verified']:
                self.copy_path = result['copy_path']
        if not result['stopped'] and result['state'] != 'applied':
            task = self.task
            self.action_btn.configure(text='继续任务')
            self._action = lambda: self._resume(task)

    def _open_copy(self):
        if self.copy_path is not None:
            try:
                os.startfile(self.copy_path)
            except OSError as exc:
                self.status.configure(text=f'无法打开目录：{exc}')

    def request_close(self):
        if not self.busy:
            self.destroy()
        elif self._cancellable:
            self.cancel.set()
            self.status.configure(text='正在等待当前文件验收和记录完成…')
            self._update_controls()


class DeepLConfigDialog(ctk.CTkToplevel):
    """DeepL credential editor; can test unsaved values with one tiny request."""
    def __init__(self, parent):
        super().__init__(parent)
        self.configure(fg_color=APP_BG)
        self.result = None
        self._config = dict(get_engine_config("DeepL"))
        self._testing = False
        info = ENGINES["DeepL"]
        self.title("DeepL 翻译配置")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()
        body = ctk.CTkScrollableFrame(self, fg_color="transparent")
        ctk.CTkLabel(body, text="DeepL 翻译配置",
                     font=(FONT, 15, "bold"), text_color=TEXT).pack(pady=(15, 8))
        self._entries = {}
        self._secret_vars = {}
        self._secret_checks = {}
        frame = ctk.CTkFrame(body, fg_color="transparent")
        frame.pack(padx=24, fill="x")
        for field in info.get("config_fields", []):
            key = field["key"]
            ctk.CTkLabel(frame, text=field.get("label", key), font=(FONT, 11)).pack(anchor="w")
            entry = ctk.CTkEntry(frame, show="*" if field.get("secret") else "")
            entry.pack(fill="x", pady=(0, 6))
            if self._config.get(key):
                entry.insert(0, str(self._config[key]))
            self._entries[key] = entry
            if field.get("secret"):
                variable = ctk.BooleanVar(value=False)
                self._secret_vars[key] = variable
                checkbox = ctk.CTkCheckBox(frame, text="显示密钥", variable=variable, font=(FONT, 11),
                                         command=lambda e=entry, v=variable: e.configure(show="" if v.get() else "*"))
                checkbox.pack(anchor="w", pady=(0, 8))
                self._secret_checks[key] = checkbox
        try:
            endpoint = deepl_endpoint(self._config)
        except ValueError:
            endpoint = DEEPL_FREE_URL
        self._endpoint = ctk.StringVar(value=endpoint)
        ctk.CTkLabel(frame, text="官方 API 地址", font=(FONT, 11)).pack(anchor="w")
        ctk.CTkOptionMenu(frame, variable=self._endpoint, values=[DEEPL_FREE_URL, DEEPL_PRO_URL],
                          width=380, **OPTION_COLORS).pack(fill="x", pady=(0, 8))
        ctk.CTkLabel(frame, text="默认第一项为 API Free/Developer；API Pro 请选择第二项。\n"
                     "测试只发送 Hello（英译简体中文），约 5 个输入字符，计入账户用量。",
                     font=(FONT, 11), text_color=MUTED,
                     wraplength=400, justify="left").pack(anchor="w", pady=(0, 10))
        self._usage_status = ctk.CTkLabel(frame, text='额度：未查询', font=(FONT, 11),
                                          wraplength=400, justify='left')
        self._usage_status.pack(fill='x', pady=(0, 4))
        self._usage_btn = ctk.CTkButton(frame, text='刷新额度', width=100, command=self._refresh_usage)
        self._usage_btn.pack(anchor='w', pady=(0, 8))
        self._test_status = ctk.CTkLabel(frame, text="", font=(FONT, 11),
                                         wraplength=400, justify="left")
        self._test_status.pack(fill="x", pady=(0, 8))
        buttons = ctk.CTkFrame(self, fg_color="transparent")
        buttons.pack(side="bottom", pady=(8, 12))
        self._test_btn = ctk.CTkButton(buttons, text="测试连接", command=self._test_connection, width=100)
        self._test_btn.pack(side="left", padx=5)
        self._save_btn = ctk.CTkButton(buttons, text="保存", command=self._confirm, width=100,
                                       fg_color=PRIMARY, hover_color=PRIMARY_HOVER)
        self._save_btn.pack(side="left", padx=5)
        ctk.CTkButton(buttons, text="取消", command=self.destroy, width=100,
                       fg_color=SURFACE_ALT, hover_color=BORDER, text_color=TEXT).pack(side="left", padx=5)
        body.pack(fill="both", expand=True, padx=(8, 4))
        fit_window(self, 510, 510, parent=parent)

    def _read_config(self):
        values = dict(self._config)
        for key, entry in self._entries.items():
            value = entry.get().strip()
            if not value:
                messagebox.showwarning("引擎配置", "请填写所有配置项。", parent=self)
                return None
            values[key] = value
        values["base_url"] = self._endpoint.get()
        try:
            deepl_endpoint(values)
        except ValueError as exc:
            messagebox.showwarning("DeepL 地址", str(exc), parent=self)
            return None
        return values

    def _test_connection(self):
        if self._testing:
            return
        values = self._read_config()
        if values is None:
            return
        self._testing = True
        self._test_btn.configure(state="disabled", text="测试中…")
        self._usage_btn.configure(state="disabled")
        self._save_btn.configure(state="disabled")
        self._test_status.configure(text="正在发送 5 字符中文翻译测试…", text_color=MUTED)

        def worker():
            try:
                ok, message = test_deepl_connection(values)
            except Exception:
                ok, message = False, "DeepL 测试未完成，请检查接口配置和网络通道。"
            try:
                self.after(0, self._finish_connection_test, ok, message)
            except (tk.TclError, RuntimeError):
                pass
        threading.Thread(target=worker, daemon=True).start()

    def _finish_connection_test(self, ok, message):
        self._testing = False
        self._test_btn.configure(state="normal", text="测试连接")
        self._usage_btn.configure(state="normal")
        self._save_btn.configure(state="normal")
        self._test_status.configure(text=message, text_color=SUCCESS if ok else DANGER)

    def _refresh_usage(self):
        if self._testing:
            return
        values = self._read_config()
        if values is None:
            return
        self._testing = True
        self._usage_btn.configure(state='disabled')
        self._test_btn.configure(state='disabled')
        self._save_btn.configure(state='disabled')
        self._usage_status.configure(text='正在查询额度…', text_color=MUTED)

        def worker():
            try:
                usage, error = get_deepl_usage(values)
            except Exception:
                usage, error = None, '额度查询失败，请检查网络通道'
            try:
                self.after(0, self._finish_usage, usage, error)
            except (tk.TclError, RuntimeError):
                pass
        threading.Thread(target=worker, daemon=True).start()

    def _finish_usage(self, usage, error):
        self._testing = False
        self._usage_btn.configure(state='normal')
        self._test_btn.configure(state='normal')
        self._save_btn.configure(state='normal')
        if usage is None:
            self._usage_status.configure(text=error, text_color=DANGER)
            return
        limit = '未设上限' if usage['limit'] == 1000000000000 else f"{usage['limit']:,}"
        remaining = '未设上限' if usage['limit'] == 1000000000000 else f"{usage['remaining']:,}"
        text = f"已用 {usage['used']:,} / 总额度 {limit} / 剩余 {remaining} 字符"
        if usage.get('key_remaining') is not None and usage['key_remaining'] < usage['remaining']:
            text += f"\n当前密钥剩余 {usage['key_remaining']:,} 字符"
        self._usage_status.configure(text=text, text_color=TEXT)

    def _confirm(self):
        if self._testing:
            return
        values = self._read_config()
        if values is None:
            return
        try:
            set_engine_config("DeepL", values)
        except OSError:
            messagebox.showerror("保存失败", "无法写入用户配置目录，请检查写入权限。", parent=self)
            return
        self.result = values
        self.destroy()


class ProfileManagerDialog(ctk.CTkToplevel):
    """Manage saved OpenAI-compatible model profiles: list / switch / add / delete."""
    def __init__(self, parent):
        super().__init__(parent)
        self.configure(fg_color=APP_BG)
        self.result = None
        self.title("大模型配置管理")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        ctk.CTkLabel(self, text="已保存的大模型配置",
                     font=(FONT, 15, "bold"),
                     text_color=TEXT).pack(pady=(15, 5))

        self._tree = ttk.Treeview(self, style="App.Treeview",
                                  columns=("name", "model"), show="tree headings",
                                  height=6)
        self._tree.heading("#0", text="配置名")
        self._tree.heading("name", text="配置名")
        self._tree.heading("model", text="模型")
        self._tree.column("#0", width=0, stretch=False)
        self._tree.column("name", width=140)
        self._tree.column("model", width=160)

        btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        btn_frame.pack(side="bottom", pady=(0, 15))
        ctk.CTkButton(btn_frame, text="设为当前", command=self._activate,
                       fg_color=PRIMARY, hover_color=PRIMARY_HOVER,
                       width=90).pack(side="left", padx=5)
        ctk.CTkButton(btn_frame, text="新建配置", command=self._add_new,
                       fg_color=SUCCESS, hover_color=SUCCESS_HOVER, width=90).pack(side="left", padx=5)
        ctk.CTkButton(btn_frame, text="删除", command=self._delete,
                       fg_color=DANGER, hover_color=DANGER_HOVER, width=70).pack(side="left", padx=5)
        ctk.CTkButton(btn_frame, text="关闭", command=self.destroy, width=70,
                       fg_color=SURFACE_ALT, hover_color=BORDER,
                       text_color=TEXT).pack(side="left", padx=5)

        self._tree.pack(fill="both", expand=True, padx=30, pady=(10, 8))
        self._populate()
        fit_window(self, 480, 380, parent=parent)

    def _populate(self):
        self._tree.delete(*self._tree.get_children())
        profiles = get_openai_profiles()
        active = get_active_openai_name()
        for name in profiles:
            cfg = get_openai_profile(name)
            model = cfg.get("model", "—")
            self._tree.insert("", "end", iid=name, text=name,
                              values=(name, f"{model}{'  [当前]' if name == active else ''}"))
        if getattr(self, "_empty_hint", None):
            self._empty_hint.destroy()
            self._empty_hint = None
        if not profiles:
            self._empty_hint = ctk.CTkLabel(self, text="尚未保存任何配置，请点击「新建配置」添加。",
                                            font=(FONT, 11),
                                            text_color=MUTED)
            self._empty_hint.pack(pady=(5, 5))

    def _activate(self):
        sel = self._tree.selection()
        if not sel:
            messagebox.showinfo("提示", "请先选择要切换的配置")
            return
        set_active_openai(sel[0])
        self._populate()

    def _delete(self):
        sel = self._tree.selection()
        if not sel:
            messagebox.showinfo("提示", "请先选择要删除的配置")
            return
        name = sel[0]
        if not messagebox.askyesno("确认删除", f"确定删除配置「{name}」吗？\n删除后不可恢复。"):
            return
        delete_openai_profile(name)
        self._populate()
        if not get_openai_profiles():
            messagebox.showinfo("提示", "已删除最后一个配置。\n可点击「新建配置」添加新的大模型。")

    def _add_new(self):
        dlg = ProfileEditDialog(self, is_new=True)
        self.wait_window(dlg)
        if dlg.result:
            name = dlg.result.pop("profile_name", "default").strip() or "default"
            add_openai_profile(name, dlg.result)
            self._populate()


class ProfileEditDialog(ctk.CTkToplevel):
    """Form to create a new OpenAI profile (name + api_key + base_url + model)."""
    def __init__(self, parent, is_new=True):
        super().__init__(parent)
        self.configure(fg_color=APP_BG)
        self.result = None
        self.title("新建大模型配置")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        body = ctk.CTkScrollableFrame(self, fg_color="transparent")

        ctk.CTkLabel(body, text="新建大模型配置",
                     font=(FONT, 15, "bold"),
                     text_color=TEXT).pack(pady=(15, 5))

        info = ENGINES["OpenAI 兼容"]
        url = info.get("config_url", "")
        if url:
            ctk.CTkLabel(body, text=url, font=(FONT, 11),
                         text_color=MUTED).pack(pady=(0, 5))

        frame = ctk.CTkFrame(body, fg_color="transparent")
        frame.pack(padx=30, fill="x")

        self._entries = {}
        fields = [{"key": "profile_name", "label": "配置名称",
                   "placeholder": "如：DeepSeek / OpenAI / 通义千问"}] + info["config_fields"]
        for field in fields:
            key = field["key"]
            label_text = field.get("label", key)
            placeholder = field.get("placeholder", f"输入{label_text}")
            ctk.CTkLabel(frame, text=label_text, font=(FONT, 11),
                         text_color=MUTED).pack(anchor="w")
            show = "*" if field.get("secret") else ""
            entry = ctk.CTkEntry(frame, placeholder_text=placeholder, show=show)
            entry.pack(fill="x", pady=(0, 8))
            self._entries[key] = entry

        btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        btn_frame.pack(side="bottom", pady=(8, 12))
        self._test_btn = ctk.CTkButton(
            btn_frame, text="测试连接", command=self._test_connection,
            fg_color=SURFACE_ALT, hover_color=BORDER, text_color=TEXT,
        )
        self._test_btn.pack(side="left", padx=5)
        ctk.CTkButton(btn_frame, text="保存", command=self._confirm,
                       fg_color=PRIMARY, hover_color=PRIMARY_HOVER).pack(side="left", padx=5)
        ctk.CTkButton(btn_frame, text="取消", command=self.destroy,
                       fg_color=SURFACE_ALT, hover_color=BORDER,
                       text_color=TEXT).pack(side="left", padx=5)

        self._test_status = ctk.CTkLabel(self, text="",
                                         font=(FONT, 10), text_color=MUTED)
        self._test_status.pack(pady=(8, 0))

        body.pack(fill="both", expand=True, padx=(8, 4))
        fit_window(self, 495, 460, parent=parent)

    def _read_config(self, require_name=False):
        config = {}
        for key, entry in self._entries.items():
            value = entry.get().strip()
            if not value and (require_name or key != "profile_name"):
                messagebox.showwarning("提示", "请填写 API Key、接口地址和模型名称")
                return None
            config[key] = value
        return config

    def _test_connection(self):
        values = self._read_config()
        if values is None:
            return
        config = {key: value for key, value in values.items() if key != "profile_name"}
        self._test_btn.configure(state="disabled", text="测试中...")
        self._test_status.configure(text="正在请求接口，请稍候...", text_color=MUTED)

        def worker():
            ok, message = test_openai_connection(config)
            try:
                self.after(0, self._finish_connection_test, ok, message)
            except tk.TclError:
                pass

        threading.Thread(target=worker, daemon=True).start()

    def _finish_connection_test(self, ok, message):
        self._test_btn.configure(state="normal", text="测试连接")
        self._test_status.configure(
            text=message,
            text_color=SUCCESS if ok else DANGER,
        )

    def _confirm(self):
        result = self._read_config(require_name=True)
        if result is None:
            return
        self.result = result
        self.destroy()


class ProjectDialog(ctk.CTkToplevel):
    """Edit the per-map translation project (glossary / style / characters)."""

    def __init__(self, parent, project, entries, map_path):
        super().__init__(parent)
        self.configure(fg_color=APP_BG)
        self.result = None
        self._entries = entries or []
        self._map_path = map_path
        self._project = project or Project(
            map_name=os.path.basename(map_path.rstrip("\\/")))

        self.title("翻译项目设置")
        self.transient(parent)
        self.grab_set()

        ctk.CTkLabel(self, text="翻译项目设置",
                     font=(FONT, 16, "bold"),
                     text_color=TEXT).pack(anchor="w", padx=20, pady=(16, 2))
        ctk.CTkLabel(
            self,
            text="术语表、人物语气和风格用于大模型翻译，可直接编辑 JSON。"
                 "「AI 补全配置」会发送地图文本样本和候选词给当前大模型。"
                 "点击「保存」才会写入项目文件。",
            font=(FONT, 10), text_color=MUTED, justify="left",
            wraplength=800).pack(anchor="w", padx=20, pady=(0, 10))

        self.textbox = ctk.CTkTextbox(self, font=("Consolas", 11), wrap="none",
                                      fg_color=SURFACE, border_width=1,
                                      border_color=BORDER, corner_radius=8)
        self.textbox.pack(fill="both", expand=True, padx=20, pady=(0, 8))
        self.textbox.insert("1.0", project_json(self._project))

        self.status_label = ctk.CTkLabel(self, text="", font=(FONT, 10),
                                         text_color=MUTED)
        self.status_label.pack(anchor="w", padx=20)

        buttons = ctk.CTkFrame(self, fg_color="transparent")
        buttons.pack(fill="x", padx=20, pady=(8, 16))
        ctk.CTkButton(buttons, text="AI 补全配置", command=self._ai_fill,
                      width=118, height=34, fg_color=SURFACE_ALT, hover_color=BORDER,
                      border_width=1, border_color=BORDER,
                      text_color=TEXT).pack(side="left")
        ctk.CTkButton(buttons, text="保存", command=self._save,
                      width=90, height=34, fg_color=PRIMARY,
                      hover_color=PRIMARY_HOVER).pack(side="right", padx=(8, 0))
        ctk.CTkButton(buttons, text="取消", command=self.destroy,
                      width=80, height=34).pack(side="right")

        fit_window(self, 860, 700, parent=parent)

    def _refresh(self):
        self.textbox.delete("1.0", "end")
        self.textbox.insert("1.0", project_json(self._project))

    def _parse(self):
        try:
            data = json.loads(self.textbox.get("1.0", "end"))
            if not isinstance(data, dict):
                raise ValueError("顶层必须是 JSON 对象")
        except (ValueError, TypeError) as exc:
            messagebox.showerror("JSON 格式错误", f"配置不是有效的 JSON：{exc}", parent=self)
            return None
        return Project.from_dict(data)

    def _ai_fill(self):
        project = self._parse()
        if project is None:
            return
        if not get_openai_profiles():
            messagebox.showinfo("提示", "还没有大模型配置，请先在翻译对话框里新建一套。", parent=self)
            return
        self.status_label.configure(text="正在调用模型生成剧情摘要、人物与术语…")
        self.update_idletasks()
        try:
            updated = generate_profile(project, self._entries, _openai_chat_completion)
        except Exception as exc:
            self.status_label.configure(text=f"生成失败：{type(exc).__name__}")
            return
        if updated is None:
            self.status_label.configure(
                text="生成失败：" + (get_last_translation_error() or "模型没有返回有效 JSON"))
            return
        self._project = updated
        self._refresh()
        self.status_label.configure(text="已补全。请检查译名和风格，确认后保存。")

    def _save(self):
        project = self._parse()
        if project is None:
            return
        try:
            save_project(self._map_path, project)
        except OSError as exc:
            messagebox.showerror("保存失败", f"无法写入翻译项目文件：{exc}", parent=self)
            return
        self.result = project
        self.destroy()


class BatchTranslateDialog(ctk.CTkToplevel):
    def __init__(self, parent, total, untranslated):
        super().__init__(parent)
        self.configure(fg_color=APP_BG)
        self.result = None
        self._tool = parent
        self.title("翻译选项")
        self.resizable(False, False)
        self.transient(parent)

        self._body = body = VerticalOptionsFrame(self, fg_color="transparent")

        ctk.CTkLabel(body, text="选择翻译范围", font=(FONT, 15, "bold")).pack(pady=(15, 5))
        self._counts_label = ctk.CTkLabel(body, text=f"总计 {total} 条，未翻译 {untranslated} 条",
                                         font=(FONT, 12))
        self._counts_label.pack(pady=(0, 10))

        choices = [
            ("all", f"全部条目 ({total} 条，已有翻译也会覆盖)"),
            ("untranslated", f"仅未翻译的 ({untranslated} 条)"),
            ("filtered", "仅当前筛选后未翻译的"),
            ("problems", "重译当前筛选中的失败 / 质检异常条目"),
        ]
        self._var = ctk.StringVar(value="untranslated")
        self._scope_buttons = {}
        for val, label in choices:
            button = ctk.CTkRadioButton(body, text=label, variable=self._var,
                                       value=val, font=(FONT, 12))
            button.pack(anchor="w", padx=30, pady=2)
            self._scope_buttons[val] = button
        self._var.trace_add("write", lambda *_: self._refresh_availability())

        # ── Translation language selector ──
        ctk.CTkLabel(body, text="翻译语言", font=(FONT, 15, "bold")).pack(pady=(15, 5))
        lang_frame = ctk.CTkFrame(body, fg_color="transparent")
        lang_frame.pack(fill="x", padx=30)

        lang_codes = [c for c in LANGUAGES if c != "auto"]
        lang_labels = [LANGUAGES[c]["label"] for c in lang_codes]
        all_labels = [LANGUAGES["auto"]["label"]] + lang_labels

        row = ctk.CTkFrame(lang_frame, fg_color="transparent")
        row.pack(fill="x")
        ctk.CTkLabel(row, text="源语言:", font=(FONT, 12)).pack(side="left")
        self._source_var = ctk.CTkOptionMenu(row, values=all_labels, width=160, **OPTION_COLORS,
                                             font=(FONT, 12))
        self._source_var.pack(side="right")
        self._source_var.set("自动检测")

        row2 = ctk.CTkFrame(lang_frame, fg_color="transparent")
        row2.pack(fill="x", pady=(6, 0))
        ctk.CTkLabel(row2, text="目标语言:", font=(FONT, 12)).pack(side="left")
        self._target_var = ctk.CTkOptionMenu(row2, values=lang_labels, width=160, **OPTION_COLORS,
                                             font=(FONT, 12))
        self._target_var.pack(side="right")
        self._target_var.set("简体中文")

        # ── Translation engine selector ──
        ctk.CTkLabel(body, text="翻译选项", font=(FONT, 15, "bold")).pack(pady=(15, 5))
        engine_frame = ctk.CTkFrame(body, fg_color="transparent")
        engine_frame.pack(fill="x", padx=30)
        ui_prefs = parent._translation_ui_settings() if isinstance(parent, TranslationTool) else get_ui_settings()
        default_engine = ui_prefs.get("engine", DEFAULT_ENGINE)
        if not isinstance(default_engine, str) or default_engine not in ENGINES:
            default_engine = DEFAULT_ENGINE
        self._engine_var = ctk.StringVar(value=default_engine)

        engine_keys = list(ENGINES.keys())
        for k in engine_keys:
            info = ENGINES[k]
            ctk.CTkRadioButton(engine_frame, text=info['label'], variable=self._engine_var,
                                value=k, font=(FONT, 12),
                                command=self._on_engine_change).pack(anchor="w", pady=2)
        self._engine_hint = ctk.CTkLabel(body, text="", font=(FONT, 11),
                                         text_color=MUTED, wraplength=360, justify="left")
        self._engine_hint.pack(fill="x", padx=30, pady=(5, 0))

        # ── OpenAI profile row (visible only when OpenAI engine selected) ──
        self._profile_row = ctk.CTkFrame(body, fg_color="transparent")
        self._profile_row.pack(fill="x", padx=30, pady=(8, 0))
        ctk.CTkLabel(self._profile_row, text="模型配置:",
                     font=(FONT, 12)).pack(side="left")
        profiles = get_openai_profiles()
        saved_profile = ui_prefs.get("openai_profile")
        active_name = saved_profile if saved_profile in profiles else get_active_openai_name()
        self._profile_var = ctk.StringVar(value=active_name or "（无配置）")
        self._profile_menu = ctk.CTkOptionMenu(
            self._profile_row, variable=self._profile_var,
            values=profiles if profiles else ["（无配置）"],
            width=160, font=(FONT, 12), **OPTION_COLORS)
        self._profile_menu.pack(side="right")
        self._manage_btn = ctk.CTkButton(self._profile_row, text="管理配置", width=80,
                                         font=(FONT, 12),
                                         command=self._open_profile_manager)
        self._manage_btn.pack(side="right", padx=(0, 8))
        self._credentials_row = ctk.CTkFrame(body, fg_color="transparent")
        self._credentials_btn = ctk.CTkButton(self._credentials_row, text="DeepL 配置", width=150,
                                               command=self._configure_engine)
        self._credentials_btn.pack(side="right")
        self._ignore_cache = ctk.BooleanVar(value=bool(ui_prefs.get("ignore_cache", False)))
        self._ignore_cache_check = ctk.CTkCheckBox(
            body, text="忽略缓存，重新请求（可能产生费用）",
            variable=self._ignore_cache, font=(FONT, 12),
        )
        self._ignore_cache_check.pack(anchor="w", padx=30, pady=(10, 0))

        self._mode = ctk.StringVar(value=MODES[mode_from_settings(ui_prefs)])
        mode_row = ctk.CTkFrame(body, fg_color="transparent")
        mode_row.pack(fill="x", padx=30, pady=(12, 0))
        ctk.CTkLabel(mode_row, text="翻译模式", font=(FONT, 12)).pack(side="left")
        self._mode_menu = ctk.CTkOptionMenu(mode_row, variable=self._mode, values=list(MODES.values()),
                                            width=160, **OPTION_COLORS)
        self._mode_menu.pack(side="right")
        self._mode_tooltip = MenuEntryTooltip(
            self._mode_menu._dropdown_menu, MODES["fine"],
            "大模型引擎会对本次新生成的全部有效初稿精翻，可能增加请求、用时和费用。"
            "DeepSeek 官方接口同时开启思考；其他接口保留原有思考设置。"
            "非大模型引擎不执行精翻。")
        self._cost_trial = ctk.BooleanVar(value=bool(ui_prefs.get("cost_trial", False)))
        ctk.CTkCheckBox(body, text="正式翻译前先试译并预估成本", variable=self._cost_trial,
                       font=(FONT, 12)).pack(anchor="w", padx=30, pady=(12, 0))
        self._billing_drafts = deepcopy(ui_prefs.get("estimate_billing", {}))
        self._price_templates = deepcopy(DEFAULT_PRICE_TEMPLATES)
        for kind, bands in ui_prefs.get("deepseek_price_templates", {}).items():
            if kind in self._price_templates and isinstance(bands, dict):
                self._price_templates[kind].update(deepcopy(bands))
        self._custom_prices = {}
        self._editing_source = self._editing_profile = None
        self._editing_period = "idle"
        self._price_source = ctk.StringVar(value=PRICE_SOURCES["flash"])
        self._billing_period = ctk.StringVar(value=BILLING_PERIODS["auto"])
        self._edit_price_period = ctk.StringVar(value="空闲")
        for label, variable, values, command in (
            ("价格来源", self._price_source, list(PRICE_SOURCES.values()), self._change_price_fields),
            ("计费时段", self._billing_period, list(BILLING_PERIODS.values()), self._change_billing_period),
            ("编辑模板档位", self._edit_price_period, ["空闲", "高峰"], self._change_price_fields),
        ):
            row = ctk.CTkFrame(body, fg_color="transparent")
            row.pack(fill="x", padx=30, pady=(8, 0))
            ctk.CTkLabel(row, text=label, font=(FONT, 11)).pack(side="left")
            menu = ctk.CTkOptionMenu(row, variable=variable, values=values, command=command,
                                     width=180, **OPTION_COLORS)
            menu.pack(side="right")
            if label == "计费时段":
                self._billing_period_menu = menu
            elif label == "编辑模板档位":
                self._edit_price_period_menu = menu
        ctk.CTkLabel(body, text="单价 / 百万 Token；北京时间按中国工作日历（含调休）。\n"
                     "日历未知或预计跨时段时显示范围。模板数值可修改。",
                     font=(FONT, 11), text_color=MUTED,
                     justify="left", wraplength=360).pack(anchor="w", padx=30, pady=(8, 0))
        self._price_entries = {}
        for key, label in (("input", "未命中输入"), ("output", "输出"),
                           ("cached_input", "缓存命中输入"), ("currency", "币种")):
            row = ctk.CTkFrame(body, fg_color="transparent")
            row.pack(fill="x", padx=30, pady=2)
            ctk.CTkLabel(row, text=label, font=(FONT, 11)).pack(side="left")
            field = ctk.CTkEntry(row, width=160)
            field.pack(side="right")
            self._price_entries[key] = field
        self._restore_price_btn = ctk.CTkButton(body, text="恢复当前模板默认价格", command=self._restore_price_defaults,
                                              fg_color=SURFACE_ALT, hover_color=BORDER, text_color=TEXT)
        self._restore_price_btn.pack(anchor="w", padx=30, pady=(5, 0))
        self._profile_menu.configure(command=lambda _: self._load_prices())
        self._load_prices()
        self._on_engine_change()

        footer = ctk.CTkFrame(self, fg_color="transparent")
        footer.pack(side="bottom", fill="x", pady=(8, 12))
        self._availability_hint = ctk.CTkLabel(footer, text="", text_color=MUTED,
                                              font=(FONT, 11), wraplength=390)
        self._availability_hint.pack(padx=20, pady=(0, 6))
        btn_frame = ctk.CTkFrame(footer, fg_color="transparent")
        btn_frame.pack()
        self._translate_btn = ctk.CTkButton(btn_frame, text="开始翻译", command=self._confirm,
                                            fg_color=PRIMARY)
        self._translate_btn.pack(side="left", padx=5)
        self._cancel_btn = ctk.CTkButton(btn_frame, text="取消翻译", width=100,
                                         command=lambda: self._tool._cancel_batch_translate(),
                                         fg_color=DANGER, hover_color=DANGER_HOVER)
        self._close_btn = ctk.CTkButton(btn_frame, text="关闭", width=100, command=self.destroy)
        self._close_btn.pack(side="left", padx=5)

        body.pack(fill="both", expand=True, padx=(8, 4))
        fit_window(self, 460, 735, parent=parent)
        self._refresh_availability()

    def _refresh_availability(self):
        entries = self._tool._entries
        total = len(entries)
        untranslated = sum(not e.is_translated for e in entries)
        self._counts_label.configure(text=f"总计 {total} 条，未翻译 {untranslated} 条")
        self._scope_buttons["all"].configure(text=f"全部条目 ({total} 条，已有翻译也会覆盖)")
        self._scope_buttons["untranslated"].configure(text=f"仅未翻译的 ({untranslated} 条)")
        scope = self._var.get()
        targets, locked = TranslationTool._batch_targets(self._tool, scope)
        if getattr(self._tool, "_is_scanning", False):
            hint = "正在扫描地图，完成后自动更新可翻译文本。"
            enabled = False
        elif getattr(self._tool, "_is_batch_translating", False):
            hint = "正在翻译，请等待当前任务结束。"
            enabled = False
        elif not total:
            hint = "没有可翻译文本，请先扫描地图或导入文本。"
            enabled = False
        elif not targets:
            hint = {"filtered": "当前筛选范围内没有待翻译文本，请调整筛选或翻译范围。",
                    "problems": "当前筛选范围内没有可重译的失败 / 质检异常文本。",
                    "untranslated": "没有待翻译文本，可切换为全部条目重译。",
                    "all": "当前范围没有可翻译文本。"}[scope]
            enabled = False
        else:
            hint = f"当前范围可翻译 {len(targets)} 条。"
            enabled = True
        if locked:
            hint += f" 已跳过 {locked} 条锁定译文。"
        self._availability_hint.configure(text=hint)
        self._translate_btn.configure(state="normal" if enabled else "disabled",
                                      fg_color=PRIMARY if enabled else SURFACE_ALT)
        busy = getattr(self._tool, "_is_batch_translating", False)
        if busy:
            cancelling = self._tool._cancel_event.is_set()
            self._cancel_btn.configure(state="disabled" if cancelling else "normal",
                                       text="正在取消…" if cancelling else "取消翻译")
            self._cancel_btn.pack(side="left", padx=5, before=self._close_btn)
        else:
            self._cancel_btn.pack_forget()
        self._credentials_btn.configure(state="disabled" if busy else "normal")
        self._manage_btn.configure(state="disabled" if busy else "normal")
        return enabled

    def _on_engine_change(self):
        self._engine_hint.configure(text=ENGINES[self._engine_var.get()]['hint'])
        self._update_profile_row_visibility()
        self._load_prices()

    def _pricing_key(self):
        if self._engine_var.get() != "OpenAI 兼容":
            return None
        profile = get_openai_profile(self._profile_var.get())
        return json.dumps([profile.get("base_url"), profile.get("model")], ensure_ascii=False)

    def _stash_price_fields(self):
        if self._editing_source is None:
            return
        values = {key: field.get().strip() for key, field in self._price_entries.items()}
        if self._editing_source in self._price_templates:
            self._price_templates[self._editing_source][self._editing_period] = values
        elif self._editing_source == "custom":
            self._custom_prices = values
        if self._editing_profile is not None:
            period = next(k for k, v in BILLING_PERIODS.items() if v == self._billing_period.get())
            self._billing_drafts[self._editing_profile] = dict(
                kind=self._editing_source, period=period, custom=deepcopy(self._custom_prices))

    def _change_price_fields(self, _value=None):
        self._stash_price_fields()
        kind = next(k for k, v in PRICE_SOURCES.items() if v == self._price_source.get())
        band = "peak" if self._edit_price_period.get() == "高峰" else "idle"
        self._editing_source, self._editing_period = kind, band
        values = self._price_templates[kind][band] if kind in self._price_templates else self._custom_prices
        for key, field in self._price_entries.items():
            field.configure(state="normal")
            field.delete(0, "end")
            value = values.get(key, "CNY" if key == "currency" else "")
            if value is not None:
                field.insert(0, str(value))
            if kind == "tokens" or self._engine_var.get() != "OpenAI 兼容":
                field.configure(state="disabled")
        scheduled = kind in self._price_templates
        self._billing_period_menu.configure(state="normal" if scheduled else "disabled")
        self._edit_price_period_menu.configure(state="normal" if scheduled else "disabled")
        self._restore_price_btn.configure(state="normal" if scheduled else "disabled")
        self._stash_price_fields()

    def _change_billing_period(self, _value=None):
        if self._billing_period.get() != BILLING_PERIODS["auto"]:
            self._edit_price_period.set("高峰" if self._billing_period.get() == BILLING_PERIODS["peak"] else "空闲")
        self._change_price_fields()

    def _restore_price_defaults(self):
        kind = self._editing_source
        if kind in DEFAULT_PRICE_TEMPLATES:
            self._price_templates[kind] = deepcopy(DEFAULT_PRICE_TEMPLATES[kind])
            self._editing_source = None  # Do not re-save the stale fields over defaults.
            self._change_price_fields()

    def _load_prices(self):
        self._stash_price_fields()
        key = self._pricing_key()
        prefs = get_ui_settings()
        saved = self._billing_drafts.get(key)
        if saved is None:
            legacy = prefs.get("estimate_prices", {}).get(key)
            profile = get_openai_profile(self._profile_var.get()) if key is not None else {}
            saved = default_billing(profile, legacy)
        kind = saved.get("kind", "tokens")
        kind = kind if kind in PRICE_SOURCES else "tokens"
        period = saved.get("period", "auto")
        period = period if period in BILLING_PERIODS else "auto"
        self._editing_source = None
        self._editing_profile = key
        self._custom_prices = deepcopy(saved.get("custom", {}))
        self._price_source.set(PRICE_SOURCES[kind])
        self._billing_period.set(BILLING_PERIODS[period])
        self._edit_price_period.set("高峰" if period == "peak" else "空闲")
        self._change_price_fields()

    def _configure_engine(self):
        if self._engine_var.get() == "DeepL":
            dialog = DeepLConfigDialog(self)
            self.wait_window(dialog)

    def _update_profile_row_visibility(self):
        is_openai = self._engine_var.get() == "OpenAI 兼容"
        if is_openai:
            self._profile_row.pack(fill="x", padx=30, pady=(8, 0), before=self._ignore_cache_check)
        else:
            self._profile_row.pack_forget()
        if self._engine_var.get() == "DeepL":
            self._credentials_row.pack(fill="x", padx=30, pady=(8, 0), before=self._ignore_cache_check)
        else:
            self._credentials_row.pack_forget()

    def _open_profile_manager(self):
        dlg = ProfileManagerDialog(self)
        self.wait_window(dlg)
        # Refresh profile dropdown after manager closes
        profiles = get_openai_profiles()
        current = get_active_openai_name()
        if profiles:
            self._profile_menu.configure(values=profiles)
            self._profile_var.set(current or profiles[0])
        else:
            self._profile_menu.configure(values=["（无配置）"])
            self._profile_var.set("（无配置）")
        self._load_prices()

    def _confirm(self):
        if not self._refresh_availability():
            return
        engine = self._engine_var.get()
        mode = next(key for key, label in MODES.items() if label == self._mode.get())
        options = mode_options(mode)
        self._stash_price_fields()
        kind = self._editing_source
        prices = None
        if engine == "OpenAI 兼容" and kind == "custom":
            prices = validate_pricing(self._custom_prices)
            if prices is None:
                messagebox.showwarning("价格配置", "请填写非负的输入和输出单价及币种；缓存输入价可留空。", parent=self)
                return
        for template, bands in self._price_templates.items():
            normalized = {band: validate_pricing(bands.get(band)) for band in ("idle", "peak")}
            if any(row is None or row["cached_input"] is None for row in normalized.values()) or \
                    len({row["currency"] for row in normalized.values() if row}) != 1:
                if engine == "OpenAI 兼容" and template == kind:
                    messagebox.showwarning("价格模板", f"{PRICE_SOURCES[template]} 两档价格须有效且币种一致。", parent=self)
                    return
                original = get_ui_settings().get("deepseek_price_templates", {}).get(template, DEFAULT_PRICE_TEMPLATES[template])
                self._price_templates[template] = deepcopy(original)
                continue  # Unused invalid edits must not block token-only mode.
            self._price_templates[template] = normalized
        if engine == "OpenAI 兼容" and kind in self._price_templates:
            prices = dict(kind=kind, period=self._billing_drafts[self._editing_profile]["period"],
                          rates=deepcopy(self._price_templates[kind]))
        result = {
            "scope": self._var.get(),
            "engine": engine,
            "source": lang_code(self._source_var.get()),
            "target": lang_code(self._target_var.get()),
            "ignore_cache": self._ignore_cache.get(),
            "mode": mode,
            "review": options["review"] and engine == "OpenAI 兼容",
            "review_only_issues": options["review_only_issues"],
            "cost_trial": self._cost_trial.get(),
            "prices": prices,
        }
        if engine == "OpenAI 兼容":
            profiles = get_openai_profiles()
            selected = self._profile_var.get()
            result["openai_profile"] = selected if selected in profiles else None
        try:
            set_ui_settings({
                "engine": engine,
                "openai_profile": result.get("openai_profile"),
                "translation_mode": mode,
                "review": options["review"],
                "review_only_issues": options["review_only_issues"],
                "cost_trial": self._cost_trial.get(),
                "estimate_billing": self._billing_drafts,
                "deepseek_price_templates": self._price_templates,
                "ignore_cache": self._ignore_cache.get(),
            })
        except OSError:
            pass
        self.result = result
        self.destroy()


if __name__ == '__main__':
    app = TranslationTool()
    app.mainloop()
