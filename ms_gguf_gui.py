#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ModelScope GGUF 模型搜索与下载器（图形界面）

Copyright (c) 2026 wfhefe
License: CC BY-NC 4.0 (署名-非商业性使用) — 禁止商业使用
https://github.com/wfhefe/modelscope-gguf-downloader

两个页面：
  * 搜索页：关键词搜索 → 选模型 → 选仓库内的 .gguf 文件 → 加入下载
  * 下载页：任务列表、总进度、暂停/继续/取消、清空已完成

用法：双击 run.bat，或在本目录执行  python ms_gguf_gui.py
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from dataclasses import dataclass, field
from tkinter import filedialog, font as tkfont, messagebox, ttk

from ms_gguf_client import (
    ApiError,
    GgufFile,
    ModelItem,
    ModelScopeClient,
    _Cancelled,
    app_dir,
    default_download_dir,
    fmt_count,
    fmt_date,
    human_size,
    resource_path,
    safe_dirname,
)

APP_TITLE = "ModelScope GGUF 下载器"
CONFIG_PATH = os.path.join(app_dir(), "config.json")

SORT_OPTIONS = {
    "下载量（最热）": "downloads",
    "点赞数": "likes",
    "最近更新": "last_modified",
    "综合排序": "default",
}
SORT_DEFAULT = "下载量（最热）"
PAGE_SIZES = [10, 20, 50]

# 下载任务状态
ST_QUEUED = "排队中"
ST_DOWNLOADING = "下载中"
ST_PAUSED = "已暂停"
ST_DONE = "已完成"
ST_ERROR = "失败"
ST_CANCELLED = "已取消"


def load_config() -> dict:
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def save_config(cfg: dict) -> None:
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh, ensure_ascii=False, indent=2)
    except Exception:
        pass


def enable_high_dpi() -> None:
    """
    让 Windows 上的 tkinter 正确响应系统 DPI 缩放（如 125% / 150% / 200%）。
    不声明 DPI 感知时，窗口会被系统按比例放大导致超出屏幕、文字发虚。
    """
    if sys.platform != "win32":
        return
    try:
        import ctypes

        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PER_MONITOR_DPI_AWARE
        except Exception:
            ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


@dataclass
class DownloadTask:
    """一个待下载文件的下载任务。"""
    repo_id: str
    file: GgufFile
    dest_dir: str
    status: str = ST_QUEUED
    done: int = 0
    total: int = 0
    speed: float = 0.0
    error: str = ""
    final_path: str = ""

    @property
    def file_name(self) -> str:
        return self.file.name

    @property
    def progress(self) -> float:
        if self.status == ST_DONE:
            return 1.0
        if self.total <= 0:
            return 0.0
        return max(0.0, min(1.0, self.done / self.total))


def set_window_icon(root: tk.Tk) -> None:
    """
    设置窗口 / 任务栏图标。

    PyInstaller 的 --icon 只改 exe 文件本身的图标，
    窗口和任务栏用的是 Tk 的默认羽毛图标，必须运行时设置。
    """
    ico = resource_path("icon.ico")
    png = resource_path("icon.png")
    # Windows 用 iconbitmap 效果最好
    try:
        if os.path.exists(ico):
            root.iconbitmap(default=ico)
            return
    except Exception:
        pass
    # 跨平台兜底：iconphoto（Linux/macOS 主要靠这个）
    try:
        if os.path.exists(png):
            img = tk.PhotoImage(file=png)
            root.iconphoto(True, img)
            root._icon_ref = img  # 防止被 GC 回收
            return
    except Exception:
        pass
    try:
        if os.path.exists(ico):
            root.iconphoto(True, tk.PhotoImage(file=ico))
    except Exception:
        pass


def pick_ui_font(root: tk.Tk) -> str:
    """
    选一个系统里真实存在的界面字体，避免 Linux/macOS 上缺字变成方块。
    按“中文字体优先、退化到默认”的顺序挑。
    """
    try:
        available = set(tkfont.families(root))
    except Exception:
        available = set()
    candidates = [
        "Microsoft YaHei UI",  # Windows
        "Microsoft YaHei",
        "PingFang SC",         # macOS
        "Hiragino Sans GB",
        "Noto Sans CJK SC",    # 常见 Linux 中文字体
        "Source Han Sans SC",
        "WenQuanYi Micro Hei",
        "DejaVu Sans",         # Linux 兜底（无中文时会退化，但不至于崩溃）
        "Segoe UI",            # 老 Windows
        "TkDefaultFont",
    ]
    for name in candidates:
        if name in available:
            return name
    return "TkDefaultFont"


def pick_theme(style: ttk.Style) -> str:
    """挑一个当前平台可用的 ttk 主题。"""
    try:
        themes = set(style.theme_names())
    except Exception:
        themes = set()
    for name in ("vista", "winnative", "clam", "alt", "default"):
        if name in themes:
            return name
    return "default"


# ---------------------------------------------------------------- 深浅色主题
LIGHT = {
    "name": "light",
    "bg": "#f5f6f8",            # 窗口底色
    "surface": "#ffffff",       # 表格/输入框底色
    "surface_alt": "#f7f9fc",   # 表格斑马纹
    "fg": "#1f2328",            # 主文字
    "fg_muted": "#666666",      # 次要文字
    "border": "#d0d7de",
    "pager_bg": "#eef1f5",
    "pager_fg": "#444444",
    "accent": "#0b5cad",
    "row_even": "#ffffff",
    "row_odd": "#f7f9fc",
    "st_done": "#1a7f37",
    "st_error": "#c62828",
    "st_paused": "#b26a00",
    "st_cancelled": "#888888",
    "st_running": "#0b5cad",
    "sel_bg": "#cfe4ff",
    "sel_fg": "#0b2e57",
}

DARK = {
    "name": "dark",
    "bg": "#1e1f22",
    "surface": "#2b2d31",
    "surface_alt": "#26282c",
    "fg": "#e6e6e6",
    "fg_muted": "#9aa0a6",
    "border": "#3a3d42",
    "pager_bg": "#26282c",
    "pager_fg": "#c9ccd1",
    "accent": "#4c9aff",
    "row_even": "#2b2d31",
    "row_odd": "#26282c",
    "st_done": "#4ade80",
    "st_error": "#ff6b6b",
    "st_paused": "#f0b429",
    "st_cancelled": "#8b9096",
    "st_running": "#4c9aff",
    "sel_bg": "#2f5d9e",
    "sel_fg": "#ffffff",
}


def apply_theme_colors(root: tk.Tk, style: ttk.Style, palette: dict, ui_font: str, scale: float) -> None:
    """
    把配色应用到 ttk 样式和 Tk 默认选项。

    深色模式统一用 clam 主题——vista/xpnative 是系统原生绘制，
    很多颜色项不生效，深色下会出现白底白字的补丁。
    """
    p = palette
    dark = p["name"] == "dark"

    # 深色必须用 clam；浅色优先用系统原生主题（更好看）
    base_theme = "clam" if dark else pick_theme(style)
    try:
        style.theme_use(base_theme)
    except Exception:
        pass

    bg = p["bg"]
    surface = p["surface"]
    alt = p["surface_alt"]
    border = p["border"]
    fg = p["fg"]
    muted = p["fg_muted"]

    root.configure(bg=bg)

    # ---- 原生 Tk 控件（Menu、下拉列表）不受 ttk 控制，用 option 数据库 ----
    root.option_add("*Background", bg)
    root.option_add("*Foreground", fg)
    root.option_add("*Menu.background", surface)
    root.option_add("*Menu.foreground", fg)
    root.option_add("*Menu.activeBackground", p["sel_bg"])
    root.option_add("*Menu.activeForeground", p["sel_fg"])
    root.option_add("*TCombobox*Listbox.background", surface)
    root.option_add("*TCombobox*Listbox.foreground", fg)
    root.option_add("*TCombobox*Listbox.selectBackground", p["sel_bg"])
    root.option_add("*TCombobox*Listbox.selectForeground", p["sel_fg"])

    # ---- 全局默认 ----
    style.configure(".", background=bg, foreground=fg, fieldbackground=surface, bordercolor=border)

    # ---- Frame / Label ----
    style.configure("TFrame", background=bg)
    style.configure("TLabel", background=bg, foreground=fg)
    style.configure("TLabelframe", background=bg, bordercolor=border, lightcolor=border, darkcolor=border)
    style.configure("TLabelframe.Label", background=bg, foreground=fg)
    # clam 主题下勾选框的 indicator 默认太小，容易出现“□”被压成一条竖线
    _ind = int(14 * scale)
    style.configure("TCheckbutton", background=bg, foreground=fg, padding=(4, 4),
                    indicatorsize=_ind, indicatorbackground=surface,
                    indicatorforeground=p["accent"], bordercolor=border,
                    lightcolor=border, darkcolor=border)
    style.map("TCheckbutton",
              background=[("active", bg)],
              indicatorbackground=[("selected", p["accent"]), ("active", alt)],
              indicatorforeground=[("selected", p["sel_fg"])],
              foreground=[("disabled", muted)])
    style.configure("TRadiobutton", background=bg, foreground=fg, padding=(4, 4),
                    indicatorsize=_ind, indicatorbackground=surface,
                    indicatorforeground=p["accent"], bordercolor=border)
    style.map("TRadiobutton", background=[("active", bg)],
              indicatorbackground=[("selected", p["accent"])])
    style.configure("TPanedwindow", background=bg)
    style.configure("TSeparator", background=border)

    # ---- 按钮 ----
    # padding 显式给足，否则 clam 主题下中文按钮文字会被裁切
    style.configure("TButton", background=surface, foreground=fg, bordercolor=border,
                    lightcolor=border, darkcolor=border, focusthickness=0, relief="flat",
                    padding=(10, 5), anchor="center")
    style.map("TButton",
              background=[("pressed", border), ("active", alt), ("disabled", bg)],
              foreground=[("disabled", muted)])

    # ---- 输入框 / 下拉框 ----
    style.configure("TEntry", fieldbackground=surface, background=surface, foreground=fg,
                    insertcolor=fg, bordercolor=border, lightcolor=border, darkcolor=border,
                    padding=(6, 4))
    style.map("TEntry",
              fieldbackground=[("disabled", bg), ("readonly", surface)],
              foreground=[("disabled", muted)])

    style.configure("TCombobox", fieldbackground=surface, background=surface, foreground=fg,
                    arrowcolor=fg, bordercolor=border, lightcolor=border, darkcolor=border,
                    padding=(6, 4), arrowsize=int(12 * scale))
    style.map("TCombobox",
              fieldbackground=[("readonly", surface), ("disabled", bg)],
              background=[("active", alt), ("readonly", surface)],
              foreground=[("readonly", fg), ("disabled", muted)],
              selectbackground=[("readonly", surface)],
              selectforeground=[("readonly", fg)])
    # 下拉箭头区域宽度：clam 下默认很窄，点不到
    try:
        style.configure("TCombobox", arrowsize=int(14 * scale))
    except Exception:
        pass

    # ---- 选项卡 ----
    style.configure("TNotebook", background=bg, bordercolor=border,
                    lightcolor=bg, darkcolor=bg, tabmargins=(2, 4, 2, 0))
    style.configure("TNotebook.Tab", background=surface, foreground=muted, padding=(12, 5),
                    bordercolor=border, lightcolor=surface, darkcolor=surface)
    style.map("TNotebook.Tab",
              background=[("selected", bg), ("active", alt)],
              foreground=[("selected", p["accent"]), ("active", fg)])

    # ---- 滚动条 ----
    style.configure("TScrollbar", background=alt, troughcolor=bg, bordercolor=bg,
                    arrowcolor=fg, lightcolor=border, darkcolor=border)
    style.map("TScrollbar", background=[("active", border), ("pressed", p["accent"])])

    # ---- 进度条 ----
    style.configure("TProgressbar", background=p["accent"], troughcolor=alt,
                    bordercolor=border, lightcolor=p["accent"], darkcolor=p["accent"])

    # ---- Treeview（表格）----
    style.configure("Treeview", background=surface, fieldbackground=surface, foreground=fg,
                    rowheight=int(22 * scale), font=(ui_font, 9),
                    bordercolor=border, lightcolor=surface, darkcolor=surface, borderwidth=1)
    style.map("Treeview",
              background=[("selected", p["sel_bg"])],
              foreground=[("selected", p["sel_fg"])])
    style.configure("Treeview.Heading", background=alt, foreground=fg,
                    font=(ui_font, 9, "bold"), relief="flat", borderwidth=0,
                    bordercolor=border, lightcolor=alt, darkcolor=alt)
    style.map("Treeview.Heading",
              background=[("active", border), ("pressed", border)],
              foreground=[("active", fg)],
              relief=[("pressed", "flat")])

    # ---- 自定义样式 ----
    style.configure("Title.TLabel", font=(ui_font, 13, "bold"), background=bg, foreground=fg)
    style.configure("Hint.TLabel", foreground=muted, background=bg)
    style.configure("Status.TLabel", foreground=fg, background=bg)
    style.configure("Pager.TFrame", background=p["pager_bg"])
    style.configure("Pager.TLabel", background=p["pager_bg"], foreground=p["pager_fg"])
    style.configure("TMenubutton", background=surface, foreground=fg, bordercolor=border,
                    lightcolor=border, darkcolor=border)
    style.map("TMenubutton", background=[("active", alt)])

class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.cfg = load_config()

        self.root.title(APP_TITLE)
        set_window_icon(self.root)
        self.scale = max(1.0, float(self.root.winfo_fpixels("1i")) / 96.0)
        self._fit_window()

        self.events: "queue.Queue[tuple]" = queue.Queue()
        self.cancel_event = threading.Event()
        self.worker: threading.Thread | None = None

        self.models: list[ModelItem] = []
        self._files: list[GgufFile] = []
        self.current_page = 1
        self.total_count = 0
        self.page_size = int(self.cfg.get("page_size", 20))
        self.download_dir = self.cfg.get("download_dir") or default_download_dir()
        # 多线程下载：并发连接数与分块大小
        self.connections = max(1, min(32, int(self.cfg.get("connections", 8))))
        self.chunk_size = int(self.cfg.get("chunk_size", 4 * 1024 * 1024))
        self.selected_model: ModelItem | None = None

        # 下载队列状态
        self.tasks: list[DownloadTask] = []
        self.running = False          # 是否有后台下载线程在跑
        self.current_task: int = -1   # 正在下载的任务索引

        # 先确定可用字体，供后续构建界面使用（跨平台关键）
        self.ui_font = pick_ui_font(self.root)
        # 主题：light / dark
        self.theme_name = self.cfg.get("theme", "light")
        if self.theme_name not in ("light", "dark"):
            self.theme_name = "light"
        self.palette = DARK if self.theme_name == "dark" else LIGHT

        self._build_ui()
        self._setup_styles()
        # 同步右侧标题与初始勾选状态
        try:
            self.right_frame.configure(text="仓库内的 GGUF 文件" if self.gguf_only_var.get() else "仓库内的全部文件")
        except Exception:
            pass
        self.root.after(100, self._poll_events)
        self.root.after(300, self.do_search)

    # ================================================================ 尺寸
    def _fit_window(self):
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        s = self.scale
        w = min(int(1180 * s), int(sw * 0.92))
        h = min(int(780 * s), int(sh * 0.88))
        w = max(w, int(760 * s))
        h = max(h, int(520 * s))
        self.root.geometry(f"{w}x{h}+{max(0, (sw - w) // 2)}+{max(0, (sh - h) // 3)}")
        self.root.minsize(int(760 * s), int(520 * s))

    def px(self, v: int) -> int:
        return int(v * self.scale)

    # ================================================================ UI
    def _setup_styles(self):
        style = ttk.Style(self.root)
        ui_font = pick_ui_font(self.root)
        self.ui_font = ui_font
        apply_theme_colors(self.root, style, self.palette, ui_font, self.scale)
        # 表格行颜色（斑马纹 + 状态色）跟随主题
        self._apply_tree_colors()

    def _apply_tree_colors(self):
        """把当前主题的行颜色应用到两个表格。"""
        p = self.palette
        try:
            self.model_tree.tag_configure("odd", background=p["row_odd"], foreground=p["fg"])
            self.model_tree.tag_configure("even", background=p["row_even"], foreground=p["fg"])
        except Exception:
            pass
        try:
            self.task_tree.tag_configure(ST_DONE, foreground=p["st_done"])
            self.task_tree.tag_configure(ST_ERROR, foreground=p["st_error"])
            self.task_tree.tag_configure(ST_PAUSED, foreground=p["st_paused"])
            self.task_tree.tag_configure(ST_CANCELLED, foreground=p["st_cancelled"])
            self.task_tree.tag_configure(ST_DOWNLOADING, foreground=p["st_running"])
        except Exception:
            pass

    def toggle_theme(self):
        """在浅色 / 深色之间切换，并记住选择。"""
        self.theme_name = "dark" if self.theme_name == "light" else "light"
        self.palette = DARK if self.theme_name == "dark" else LIGHT
        self.cfg["theme"] = self.theme_name
        save_config(self.cfg)
        self._setup_styles()
        self._restyle_menus()
        self._update_theme_button()
        self.status_var.set(f"已切换到{'深色' if self.theme_name == 'dark' else '浅色'}主题。")

    def _update_theme_button(self):
        try:
            self.btn_theme.configure(text="☀ 浅色" if self.theme_name == "dark" else "🌙 深色")
        except Exception:
            pass

    def _restyle_menus(self):
        """Tk 的 Menu 不受 ttk 样式影响，切换主题时要重建。"""
        p = self.palette
        try:
            self.task_menu.destroy()
        except Exception:
            pass
        self.task_menu = tk.Menu(
            self.root, tearoff=0,
            background=p["surface"], foreground=p["fg"],
            activebackground=p["sel_bg"], activeforeground=p["sel_fg"],
            bd=0, relief="flat",
        )
        self.task_menu.add_command(label="暂停", command=self.pause_selected)
        self.task_menu.add_command(label="继续", command=self.resume_selected)
        self.task_menu.add_separator()
        self.task_menu.add_command(label="删除任务", command=self.delete_selected)
        self.task_menu.add_command(label="删除任务并删已下载文件", command=lambda: self.delete_selected(remove_files=True))
        self.task_menu.add_separator()
        self.task_menu.add_command(label="打开所在文件夹", command=self.reveal_selected)
        self.task_menu.add_command(label="复制下载链接", command=self.copy_selected_links)

    def _build_ui(self):
        pad = 8
        px = self.px

        # ---------- 顶部 ----------
        top = ttk.Frame(self.root, padding=(pad, pad, pad, 0))
        top.pack(fill="x")
        ttk.Label(top, text="ModelScope GGUF 下载器", style="Title.TLabel").pack(side="left")
        ttk.Label(top, text="by wfhefe", style="Hint.TLabel").pack(side="left", padx=(8, 0), pady=(6, 0))
        ttk.Button(top, text="设置", width=8, command=self.open_settings).pack(side="right")
        ttk.Button(top, text="打开下载目录", width=13, command=self.open_download_dir).pack(side="right", padx=(0, 6))
        self.btn_theme = ttk.Button(top, text="🌙 深色", width=9, command=self.toggle_theme)
        self.btn_theme.pack(side="right", padx=(0, 6))
        self._update_theme_button()

        # ---------- 选项卡 ----------
        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill="both", expand=True, padx=pad, pady=pad)

        self.search_tab = ttk.Frame(self.notebook, padding=0)
        self.download_tab = ttk.Frame(self.notebook, padding=0)
        self.notebook.add(self.search_tab, text="  搜索模型  ")
        self.notebook.add(self.download_tab, text="  下载  ")

        self._build_search_tab(self.search_tab)
        self._build_download_tab(self.download_tab)

        # ---------- 状态栏 ----------
        status = ttk.Frame(self.root, padding=(pad, 0, pad, 4))
        status.pack(fill="x")
        self.status_var = tk.StringVar(value="就绪")
        ttk.Label(status, textvariable=self.status_var, style="Status.TLabel").pack(side="left")
        self.dir_label = ttk.Label(status, style="Hint.TLabel")
        self.dir_label.pack(side="right")
        self._refresh_dir_label()

    # ------------------------------------------------------------ 搜索页
    def _build_search_tab(self, parent: ttk.Frame):
        pad = 8
        px = self.px

        bar = ttk.LabelFrame(parent, text="搜索", padding=pad)
        bar.pack(fill="x", padx=pad, pady=(pad, 0))

        self.keyword_var = tk.StringVar()
        entry = ttk.Entry(bar, textvariable=self.keyword_var, font=(getattr(self, "ui_font", "TkDefaultFont"), 10))
        entry.grid(row=0, column=0, sticky="ew", padx=(0, 8), ipady=3)
        entry.bind("<Return>", lambda e: self.do_search())
        bar.columnconfigure(0, weight=1)

        self.sort_var = tk.StringVar(value=SORT_DEFAULT)
        ttk.Combobox(bar, textvariable=self.sort_var, values=list(SORT_OPTIONS), state="readonly", width=15).grid(
            row=0, column=1, padx=(0, 8)
        )
        self.gguf_only_var = tk.BooleanVar(value=bool(self.cfg.get("only_gguf", True)))
        chk = ttk.Checkbutton(bar, text="只看 GGUF 仓库", variable=self.gguf_only_var, command=self._on_gguf_only_toggle)
        chk.grid(row=0, column=2, padx=(0, 8))
        self.btn_search = ttk.Button(bar, text="搜索", width=9, command=self.do_search)
        self.btn_search.grid(row=0, column=3)

        body = ttk.PanedWindow(parent, orient="horizontal")
        body.pack(fill="both", expand=True, padx=pad, pady=pad)

        # ---- 左：搜索结果（表格 + 紧贴其下的分页条）----
        left = ttk.Frame(body)

        mwrap = ttk.Frame(left)
        mwrap.pack(side="top", fill="both", expand=True)
        cols = ("repo", "downloads", "size", "updated", "license")
        self.model_tree = ttk.Treeview(mwrap, columns=cols, show="headings", selectmode="browse")
        heads = {
            "repo": ("模型（作者/名称）", 240),
            "downloads": ("下载量", 68),
            "size": ("大小", 74),
            "updated": ("更新时间", 82),
            "license": ("许可证", 84),
        }
        for c, (txt, w) in heads.items():
            self.model_tree.heading(c, text=txt, command=lambda cc=c: self.sort_local(cc))
            self.model_tree.column(c, width=px(w), anchor="w" if c in ("repo", "license") else "center", stretch=(c == "repo"))
        mscroll = ttk.Scrollbar(mwrap, orient="vertical", command=self.model_tree.yview)
        self.model_tree.configure(yscrollcommand=mscroll.set)
        self.model_tree.pack(side="left", fill="both", expand=True)
        mscroll.pack(side="right", fill="y")
        self.model_tree.bind("<<TreeviewSelect>>", self.on_model_select)

        # 分页条：嵌在结果表格正下方，不单独占一整行
        pager = ttk.Frame(left, style="Pager.TFrame", padding=(px(6), px(3)))
        pager.pack(side="bottom", fill="x", pady=(2, 0))
        self.btn_prev = ttk.Button(pager, text="‹ 上一页", width=9, command=self.prev_page)
        self.btn_prev.pack(side="left")
        self.page_label = ttk.Label(pager, text="第 1 / 1 页", style="Pager.TLabel")
        self.page_label.pack(side="left", padx=px(8))
        self.btn_next = ttk.Button(pager, text="下一页 ›", width=9, command=self.next_page)
        self.btn_next.pack(side="left")
        ttk.Label(pager, text="每页", style="Pager.TLabel").pack(side="left", padx=(px(12), px(2)))
        self.page_size_var = tk.StringVar(value=str(self.page_size))
        ps = ttk.Combobox(pager, textvariable=self.page_size_var, values=[str(x) for x in PAGE_SIZES], width=4, state="readonly")
        ps.pack(side="left")
        ps.bind("<<ComboboxSelected>>", lambda e: self.change_page_size())
        # 页码直达
        ttk.Label(pager, text="跳至", style="Pager.TLabel").pack(side="left", padx=(px(10), px(2)))
        self.jump_var = tk.StringVar()
        jump = ttk.Entry(pager, textvariable=self.jump_var, width=4)
        jump.pack(side="left")
        jump.bind("<Return>", lambda e: self.jump_page())
        ttk.Button(pager, text="跳转", width=6, command=self.jump_page).pack(side="left", padx=(px(2), 0))

        # ---- 右：仓库文件 ----
        right = ttk.LabelFrame(body, text="仓库内的 GGUF 文件", padding=4)
        self.right_frame = right
        self.repo_label_var = tk.StringVar(value="（先在左侧选择一个模型）")
        ttk.Label(right, textvariable=self.repo_label_var, style="Hint.TLabel").pack(anchor="w", pady=(0, 3))

        fwrap = ttk.Frame(right)
        fwrap.pack(side="top", fill="both", expand=True)
        fcols = ("file", "size")
        self.file_tree = ttk.Treeview(fwrap, columns=fcols, show="headings", selectmode="extended")
        self.file_tree.heading("file", text="文件名（含子目录）")
        self.file_tree.heading("size", text="大小")
        self.file_tree.column("file", width=px(340), anchor="w")
        self.file_tree.column("size", width=px(96), anchor="e", stretch=False)
        fscroll = ttk.Scrollbar(fwrap, orient="vertical", command=self.file_tree.yview)
        self.file_tree.configure(yscrollcommand=fscroll.set)
        self.file_tree.pack(side="left", fill="both", expand=True)
        fscroll.pack(side="right", fill="y")
        self.file_tree.bind("<Double-1>", lambda e: self.add_selected_to_queue())

        ctrl = ttk.Frame(right)
        ctrl.pack(side="bottom", fill="x", pady=(4, 0))
        self.btn_add = ttk.Button(ctrl, text="加入下载", command=self.add_selected_to_queue, state="disabled")
        self.btn_add.pack(side="left")
        ttk.Button(ctrl, text="全选", width=7, command=lambda: self.file_tree.selection_set(self.file_tree.get_children())).pack(
            side="left", padx=(6, 0)
        )
        self.hint_label = ttk.Label(ctrl, text="可 Ctrl/Shift 多选", style="Hint.TLabel")
        self.hint_label.pack(side="left", padx=(8, 0))

        body.add(left, weight=5)
        body.add(right, weight=6)

    # ------------------------------------------------------------ 下载页
    def _build_download_tab(self, parent: ttk.Frame):
        pad = 8
        px = self.px

        # 顶部汇总
        head = ttk.Frame(parent, padding=(pad, pad, pad, 0))
        head.pack(fill="x")
        self.dl_summary_var = tk.StringVar(value="暂无下载任务")
        ttk.Label(head, textvariable=self.dl_summary_var, style="Status.TLabel").pack(side="left")
        # 当前线程数提示
        self.conn_label = ttk.Label(head, text=f"线程 {self.connections}", style="Hint.TLabel")
        self.conn_label.pack(side="left", padx=(10, 0))

        btns = ttk.Frame(head)
        btns.pack(side="right")
        self.btn_dl_pause = ttk.Button(btns, text="暂停", width=8, command=self.pause_selected, state="disabled")
        self.btn_dl_pause.pack(side="right", padx=(6, 0))
        self.btn_dl_resume = ttk.Button(btns, text="继续", width=8, command=self.resume_selected, state="disabled")
        self.btn_dl_resume.pack(side="right", padx=(6, 0))
        self.btn_dl_delete = ttk.Button(btns, text="删除", width=8, command=self.delete_selected, state="disabled")
        self.btn_dl_delete.pack(side="right", padx=(6, 0))
        ttk.Button(btns, text="清空已完成", width=11, command=self.clear_finished).pack(side="right", padx=(6, 0))
        ttk.Button(btns, text="打开下载目录", width=12, command=self.open_download_dir).pack(side="right", padx=(6, 0))

        # 总进度条
        tot = ttk.Frame(parent, padding=(pad, px(4), pad, 0))
        tot.pack(fill="x")
        self.overall_bar = ttk.Progressbar(tot, mode="determinate", maximum=1000)
        self.overall_bar.pack(side="left", fill="x", expand=True)
        self.overall_label = ttk.Label(tot, text="—", style="Status.TLabel", width=30, anchor="e")
        self.overall_label.pack(side="left", padx=(8, 0))

        # 任务表格
        wrap = ttk.Frame(parent, padding=(pad, px(4), pad, pad))
        wrap.pack(fill="both", expand=True)
        tcols = ("file", "repo", "size", "progress", "speed", "status", "action")
        self.task_tree = ttk.Treeview(wrap, columns=tcols, show="headings", selectmode="extended")
        theads = {
            "file": ("文件", 230),
            "repo": ("来源模型", 190),
            "size": ("大小", 86),
            "progress": ("进度", 76),
            "speed": ("速度", 86),
            "status": ("状态", 90),
            "action": ("操作", 150),
        }
        for c, (txt, w) in theads.items():
            self.task_tree.heading(c, text=txt)
            anchor = "w" if c in ("file", "repo") else "center"
            self.task_tree.column(c, width=px(w), anchor=anchor, stretch=(c in ("file", "repo")))

        tscroll = ttk.Scrollbar(wrap, orient="vertical", command=self.task_tree.yview)
        self.task_tree.configure(yscrollcommand=tscroll.set)
        self.task_tree.pack(side="left", fill="both", expand=True)
        tscroll.pack(side="right", fill="y")

        # 状态颜色在 _apply_tree_colors 里按主题统一设置
        try:
            self._apply_tree_colors()
        except Exception:
            pass

        # 双击任务行 → 当前任务则暂停/继续
        self.task_tree.bind("<Double-1>", self._on_task_double_click)
        # 右键菜单
        self.task_tree.bind("<Button-3>", self._on_task_right_click)
        self.task_tree.bind("<<TreeviewSelect>>", lambda e: self._refresh_task_buttons())
        self._build_task_menu()

        tip = ttk.Label(
            parent,
            text="提示：右键任务可删除/继续/暂停；也可选中任务后用上方按钮操作，Ctrl/Shift 可多选。",
            style="Hint.TLabel",
            padding=(pad, 0, pad, px(6)),
        )
        tip.pack(fill="x")

    def _build_task_menu(self):
        """任务右键菜单（配色由当前主题决定）。"""
        self._restyle_menus()

    def _on_task_right_click(self, event):
        """右键：选中右键点中的那一行（若未选中），再弹出菜单。"""
        iid = self.task_tree.identify_row(event.y)
        if iid:
            if iid not in self.task_tree.selection():
                self.task_tree.selection_set(iid)
            self.task_tree.focus(iid)
        if not self.task_tree.selection():
            return
        self._refresh_task_buttons()
        try:
            self.task_menu.tk_popup(event.x_root, event.y_root)
        except tk.TclError:
            pass
        finally:
            try:
                self.task_menu.grab_release()
            except tk.TclError:
                pass

    # ============================================================ 事件通道
    def _poll_events(self):
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "search_ok":
                    models, total, page = payload
                    self._apply_search(models, total, page)
                elif kind == "search_err":
                    self._set_search_busy(False)
                    self.status_var.set(f"搜索失败：{payload}")
                elif kind == "files_ok":
                    repo_id, files, gguf_only = payload
                    self._apply_files(repo_id, files, gguf_only)
                elif kind == "files_err":
                    self.status_var.set(f"获取文件列表失败：{payload}")
                elif kind == "task_progress":
                    self._on_task_progress(*payload)
                elif kind == "task_done":
                    self._on_task_done(payload)
                elif kind == "task_error":
                    self._on_task_error(*payload)
                elif kind == "task_paused":
                    self._on_task_paused(*payload)
                elif kind == "queue_empty":
                    self._on_queue_empty()
                elif kind == "status":
                    self.status_var.set(payload)
        except queue.Empty:
            pass
        self.root.after(100, self._poll_events)

    def _set_search_busy(self, busy: bool):
        state = "disabled" if busy else "normal"
        self.btn_search.configure(state=state)
        self.btn_prev.configure(state=state)
        self.btn_next.configure(state=state)

    def _on_gguf_only_toggle(self):
        """勾选「只看 GGUF 仓库」后立即重搜，并让右侧文件列表同步切换模式。"""
        self.cfg["only_gguf"] = bool(self.gguf_only_var.get())
        save_config(self.cfg)
        gguf_only = bool(self.gguf_only_var.get())
        try:
            self.right_frame.configure(text="仓库内的 GGUF 文件" if gguf_only else "仓库内的全部文件")
        except Exception:
            pass
        self.do_search(1)
        # 已经选了模型的话，按新模式重新拉取该仓库的文件
        if self.selected_model:
            self.on_model_select()

    # ============================================================== 搜索
    def do_search(self, page: int | None = None):
        page = page or 1
        keyword = self.keyword_var.get().strip()
        sort = SORT_OPTIONS.get(self.sort_var.get(), "downloads")
        only_gguf = self.gguf_only_var.get()
        page_size = self.page_size
        token = self.cfg.get("token", "")
        self._set_search_busy(True)
        self.status_var.set("正在搜索……")

        def work():
            try:
                client = ModelScopeClient(token)
                models, total = client.search_models(
                    keyword=keyword, page=page, page_size=page_size, sort=sort, only_gguf=only_gguf
                )
                self.events.put(("search_ok", (models, total, page)))
            except ApiError as e:
                self.events.put(("search_err", str(e)))
            except Exception as e:  # noqa: BLE001
                self.events.put(("search_err", f"{type(e).__name__}: {e}"))

        threading.Thread(target=work, daemon=True).start()

    def _apply_search(self, models: list[ModelItem], total: int, page: int):
        self._set_search_busy(False)
        self.models = models
        self.total_count = total
        self.current_page = page

        self.model_tree.delete(*self.model_tree.get_children())
        for i, m in enumerate(models):
            self.model_tree.insert(
                "",
                "end",
                iid=str(i),
                values=(m.repo_id, fmt_count(m.downloads), human_size(m.file_size), fmt_date(m.last_modified), m.license),
                tags=("odd" if i % 2 else "even",),
            )
        self._apply_tree_colors()

        pages = max(1, (total + self.page_size - 1) // self.page_size) if total else 1
        self.page_label.configure(text=f"第 {page} / {pages} 页")
        self.btn_prev.configure(state="normal" if page > 1 else "disabled")
        self.btn_next.configure(state="normal" if page < pages else "disabled")

        if total:
            self.status_var.set(f"共 {total:,} 个结果，当前第 {page} 页（{len(models)} 条）")
        else:
            self.status_var.set("没有找到结果，换个关键词试试。")

        self.file_tree.delete(*self.file_tree.get_children())
        self._files = []
        self.repo_label_var.set("（先在左侧选择一个模型）")
        self.selected_model = None
        self.btn_add.configure(state="disabled")

    def prev_page(self):
        if self.current_page > 1:
            self.do_search(self.current_page - 1)

    def next_page(self):
        pages = max(1, (self.total_count + self.page_size - 1) // self.page_size)
        if self.current_page < pages:
            self.do_search(self.current_page + 1)

    def jump_page(self):
        try:
            p = int(self.jump_var.get().strip())
        except ValueError:
            return
        pages = max(1, (self.total_count + self.page_size - 1) // self.page_size)
        p = max(1, min(p, pages))
        if p != self.current_page:
            self.do_search(p)
        self.jump_var.set("")

    def change_page_size(self):
        try:
            self.page_size = int(self.page_size_var.get())
        except ValueError:
            self.page_size = 20
        self.cfg["page_size"] = self.page_size
        save_config(self.cfg)
        self.do_search(1)

    def sort_local(self, col: str):
        if not self.models:
            return
        keymap = {
            "repo": lambda m: m.repo_id.lower(),
            "downloads": lambda m: m.downloads,
            "size": lambda m: m.file_size,
            "updated": lambda m: m.last_modified,
            "license": lambda m: m.license.lower(),
        }
        reverse = not getattr(self, "_sort_rev", {}).get(col, False)
        self._sort_rev = {col: reverse}
        self.models.sort(key=keymap[col], reverse=reverse)
        self.model_tree.delete(*self.model_tree.get_children())
        for i, m in enumerate(self.models):
            self.model_tree.insert(
                "",
                "end",
                iid=str(i),
                values=(m.repo_id, fmt_count(m.downloads), human_size(m.file_size), fmt_date(m.last_modified), m.license),
                tags=("odd" if i % 2 else "even",),
            )

    # ========================================================== 文件列表
    def on_model_select(self, _event=None):
        sel = self.model_tree.selection()
        if not sel:
            return
        idx = int(sel[0])
        if idx >= len(self.models):
            return
        self.selected_model = self.models[idx]
        repo_id = self.selected_model.repo_id
        # 右侧文件列表跟随「只看 GGUF 仓库」：勾选只列 GGUF，取消则列全部文件
        gguf_only = bool(self.gguf_only_var.get())
        self.file_tree.delete(*self.file_tree.get_children())
        self.btn_add.configure(state="disabled")
        self.repo_label_var.set(f"{repo_id} —— 正在获取文件列表……")
        token = self.cfg.get("token", "")

        def work():
            try:
                files = ModelScopeClient(token).list_files(repo_id, gguf_only=gguf_only)
                self.events.put(("files_ok", (repo_id, files, gguf_only)))
            except ApiError as e:
                self.events.put(("files_err", str(e)))
            except Exception as e:  # noqa: BLE001
                self.events.put(("files_err", f"{type(e).__name__}: {e}"))

        threading.Thread(target=work, daemon=True).start()

    def _apply_files(self, repo_id: str, files: list[GgufFile], gguf_only: bool = True):
        if not self.selected_model or self.selected_model.repo_id != repo_id:
            return
        self._files = files
        self._files_gguf_only = gguf_only
        self.file_tree.delete(*self.file_tree.get_children())
        for i, f in enumerate(files):
            self.file_tree.insert("", "end", iid=str(i), values=(f.path, human_size(f.size)))
        if files:
            total = sum(f.size for f in files)
            kind = "个 GGUF 文件" if gguf_only else "个文件"
            self.repo_label_var.set(f"{repo_id} —— {len(files)} {kind}，合计 {human_size(total)}")
            self.btn_add.configure(state="normal")
        else:
            if gguf_only:
                self.repo_label_var.set(
                    f"{repo_id} —— 该仓库中没有 .gguf 文件（取消勾选「只看 GGUF 仓库」可查看全部文件）"
                )
            else:
                self.repo_label_var.set(f"{repo_id} —— 该仓库中没有可下载的文件")
            self.btn_add.configure(state="disabled")

    # ========================================================== 加入下载队列
    def add_selected_to_queue(self):
        if not self.selected_model:
            return
        sels = self.file_tree.selection()
        if not sels:
            messagebox.showinfo(APP_TITLE, "请先在右侧选中要下载的文件（可 Ctrl/Shift 多选）。")
            return
        added = 0
        for iid in sels:
            try:
                f = self._files[int(iid)]
            except (ValueError, IndexError):
                continue
            # 去重：同一仓库同一文件已在队列且未完成，则跳过
            dup = any(
                t.repo_id == self.selected_model.repo_id and t.file.path == f.path and t.status in (ST_QUEUED, ST_DOWNLOADING, ST_PAUSED, ST_DONE)
                for t in self.tasks
            )
            if dup:
                continue
            self.tasks.append(DownloadTask(repo_id=self.selected_model.repo_id, file=f, dest_dir=self.download_dir, total=f.size))
            added += 1

        self._refresh_task_tree()
        self._refresh_dl_summary()
        if added:
            self.status_var.set(f"已加入下载队列 {added} 个文件，共 {len(self.tasks)} 个任务")
            self.notebook.select(self.download_tab)
            self._start_worker()
        else:
            self.status_var.set("所选文件已在下载队列中，未重复添加。")

    # ============================================================== 下载
    def _start_worker(self):
        """有排队任务且当前没有工作线程时，启动后台下载线程。"""
        if self.running:
            return
        if not any(t.status == ST_QUEUED for t in self.tasks):
            return
        self.cancel_event.clear()
        self.running = True
        self.worker = threading.Thread(target=self._download_loop, daemon=True)
        self.worker.start()

    def _download_loop(self):
        """按队列顺序串行下载：一次只下一个文件，便于显示单文件速度。"""
        token = self.cfg.get("token", "")
        client = ModelScopeClient(token)

        while True:
            idx = next((i for i, t in enumerate(self.tasks) if t.status == ST_QUEUED), -1)
            if idx < 0:
                break
            task = self.tasks[idx]
            task.status = ST_DOWNLOADING
            task.done = 0
            task.error = ""
            self.current_task = idx
            self.events.put(("task_progress", (idx, 0, task.total, 0.0, task.file_name)))

            path = None
            last_err = None
            # 卡死/断线时自动重试：最多 3 次，每次从已下载的断点继续
            try:
                for attempt in range(1, 4):
                    try:
                        path = client.download_file(
                            task.repo_id,
                            task.file.path,
                            task.dest_dir,
                            on_progress=lambda d, t, s, _t=task: self.events.put(
                                ("task_progress", (_t, d, t, s, _t.file_name))
                            ),
                            cancel_event=self.cancel_event,
                            expected_size=task.file.size,
                            connections=self.connections,
                            chunk_size=self.chunk_size,
                        )
                        break
                    except _Cancelled:
                        raise
                    except Exception as e:  # noqa: BLE001
                        last_err = str(e) if isinstance(e, ApiError) else f"{type(e).__name__}: {e}"
                        if self.cancel_event.is_set():
                            raise _Cancelled(task.done, task.total)
                        if attempt < 3:
                            self.events.put(("status", f"下载中断，正在自动重试（第 {attempt} 次）……"))
                            time.sleep(2)
                            continue
                        break

                if path is None:
                    task.status = ST_ERROR
                    task.error = last_err or "未知错误"
                    self.events.put(("task_error", (task, task.error)))
                else:
                    task.final_path = path
                    task.done = task.total or (os.path.getsize(path) if os.path.exists(path) else 0)
                    task.status = ST_DONE
                    self.events.put(("task_done", task))
            except _Cancelled:
                task.status = ST_PAUSED
                self.events.put(("task_paused", (task, task.done, task.total)))
                # 用户暂停：把后面还在排队的任务也标为暂停，避免“排队中”卡住
                for other in list(self.tasks):
                    if other.status == ST_QUEUED:
                        other.status = ST_PAUSED
                        self.events.put(("task_paused", (other, other.done, other.total)))
                break

        self.running = False
        self.current_task = -1
        self.events.put(("queue_empty", None))

    def _index_of(self, task: DownloadTask) -> int:
        """任务对象 -> 当前列表索引；任务已被删除则返回 -1。"""
        try:
            return self.tasks.index(task)
        except ValueError:
            return -1

    def _on_task_progress(self, task: DownloadTask, done: int, total: int, speed: float, name: str):
        idx = self._index_of(task)
        if idx < 0:
            return  # 任务已被用户删除，忽略其进度
        task.done, task.total, task.speed = done, total or task.total, speed
        self._update_task_row(idx)
        self._refresh_dl_summary()
        spd = f"{human_size(speed)}/s" if speed > 0 else "—"
        self.status_var.set(f"下载中：{name}  {human_size(done)}/{human_size(task.total)}  {spd}")

    def _on_task_done(self, task: DownloadTask):
        idx = self._index_of(task)
        if idx >= 0:
            task.status = ST_DONE
            task.speed = 0.0
            self._update_task_row(idx)
            self._refresh_task_buttons()
        self._refresh_dl_summary()

    def _on_task_error(self, task: DownloadTask, err: str):
        idx = self._index_of(task)
        if idx >= 0:
            task.status = ST_ERROR
            task.error = err
            task.speed = 0.0
            self._update_task_row(idx)
            self._refresh_task_buttons()
        self._refresh_dl_summary()
        self.status_var.set(f"下载失败：{err[:120]}")

    def _on_task_paused(self, task: DownloadTask, done: int, total: int):
        idx = self._index_of(task)
        if idx >= 0:
            task.status = ST_PAUSED
            task.done = done
            task.speed = 0.0
            self._update_task_row(idx)
            self._refresh_task_buttons()
        self._refresh_dl_summary()
        self.status_var.set("已暂停。选中任务点「继续」可断点续传。")

    def _on_queue_empty(self):
        if self.tasks and all(t.status == ST_DONE for t in self.tasks):
            self.status_var.set(f"全部下载完成：{len(self.tasks)} 个文件 → {self.download_dir}")
        elif any(t.status == ST_DONE for t in self.tasks):
            self.status_var.set("当前队列已处理完。")

    # ------------------------------------------------ 任务选中与操作
    def _selected_indices(self) -> list[int]:
        out = []
        for iid in self.task_tree.selection():
            try:
                idx = int(iid)
                if 0 <= idx < len(self.tasks):
                    out.append(idx)
            except ValueError:
                continue
        return sorted(out)

    def _refresh_task_buttons(self):
        """根据选中任务的状态，决定哪个按钮可用。"""
        idxs = self._selected_indices()
        if not idxs:
            for b in (self.btn_dl_pause, self.btn_dl_resume, self.btn_dl_delete):
                b.configure(state="disabled")
            return
        tasks = [self.tasks[i] for i in idxs]
        can_pause = any(t.status in (ST_DOWNLOADING, ST_QUEUED) for t in tasks)
        can_resume = any(t.status in (ST_PAUSED, ST_ERROR, ST_CANCELLED) for t in tasks)
        self.btn_dl_pause.configure(state="normal" if can_pause else "disabled")
        self.btn_dl_resume.configure(state="normal" if can_resume else "disabled")
        self.btn_dl_delete.configure(state="normal")

    def pause_selected(self):
        """暂停选中任务：正在下载的立即中断，排队中的直接标记暂停。"""
        idxs = self._selected_indices()
        if not idxs:
            self.status_var.set("请先选中要暂停的任务。")
            return
        hit_running = False
        for i in idxs:
            t = self.tasks[i]
            if t.status == ST_DOWNLOADING and i == self.current_task:
                hit_running = True
            elif t.status in (ST_QUEUED, ST_DOWNLOADING):
                t.status = ST_PAUSED
                t.speed = 0.0
        if hit_running:
            self.cancel_event.set()
            self.status_var.set("正在暂停……已下载部分会保留，稍后可从断点继续。")
        else:
            self.status_var.set(f"已暂停 {len([i for i in idxs if self.tasks[i].status == ST_PAUSED])} 个任务。")
        self._refresh_task_tree()
        self._refresh_dl_summary()
        self._refresh_task_buttons()

    def resume_selected(self):
        """继续选中任务（自动断点续传）。"""
        idxs = self._selected_indices()
        if not idxs:
            self.status_var.set("请先选中要继续的任务。")
            return
        n = 0
        for i in idxs:
            t = self.tasks[i]
            if t.status in (ST_PAUSED, ST_ERROR, ST_CANCELLED):
                t.status = ST_QUEUED
                t.error = ""
                n += 1
        if n:
            self._refresh_task_tree()
            self._refresh_dl_summary()
            self._start_worker()
            self.status_var.set(f"已继续 {n} 个任务（自动断点续传）。")
        else:
            self.status_var.set("选中的任务没有可继续的。")
        self._refresh_task_buttons()

    def delete_selected(self, remove_files: bool = False):
        """删除选中任务。remove_files=True 时同时删除已下载/未完成的本地文件。"""
        idxs = self._selected_indices()
        if not idxs:
            self.status_var.set("请先选中要删除的任务。")
            return

        tasks = [self.tasks[i] for i in idxs]
        active = [t for t in tasks if t.status == ST_DOWNLOADING]
        if active:
            if not messagebox.askyesno(APP_TITLE, "选中的任务正在下载，删除会中断它。\n确定删除吗？"):
                return

        if remove_files:
            if not messagebox.askyesno(APP_TITLE, f"将同时删除这 {len(tasks)} 个任务的本地文件（含未下载完的 .part），不可恢复。\n确定吗？"):
                return

        # 正在跑的那个任务要中断
        if any(i == self.current_task for i in idxs):
            self.cancel_event.set()

        removed_bytes = 0
        if remove_files:
            for t in tasks:
                base = os.path.join(t.dest_dir, t.file.path.replace("/", os.sep))
                for p in (base, base + ".part"):
                    try:
                        if os.path.exists(p):
                            removed_bytes += os.path.getsize(p)
                            os.remove(p)
                    except OSError:
                        pass

        # 删除后索引会变，先删大的
        for i in sorted(idxs, reverse=True):
            if 0 <= i < len(self.tasks):
                del self.tasks[i]

        # current_task 索引需要跟着调整
        self.current_task = -1

        # 被删掉的是排队任务时，重新触发一次 worker（可能还有剩余排队任务）
        self._refresh_task_tree()
        self._refresh_dl_summary()
        self._refresh_task_buttons()
        msg = f"已删除 {len(tasks)} 个任务"
        if remove_files:
            msg += f"，并清理了 {human_size(removed_bytes)} 本地文件"
        self.status_var.set(msg + "。")
        if not self.running:
            self._start_worker()

    def clear_finished(self):
        before = len(self.tasks)
        self.tasks = [t for t in self.tasks if t.status not in (ST_DONE, ST_CANCELLED)]
        self._refresh_task_tree()
        self._refresh_dl_summary()
        self._refresh_task_buttons()
        self.status_var.set(f"已清空 {before - len(self.tasks)} 个已完成任务。")

    def reveal_selected(self):
        """在资源管理器中定位选中任务的文件。"""
        idxs = self._selected_indices()
        if not idxs:
            return
        t = self.tasks[idxs[0]]
        base = os.path.join(t.dest_dir, t.file.path.replace("/", os.sep))
        target = base if os.path.exists(base) else (base + ".part" if os.path.exists(base + ".part") else t.dest_dir)
        try:
            if os.name == "nt":
                if os.path.isfile(target):
                    subprocess.Popen(["explorer", "/select,", target])
                else:
                    os.startfile(target)  # noqa: S606
                    return
            elif sys.platform == "darwin":
                subprocess.Popen(["open", "-R", target])
            else:
                subprocess.Popen(["xdg-open", os.path.dirname(target)])
        except Exception as e:  # noqa: BLE001
            messagebox.showerror(APP_TITLE, f"无法打开：{e}")

    def copy_selected_links(self):
        """把选中任务的下载直链复制到剪贴板，方便丢给别的下载器。"""
        idxs = self._selected_indices()
        if not idxs:
            return
        client = ModelScopeClient(self.cfg.get("token", ""))
        links = [client.file_url(self.tasks[i].repo_id, self.tasks[i].file.path) for i in idxs]
        self.root.clipboard_clear()
        self.root.clipboard_append("\n".join(links))
        self.status_var.set(f"已复制 {len(links)} 个下载链接到剪贴板。")

    def _on_task_double_click(self, event):
        iid = self.task_tree.identify_row(event.y)
        if not iid:
            return
        try:
            idx = int(iid)
            t = self.tasks[idx]
        except (ValueError, IndexError):
            return
        if t.status in (ST_DOWNLOADING, ST_QUEUED):
            self.task_tree.selection_set(iid)
            self.pause_selected()
        elif t.status in (ST_PAUSED, ST_ERROR, ST_CANCELLED):
            self.task_tree.selection_set(iid)
            self.resume_selected()

    # ------------------------------------------------ 下载页表格刷新
    def _task_values(self, t: DownloadTask) -> tuple:
        if t.status == ST_DONE:
            prog = "100%"
            speed = "—"
        else:
            prog = f"{t.progress * 100:.1f}%" if t.total else "—"
            speed = f"{human_size(t.speed)}/s" if t.speed > 0 else "—"
        return (t.file_name, t.repo_id, human_size(t.total or t.file.size), prog, speed, t.status, t.error[:60] or "—")

    def _update_task_row(self, idx: int):
        if idx >= len(self.tasks):
            return
        iid = str(idx)
        t = self.tasks[idx]
        vals = self._task_values(t)
        tags = (t.status,)
        if self.task_tree.exists(iid):
            self.task_tree.item(iid, values=vals, tags=tags)
        else:
            self.task_tree.insert("", "end", iid=iid, values=vals, tags=tags)

    def _refresh_task_tree(self):
        self.task_tree.delete(*self.task_tree.get_children())
        for i, t in enumerate(self.tasks):
            self.task_tree.insert("", "end", iid=str(i), values=self._task_values(t), tags=(t.status,))

    def _refresh_dl_summary(self):
        if not self.tasks:
            self.dl_summary_var.set("暂无下载任务")
            self.overall_bar["value"] = 0
            self.overall_label.configure(text="—")
            self.notebook.tab(self.download_tab, text="  下载  ")
            return

        n_done = sum(1 for t in self.tasks if t.status == ST_DONE)
        n_fail = sum(1 for t in self.tasks if t.status == ST_ERROR)
        n_pause = sum(1 for t in self.tasks if t.status == ST_PAUSED)
        n_run = sum(1 for t in self.tasks if t.status in (ST_DOWNLOADING, ST_QUEUED))
        active = [t for t in self.tasks if t.status != ST_CANCELLED]
        total_bytes = sum((t.total or t.file.size) for t in active)
        done_bytes = sum((t.total if t.status == ST_DONE else t.done) for t in active)
        overall_speed = sum(t.speed for t in self.tasks if t.status == ST_DOWNLOADING)

        parts = [f"共 {len(self.tasks)} 个任务", f"完成 {n_done}"]
        if n_run:
            parts.append(f"进行 {n_run}")
        if n_pause:
            parts.append(f"暂停 {n_pause}")
        if n_fail:
            parts.append(f"失败 {n_fail}")
        self.dl_summary_var.set(" · ".join(parts))

        if total_bytes > 0:
            ratio = max(0.0, min(1.0, done_bytes / total_bytes))
            self.overall_bar["value"] = ratio * 1000
            spd = f"  {human_size(overall_speed)}/s" if overall_speed > 0 else ""
            self.overall_label.configure(text=f"{human_size(done_bytes)}/{human_size(total_bytes)}  {ratio*100:.1f}%{spd}")
        else:
            self.overall_bar["value"] = 0
            self.overall_label.configure(text="—")

        # 标签上显示进行中的数量
        running_n = sum(1 for t in self.tasks if t.status in (ST_QUEUED, ST_DOWNLOADING))
        if running_n:
            self.notebook.tab(self.download_tab, text=f"  下载 ({running_n})  ")
        elif n_fail:
            self.notebook.tab(self.download_tab, text=f"  下载 (!{n_fail})  ")
        else:
            self.notebook.tab(self.download_tab, text="  下载  ")

    # ============================================================== 设置
    def open_settings(self):
        win = tk.Toplevel(self.root)
        win.title("设置")
        win.transient(self.root)
        win.grab_set()
        win.resizable(False, False)
        pad = 12

        ttk.Label(win, text="下载目录（新任务保存到这里）").grid(row=0, column=0, sticky="w", padx=pad, pady=(pad, 4))
        dir_var = tk.StringVar(value=self.download_dir)
        ttk.Entry(win, textvariable=dir_var, width=58).grid(row=1, column=0, padx=(pad, 4), sticky="we")

        def choose_dir():
            d = filedialog.askdirectory(initialdir=dir_var.get() or os.getcwd(), title="选择下载目录")
            if d:
                dir_var.set(os.path.normpath(d))

        ttk.Button(win, text="浏览…", width=8, command=choose_dir).grid(row=1, column=1, padx=(0, pad))

        ttk.Label(
            win,
            text="ModelScope Token（可选）：只有访问私有/受限模型时才需要，留空也能正常搜索下载公开模型。\n"
            "获取：https://modelscope.cn/my/myaccesstoken",
            style="Hint.TLabel",
            justify="left",
        ).grid(row=2, column=0, columnspan=2, sticky="w", padx=pad, pady=(12, 4))

        token_var = tk.StringVar(value=self.cfg.get("token", ""))
        tok_entry = ttk.Entry(win, textvariable=token_var, width=58, show="•")
        tok_entry.grid(row=3, column=0, padx=(pad, 4), sticky="we")
        show_var = tk.BooleanVar(value=False)

        def toggle_show():
            tok_entry.configure(show="" if show_var.get() else "•")

        ttk.Button(win, text="显示", width=8, command=toggle_show).grid(row=3, column=1, padx=(0, pad))
        ttk.Checkbutton(win, text="显示 Token", variable=show_var, command=toggle_show).grid(
            row=4, column=0, sticky="w", padx=pad, pady=(4, 0)
        )

        # ---- 多线程下载设置 ----
        ttk.Separator(win, orient="horizontal").grid(row=5, column=0, columnspan=2, sticky="we", padx=pad, pady=(12, 8))
        ttk.Label(win, text="下载线程数（并发连接）").grid(row=6, column=0, sticky="w", padx=pad)
        conn_var = tk.StringVar(value=str(self.connections))
        conn_box = ttk.Combobox(
            win, textvariable=conn_var, values=[str(x) for x in (1, 2, 4, 6, 8, 12, 16, 24, 32)], width=6, state="readonly"
        )
        conn_box.grid(row=6, column=1, sticky="w", padx=(0, pad))
        ttk.Label(
            win,
            text="单连接常常跑不满千兆宽带，多线程分片能明显提速。\n"
            "实测：1 线程≈11 MB/s，8 线程≈37 MB/s（峰值 100+ MB/s）。\n"
            "建议 8～16；线程并非越多越好，16 以上收益递减且更占内存。",
            style="Hint.TLabel",
            justify="left",
        ).grid(row=7, column=0, columnspan=2, sticky="w", padx=pad, pady=(4, 0))

        def apply_and_close():
            d = dir_var.get().strip() or default_download_dir()
            try:
                os.makedirs(d, exist_ok=True)
            except OSError as e:
                messagebox.showerror(APP_TITLE, f"无法创建目录：{d}\n{e}")
                return
            self.download_dir = d
            self.cfg["download_dir"] = d
            self.cfg["token"] = token_var.get().strip()
            self.cfg["only_gguf"] = self.gguf_only_var.get()
            try:
                self.connections = max(1, min(32, int(conn_var.get())))
            except (ValueError, TypeError):
                self.connections = 8
            self.cfg["connections"] = self.connections
            save_config(self.cfg)
            self._refresh_dir_label()
            try:
                self.conn_label.configure(text=f"线程 {self.connections}")
            except Exception:
                pass
            self.status_var.set(f"设置已保存（下载线程数：{self.connections}）。")
            win.destroy()

        btns = ttk.Frame(win)
        btns.grid(row=8, column=0, columnspan=2, sticky="e", padx=pad, pady=pad)
        ttk.Button(btns, text="取消", width=10, command=win.destroy).pack(side="right", padx=(6, 0))
        ttk.Button(btns, text="保存", width=10, command=apply_and_close).pack(side="right")
        win.wait_visibility()
        win.focus_set()

    def _refresh_dir_label(self):
        self.dir_label.configure(text=f"下载到：{self.download_dir}")

    def open_download_dir(self):
        try:
            os.makedirs(self.download_dir, exist_ok=True)
            if os.name == "nt":
                os.startfile(self.download_dir)  # noqa: S606
            elif sys.platform == "darwin":
                subprocess.Popen(["open", self.download_dir])
            else:
                subprocess.Popen(["xdg-open", self.download_dir])
        except Exception as e:  # noqa: BLE001
            messagebox.showerror(APP_TITLE, f"无法打开目录：{e}")


def main():
    enable_high_dpi()  # 必须在创建 Tk 之前调用
    root = tk.Tk()
    try:
        root.tk.call("tk", "scaling", root.winfo_fpixels("1i") / 72.0)
    except Exception:
        pass
    app = App(root)

    def on_close():
        if app.running:
            if not messagebox.askyesno(APP_TITLE, "正在下载中，确定要退出吗？\n（已下载的部分会保留，下次可续传）"):
                return
            app.cancel_event.set()
        app.cfg["only_gguf"] = app.gguf_only_var.get()
        save_config(app.cfg)
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    root.mainloop()


def selftest() -> int:
    """
    --selftest：只初始化界面然后退出，用于 CI 验证打包后的二进制能正常加载。
    返回 0 表示成功。
    """
    try:
        enable_high_dpi()
        root = tk.Tk()
        try:
            root.tk.call("tk", "scaling", root.winfo_fpixels("1i") / 72.0)
        except Exception:
            pass
        app = App(root)
        root.update_idletasks()
        root.update()
        print(f"selftest OK | font={app.ui_font} | tk={root.tk.call('info', 'patchlevel')}")
        root.destroy()
        return 0
    except Exception:
        import traceback

        traceback.print_exc()
        return 1


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    try:
        main()
    except Exception:
        # 双击运行时窗口一闪而过看不到报错，写入日志并停留
        import traceback

        err = traceback.format_exc()
        try:
            log_path = os.path.join(app_dir(), "error.log")
            with open(log_path, "w", encoding="utf-8") as fh:
                fh.write(err)
        except Exception:
            log_path = "(无法写入日志)"
        print(err)
        print(f"\n错误已记录到：{log_path}")
        try:
            import tkinter.messagebox as _mb

            _mb.showerror(APP_TITLE, f"程序启动失败：\n\n{err[-800:]}\n\n完整日志：{log_path}")
        except Exception:
            pass
        input("\n按回车键退出……")

