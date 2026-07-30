#!/usr/bin/env python3
"""Minecraft 地图翻译可视化工具 - GUI 主程序"""

import os
import sys
import threading
import time
from tkinter import filedialog, messagebox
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
from translator import batch_translate, ENGINES, is_engine_configured, get_engine_config, set_engine_config

ctk.set_appearance_mode("system")
ctk.set_default_color_theme("blue")

TYPE_NAMES = {
    'sign': '告示牌', 'entity_name': '命名牌',
    'command': '命令方块', 'book': '书',
    'scoreboard': '计分板', 'level_name': '世界名',
}



class TranslationTool(ctk.CTk):
    def __init__(self):
        super().__init__()
        self.title("阿鑫地图翻译工具")
        self.geometry("1200x750")
        self.minsize(900, 600)

        self.scan_result: Optional[ScanResult] = None
        self._entries: list[TextEntry] = []
        self._filtered_entries: list[TextEntry] = []
        self._selected_entry: Optional[TextEntry] = None
        self._is_scanning = False
        self._is_applying = False
        self._is_batch_translating = False
        self._row_cache: dict = {}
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
        self.top_frame = ctk.CTkFrame(self)
        self.top_frame.pack(fill="x", padx=10, pady=(10, 5))
        ctk.CTkLabel(self.top_frame, text="地图目录:", font=("Microsoft YaHei", 13)).pack(side="left", padx=(10, 5))
        self.dir_var = ctk.StringVar()
        self.dir_entry = ctk.CTkEntry(self.top_frame, textvariable=self.dir_var, width=400,
                                      placeholder_text="选择 Minecraft 存档文件夹...")
        self.dir_entry.pack(side="left", fill="x", expand=True, padx=5)
        self.browse_btn = ctk.CTkButton(self.top_frame, text="浏览", command=self._browse_directory, width=80)
        self.browse_btn.pack(side="left", padx=5)
        self.scan_btn = ctk.CTkButton(self.top_frame, text="扫描", command=self._start_scan, width=80,
                                      fg_color="#2d8a4e", hover_color="#236b3d")
        self.scan_btn.pack(side="left", padx=(5, 10))

        # ── Status bar ──
        self.status_frame = ctk.CTkFrame(self, height=32)
        self.status_frame.pack(fill="x", padx=10, pady=2)
        self.status_frame.pack_propagate(False)
        self.status_label = ctk.CTkLabel(self.status_frame, text="就绪", font=("Microsoft YaHei", 12))
        self.status_label.pack(side="left", padx=10)
        self.progress_bar = ctk.CTkProgressBar(self.status_frame, width=200)
        self.progress_bar.pack(side="right", padx=10)
        self.progress_bar.set(0)

        # ── Main content ──
        self.content_frame = ctk.CTkFrame(self)
        self.content_frame.pack(fill="both", expand=True, padx=10, pady=5)

        # ── Left: filters + table ──
        self.left_frame = ctk.CTkFrame(self.content_frame)
        self.left_frame.pack(side="left", fill="both", expand=True, padx=(0, 5))

        self._build_filters()

        # ── Translation progress state ──
        self._trans_progress = 0
        self._trans_display = 0
        self._trans_total = 0
        self._trans_preview = ""
        self._trans_start = 0.0
        self._trans_engine = "Google"

        # Table
        self.table_frame = ctk.CTkFrame(self.left_frame)
        self.table_frame.pack(fill="both", expand=True, padx=5, pady=5)

        self.table_scroll = ctk.CTkScrollableFrame(self.table_frame)
        self.table_scroll.pack(fill="both", expand=True)

        # ── Right: editor ──
        self.right_frame = ctk.CTkFrame(self.content_frame, width=350)
        self.right_frame.pack(side="right", fill="y", padx=(5, 0))
        self.right_frame.pack_propagate(False)
        ctk.CTkLabel(self.right_frame, text="翻译编辑器", font=("Microsoft YaHei", 14, "bold")).pack(pady=(10, 5))
        self.editor_frame = ctk.CTkScrollableFrame(self.right_frame)
        self.editor_frame.pack(fill="both", expand=True, padx=10, pady=5)
        self.editor_placeholder = ctk.CTkLabel(self.editor_frame, text="选择左侧条目\n以开始翻译",
                                                font=("Microsoft YaHei", 12), text_color="gray")
        self.editor_placeholder.pack(expand=True, pady=50)

        # ── Bottom bar ──
        self.bottom_frame = ctk.CTkFrame(self, height=45)
        self.bottom_frame.pack(fill="x", padx=10, pady=(5, 10))
        self.bottom_frame.pack_propagate(False)

        self.batch_btn = ctk.CTkButton(self.bottom_frame, text="🤖 一键翻译",
                                       command=self._on_batch_click, state="disabled",
                                       width=120, fg_color="#8e44ad", hover_color="#6c3483")
        self.batch_btn.pack(side="left", padx=5)
        self.export_json_btn = ctk.CTkButton(self.bottom_frame, text="导出 (JSON)",
                                             command=self._export_json, state="disabled", width=100)
        self.export_json_btn.pack(side="left", padx=5)
        self.export_csv_btn = ctk.CTkButton(self.bottom_frame, text="导出 (CSV)",
                                            command=self._export_csv, state="disabled", width=100)
        self.export_csv_btn.pack(side="left", padx=5)
        self.import_btn = ctk.CTkButton(self.bottom_frame, text="导入", command=self._import_translations,
                                        state="disabled", width=80)
        self.import_btn.pack(side="left", padx=5)
        self.guide_btn = ctk.CTkButton(self.bottom_frame, text="替换指南", command=self._generate_guide,
                                       state="disabled", width=100)
        self.guide_btn.pack(side="right", padx=5)
        self.apply_btn = ctk.CTkButton(self.bottom_frame, text="应用到地图", command=self._start_apply,
                                       state="disabled", width=120, fg_color="#c0392b", hover_color="#962d22")
        self.apply_btn.pack(side="right", padx=5)

    def _build_filters(self):
        self.filter_frame = ctk.CTkFrame(self.left_frame, height=40)
        self.filter_frame.pack(fill="x", padx=5, pady=5)
        self.filter_frame.pack_propagate(False)

        ctk.CTkLabel(self.filter_frame, text="搜索:", font=("Microsoft YaHei", 12)).pack(side="left", padx=(8, 3))
        self.search_entry = ctk.CTkEntry(self.filter_frame, width=140, placeholder_text="搜索原文/译文...")
        self.search_entry.pack(side="left", padx=3)
        self._search_debounce_id = None
        self.search_entry.bind("<KeyRelease>", self._on_search_key)

        ctk.CTkLabel(self.filter_frame, text="类型:", font=("Microsoft YaHei", 12)).pack(side="left", padx=(8, 3))
        self.type_filter = ctk.CTkOptionMenu(self.filter_frame, width=90,
                                              values=["全部", "sign", "entity_name", "command", "book", "scoreboard", "level_name"],
                                              command=lambda v: self._apply_filters())
        self.type_filter.pack(side="left", padx=3)
        self.type_filter.set("全部")

        ctk.CTkLabel(self.filter_frame, text="翻译:", font=("Microsoft YaHei", 12)).pack(side="left", padx=(8, 3))
        self.trans_filter = ctk.CTkOptionMenu(self.filter_frame, width=80,
                                               values=["全部", "已翻译", "未翻译"],
                                               command=lambda v: self._apply_filters())
        self.trans_filter.pack(side="left", padx=3)
        self.trans_filter.set("全部")

        self.count_label = ctk.CTkLabel(self.filter_frame, text="", font=("Microsoft YaHei", 11))
        self.count_label.pack(side="right", padx=10)

    # ─── Directory ──────────────────────────

    def _browse_directory(self):
        path = filedialog.askdirectory(title="选择 Minecraft 地图存档目录")
        if path:
            self.dir_var.set(path)

    def _on_search_key(self, event):
        if self._search_debounce_id:
            self.after_cancel(self._search_debounce_id)
        self._search_debounce_id = self.after(200, self._apply_filters)

    # ─── Scan ───────────────────────────────

    def _start_scan(self):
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
        self._selected_entry = None
        self._is_scanning = False
        self._clear_row_cache()
        self._apply_filters()
        self._update_buttons()
        self.scan_btn.configure(state="normal", text="扫描")
        self.status_label.configure(text=f"扫描完成！共 {len(self._entries)} 条文本 ({result.scan_time_ms/1000:.1f} 秒)")
        self.progress_bar.set(1.0)

    def _scan_error(self, error_msg):
        self._is_scanning = False
        self.scan_btn.configure(state="normal", text="扫描")
        self.status_label.configure(text="扫描失败")
        self.progress_bar.set(0)
        messagebox.showerror("扫描失败", error_msg)

    # ─── Row cache ──────────────────────────

    def _clear_row_cache(self):
        self._row_cache.clear()

    def _build_row_widgets(self):
        self._clear_row_cache()
        for w in self.table_scroll.winfo_children():
            w.destroy()

        if not self._filtered_entries:
            ctk.CTkLabel(self.table_scroll, text="无匹配条目",
                         font=("Microsoft YaHei", 12), text_color="gray").pack(expand=True, pady=20)
            self.count_label.configure(text="0 / 0")
            return

        # Shared grid columns on the scrollable frame itself — all rows aligned
        self.table_scroll.grid_columnconfigure(0, weight=1, minsize=200)
        self.table_scroll.grid_columnconfigure(1, weight=0, minsize=72)
        self.table_scroll.grid_columnconfigure(2, weight=0, minsize=130)
        self.table_scroll.grid_columnconfigure(3, weight=1, minsize=100)
        self.table_scroll.grid_columnconfigure(4, weight=0, minsize=34)

        # ── Styled header background ──
        hdr_bg = ctk.CTkFrame(self.table_scroll, height=32, fg_color=("#d9d9d9", "#2a2a2a"))
        hdr_bg.grid(row=0, column=0, columnspan=5, sticky="ew", pady=(0, 3))
        hdr_bg.grid_propagate(False)
        # Header labels gridded directly into table_scroll → same grid as data rows
        for i, text in enumerate(["原文", "类型", "坐标", "文件", "状态"]):
            ctk.CTkLabel(self.table_scroll, text=text, text_color=("black", "white"),
                         font=("Microsoft YaHei", 12, "bold"),
                         anchor="w").grid(row=0, column=i, padx=4, pady=4, sticky="ew")

        # Color scheme
        even_bg = ("#f5f5f5", "#2b2b2b")
        odd_bg = ("white", "#2e2e2e")
        sel_bg = ("#d0e4f7", "#1a3d5c")

        # Data rows — all gridded directly into the SAME parent
        for row_idx, entry in enumerate(self._filtered_entries, start=1):
            is_sel = entry is self._selected_entry
            parity = row_idx % 2
            bg = sel_bg if is_sel else (even_bg if parity == 0 else odd_bg)

            text_display = entry.original_text[:40] + ("..." if len(entry.original_text) > 40 else "")
            lbl_text = ctk.CTkLabel(self.table_scroll, text=text_display,
                                     font=("Microsoft YaHei", 11), anchor="w",
                                     fg_color=bg)
            lbl_text.grid(row=row_idx, column=0, padx=4, pady=1, sticky="ew")

            lbl_type = ctk.CTkLabel(self.table_scroll, text=TYPE_NAMES.get(entry.text_type, entry.text_type),
                                     font=("Microsoft YaHei", 11), anchor="w",
                                     fg_color=bg)
            lbl_type.grid(row=row_idx, column=1, padx=4, pady=1, sticky="ew")

            lbl_coord = ctk.CTkLabel(self.table_scroll, text=f"[{entry.block_x},{entry.block_y},{entry.block_z}]",
                                      font=("Microsoft YaHei", 10), anchor="w",
                                      fg_color=bg)
            lbl_coord.grid(row=row_idx, column=2, padx=4, pady=1, sticky="ew")

            lbl_file = ctk.CTkLabel(self.table_scroll, text=os.path.basename(entry.source_file),
                                     font=("Microsoft YaHei", 10), anchor="w",
                                     fg_color=bg)
            lbl_file.grid(row=row_idx, column=3, padx=4, pady=1, sticky="ew")

            status_text = "✓" if entry.is_translated else "○"
            status_color = "#2d8a4e" if entry.is_translated else "#888"
            lbl_status = ctk.CTkLabel(self.table_scroll, text=status_text,
                                       font=("Microsoft YaHei", 13),
                                       text_color=status_color, anchor="center",
                                       fg_color=bg)
            lbl_status.grid(row=row_idx, column=4, padx=4, pady=1, sticky="ew")

            labels = [lbl_text, lbl_type, lbl_coord, lbl_file, lbl_status]
            cb = lambda e, en=entry: self._select_entry(en)
            for ch in labels:
                ch.bind("<Button-1>", cb)

            self._row_cache[id(entry)] = (parity, labels)

        self.count_label.configure(text=f"{len(self._filtered_entries)} / {len(self._entries)}")

    def _highlight_row(self, entry, selected):
        cache = self._row_cache.get(id(entry))
        if not cache:
            return
        parity, labels = cache
        if selected:
            bg = ("#d0e4f7", "#1a3d5c")
        else:
            even_bg = ("#f5f5f5", "#2b2b2b")
            odd_bg = ("white", "#2e2e2e")
            bg = even_bg if parity == 0 else odd_bg
        for lbl in labels:
            if lbl and lbl.winfo_exists():
                lbl.configure(fg_color=bg)

    # ─── Filters ────────────────────────────

    def _apply_filters(self):
        self._filter_text = self.search_entry.get().strip().lower()
        self._filter_type = self.type_filter.get()
        self._filter_translated = self.trans_filter.get()

        if not self._entries:
            self._filtered_entries = []
            self._build_row_widgets()
            return

        filtered = self._entries[:]
        if self._filter_type != "全部":
            filtered = [e for e in filtered if e.text_type == self._filter_type]
        if self._filter_translated == "已翻译":
            filtered = [e for e in filtered if e.is_translated]
        elif self._filter_translated == "未翻译":
            filtered = [e for e in filtered if not e.is_translated]
        if self._filter_text:
            filtered = [e for e in filtered
                        if self._filter_text in e.original_text.lower()
                        or self._filter_text in e.translation.lower()]

        self._filtered_entries = filtered
        self._build_row_widgets()

    # ─── Selection ──────────────────────────

    def _select_entry(self, entry):
        if self._selected_entry is entry:
            return
        old = self._selected_entry
        self._selected_entry = entry
        if old:
            self._highlight_row(old, False)
        self._highlight_row(entry, True)
        self._show_editor(entry)

    # ─── Editor ─────────────────────────────

    def _show_editor(self, entry):
        for w in self.editor_frame.winfo_children():
            w.destroy()

        et = {'sign': '告示牌', 'entity_name': '命名牌 / CustomName',
              'command': '命令方块', 'book': '书与笔',
              'scoreboard': '计分板', 'level_name': '世界名称'}

        for label, value in [
            ("原文", entry.original_text),
            ("类型", et.get(entry.text_type, entry.text_type)),
            ("文件", entry.source_file),
            ("坐标", f"[{entry.block_x}, {entry.block_y}, {entry.block_z}]"),
            ("字段路径", entry.field_path),
        ]:
            frame = ctk.CTkFrame(self.editor_frame)
            frame.pack(fill="x", pady=3)
            ctk.CTkLabel(frame, text=f"{label}:", font=("Microsoft YaHei", 11, "bold"),
                         anchor="w").pack(anchor="w", padx=5, pady=(3, 0))
            ctk.CTkLabel(frame, text=value, font=("Microsoft YaHei", 11),
                         anchor="w", wraplength=300).pack(anchor="w", padx=5, pady=(0, 3))

        ctk.CTkLabel(self.editor_frame, text="翻译:", font=("Microsoft YaHei", 11, "bold"),
                     anchor="w").pack(anchor="w", padx=5, pady=(10, 2))
        self.trans_text = ctk.CTkTextbox(self.editor_frame, height=80, font=("Microsoft YaHei", 12))
        self.trans_text.pack(fill="x", padx=5, pady=5)
        self.trans_text.insert("1.0", entry.translation)

        btn_frame = ctk.CTkFrame(self.editor_frame, fg_color="transparent")
        btn_frame.pack(fill="x", padx=5, pady=5)
        ctk.CTkButton(btn_frame, text="保存翻译",
                       command=self._save_translation, width=90).pack(side="left", padx=2)
        ctk.CTkButton(btn_frame, text="复制原文",
                       command=lambda: self.clipboard_append(entry.original_text),
                       width=90).pack(side="left", padx=2)
        ctk.CTkButton(btn_frame, text="清空翻译",
                       command=self._clear_translation, width=90).pack(side="left", padx=2)

    def _save_translation(self):
        if not self._selected_entry:
            return
        trans = self.trans_text.get("1.0", "end-1c").strip()
        self._selected_entry.translation = trans
        cache = self._row_cache.get(id(self._selected_entry))
        if cache:
            lbl_status = cache[1][4]
            if lbl_status and lbl_status.winfo_exists():
                lbl_status.configure(text="✓" if trans else "○",
                                     text_color="#2d8a4e" if trans else "#888")
        self.status_label.configure(text=f"已保存: {self._selected_entry.original_text[:30]} → {trans}")
        self._update_buttons()

    def _clear_translation(self):
        if not self._selected_entry:
            return
        self._selected_entry.translation = ""
        self.trans_text.delete("1.0", "end")
        cache = self._row_cache.get(id(self._selected_entry))
        if cache:
            lbl_status = cache[1][4]
            if lbl_status and lbl_status.winfo_exists():
                lbl_status.configure(text="○", text_color="#888")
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
        if self._is_batch_translating or not self.scan_result:
            return

        dialog = BatchTranslateDialog(self, total=len(self._entries),
                                       untranslated=self.scan_result.total_count - self.scan_result.translated_count)
        self.wait_window(dialog)
        if not dialog.result:
            return

        scope = dialog.result["scope"]
        engine = dialog.result["engine"]

        # Check engine config (e.g. Baidu needs API keys, OpenAI needs base_url)
        if ENGINES.get(engine, {}).get("needs_config") and not is_engine_configured(engine):
            cred_dialog = EngineConfigDialog(self, engine)
            self.wait_window(cred_dialog)
            if not cred_dialog.result:
                return
            set_engine_config(engine, cred_dialog.result)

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

        if not messagebox.askyesno("确认批量翻译",
                                    f"将对 {len(targets)} 条文本进行机器翻译\n"
                                    "已有翻译的条目会被覆盖。\n是否继续？"):
            return

        self._is_batch_translating = True
        self._cancel_event.clear()
        self.batch_btn.configure(state="normal", text="✕ 取消翻译", fg_color="#c0392b", hover_color="#962d22")
        self.status_label.configure(text=f"正在翻译 0/{len(targets)} ({self._trans_engine_label})...")
        self.progress_bar.set(0)

        self._trans_progress = 0
        self._trans_total = len(targets)
        self._trans_preview = ""
        self._trans_start = time.time()

        # Start recurring UI refresh timer (~100ms interval)
        self._pull_trans_progress()

        texts = [e.original_text for e in targets]
        threading.Thread(target=self._batch_worker, args=(targets, texts), daemon=True).start()

    def _pull_trans_progress(self):
        """Recurring progress monitor — fires every ~100ms during translation."""
        if not self._is_batch_translating:
            return
        if self._cancel_event.is_set():
            self._on_batch_cancelled()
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

    def _batch_worker(self, targets, texts):
        def pc(current, total, preview):
            self._trans_progress = current
            self._trans_preview = preview

        translations = batch_translate(texts, engine=self._trans_engine,
                                       progress_callback=pc,
                                       cancel_event=self._cancel_event)

        self._trans_progress = self._trans_total
        self._trans_display = self._trans_total
        elapsed = time.time() - self._trans_start
        success = sum(1 for t in translations if t)
        fail = len(translations) - success
        cancelled = self._cancel_event.is_set()
        for entry, trans in zip(targets, translations):
            if trans:
                entry.translation = trans
        self._after(0, self._batch_complete, success, fail, elapsed, cancelled)

    def _on_batch_cancelled(self):
        self._is_batch_translating = False
        self.batch_btn.configure(state="normal", text="🤖 一键翻译",
                                 fg_color="#8e44ad", hover_color="#6c3483")
        self.progress_bar.set(0)
        self.status_label.configure(text="翻译已取消")

    def _batch_complete(self, success, fail, elapsed=0.0, cancelled=False):
        self._is_batch_translating = False
        self.batch_btn.configure(state="normal", text="🤖 一键翻译",
                                 fg_color="#8e44ad", hover_color="#6c3483")
        self.progress_bar.set(1.0 if not cancelled else 0)
        for entry in self._filtered_entries:
            cache = self._row_cache.get(id(entry))
            if cache:
                lbl_status = cache[1][4]
                if lbl_status and lbl_status.winfo_exists():
                    lbl_status.configure(text="✓" if entry.is_translated else "○",
                                         text_color="#2d8a4e" if entry.is_translated else "#888")
        if self._selected_entry and self._selected_entry.translation:
            self._show_editor(self._selected_entry)
        self._update_buttons()
        if cancelled:
            msg = f"翻译已取消，已完成 {success} 条。用时 {elapsed:.0f} 秒"
        else:
            msg = f"批量翻译完成！成功 {success} 条" + (f"，{fail} 条失败" if fail else "")
            msg += f"。用时 {elapsed:.0f} 秒"
        self.status_label.configure(text=msg)
        if not cancelled:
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
            messagebox.showinfo("导入成功", f"匹配到 {n}/{len(entries)} 条翻译\n共 {t}/{self.scan_result.total_count} 条已翻译")
        except Exception as e:
            messagebox.showerror("导入失败", str(e))

    # ─── Apply ───────────────────────────────

    def _start_apply(self):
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
        if stats.get('backup_path'):
            msg += f"\n备份: {stats['backup_path']}"
        messagebox.showinfo("回写完成", msg)
        self.status_label.configure(text=f"回写完成: {stats['applied']} 条已应用")
        if os.path.exists(json_path):
            os.unlink(json_path)

    def _apply_error(self, error_msg, json_path):
        self._is_applying = False
        self.apply_btn.configure(state="normal", text="应用到地图")
        self.progress_bar.set(0)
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
                     font=("Microsoft YaHei", 14, "bold")).pack(pady=(15, 5))

        url = info.get("config_url", "")
        if url:
            ctk.CTkLabel(self, text=url, font=("Microsoft YaHei", 11),
                         text_color="gray").pack(pady=(0, 10))

        frame = ctk.CTkFrame(self, fg_color="transparent")
        frame.pack(padx=30, fill="x")

        self._entries = {}
        for field in info.get("config_fields", []):
            key = field["key"]
            label_text = field.get("label", key)
            placeholder = field.get("placeholder", f"输入{label_text}")
            ctk.CTkLabel(frame, text=f"{label_text}:", font=("Microsoft YaHei", 12)).pack(anchor="w")
            show = "*" if field.get("secret") else ""
            entry = ctk.CTkEntry(frame, placeholder_text=placeholder, show=show)
            entry.pack(fill="x", pady=(0, 8))
            self._entries[key] = entry

        btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        btn_frame.pack(pady=(15, 0))
        ctk.CTkButton(btn_frame, text="确认", command=self._confirm,
                       fg_color="#8e44ad").pack(side="left", padx=5)
        ctk.CTkButton(btn_frame, text="取消", command=self.destroy).pack(side="left", padx=5)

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


class BatchTranslateDialog(ctk.CTkToplevel):
    def __init__(self, parent, total, untranslated):
        super().__init__(parent)
        self.result = None
        self.title("批量翻译")
        self.geometry("440x400")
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
                                value=k, font=("Microsoft YaHei", 12)).pack(anchor="w", pady=2)

        btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        btn_frame.pack(fill="x", padx=30, pady=(15, 0))
        ctk.CTkButton(btn_frame, text="开始翻译", command=self._confirm,
                       fg_color="#8e44ad").pack(side="left", padx=5)
        ctk.CTkButton(btn_frame, text="取消", command=self.destroy).pack(side="left", padx=5)

        self.update_idletasks()
        pw, ph = parent.winfo_width(), parent.winfo_height()
        px, py = parent.winfo_x(), parent.winfo_y()
        self.geometry(f"440x400+{px + (pw - 440)//2}+{py + (ph - 400)//2}")

    def _confirm(self):
        self.result = {"scope": self._var.get(), "engine": self._engine_var.get()}
        self.destroy()


if __name__ == '__main__':
    app = TranslationTool()
    app.mainloop()
