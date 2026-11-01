#!/usr/bin/env python3
"""Minecraft 地图翻译可视化工具 - GUI 主程序"""

import os
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Optional

import customtkinter as ctk

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from models import ScanResult, TextEntry
from nbt_walker import scan_map
from writer import (
    export_json, export_csv, import_json, import_csv,
    apply_translations_from_dict, generate_replacement_guide
)
from apply_translation import apply_translations
from translator import (
    batch_translate, ENGINES, is_engine_configured, get_engine_config, set_engine_config,
    LANGUAGES, lang_label, lang_code,
    get_openai_profiles, get_openai_profile, get_active_openai, get_active_openai_name,
    set_active_openai, add_openai_profile, delete_openai_profile, CONFIG_FILE,
    test_openai_connection, get_last_translation_error,
)

ctk.set_appearance_mode("system")
ctk.set_default_color_theme("blue")

# ── Linear-inspired neutral palette ──
# Keep the reference's layered surfaces and restrained indigo accent, while
# retaining a comfortable light theme for a Windows desktop utility.
APP_BG = ("#F4F5F8", "#101114")
SURFACE = ("#FFFFFF", "#17181C")
SURFACE_ALT = ("#F1F2F6", "#1E2025")
HEADER_BG = ("#ECEEF8", "#18191F")
BORDER = ("#DFE1E8", "#2B2D34")
TEXT = ("#20212A", "#F0F1F4")
MUTED = ("#737783", "#969AA5")
PRIMARY = "#5E6AD2"          # primary action / focus
PRIMARY_HOVER = "#4E59BE"
ACCENT = "#6875E5"           # scan / attention
ACCENT_HOVER = "#5965D2"
SUCCESS = "#3D8B62"          # completed / safe action
SUCCESS_HOVER = "#2F744F"
DANGER = "#B94E54"           # apply / cancel
DANGER_HOVER = "#9B3F45"
ROW_EVEN = ("#F8F9FB", "#1B1C21")
ROW_ODD = ("#FFFFFF", "#17181C")
ROW_SEL = ("#E4E7FB", "#292D49")

TYPE_NAMES = {
    'sign': '告示牌', 'entity_name': '命名牌',
    'command': '命令方块', 'book': '书',
    'scoreboard': '计分板', 'level_name': '世界名',
    'unknown': '未知',
}
TYPE_KEYS = {v: k for k, v in TYPE_NAMES.items()}


def _entry_preview(text: str, limit: int = 40) -> str:
    """Keep grouped multi-line text readable in the one-line table cell."""
    compact = (text or '').replace('\r\n', '\n').replace('\r', '\n').replace('\n', ' / ')
    return compact[:limit] + ("..." if len(compact) > limit else "")


def _entry_row_values(entry: TextEntry, number: int) -> tuple:
    """Create the same table values for initial display and later edits."""
    return (number, _entry_preview(entry.original_text),
            TYPE_NAMES.get(entry.text_type, entry.text_type),
            f"[{entry.block_x},{entry.block_y},{entry.block_z}]",
            os.path.basename(entry.source_file),
            "✓" if entry.is_translated else "○")



class TranslationTool(ctk.CTk):
    def __init__(self):
        super().__init__()
        self.title("画世界 · 地图翻译工作台")
        self.geometry("1240x780")
        self.minsize(960, 640)
        self.configure(fg_color=APP_BG)

        self.scan_result: Optional[ScanResult] = None
        self._entries: list[TextEntry] = []
        self._entry_numbers: dict[int, int] = {}
        self._filtered_entries: list[TextEntry] = []
        self._selected_entry: Optional[TextEntry] = None
        self._is_scanning = False
        self._is_applying = False
        self._is_batch_translating = False
        self._after_ids: list[str] = []
        self._running = True
        self._cancel_event = threading.Event()

        self._setup_ui()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _after(self, ms, func, *args):
        """Track after() IDs for cleanup on close."""
        aid = self.after(ms, func, *args)
        self._after_ids.append(aid)
        return aid

    def _setup_ui(self):
        # ── Top bar ──
        self.title_frame = ctk.CTkFrame(self, fg_color=HEADER_BG,
                                        corner_radius=12, border_width=1,
                                        border_color=BORDER, height=78)
        self.title_frame.pack(fill="x", padx=16, pady=(16, 8))
        self.title_frame.pack_propagate(False)
        brand = ctk.CTkFrame(self.title_frame, fg_color="transparent")
        brand.pack(side="left", padx=16, pady=10)
        brand_mark = ctk.CTkLabel(
            brand, text="MW", width=40, height=40,
            font=("Segoe UI", 11, "bold"), text_color="#FFFFFF",
            fg_color=PRIMARY, corner_radius=10)
        brand_mark.pack(side="left", padx=(0, 12))
        brand_copy = ctk.CTkFrame(brand, fg_color="transparent")
        brand_copy.pack(side="left")
        ctk.CTkLabel(brand_copy, text="画世界 · 地图翻译工作台",
                     font=("Microsoft YaHei", 19, "bold"),
                     text_color=TEXT).pack(anchor="w")
        ctk.CTkLabel(brand_copy, text="扫描存档文本，校对译文，再安全回写地图",
                     font=("Microsoft YaHei", 11),
                     text_color=MUTED).pack(anchor="w", pady=(2, 0))
        self.header_meta = ctk.CTkLabel(
            self.title_frame, text="选择存档目录并开始扫描",
            font=("Microsoft YaHei", 10), text_color=MUTED,
            anchor="e")
        self.header_meta.pack(side="right", padx=(8, 16))
        self.header_badge = ctk.CTkLabel(
            self.title_frame, text="● 未载入", font=("Microsoft YaHei", 10, "bold"),
            text_color=MUTED, fg_color=SURFACE, corner_radius=8,
            padx=10, pady=6)
        self.header_badge.pack(side="right", padx=(12, 0))

        self.top_frame = ctk.CTkFrame(self, fg_color=SURFACE,
                                      corner_radius=12, border_width=1,
                                      border_color=BORDER, height=60)
        self.top_frame.pack(fill="x", padx=16, pady=(0, 8))
        self.top_frame.pack_propagate(False)
        ctk.CTkLabel(self.top_frame, text="地图存档", font=("Microsoft YaHei", 11, "bold"),
                     text_color=TEXT).pack(side="left", padx=(16, 8))
        self.dir_var = ctk.StringVar()
        self.dir_entry = ctk.CTkEntry(self.top_frame, textvariable=self.dir_var,
                                      placeholder_text="选择 Minecraft 存档文件夹...",
                                      border_width=1, border_color=BORDER,
                                      fg_color=SURFACE_ALT, height=36,
                                      corner_radius=8)
        self.dir_entry.pack(side="left", fill="x", expand=True, padx=5, pady=10)
        self.browse_btn = ctk.CTkButton(self.top_frame, text="选择文件夹",
                                        command=self._browse_directory, width=106,
                                        height=36, corner_radius=8,
                                        border_width=1, border_color=BORDER,
                                        fg_color=SURFACE_ALT, hover_color=BORDER,
                                        text_color=TEXT)
        self.browse_btn.pack(side="left", padx=5)
        self.scan_btn = ctk.CTkButton(self.top_frame, text="开始扫描",
                                      command=self._start_scan, width=108, height=36,
                                      corner_radius=8,
                                      fg_color=ACCENT, hover_color=ACCENT_HOVER)
        self.scan_btn.pack(side="left", padx=(5, 12))

        # ── Status bar ──
        self.status_frame = ctk.CTkFrame(self, height=38, corner_radius=10,
                                         border_width=1, border_color=BORDER,
                                         fg_color=SURFACE_ALT)
        self.status_frame.pack(fill="x", padx=16, pady=(0, 10))
        self.status_frame.pack_propagate(False)
        self.status_label = ctk.CTkLabel(self.status_frame, text="就绪",
                                         font=("Microsoft YaHei", 10), text_color=MUTED,
                                         anchor="w")
        self.status_label.pack(side="left", fill="x", expand=True, padx=14)
        ctk.CTkLabel(self.status_frame, text="进度", font=("Microsoft YaHei", 9),
                     text_color=MUTED).pack(side="right", padx=(8, 0))
        self.progress_bar = ctk.CTkProgressBar(self.status_frame, width=180,
                                               height=8, corner_radius=5,
                                               progress_color=PRIMARY)
        self.progress_bar.pack(side="right", padx=(8, 14))
        self.progress_bar.set(0)

        # ── Main content ──
        self.content_frame = ctk.CTkFrame(self, fg_color="transparent")
        self.content_frame.pack(fill="both", expand=True, padx=16, pady=0)

        # ── Left: filters + table ──
        self.left_frame = ctk.CTkFrame(self.content_frame, fg_color=SURFACE,
                                       corner_radius=12, border_width=1,
                                       border_color=BORDER)
        self.left_frame.pack(side="left", fill="both", expand=True, padx=(0, 7))

        self._build_filters()

        # ── Translation progress state ──
        self._trans_progress = 0
        self._trans_display = 0
        self._trans_total = 0
        self._trans_preview = ""
        self._trans_start = 0.0
        self._trans_engine = "Google"

        # Table
        self.table_frame = ctk.CTkFrame(self.left_frame, fg_color=SURFACE,
                                        corner_radius=8, border_width=1,
                                        border_color=BORDER)
        self.table_frame.pack(fill="both", expand=True, padx=12, pady=(0, 12))

        self._build_table()

        # ── Right: editor ──
        self.right_frame = ctk.CTkFrame(self.content_frame, width=378,
                                        fg_color=SURFACE, corner_radius=12,
                                        border_width=1, border_color=BORDER)
        self.right_frame.pack(side="right", fill="y", padx=(7, 0))
        self.right_frame.pack_propagate(False)
        ctk.CTkLabel(self.right_frame, text="翻译编辑器",
                     font=("Microsoft YaHei", 16, "bold"),
                     text_color=TEXT).pack(anchor="w", padx=16, pady=(16, 0))
        ctk.CTkLabel(self.right_frame, text="检查上下文，编辑并保存译文",
                     font=("Microsoft YaHei", 10), text_color=MUTED).pack(
                         anchor="w", padx=16, pady=(3, 10))
        self.editor_frame = ctk.CTkScrollableFrame(self.right_frame,
                                                   fg_color="transparent",
                                                   scrollbar_button_color=BORDER)
        self.editor_frame.pack(fill="both", expand=True, padx=12, pady=(0, 10))
        self.editor_placeholder = ctk.CTkLabel(
            self.editor_frame, text="尚未选中条目\n\n扫描地图后，点击左侧文本即可开始校对。",
            font=("Microsoft YaHei", 11), text_color=MUTED,
            justify="center", wraplength=290)
        self.editor_placeholder.pack(expand=True, pady=80)

        # ── Bottom bar ──
        self.bottom_frame = ctk.CTkFrame(self, height=58, fg_color=SURFACE,
                                         corner_radius=12, border_width=1,
                                         border_color=BORDER)
        self.bottom_frame.pack(fill="x", padx=16, pady=(10, 16))
        self.bottom_frame.pack_propagate(False)

        self.batch_btn = ctk.CTkButton(self.bottom_frame, text="一键翻译",
                                       command=self._on_batch_click, state="disabled",
                                       width=118, height=36, corner_radius=8,
                                       fg_color=PRIMARY, hover_color=PRIMARY_HOVER)
        self.batch_btn.pack(side="left", padx=(12, 8), pady=10)
        self.export_json_btn = ctk.CTkButton(self.bottom_frame, text="导出 JSON",
                                             command=self._export_json, state="disabled",
                                             width=100, height=36, corner_radius=8,
                                             fg_color=SURFACE_ALT, hover_color=BORDER,
                                             border_width=1, border_color=BORDER, text_color=TEXT)
        self.export_json_btn.pack(side="left", padx=4, pady=10)
        self.export_csv_btn = ctk.CTkButton(self.bottom_frame, text="导出 CSV",
                                            command=self._export_csv, state="disabled",
                                            width=100, height=36, corner_radius=8,
                                            fg_color=SURFACE_ALT, hover_color=BORDER,
                                            border_width=1, border_color=BORDER, text_color=TEXT)
        self.export_csv_btn.pack(side="left", padx=4, pady=10)
        self.import_btn = ctk.CTkButton(self.bottom_frame, text="导入", command=self._import_translations,
                                        state="disabled", width=78, height=36, corner_radius=8,
                                        fg_color=SURFACE_ALT, hover_color=BORDER,
                                        border_width=1, border_color=BORDER, text_color=TEXT)
        self.import_btn.pack(side="left", padx=4, pady=10)
        self.guide_btn = ctk.CTkButton(self.bottom_frame, text="替换指南", command=self._generate_guide,
                                       state="disabled", width=92, height=36, corner_radius=8,
                                       fg_color="transparent", hover_color=SURFACE_ALT,
                                       border_width=1, border_color=BORDER, text_color=TEXT)
        self.guide_btn.pack(side="right", padx=5, pady=10)
        self.apply_btn = ctk.CTkButton(self.bottom_frame, text="应用到地图", command=self._start_apply,
                                       state="disabled", width=126, height=36, corner_radius=8,
                                       fg_color=DANGER, hover_color=DANGER_HOVER)
        self.apply_btn.pack(side="right", padx=(5, 12), pady=10)

    def _build_filters(self):
        self.filter_frame = ctk.CTkFrame(self.left_frame, height=88,
                                         fg_color="transparent")
        self.filter_frame.pack(fill="x", padx=12, pady=(8, 2))
        self.filter_frame.pack_propagate(False)

        title_row = ctk.CTkFrame(self.filter_frame, fg_color="transparent", height=34)
        title_row.pack(fill="x")
        title_row.pack_propagate(False)
        ctk.CTkLabel(title_row, text="地图文本",
                     font=("Microsoft YaHei", 15, "bold"), text_color=TEXT).pack(
                         side="left", padx=(2, 0))
        self.count_label = ctk.CTkLabel(
            title_row, text="等待扫描", font=("Microsoft YaHei", 10, "bold"),
            text_color=MUTED, fg_color=SURFACE_ALT, corner_radius=7,
            padx=9, pady=4)
        self.count_label.pack(side="right", padx=2)

        controls = ctk.CTkFrame(self.filter_frame, fg_color="transparent", height=38)
        controls.pack(fill="x", pady=(5, 0))
        controls.pack_propagate(False)
        self.search_entry = ctk.CTkEntry(controls, width=170,
                                         placeholder_text="搜索原文或译文",
                                         border_width=1, border_color=BORDER,
                                         fg_color=SURFACE_ALT, height=34,
                                         corner_radius=8)
        self.search_entry.pack(side="left", fill="x", expand=True, padx=(0, 7), pady=1)
        self._search_debounce_id = None
        self.search_entry.bind("<KeyRelease>", self._on_search_key)

        ctk.CTkLabel(controls, text="类型", font=("Microsoft YaHei", 10),
                     text_color=MUTED).pack(side="left", padx=(3, 4))
        self.type_filter = ctk.CTkOptionMenu(controls, width=108, height=34,
                                              corner_radius=8,
                                              values=["全部"] + sorted(TYPE_NAMES.values()),
                                              command=lambda v: self._apply_filters())
        self.type_filter.pack(side="left", padx=(0, 8), pady=1)
        self.type_filter.set("全部")

        ctk.CTkLabel(controls, text="状态", font=("Microsoft YaHei", 10),
                     text_color=MUTED).pack(side="left", padx=(2, 4))
        self.trans_filter = ctk.CTkOptionMenu(controls, width=92, height=34,
                                               corner_radius=8,
                                               values=["全部", "已翻译", "未翻译"],
                                               command=lambda v: self._apply_filters())
        self.trans_filter.pack(side="left", padx=(0, 1), pady=1)
        self.trans_filter.set("全部")

    # ─── Directory ──────────────────────────

    def _browse_directory(self):
        path = filedialog.askdirectory(title="选择 Minecraft 地图存档目录")
        if path:
            self.dir_var.set(path)

    def _on_search_key(self, event):
        if self._search_debounce_id:
            self.after_cancel(self._search_debounce_id)
        self._search_debounce_id = self.after(300, self._apply_filters)

    # ─── Scan ───────────────────────────────

    def _start_scan(self):
        if self._is_batch_translating or self._is_applying or self._is_scanning:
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
        self.scan_btn.configure(state="disabled", text="扫描中...")
        self.status_label.configure(text="正在扫描...")
        self.header_meta.configure(text=os.path.basename(os.path.normpath(map_path)))
        self._set_workspace_badge("扫描中", ACCENT)
        self.progress_bar.set(0)
        threading.Thread(target=self._scan_worker, args=(map_path,), daemon=True).start()

    def _scan_worker(self, map_path):
        try:
            result = scan_map(map_path, progress_callback=self._update_progress)
            self._after(0, self._scan_complete, result)
        except Exception as e:
            self._after(0, self._scan_error, str(e))

    def _update_progress(self, message, progress):
        self._after(0, lambda: self.status_label.configure(text=message))
        if progress is not None:
            self._after(0, lambda: self.progress_bar.set(progress))

    def _scan_complete(self, result):
        self.scan_result = result
        self._entries = result.entries
        self._entry_numbers = {id(entry): i for i, entry in enumerate(self._entries, 1)}
        self._selected_entry = None
        self._is_scanning = False
        self._apply_filters()
        self._update_buttons()
        self.scan_btn.configure(state="normal", text="扫描")
        status = f"扫描完成！共 {len(self._entries)} 条文本 ({result.scan_time_ms/1000:.1f} 秒)"
        if result.skipped_chunks:
            status += f"；跳过 {len(result.skipped_chunks)} 个损坏区块"
            self._set_workspace_badge("部分区块损坏", DANGER)
        else:
            self._set_workspace_badge("地图已载入", SUCCESS)
        self.status_label.configure(text=status)
        self._refresh_header_meta()
        self.progress_bar.set(1.0)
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
        self.scan_btn.configure(state="normal", text="扫描")
        self.status_label.configure(text="扫描失败")
        self.header_meta.configure(text="检查存档路径或地图区域文件")
        self._set_workspace_badge("扫描失败", DANGER)
        self.progress_bar.set(0)
        messagebox.showerror("扫描失败", error_msg)

    def _set_workspace_badge(self, text, color):
        self.header_badge.configure(text=f"● {text}", text_color=color)

    def _refresh_header_meta(self):
        if not self.scan_result:
            self.header_meta.configure(text="选择存档目录并开始扫描")
            return
        result = self.scan_result
        summary = (f"{result.map_name}  ·  文本 {result.total_count} 条  ·  "
                   f"已译 {result.translated_count} 条")
        if result.skipped_chunks:
            summary += f"  ·  跳过 {len(result.skipped_chunks)} 区块"
        self.header_meta.configure(text=summary)

    # ─── Table (virtualized ttk.Treeview) ─────

    def _build_table(self):
        """Create the results table. Uses a native ttk.Treeview, which
        virtualizes rendering — only visible rows are drawn regardless of
        how many entries match the filter, so search stays instant even
        with hundreds of rows."""
        dark = ctk.get_appearance_mode().lower() == "dark"
        bg = ROW_ODD[1] if dark else ROW_ODD[0]
        fg = TEXT[1] if dark else TEXT[0]
        hdr_bg = SURFACE_ALT[1] if dark else SURFACE_ALT[0]
        heading_fg = TEXT[1] if dark else TEXT[0]

        style = ttk.Style(self.table_frame)
        try:
            style.theme_use("clam")  # clam theme honors tag background colors
        except tk.TclError:
            pass
        style.configure("App.Treeview", background=bg, fieldbackground=bg,
                        foreground=fg, rowheight=30, borderwidth=0,
                        relief="flat", font=("Microsoft YaHei", 10))
        style.configure("App.Treeview.Heading", font=("Microsoft YaHei", 10, "bold"),
                        background=hdr_bg, foreground=heading_fg, relief="flat",
                        padding=(8, 7))
        style.map("App.Treeview", background=[("selected", ROW_SEL[1] if dark else ROW_SEL[0])],
                  foreground=[("selected", TEXT[1] if dark else TEXT[0])])

        self.tree = ttk.Treeview(
            self.table_frame, style="App.Treeview",
            columns=("number", "orig", "type", "coords", "file", "status"),
            show="headings",
            selectmode="browse",
        )
        headings = [("number", "序号"), ("orig", "原文"), ("type", "类型"), ("coords", "坐标"),
                    ("file", "文件"), ("status", "状态")]
        widths = [60, 420, 78, 142, 120, 54]
        anchors = ["center", "w", "center", "center", "center", "center"]
        for col, text, w, a in zip(("number", "orig", "type", "coords", "file", "status"),
                                   [h[1] for h in headings], widths, anchors):
            self.tree.heading(col, text=text)
            self.tree.column(col, width=w, anchor=a, stretch=(col == "orig"))
        # Rows reference the entries themselves via iid, so selection mapping is direct.
        self.tree.tag_configure("even", background=ROW_EVEN[1] if dark else ROW_EVEN[0])
        self.tree.tag_configure("odd", background=ROW_ODD[1] if dark else ROW_ODD[0])
        self.tree.tag_configure("translated", foreground=SUCCESS)
        self.tree.bind("<<TreeviewSelect>>", self._on_tree_select)

        vsb = ttk.Scrollbar(self.table_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")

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
            self.count_label.configure(text=f"已译 {translated} / {total} · 显示 {shown}")
        self._refresh_header_meta()

    def _sync_tree(self):
        """Replace the tree's rows to match _filtered_entries."""
        entries = self._filtered_entries
        children = self.tree.get_children()
        for iid in children:
            self.tree.delete(iid)

        if not entries:
            self._update_count_label()
            return

        for i, e in enumerate(entries):
            tag = "even" if i % 2 == 0 else "odd"
            if e.is_translated:
                tag += " translated"
            self.tree.insert("", "end", iid=str(i), tags=(tag,),
                             values=_entry_row_values(e, self._entry_numbers[id(e)]))

        self._update_count_label()

    def _on_tree_select(self, _event=None):
        sel = self.tree.selection()
        if not sel:
            return
        idx = int(sel[0])
        entry = self._filtered_entries[idx]
        self._selected_entry = entry
        self._show_editor(entry)

    def _highlight_row(self, entry, selected):
        # Treeview selection is handled natively; nothing to do here.
        pass

    def _refresh_entry_row(self, entry):
        """Update a single row's status cell after a translation change."""
        if not hasattr(self, 'tree'):
            return
        try:
            idx = self._filtered_entries.index(entry)
        except ValueError:
            return
        iid = str(idx)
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

        if not self._entries:
            self._filtered_entries = []
            self._sync_tree()
            return

        filtered = self._entries[:]
        if self._filter_type != "全部":
            type_key = TYPE_KEYS.get(self._filter_type, self._filter_type)
            filtered = [e for e in filtered if e.text_type == type_key]
        if self._filter_translated == "已翻译":
            filtered = [e for e in filtered if e.is_translated]
        elif self._filter_translated == "未翻译":
            filtered = [e for e in filtered if not e.is_translated]
        if self._filter_text:
            filtered = [e for e in filtered
                        if self._filter_text in e.original_text.lower()
                        or self._filter_text in e.translation.lower()]

        self._filtered_entries = filtered
        self._sync_tree()

    # ─── Editor ─────────────────────────────

    def _show_editor(self, entry):
        for w in self.editor_frame.winfo_children():
            w.destroy()

        et = {'sign': '告示牌', 'entity_name': '命名牌 / CustomName',
              'command': '命令方块', 'book': '书与笔',
              'scoreboard': '计分板', 'level_name': '世界名称'}
        header = ctk.CTkFrame(self.editor_frame, fg_color="transparent")
        header.pack(fill="x", padx=2, pady=(0, 9))
        ctk.CTkLabel(
            header, text=et.get(entry.text_type, entry.text_type),
            font=("Microsoft YaHei", 10, "bold"), text_color=PRIMARY,
            fg_color=SURFACE_ALT, corner_radius=7, padx=9, pady=5).pack(side="left")
        state_text = "已翻译" if entry.is_translated else "待翻译"
        state_color = SUCCESS if entry.is_translated else MUTED
        ctk.CTkLabel(
            header, text=f"● {state_text}", font=("Microsoft YaHei", 10),
            text_color=state_color).pack(side="right", padx=4)

        original_card = ctk.CTkFrame(
            self.editor_frame, fg_color=SURFACE_ALT, corner_radius=9,
            border_width=1, border_color=BORDER)
        original_card.pack(fill="x", padx=2, pady=(0, 10))
        ctk.CTkLabel(original_card, text="原文", font=("Microsoft YaHei", 10, "bold"),
                     text_color=MUTED, anchor="w").pack(anchor="w", padx=11, pady=(9, 3))
        ctk.CTkLabel(original_card, text=entry.original_text,
                     font=("Microsoft YaHei", 12), text_color=TEXT, anchor="w",
                     wraplength=310, justify="left").pack(
                         anchor="w", fill="x", padx=11, pady=(0, 11))

        meta_card = ctk.CTkFrame(
            self.editor_frame, fg_color="transparent", corner_radius=8,
            border_width=1, border_color=BORDER)
        meta_card.pack(fill="x", padx=2, pady=(0, 12))
        for label, value in [
            ("位置", f"{entry.block_x}, {entry.block_y}, {entry.block_z}"),
            ("来源文件", entry.source_file),
            ("字段路径", entry.field_path),
        ]:
            row = ctk.CTkFrame(meta_card, fg_color="transparent")
            row.pack(fill="x", padx=10, pady=(7, 0))
            ctk.CTkLabel(row, text=label, width=58, font=("Microsoft YaHei", 9),
                         text_color=MUTED, anchor="w").pack(side="left", anchor="n")
            ctk.CTkLabel(row, text=value, font=("Microsoft YaHei", 9),
                         text_color=TEXT, anchor="w", wraplength=235,
                         justify="left").pack(side="left", fill="x", expand=True)
        ctk.CTkFrame(meta_card, height=7, fg_color="transparent").pack(fill="x")

        translation_header = ctk.CTkFrame(self.editor_frame, fg_color="transparent")
        translation_header.pack(fill="x", padx=3, pady=(0, 3))
        ctk.CTkLabel(translation_header, text="译文",
                     font=("Microsoft YaHei", 12, "bold"),
                     text_color=TEXT, anchor="w").pack(side="left")
        translation_tip = (
            "多行告示牌请保留换行，应用时按原行写回"
            if getattr(entry, 'related_field_paths', None)
            else "保存后可应用到地图"
        )
        ctk.CTkLabel(translation_header, text=translation_tip,
                     font=("Microsoft YaHei", 9), text_color=MUTED,
                     anchor="e").pack(side="right")
        self.trans_text = ctk.CTkTextbox(self.editor_frame, height=104,
                                         font=("Microsoft YaHei", 12),
                                         border_width=1, border_color=BORDER,
                                         fg_color=SURFACE_ALT,
                                         corner_radius=8, wrap="word")
        self.trans_text.pack(fill="x", padx=2, pady=(3, 8))
        self.trans_text.insert("1.0", entry.translation)

        btn_frame = ctk.CTkFrame(self.editor_frame, fg_color="transparent")
        btn_frame.pack(fill="x", padx=1, pady=(3, 12))
        ctk.CTkButton(btn_frame, text="保存译文",
                       command=self._save_translation, width=98, height=34,
                       corner_radius=8,
                       fg_color=PRIMARY, hover_color=PRIMARY_HOVER).pack(side="left", padx=2)
        ctk.CTkButton(btn_frame, text="复制原文",
                       command=lambda: self.clipboard_append(entry.original_text),
                       width=92, height=34, corner_radius=8,
                       fg_color=SURFACE_ALT, hover_color=BORDER,
                       border_width=1, border_color=BORDER,
                       text_color=TEXT).pack(side="left", padx=2)
        ctk.CTkButton(btn_frame, text="清空",
                       command=self._clear_translation, width=66, height=34,
                       corner_radius=8,
                       fg_color="transparent", hover_color=SURFACE_ALT,
                       border_width=1, border_color=BORDER,
                       text_color=MUTED).pack(side="left", padx=2)

    def _save_translation(self):
        if not self._selected_entry:
            return
        trans = self.trans_text.get("1.0", "end-1c").strip()
        self._selected_entry.translation = trans
        self._refresh_entry_row(self._selected_entry)
        self.status_label.configure(text=f"已保存: {self._selected_entry.original_text[:30]} → {trans}")
        self._set_workspace_badge("译文已保存", SUCCESS)
        self._update_buttons()

    def _clear_translation(self):
        if not self._selected_entry:
            return
        self._selected_entry.translation = ""
        self.trans_text.delete("1.0", "end")
        self._refresh_entry_row(self._selected_entry)
        self._set_workspace_badge("待翻译", MUTED)
        self._update_buttons()

    # ─── Batch translate ─────────────────────

    def _on_batch_click(self):
        """Entry point for batch translate button — handles engine checks."""
        if self._is_batch_translating:
            # Cancel
            self._cancel_event.set()
            self.batch_btn.configure(state="disabled", text="正在取消...")
            return
        self._start_batch_translate()

    def _start_batch_translate(self):
        if self._is_batch_translating or self._is_scanning or self._is_applying or not self.scan_result:
            return

        dialog = BatchTranslateDialog(self, total=len(self._entries),
                                       untranslated=self.scan_result.total_count - self.scan_result.translated_count)
        self.wait_window(dialog)
        if not dialog.result:
            return

        scope = dialog.result["scope"]
        engine = dialog.result["engine"]
        source = dialog.result.get("source", "auto")
        target = dialog.result.get("target", "zh-CN")

        # Check engine config (e.g. Baidu needs API keys, OpenAI needs a profile)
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
        elif ENGINES.get(engine, {}).get("needs_config") and not is_engine_configured(engine):
            cred_dialog = EngineConfigDialog(self, engine)
            self.wait_window(cred_dialog)
            if not cred_dialog.result:
                return
            set_engine_config(engine, cred_dialog.result)  # persisted to config.json

        self._trans_engine_label = ENGINES.get(engine, {}).get("label", engine)
        self._trans_engine = engine
        if scope == "filtered":
            targets = [e for e in self._filtered_entries if not e.is_translated]
        elif scope == "untranslated":
            targets = [e for e in self._entries if not e.is_translated]
        else:
            targets = [e for e in self._entries]

        if not targets:
            messagebox.showinfo("提示", "没有需要翻译的条目")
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

        if not messagebox.askyesno("确认批量翻译",
                                    f"将对 {len(targets)} 条文本进行机器翻译\n"
                                    f"语言: {lang_label(source)} → {lang_label(target)}\n"
                                    "已有翻译的条目会被覆盖。\n是否继续？"):
            return

        self._is_batch_translating = True
        self._cancel_event.clear()
        self.batch_btn.configure(state="normal", text="✕ 取消翻译", fg_color=DANGER, hover_color=DANGER_HOVER)
        self._set_workspace_badge("翻译中", PRIMARY)
        self.status_label.configure(text=f"正在翻译 0/{len(targets)} ({self._trans_engine_label})...")
        self.progress_bar.set(0)

        self._trans_progress = 0
        self._trans_display = 0
        self._trans_total = len(targets)
        self._trans_preview = ""
        self._trans_start = time.time()
        self._trans_error = ""
        self.scan_btn.configure(state="disabled")
        self.apply_btn.configure(state="disabled")
        self.import_btn.configure(state="disabled")

        # Start recurring UI refresh timer (~100ms interval)
        self._pull_trans_progress()

        texts = [e.original_text for e in targets]
        text_types = [e.text_type for e in targets]
        threading.Thread(
            target=self._batch_worker,
            args=(targets, texts, source, target, text_types, dialog.result.get('ignore_cache', False)),
            daemon=True,
        ).start()

    def _pull_trans_progress(self):
        """Recurring progress monitor — fires every ~100ms during translation."""
        if not self._is_batch_translating:
            return
        if self._cancel_event.is_set():
            self.status_label.configure(text="正在取消，等待当前请求结束；已完成译文会保留")
            self._after(100, self._pull_trans_progress)
            return
        # Smoothly step towards the real progress (max +3 per tick)
        if self._trans_display < self._trans_progress:
            self._trans_display = min(self._trans_display + 3, self._trans_progress)
        elapsed = time.time() - self._trans_start
        pct = self._trans_display / self._trans_total if self._trans_total else 0
        self.status_label.configure(
            text=f"翻译 {self._trans_display}/{self._trans_total} ({elapsed:.0f}s, {self._trans_engine_label}) {self._trans_preview}")
        self.progress_bar.set(pct)
        self._after(100, self._pull_trans_progress)

    def _batch_worker(self, targets, texts, source='auto', target='zh-CN', text_types=None, ignore_cache=False):
        def pc(current, total, preview):
            self._trans_progress = current
            self._trans_preview = preview

        try:
            translations = batch_translate(texts, source=source, target=target,
                                           engine=self._trans_engine,
                                           progress_callback=pc,
                                           cancel_event=self._cancel_event,
                                           text_types=text_types,
                                           ignore_cache=ignore_cache)
            self._trans_error = get_last_translation_error()
        except Exception as exc:
            translations = [None] * len(texts)
            self._trans_error = f"翻译任务异常：{type(exc).__name__}"
        elapsed = time.time() - self._trans_start
        success = sum(1 for t in translations if t)
        fail = len(translations) - success
        cancelled = self._cancel_event.is_set()
        for entry, trans in zip(targets, translations):
            if trans:
                entry.translation = trans
        self._after(0, self._batch_complete, success, fail, elapsed, cancelled)

    def _batch_complete(self, success, fail, elapsed=0.0, cancelled=False):
        self._is_batch_translating = False
        self.batch_btn.configure(state="normal", text="🤖 一键翻译",
                                 fg_color=PRIMARY, hover_color=PRIMARY_HOVER)
        self.scan_btn.configure(state="normal")
        self.progress_bar.set(self._trans_progress / self._trans_total if self._trans_total else 0)
        self._sync_tree()  # 翻译可能改变了筛选之外的条目，整树刷新以同步状态和计数
        if self._selected_entry and self._selected_entry.translation:
            self._show_editor(self._selected_entry)
        self._update_buttons()
        if cancelled:
            msg = f"翻译已取消，已完成 {success} 条。用时 {elapsed:.0f} 秒"
        elif success == 0:
            msg = f"未获得有效译文，待翻译 {fail} 条。"
        else:
            msg = f"批量翻译完成！成功 {success} 条" + (f"，{fail} 条失败" if fail else "")
            msg += f"。用时 {elapsed:.0f} 秒"
        self.status_label.configure(text=msg)
        if fail and self._trans_error and not cancelled:
            msg += f"\n\n原因：{self._trans_error}\n已有译文未清空。修正配置或网络后选择“未翻译”重试。"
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
                                             initialfile=f"translation_{self.scan_result.map_name}.json")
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
                                             initialfile=f"translation_{self.scan_result.map_name}.csv")
        if not path:
            return
        try:
            export_csv(self.scan_result, path)
            messagebox.showinfo("导出成功", f"翻译已导出到:\n{path}")
        except Exception as e:
            messagebox.showerror("导出失败", str(e))

    def _import_translations(self):
        if self._is_batch_translating or self._is_scanning or self._is_applying:
            return
        if not self.scan_result:
            return
        path = filedialog.askopenfilename(title="导入翻译文件",
                                           filetypes=[("JSON/CSV", "*.json *.csv")])
        if not path:
            return
        try:
            entries = import_csv(path) if path.endswith('.csv') else import_json(path)
            n = apply_translations_from_dict(entries, self.scan_result)
            self._apply_filters()
            self._update_buttons()
            t = self.scan_result.translated_count
            self.status_label.configure(text=f"导入完成！匹配 {n} 条，共 {t}/{self.scan_result.total_count} 条已翻译")
            self._set_workspace_badge("译文已导入", SUCCESS if n else MUTED)
            messagebox.showinfo("导入成功", f"匹配到 {n}/{len(entries)} 条翻译\n共 {t}/{self.scan_result.total_count} 条已翻译")
        except Exception as e:
            messagebox.showerror("导入失败", str(e))

    # ─── Apply ───────────────────────────────

    def _start_apply(self):
        if self._is_batch_translating or self._is_scanning or self._is_applying:
            return
        if not self.scan_result or self.scan_result.translated_count == 0:
            messagebox.showwarning("提示", "没有已翻译的内容可应用")
            return

        temp_json = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                  f"_temp_trans_{self.scan_result.map_name}.json")
        export_json(self.scan_result, temp_json)

        if not messagebox.askyesno("确认回写",
                                    f"将修改 {self.scan_result.map_name} 中的 {self.scan_result.translated_count} 条文本\n"
                                    "程序会自动创建 .bak 备份。\n是否继续？"):
            if os.path.exists(temp_json):
                os.unlink(temp_json)
            return

        self._is_applying = True
        self.apply_btn.configure(state="disabled", text="回写中...")
        self._set_workspace_badge("回写中", DANGER)
        threading.Thread(target=self._apply_worker,
                         args=(self.scan_result.map_path, temp_json), daemon=True).start()

    def _apply_worker(self, map_path, json_path):
        try:
            stats = apply_translations(map_path, json_path, create_backup=True,
                                        dry_run=False, progress_callback=self._update_progress)
            self._after(0, self._apply_complete, stats, json_path)
        except Exception as e:
            self._after(0, self._apply_error, str(e), json_path)

    def _apply_complete(self, stats, json_path):
        self._is_applying = False
        self.apply_btn.configure(state="normal", text="应用到地图")
        self.progress_bar.set(1.0)
        msg = (f"回写完成！\n修改了 {stats['files_modified']} 个文件\n"
               f"应用了 {stats['applied']} 条\n失败 {stats['failed']} 条\n跳过 {stats['skipped']} 条")
        if stats.get('protected_skipped'):
            msg += f"\n受保护的标记名 {stats['protected_skipped']} 条 (未改写，保证机关正常运行)"
        if stats.get('backup_path'):
            msg += f"\n备份: {stats['backup_path']}"
        messagebox.showinfo("回写完成", msg)
        self.status_label.configure(text=f"回写完成: {stats['applied']} 条已应用")
        self._set_workspace_badge("回写完成", SUCCESS)
        if os.path.exists(json_path):
            os.unlink(json_path)

    def _apply_error(self, error_msg, json_path):
        self._is_applying = False
        self.apply_btn.configure(state="normal", text="应用到地图")
        self.progress_bar.set(0)
        self._set_workspace_badge("回写失败", DANGER)
        messagebox.showerror("回写失败", error_msg)
        if os.path.exists(json_path):
            os.unlink(json_path)

    # ─── Guide ──────────────────────────────

    def _generate_guide(self):
        if not self.scan_result:
            return
        path = filedialog.asksaveasfilename(title="保存替换指南", defaultextension=".html",
                                             filetypes=[("HTML files", "*.html")],
                                             initialfile=f"替换指南_{self.scan_result.map_name}.html")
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
        has_translated = has_data and self.scan_result.translated_count > 0
        s = "normal" if has_data else "disabled"
        self.export_json_btn.configure(state=s)
        self.export_csv_btn.configure(state=s)
        self.import_btn.configure(state=s)
        self.guide_btn.configure(state=s)
        bs = "normal" if (has_data and not self._is_batch_translating) else "disabled"
        self.batch_btn.configure(state=bs)
        self.apply_btn.configure(state="normal" if has_translated else "disabled")
        if self._is_batch_translating:
            self.batch_btn.configure(state="normal" if not self._cancel_event.is_set() else "disabled")
            self.apply_btn.configure(state="disabled")
            self.import_btn.configure(state="disabled")

    # ─── Close ──────────────────────────────

    def _on_close(self):
        """Clean shutdown — cancel pending after() callbacks, then destroy."""
        if self._is_scanning or self._is_applying or self._is_batch_translating:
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


class EngineConfigDialog(ctk.CTkToplevel):
    """Generic dialog for configuring translation engine API credentials."""
    def __init__(self, parent, engine_name):
        super().__init__(parent)
        self.configure(fg_color=APP_BG)
        self.result = None
        self.engine_name = engine_name
        info = ENGINES.get(engine_name, {})
        self.title(f"{info.get('label', engine_name)} 配置")

        height = 200 + len(info.get("config_fields", [])) * 60
        self.geometry(f"480x{height}")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        ctk.CTkLabel(self, text=f"{info.get('label', engine_name)} 需要配置参数",
                     font=("Microsoft YaHei", 14, "bold"),
                     text_color=TEXT).pack(pady=(15, 5))

        url = info.get("config_url", "")
        if url:
            ctk.CTkLabel(self, text=url, font=("Microsoft YaHei", 11),
                         text_color=MUTED).pack(pady=(0, 10))

        frame = ctk.CTkFrame(self, fg_color="transparent")
        frame.pack(padx=30, fill="x")

        self._entries = {}
        for field in info.get("config_fields", []):
            key = field["key"]
            label_text = field.get("label", key)
            placeholder = field.get("placeholder", f"输入{label_text}")
            ctk.CTkLabel(frame, text=label_text, font=("Microsoft YaHei", 11),
                         text_color=MUTED).pack(anchor="w")
            show = "*" if field.get("secret") else ""
            entry = ctk.CTkEntry(frame, placeholder_text=placeholder, show=show)
            entry.pack(fill="x", pady=(0, 8))
            self._entries[key] = entry

        btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        btn_frame.pack(pady=(15, 0))
        ctk.CTkButton(btn_frame, text="确认", command=self._confirm,
                       fg_color=PRIMARY, hover_color=PRIMARY_HOVER).pack(side="left", padx=5)
        ctk.CTkButton(btn_frame, text="取消", command=self.destroy,
                       fg_color=SURFACE_ALT, hover_color=BORDER,
                       text_color=TEXT).pack(side="left", padx=5)

        self.update_idletasks()
        pw, ph = parent.winfo_width(), parent.winfo_height()
        px, py = parent.winfo_x(), parent.winfo_y()
        self.geometry(f"480x{height}+{px + (pw - 480)//2}+{py + (ph - height)//2}")

    def _confirm(self):
        result = {}
        for key, entry in self._entries.items():
            val = entry.get().strip()
            if not val:
                messagebox.showwarning("提示", f"请填写所有配置项")
                return
            result[key] = val
        self.result = result
        self.destroy()


class ProfileManagerDialog(ctk.CTkToplevel):
    """Manage saved OpenAI-compatible model profiles: list / switch / add / delete."""
    def __init__(self, parent):
        super().__init__(parent)
        self.configure(fg_color=APP_BG)
        self.result = None
        self.title("大模型配置管理")
        self.geometry("480x380")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        ctk.CTkLabel(self, text="已保存的大模型配置",
                     font=("Microsoft YaHei", 15, "bold"),
                     text_color=TEXT).pack(pady=(15, 5))

        hint = ("配置保存在 config.json，下次启动自动加载。\n"
                "列表中的配置可切换为当前使用，也可删除或新建。")
        ctk.CTkLabel(self, text=hint, font=("Microsoft YaHei", 11),
                     text_color=MUTED, justify="left").pack(padx=30, anchor="w")

        dark = ctk.get_appearance_mode().lower() == "dark"
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("Profile.Treeview",
                        background=ROW_ODD[1] if dark else ROW_ODD[0],
                        fieldbackground=ROW_ODD[1] if dark else ROW_ODD[0],
                        foreground=TEXT[1] if dark else TEXT[0],
                        rowheight=28, borderwidth=0,
                        font=("Microsoft YaHei", 10))
        style.configure("Profile.Treeview.Heading",
                        background=SURFACE_ALT[1] if dark else SURFACE_ALT[0],
                        foreground=TEXT[1] if dark else TEXT[0],
                        font=("Microsoft YaHei", 10, "bold"), padding=(6, 6))
        self._tree = ttk.Treeview(self, style="Profile.Treeview",
                                  columns=("name", "model"), show="tree headings",
                                  height=6)
        self._tree.heading("#0", text="配置名")
        self._tree.heading("name", text="配置名")
        self._tree.heading("model", text="模型")
        self._tree.column("#0", width=0, stretch=False)
        self._tree.column("name", width=140)
        self._tree.column("model", width=160)
        self._tree.pack(fill="both", expand=True, padx=30, pady=(10, 8))

        self._populate()

        btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        btn_frame.pack(pady=(0, 15))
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

        self.update_idletasks()
        pw, ph = parent.winfo_width(), parent.winfo_height()
        px, py = parent.winfo_x(), parent.winfo_y()
        self.geometry(f"480x380+{px + (pw - 480)//2}+{py + (ph - 380)//2}")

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
                                            font=("Microsoft YaHei", 11),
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
        self.geometry("480x430")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        ctk.CTkLabel(self, text="新建大模型配置",
                     font=("Microsoft YaHei", 15, "bold"),
                     text_color=TEXT).pack(pady=(15, 5))

        info = ENGINES["OpenAI 兼容"]
        url = info.get("config_url", "")
        if url:
            ctk.CTkLabel(self, text=url, font=("Microsoft YaHei", 11),
                         text_color=MUTED).pack(pady=(0, 5))

        frame = ctk.CTkFrame(self, fg_color="transparent")
        frame.pack(padx=30, fill="x")

        self._entries = {}
        fields = [{"key": "profile_name", "label": "配置名称",
                   "placeholder": "如：DeepSeek / OpenAI / 通义千问"}] + info["config_fields"]
        for field in fields:
            key = field["key"]
            label_text = field.get("label", key)
            placeholder = field.get("placeholder", f"输入{label_text}")
            ctk.CTkLabel(frame, text=label_text, font=("Microsoft YaHei", 11),
                         text_color=MUTED).pack(anchor="w")
            show = "*" if field.get("secret") else ""
            entry = ctk.CTkEntry(frame, placeholder_text=placeholder, show=show)
            entry.pack(fill="x", pady=(0, 8))
            self._entries[key] = entry

        btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        btn_frame.pack(pady=(15, 0))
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
                                         font=("Microsoft YaHei", 10), text_color=MUTED)
        self._test_status.pack(pady=(8, 0))

        self.update_idletasks()
        pw, ph = parent.winfo_width(), parent.winfo_height()
        px, py = parent.winfo_x(), parent.winfo_y()
        self.geometry(f"480x430+{px + (pw - 480)//2}+{py + (ph - 430)//2}")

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


class BatchTranslateDialog(ctk.CTkToplevel):
    def __init__(self, parent, total, untranslated):
        super().__init__(parent)
        self.configure(fg_color=APP_BG)
        self.result = None
        self.title("批量翻译")
        self.geometry("440x650")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        ctk.CTkLabel(self, text="选择翻译范围", font=("Microsoft YaHei", 15, "bold")).pack(pady=(15, 5))
        ctk.CTkLabel(self, text=f"总计 {total} 条，未翻译 {untranslated} 条",
                     font=("Microsoft YaHei", 12)).pack(pady=(0, 10))

        choices = [
            ("all", f"全部条目 ({total} 条，已有翻译也会覆盖)"),
            ("untranslated", f"仅未翻译的 ({untranslated} 条)"),
            ("filtered", "仅当前筛选后未翻译的"),
        ]
        self._var = ctk.StringVar(value="untranslated")
        for val, label in choices:
            ctk.CTkRadioButton(self, text=label, variable=self._var,
                                value=val, font=("Microsoft YaHei", 12)).pack(anchor="w", padx=30, pady=2)

        # ── Translation language selector ──
        ctk.CTkLabel(self, text="翻译语言", font=("Microsoft YaHei", 15, "bold")).pack(pady=(15, 5))
        lang_frame = ctk.CTkFrame(self, fg_color="transparent")
        lang_frame.pack(fill="x", padx=30)

        lang_codes = [c for c in LANGUAGES if c != "auto"]
        lang_labels = [LANGUAGES[c]["label"] for c in lang_codes]
        all_labels = [LANGUAGES["auto"]["label"]] + lang_labels

        row = ctk.CTkFrame(lang_frame, fg_color="transparent")
        row.pack(fill="x")
        ctk.CTkLabel(row, text="源语言:", font=("Microsoft YaHei", 12)).pack(side="left")
        self._source_var = ctk.CTkOptionMenu(row, values=all_labels, width=160,
                                             font=("Microsoft YaHei", 12))
        self._source_var.pack(side="right")
        self._source_var.set("自动检测")

        row2 = ctk.CTkFrame(lang_frame, fg_color="transparent")
        row2.pack(fill="x", pady=(6, 0))
        ctk.CTkLabel(row2, text="目标语言:", font=("Microsoft YaHei", 12)).pack(side="left")
        self._target_var = ctk.CTkOptionMenu(row2, values=lang_labels, width=160,
                                             font=("Microsoft YaHei", 12))
        self._target_var.pack(side="right")
        self._target_var.set("简体中文")

        # ── Translation engine selector ──
        ctk.CTkLabel(self, text="翻译引擎", font=("Microsoft YaHei", 15, "bold")).pack(pady=(15, 5))
        engine_frame = ctk.CTkFrame(self, fg_color="transparent")
        engine_frame.pack(fill="x", padx=30)
        self._engine_var = ctk.StringVar(value="Google")

        engine_keys = list(ENGINES.keys())
        for k in engine_keys:
            info = ENGINES[k]
            label = f"{info['label']} ({info['hint']})"
            ctk.CTkRadioButton(engine_frame, text=label, variable=self._engine_var,
                                value=k, font=("Microsoft YaHei", 12),
                                command=self._on_engine_change).pack(anchor="w", pady=2)

        # ── OpenAI profile row (visible only when OpenAI engine selected) ──
        self._profile_row = ctk.CTkFrame(self, fg_color="transparent")
        self._profile_row.pack(fill="x", padx=30, pady=(8, 0))
        ctk.CTkLabel(self._profile_row, text="模型配置:",
                     font=("Microsoft YaHei", 12)).pack(side="left")
        profiles = get_openai_profiles()
        active_name = get_active_openai_name()
        self._profile_var = ctk.StringVar(value=active_name or "（无配置）")
        self._profile_menu = ctk.CTkOptionMenu(
            self._profile_row, variable=self._profile_var,
            values=profiles if profiles else ["（无配置）"],
            width=160, font=("Microsoft YaHei", 12))
        self._profile_menu.pack(side="right")
        self._manage_btn = ctk.CTkButton(self._profile_row, text="管理配置", width=80,
                                         font=("Microsoft YaHei", 12),
                                         command=self._open_profile_manager)
        self._manage_btn.pack(side="right", padx=(0, 8))
        self._update_profile_row_visibility()

        self._ignore_cache = ctk.BooleanVar(value=False)
        ctk.CTkCheckBox(self, text="忽略缓存，重新请求（可能产生费用）",
                       variable=self._ignore_cache,
                       font=("Microsoft YaHei", 12)).pack(anchor="w", padx=30, pady=(12, 0))

        btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        btn_frame.pack(fill="x", padx=30, pady=(15, 0))
        ctk.CTkButton(btn_frame, text="开始翻译", command=self._confirm,
                       fg_color=PRIMARY).pack(side="left", padx=5)
        ctk.CTkButton(btn_frame, text="取消", command=self.destroy).pack(side="left", padx=5)

        self.update_idletasks()
        pw, ph = parent.winfo_width(), parent.winfo_height()
        px, py = parent.winfo_x(), parent.winfo_y()
        self.geometry(f"440x650+{px + (pw - 440)//2}+{py + (ph - 650)//2}")

    def _on_engine_change(self):
        self._update_profile_row_visibility()

    def _update_profile_row_visibility(self):
        is_openai = self._engine_var.get() == "OpenAI 兼容"
        if is_openai:
            self._profile_row.pack(fill="x", padx=30, pady=(8, 0))
        else:
            self._profile_row.pack_forget()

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

    def _confirm(self):
        engine = self._engine_var.get()
        result = {
            "scope": self._var.get(),
            "engine": engine,
            "source": lang_code(self._source_var.get()),
            "target": lang_code(self._target_var.get()),
            "ignore_cache": self._ignore_cache.get(),
        }
        if engine == "OpenAI 兼容":
            profiles = get_openai_profiles()
            selected = self._profile_var.get()
            result["openai_profile"] = selected if selected in profiles else None
        self.result = result
        self.destroy()


if __name__ == '__main__':
    app = TranslationTool()
    app.mainloop()
