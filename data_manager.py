"""Small CustomTkinter view for managed data; maps and tasks have no delete action."""
from datetime import date, timedelta
import os
from pathlib import Path
from tkinter import messagebox, ttk
import customtkinter as ctk

import local_data as storage
from translator import clear_memory_cache
from ui_layout import fit_window


def size_label(size):
    for unit in ('B', 'KiB', 'MiB', 'GiB'):
        if size < 1024 or unit == 'GiB':
            return f'{size:.1f} {unit}'
        size /= 1024


class LocalDataDialog(ctk.CTkToplevel):
    def __init__(self, parent):
        super().__init__(parent)
        self._tool = parent
        self._rows = {}
        self.title('本地数据')
        self.transient(parent)
        toolbar = ctk.CTkFrame(self, fg_color='transparent')
        toolbar.pack(fill='x', padx=14, pady=12)
        ctk.CTkButton(toolbar, text='刷新', width=70, command=self.refresh).pack(side='left', padx=4)
        ctk.CTkButton(toolbar, text='打开数据目录', width=110, command=self._open_root).pack(side='left', padx=4)
        self.cache_button = ctk.CTkButton(toolbar, text='清理选中缓存', width=110, command=self._clear_selected)
        self.cache_button.pack(side='left', padx=4)
        ctk.CTkButton(toolbar, text='清理全部缓存', width=110, command=self._clear_all).pack(side='left', padx=4)
        table = ctk.CTkFrame(self, fg_color='transparent')
        table.pack(fill='both', expand=True, padx=14)
        self.tree = ttk.Treeview(table, columns=('size', 'state'), show='tree headings', style='App.Treeview')
        self.tree.heading('#0', text='数据')
        self.tree.heading('size', text='文件大小')
        self.tree.heading('state', text='状态')
        self.tree.column('#0', width=400)
        self.tree.column('size', width=110, stretch=False)
        self.tree.column('state', width=150, stretch=False)
        scrollbar = ttk.Scrollbar(table, orient='vertical', command=self.tree.yview)
        scrollbar.pack(side='right', fill='y')
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.pack(fill='both', expand=True)
        self.tree.bind('<<TreeviewSelect>>', lambda _: self._selection())
        footer = ctk.CTkFrame(self, fg_color='transparent')
        footer.pack(fill='x', padx=14, pady=12)
        self.cutoff = ctk.CTkEntry(footer, width=115)
        self.cutoff.insert(0, (date.today() - timedelta(days=30)).isoformat())
        self.cutoff.pack(side='left', padx=4)
        ctk.CTkButton(footer, text='清理此前统计', width=110, command=self._clear_reports).pack(side='left', padx=4)
        ctk.CTkButton(footer, text='清空清理区', width=110, command=self._purge).pack(side='left', padx=4)
        ctk.CTkButton(footer, text='关闭', width=80, command=self.destroy).pack(side='right', padx=4)
        self.refresh()
        fit_window(self, 760, 560, parent=parent, minimum=(640, 420))

    def _insert(self, name, path, state, kind='protected', parent=''):
        usage = storage.usage(path)
        row = self.tree.insert(parent, 'end', text=name, values=(size_label(usage['bytes']), state), open=True)
        self._rows[row] = dict(kind=kind, path=Path(path), name=name)
        return row

    def refresh(self):
        self.tree.delete(*self.tree.get_children())
        self._rows.clear()
        root = storage.data_root()
        self._insert('配置', root / 'config.json', '保护')
        self._insert('校对记录', root / 'translation-reviews.sqlite3', '保护')
        caches = self._insert('翻译缓存', root / 'translation-cache', '')
        for row in storage.list_caches():
            suffix = f" [{row['path'].name[-6:]}]" if row['path'].parent.name == 'maps' else ''
            self._insert(row['name'] + suffix, row['path'], '可清理', 'cache', caches)
        self._insert('旧共享缓存', storage.LEGACY_CACHE, '兼容保留')
        self._insert('运行统计', root / 'translation-runs', '按日期清理')
        tasks = self._insert('回写任务', root / 'writeback', '保护')
        states = {'paused': '已暂停', 'apply_failed': '失败待恢复', 'partial': '部分完成',
                  'applied': '已完成', 'planned': '待执行', 'copy_failed': '复制失败', 'unreadable': '不可读',
                  'new': '未准备', 'copying': '复制中', 'preflighting': '预检中', 'preflight_failed': '预检失败'}
        for row in storage.list_tasks():
            self._insert(row['name'], row['path'], states.get(row['state'], '待检查') + ' · 保护', parent=tasks)
        self._insert('清理区', root / 'trash', '可恢复')
        temporary = storage.PROJECT_ROOT / '.codex-tmp'
        node = self._insert('项目临时文件与历史备份', temporary, '人工确认')
        if temporary.is_dir():
            for path in sorted(temporary.iterdir()):
                self._insert(path.name, path, '人工确认', parent=node)
        self._insert('Python 缓存', storage.PROJECT_ROOT / '__pycache__', '可再生成')
        self._insert('pip 缓存', Path(os.getenv('PIP_CACHE_DIR') or str(storage.legacy_data_root().parent / 'pip/Cache')),
                     '人工确认')
        self._selection()

    def _selection(self):
        selected = self.tree.selection()
        row = self._rows.get(selected[0]) if selected else None
        self.cache_button.configure(state='normal' if row and row['kind'] == 'cache' else 'disabled')

    def _guard(self):
        if getattr(self._tool, '_is_batch_translating', False):
            messagebox.showinfo('本地数据', '翻译结束后再清理缓存。', parent=self)
            return False
        return True

    def _perform(self, operation):
        try:
            operation()
            self.refresh()
        except (OSError, ValueError) as exc:
            messagebox.showerror('未完成', str(exc), parent=self)

    def _open_root(self):
        root = storage.data_root()
        root.mkdir(parents=True, exist_ok=True)
        if os.name == 'nt':
            os.startfile(root)

    def _clear_selected(self):
        if not self._guard():
            return
        selected = self.tree.selection()
        row = self._rows.get(selected[0]) if selected else None
        if not row or row['kind'] != 'cache':
            return
        if messagebox.askyesno('清理缓存', f"将“{row['name']}”缓存移入清理区，暂不释放空间。\n"
                '该地图不再回读旧共享缓存，再次翻译可能产生 API 用量。继续？', parent=self):
            def clear():
                storage.clear_cache(row['path'])
                clear_memory_cache(row['path'])
            self._perform(clear)

    def _clear_all(self):
        if self._guard() and messagebox.askyesno('清理全部缓存',
                '将全部地图和通用缓存移入清理区，暂不释放空间；保留旧共享缓存并停止回读。\n'
                '再次翻译可能产生 API 用量。继续？', parent=self):
            def clear():
                storage.clear_all_caches()
                clear_memory_cache()
            self._perform(clear)

    def _clear_reports(self):
        try:
            cutoff = date.fromisoformat(self.cutoff.get().strip())
            paths = storage.reports_before(cutoff)
        except ValueError:
            messagebox.showwarning('日期', '日期格式：YYYY-MM-DD', parent=self)
            return
        if not paths:
            messagebox.showinfo('运行统计', '该日期前没有统计。', parent=self)
            return
        if messagebox.askyesno('清理运行统计', f'将 {cutoff} 之前的 {len(paths)} 份统计移入清理区。\n'
                '不删除译文、配置或任务。继续？', parent=self):
            self._perform(lambda: storage.clear_reports(paths, cutoff))

    def _purge(self):
        try:
            paths = storage.trash_candidates()
        except (ValueError, OSError) as exc:
            messagebox.showerror('清理区', str(exc), parent=self)
            return
        if paths and messagebox.askyesno('永久删除', '永久删除清理区中的缓存和旧统计以释放空间，无法撤销。\n'
                '配置、校对记录、回写任务和历史备份不在范围内。继续？', parent=self):
            self._perform(lambda: storage.purge_trash(paths))
