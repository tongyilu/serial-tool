#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
串口调试助手 (Serial Tool) —— Windows / WSLg

功能:
  * 端口自动枚举 / 手动输入, 波特率、数据位、校验、停止位可选
  * 后台线程接收, 不卡界面
  * 接收区: 时间戳、HEX、ANSI 颜色、自动滚动、清空、保存日志
  * 发送区: 文本 / HEX, 行尾默认 CRLF, Enter 发送
  * 编码自动识别 (UTF-8 优先, 失败回落 GBK)
  * 收发字节统计; 权限问题一键自动修复 (wsl.exe -u root chmod)
"""

import datetime
import glob
import os
import queue
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from serial_share import SerialShare
from cat1_trace import AUTO, CAT, DVR, CAT_BAUD, DVR_BAUD, Detector, TraceDecoder, load_db

try:
    import serial
    from serial.tools import list_ports
except ImportError:
    sys.exit("缺少 pyserial: sudo apt install python3-serial")

WINDOWS = os.name == "nt"
APP_TITLE = "串口调试助手 · Windows / WSL" if WINDOWS else "串口调试助手 · WSL"
BAUDS = ["1200", "2400", "4800", "9600", "19200", "38400", "57600",
         "115200", "230400", "460800", "921600", "1500000", "2000000"]
PARITIES = {"无 (None)": "N", "偶 (Even)": "E", "奇 (Odd)": "O",
            "标记 (Mark)": "M", "空格 (Space)": "S"}
STOPBITS = {"1": 1, "1.5": 1.5, "2": 2}
BYTESIZES = ["5", "6", "7", "8"]
ENCODINGS = ["自动", "UTF-8", "GBK", "Latin-1"]
EOLS = {"无": b"", "LF  \\n": b"\n", "CR  \\r": b"\r", "CRLF \\r\\n": b"\r\n"}

BG       = "#1e1f22"
BG_ALT   = "#2b2d30"
BG_INPUT = "#111214"
FG       = "#d7d7d7"
FG_DIM   = "#8b8f96"
ACCENT   = "#4a9eff"
COL_RX   = "#9fb3c8"
COL_TX   = "#7cb7ff"
COL_SYS  = "#b48ead"
COL_ERR  = "#f2777a"

FONT_FAMILY = "Microsoft YaHei UI" if WINDOWS else "WenQuanYi Micro Hei"
MONO = ("Consolas" if WINDOWS else FONT_FAMILY + " Mono", 11)
UI   = (FONT_FAMILY, 11)

# ANSI SGR -> Tk tag
ANSI_SEQ = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[@-_]")
ANSI_COLORS = {
    30: "#5c6370", 31: "#e06c75", 32: "#98c379", 33: "#e5c07b",
    34: "#61afef", 35: "#c678dd", 36: "#56b6c2", 37: "#dcdfe4",
    90: "#7f848e", 91: "#ff7b86", 92: "#b5e890", 93: "#ffd68a",
    94: "#82c0ff", 95: "#e0a0ff", 96: "#7ee0ea", 97: "#ffffff",
}


def raise_windows_switcher():
    """恢复原生切换器窗口，忽略旧的 WSLg 映射窗口。"""
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    user32.FindWindowW.restype = wintypes.HWND
    hwnd = user32.FindWindowW("TkTopLevel", "串口切换器 · Windows / WSL")
    if not hwnd or not user32.IsWindowVisible(hwnd):
        return False
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    if not user32.SetForegroundWindow(hwnd) or user32.IsIconic(hwnd):
        flags = 0x0001 | 0x0002 | 0x0040  # NOSIZE | NOMOVE | SHOWWINDOW
        user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, flags)
        user32.SetForegroundWindow(hwnd)
        user32.SetWindowPos(hwnd, -2, 0, 0, 0, 0, flags)
    return not user32.IsIconic(hwnd)


class SerialApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(APP_TITLE)
        self.minsize(1000, 640)
        self.configure(bg=BG)

        self.ser = None
        self.share = None
        self._ai_send_wanted = False
        self.reader = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.q = queue.Queue()
        self._db = None
        self._trace = None
        self._manual_dvr = threading.Event()
        self._probe_bytes = 0
        self._pending_lock = threading.Lock()
        self._skipped = 0
        self.rx_bytes = 0
        self.tx_bytes = 0
        self._port_desc = {}
        self._usb_ports = {}
        self._scanning = False
        self._switching = False
        self._pbuf = b""
        self._rx_line_started = False
        self._flush_job = None
        self._cursor_job = None

        self._place_window()
        self._setup_fonts()
        self._build_style()
        self._build_ui()
        self.refresh_ports()
        self._poll_queue()
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.bind_all("<Control-o>", lambda e: self.toggle_port())
        self.bind_all("<Control-l>", lambda e: self.clear_rx())
        self.bind_all("<Control-s>", lambda e: self.save_log())

    # ------------------------------------------------------------- 窗口 / 字体
    def _output_size(self):
        """weston 的 X screen 可能比单个输出大(5760x2160 vs 3840x2160),
        用 xrandr 拿真实输出尺寸, 否则窗口会跑到屏幕外"""
        if WINDOWS:
            return self.winfo_screenwidth(), self.winfo_screenheight()
        try:
            out = subprocess.run(["xrandr", "--current"], capture_output=True,
                                 text=True, timeout=5).stdout
            for line in out.splitlines():
                m = re.search(r"connected\s+(\d+)x(\d+)\+", line)
                if m:
                    return int(m.group(1)), int(m.group(2))
        except Exception:
            pass
        return self.winfo_screenwidth(), self.winfo_screenheight()

    def _place_window(self):
        osw, osh = self._output_size()
        w = max(1000, min(1620, int(osw * 0.42)))
        h = max(650, min(1200, int(osh * 0.55)))
        self._geom = f"{w}x{h}+40+40"
        self.geometry(self._geom)
        # 映射后 compositor 还会做一次"层叠"摆放, 再摆一次纠正
        self.after(350, lambda: self.geometry(self._geom))
        self.after(600, self.lift)

    def _setup_fonts(self):
        import tkinter.font as tkfont
        # WSLg 只上报 96dpi, 但 Windows 常用 150%/200% 缩放,
        # 不修正的话字只有实际大小的 2/3。可用 SERIAL_TOOL_SCALE 覆盖。
        scale = os.environ.get("SERIAL_TOOL_SCALE")
        if not scale:
            try:
                scale = self._guess_scale()
            except Exception:
                scale = 2.0
        try:
            self.tk.call("tk", "scaling", float(scale))
        except Exception:
            pass
        for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont"):
            try:
                tkfont.nametofont(name).configure(family=FONT_FAMILY, size=11)
            except Exception:
                pass

    def _guess_scale(self):
        """根据 Windows 物理分辨率与 WSLg 逻辑输出确定 Tk 缩放。"""
        if WINDOWS:
            return float(self.tk.call("tk", "scaling"))
        osw, _ = self._output_size()
        out = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command",
             "Add-Type -AssemblyName System.Windows.Forms;"
             "[System.Windows.Forms.Screen]::PrimaryScreen.Bounds.Width"],
            capture_output=True, text=True, timeout=8).stdout.strip()
        phys = int(out.split()[-1]) if out else 0
        if phys and osw:
            ratio = osw / phys
            if 0.9 < ratio < 4:
                return 1.3333 * ratio
        return 2.0

    # ------------------------------------------------------------------ 样式
    def _build_style(self):
        st = ttk.Style(self)
        st.theme_use("clam")
        st.configure(".", background=BG, foreground=FG, fieldbackground=BG_INPUT,
                     bordercolor="#3a3d41", lightcolor=BG, darkcolor=BG)
        st.configure("TFrame", background=BG)
        st.configure("TLabel", background=BG, foreground=FG)
        st.configure("Dim.TLabel", background=BG, foreground=FG_DIM, font=(FONT_FAMILY, 10))
        st.configure("TLabelframe", background=BG, bordercolor="#3a3d41",
                     lightcolor="#3a3d41", darkcolor="#3a3d41")
        st.configure("TLabelframe.Label", background=BG, foreground=ACCENT, font=UI)
        st.configure("TCombobox", fieldbackground=BG_INPUT, background=BG_ALT,
                     foreground=FG, arrowcolor=FG, selectbackground=BG_ALT,
                     selectforeground=FG, padding=5)
        st.map("TCombobox", fieldbackground=[("readonly", BG_INPUT)],
               foreground=[("readonly", FG)])
        st.configure("TCheckbutton", background=BG, foreground=FG)
        st.map("TCheckbutton", background=[("active", BG)],
               foreground=[("active", ACCENT)])
        st.configure("Accent.TButton", background=ACCENT, foreground="#0b1220",
                     font=(FONT_FAMILY, 11, "bold"), padding=(18, 8), borderwidth=0)
        st.map("Accent.TButton", background=[("active", "#6fb6ff"), ("disabled", "#3c4a5c")])
        st.configure("Danger.TButton", background="#5d3a3a", foreground="#ffd7d7",
                     font=(FONT_FAMILY, 11, "bold"), padding=(18, 8), borderwidth=0)
        st.map("Danger.TButton", background=[("active", "#7a4747")])
        st.configure("TButton", background=BG_ALT, foreground=FG, padding=(12, 6),
                     borderwidth=0, focusthickness=0)
        st.map("TButton", background=[("active", "#3a3d41")])
        st.configure("Vertical.TScrollbar", background=BG_ALT, troughcolor=BG,
                     arrowcolor=FG_DIM, borderwidth=0)
        self.option_add("*TCombobox*Listbox.background", BG_ALT)
        self.option_add("*TCombobox*Listbox.foreground", FG)
        self.option_add("*TCombobox*Listbox.selectBackground", ACCENT)
        self.option_add("*TCombobox*Listbox.selectForeground", "#0b1220")

    # -------------------------------------------------------------------- UI
    def _build_ui(self):
        pad = dict(padx=8, pady=6)

        top = ttk.LabelFrame(self, text=" 串口设置 ")
        top.pack(fill="x", padx=10, pady=(10, 4))

        row = ttk.Frame(top); row.pack(fill="x", **pad)
        ttk.Label(row, text="端口").pack(side="left")
        self.port_var = tk.StringVar()
        self.port_cb = ttk.Combobox(row, textvariable=self.port_var, width=24, font=UI)
        self.port_cb.pack(side="left", padx=(6, 6))
        self.port_cb.bind("<Return>", lambda e: self.refresh_ports())
        self.refresh_btn = ttk.Button(row, text="刷新", command=self.refresh_ports)
        self.refresh_btn.pack(side="left")
        ttk.Button(row, text="新窗口", width=7, command=self._new_window).pack(side="left", padx=(5, 0))
        self.switch_btn = ttk.Button(row, text="切换系统" if WINDOWS else "串口切换器", command=self._switch_device)
        self.switch_btn.pack(side="right")
        self.desc_lbl = ttk.Label(row, text="", style="Dim.TLabel", width=32)
        self.desc_lbl.pack(side="left", padx=(10, 0))
        self.profile_var = tk.StringVar(value=AUTO)
        self.profile_cb = ttk.Combobox(row, textvariable=self.profile_var,
                                       values=(AUTO, CAT, DVR), state="readonly", width=7, font=UI)
        self.profile_cb.pack(side="right", padx=(4, 12))
        self.profile_cb.bind("<<ComboboxSelected>>", self._preset)
        ttk.Label(row, text="设备").pack(side="right")
        self.port_var.trace_add("write", lambda *_: self._on_port_selected())
        self.switch_notice = ttk.Label(top, style="Dim.TLabel", wraplength=920)

        row2 = ttk.Frame(top); row2.pack(fill="x", padx=8, pady=(0, 8))
        ttk.Label(row2, text="波特率").pack(side="left")
        self.baud_var = tk.StringVar(value=str(CAT_BAUD))
        self.baud_cb = ttk.Combobox(row2, textvariable=self.baud_var, values=BAUDS, width=9, font=UI)
        self.baud_cb.pack(side="left", padx=(6, 14))
        self.baud_cb.bind("<<ComboboxSelected>>", self._baud_selected)
        self.baud_cb.bind("<KeyRelease>", self._baud_selected)
        ttk.Label(row2, text="数据位").pack(side="left")
        self.bits_var = tk.StringVar(value="8")
        ttk.Combobox(row2, textvariable=self.bits_var, values=BYTESIZES, width=3,
                     state="readonly", font=UI).pack(side="left", padx=(6, 14))
        ttk.Label(row2, text="校验").pack(side="left")
        self.parity_var = tk.StringVar(value="无 (None)")
        ttk.Combobox(row2, textvariable=self.parity_var, values=list(PARITIES),
                     width=10, state="readonly", font=UI).pack(side="left", padx=(6, 14))
        ttk.Label(row2, text="停止位").pack(side="left")
        self.stop_var = tk.StringVar(value="1")
        ttk.Combobox(row2, textvariable=self.stop_var, values=list(STOPBITS), width=4,
                     state="readonly", font=UI).pack(side="left", padx=(6, 18))

        self.open_btn = ttk.Button(row2, text="打开串口", style="Accent.TButton",
                                   command=self.toggle_port)
        self.open_btn.pack(side="left")
        self.state_lbl = ttk.Label(row2, text="● 未连接", foreground=FG_DIM, font=UI)
        self.state_lbl.pack(side="left", padx=(12, 0))

        ai = ttk.Frame(top)
        ai.pack(fill="x", padx=8, pady=(0, 8))
        self.ai_local = tk.BooleanVar()
        self.ai_remote = tk.BooleanVar()
        self.ai_write = tk.BooleanVar()
        self._remote_state = ""
        self.share_btn = ttk.Checkbutton(ai, text="本机 AI 共享", variable=self.ai_local,
                                         command=self._toggle_share, state="disabled")
        self.remote_btn = ttk.Checkbutton(ai, text="远程共享", variable=self.ai_remote,
                                          command=self._toggle_remote, state="disabled")
        self.write_btn = ttk.Checkbutton(ai, text="允许 AI 发送", variable=self.ai_write,
                                         command=self._toggle_write, state="disabled")
        self.share_btn.pack(side="left", padx=(0, 15))
        self.remote_btn.pack(side="left", padx=(0, 6))
        self.remote_target = tk.StringVar(value=os.environ.get("SERIAL_SSH_TARGET", ""))
        self.remote_entry = ttk.Entry(ai, textvariable=self.remote_target, width=23, font=UI)
        self.remote_entry.pack(side="left", padx=(0, 15))
        self.write_btn.pack(side="left", padx=(0, 15))
        self.ai_status = ttk.Label(ai, text="打开后仅本机共享 · DVR 可写", style="Dim.TLabel")
        self.ai_status.pack(side="left")
        self.ai_error = ttk.Label(top, foreground=COL_ERR, wraplength=890, justify="left")

        # ---------------- 接收区
        mid = ttk.LabelFrame(self, text=" 接收数据 ")
        mid.pack(fill="both", expand=True, padx=10, pady=4)

        bar = ttk.Frame(mid); bar.pack(fill="x", padx=8, pady=(6, 0))
        self.ts_var = tk.BooleanVar(value=True)
        self.hex_var = tk.BooleanVar(value=False)
        self.scroll_var = tk.BooleanVar(value=True)
        self.echo_var = tk.BooleanVar(value=True)
        self.ansi_var = tk.BooleanVar(value=True)
        self.terminal_var = tk.BooleanVar(value=True)
        self.terminal_btn = ttk.Checkbutton(bar, text="终端输入", variable=self.terminal_var,
                                            command=self._schedule_terminal_cursor)
        self.terminal_btn.pack(side="left", padx=(0, 12))
        ttk.Checkbutton(bar, text="时间戳", variable=self.ts_var).pack(side="left")
        ttk.Checkbutton(bar, text="HEX 显示", variable=self.hex_var,
                        command=lambda: self._sys("[切换] HEX 显示\n")).pack(side="left", padx=(12, 0))
        ttk.Checkbutton(bar, text="ANSI 颜色", variable=self.ansi_var).pack(side="left", padx=(12, 0))
        ttk.Checkbutton(bar, text="自动滚动", variable=self.scroll_var).pack(side="left", padx=(12, 0))
        ttk.Checkbutton(bar, text="回显发送", variable=self.echo_var).pack(side="left", padx=(12, 0))
        ttk.Label(bar, text="编码").pack(side="left", padx=(16, 6))
        self.enc_var = tk.StringVar(value="自动")
        ttk.Combobox(bar, textvariable=self.enc_var, values=ENCODINGS, width=8,
                     state="readonly", font=UI).pack(side="left")
        ttk.Button(bar, text="清空", command=self.clear_rx).pack(side="right")
        ttk.Button(bar, text="保存日志", command=self.save_log).pack(side="right", padx=(0, 8))

        wrap = ttk.Frame(mid); wrap.pack(fill="both", expand=True, padx=8, pady=(6, 8))
        self.rx_text = tk.Text(wrap, height=5, bg=BG_INPUT, fg=FG, insertbackground=FG, font=MONO,
                               relief="flat", wrap="char", undo=False, state="disabled",
                               padx=10, pady=8, selectbackground="#3a5a80")
        sb = ttk.Scrollbar(wrap, orient="vertical", command=self.rx_text.yview)
        def update_scroll(first, last):
            sb.set(first, last)
            self._schedule_terminal_cursor()

        self.rx_text.configure(yscrollcommand=update_scroll)
        self.rx_text.pack(side="left", fill="both", expand=True)
        self.rx_text.bind("<Button-1>", lambda event: self.rx_text.focus_set(), add="+")
        self.rx_text.bind("<KeyPress>", self._terminal_key)
        for event in ("<FocusIn>", "<FocusOut>", "<Configure>"):
            self.rx_text.bind(event, self._schedule_terminal_cursor, add="+")
        self.terminal_caret = tk.Frame(self.rx_text, background=FG, borderwidth=0, takefocus=False)
        self.terminal_caret.bind("<Button-1>", lambda event: self.rx_text.focus_set())
        sb.pack(side="right", fill="y")
        self.rx_text.mark_set("terminal_start", "1.0")
        self.rx_text.mark_gravity("terminal_start", "left")
        self.rx_text.mark_set("terminal_cursor", "1.0")
        self.rx_text.tag_configure("rx", foreground=COL_RX)
        self.rx_text.tag_configure("tx", foreground=COL_TX)
        self.rx_text.tag_configure("sys", foreground=COL_SYS)
        self.rx_text.tag_configure("err", foreground=COL_ERR)
        self.rx_text.tag_configure("bold", font=(FONT_FAMILY + " Mono", 11, "bold"))
        for code, color in ANSI_COLORS.items():
            self.rx_text.tag_configure(f"c{code}", foreground=color)

        # ---------------- 发送区
        bot = ttk.LabelFrame(self, text=" 发送 ")
        bot.pack(fill="x", padx=10, pady=(4, 10))

        sbar = ttk.Frame(bot); sbar.pack(fill="x", padx=8, pady=(6, 0))
        self.hexsend_var = tk.BooleanVar(value=False)
        self.text_eol = "CRLF \\r\\n"
        ttk.Checkbutton(sbar, text="HEX 发送", variable=self.hexsend_var,
                        command=self._hex_mode).pack(side="left")
        ttk.Label(sbar, text="行尾").pack(side="left", padx=(14, 6))
        self.eol_var = tk.StringVar(value=self.text_eol)
        ttk.Combobox(sbar, textvariable=self.eol_var, values=list(EOLS), width=12,
                     state="readonly", font=UI).pack(side="left")
        self.send_hint = ttk.Label(sbar, style="Dim.TLabel")
        self.send_hint.pack(side="left", padx=(14, 0))
        self.confirm_dvr = ttk.Button(sbar, text="手动设为 DVR", command=self._manual_dvr.set)

        srow = ttk.Frame(bot); srow.pack(fill="x", padx=8, pady=(6, 8))
        self.tx_text = tk.Text(srow, height=3, bg=BG_INPUT, fg=FG, insertbackground=FG,
                               font=MONO, relief="flat", wrap="word", padx=10, pady=8,
                               selectbackground="#3a5a80")
        self.tx_text.pack(side="left", fill="both", expand=True)
        self.tx_text.bind("<Return>", self._on_return)
        self.tx_text.bind("<Shift-Return>", lambda e: None)
        self.tx_text.bind("<Control-Return>", lambda e: (self.send(), "break")[1])

        btns = ttk.Frame(srow); btns.pack(side="right", fill="y", padx=(10, 0))
        self.send_btn = ttk.Button(btns, text="发送 ⏎", style="Accent.TButton", command=self.send)
        self.send_btn.pack(fill="x")
        ttk.Button(btns, text="清空输入", command=lambda: self.tx_text.delete("1.0", "end")
                   ).pack(fill="x", pady=(8, 0))

        self.status = ttk.Label(self, text="就绪", style="Dim.TLabel", anchor="w")
        self.status.pack(fill="x", padx=14, pady=(0, 6))
        self._apply_mode()
        self._update_status()

    def _preset(self, _event=None):
        self.baud_var.set(str(DVR_BAUD if self.profile_var.get() == DVR else CAT_BAUD))
        self._apply_mode()

    def _baud_selected(self, _event=None):
        if not self.ser and self.baud_var.get().isdigit():
            self.profile_var.set(CAT if int(self.baud_var.get()) == CAT_BAUD else DVR)
            self._apply_mode()

    def _readonly(self):
        return self.ser is not None and (self.ser.profile != DVR or self.ser.rx_only
                                         or self.ser.baudrate == CAT_BAUD)

    def _apply_mode(self):
        mode = self.ser.profile if self.ser else self.profile_var.get()
        waiting = self.ser and mode == AUTO and self.ser.waiting_for_dvr
        self.confirm_dvr.pack_forget()
        locked = self._readonly() or (not self.ser and mode == CAT)
        if self.ser:
            self.baud_var.set(str(self.ser.baudrate))
            label = {AUTO: "识别中 · 只读", CAT: "CAT1 · 只读", DVR: "DVR · 已连接"}[mode]
            if waiting:
                label = "等待输出 · 只读"
            self.state_lbl.configure(text=label, foreground=ACCENT if locked else "#98c379")
        self.profile_cb.configure(state="disabled" if self.ser else "readonly")
        self.baud_cb.configure(state="disabled" if self.ser else "normal")
        for button in (self.send_btn, self.terminal_btn):
            button.state(["disabled" if locked else "!disabled"])
        self.tx_text.configure(state="disabled" if locked else "normal")
        self._share_status()
        if mode == CAT:
            hint = "CAT1 诊断口只读 · 已禁用终端、发送框和 AI 写入"
        elif waiting:
            hint = "尚未识别。确认接的是 DVR 时可手动选择"
            self.confirm_dvr.pack(side="right")
        elif mode == AUTO:
            hint = "正在监听，不发送探测命令" if self.ser else "自动识别 CAT1 / DVR · 静默设备可预选类型"
        else:
            hint = "Enter 发送 / Shift+Enter 换行 / Ctrl+O 开关串口"
        self.send_hint.configure(text=hint)
        self._schedule_terminal_cursor()

    def _hex_mode(self):
        if self.hexsend_var.get():
            self.text_eol = self.eol_var.get()
            self.eol_var.set("无")
        else:
            self.eol_var.set(self.text_eol)

    def _switch_device(self):
        if not WINDOWS:
            self._open_switch()
            return
        if self.ser or self._scanning:
            return
        port = self._usb_ports.get(self.port_var.get().strip())
        if not port:
            return
        target = "windows" if port.name.startswith("/dev/") else "wsl"
        self._scan_usb((target, port))

    def _open_switch(self):
        if self.ser:
            messagebox.showinfo("串口正在使用", "切换系统前，请先关闭串口。关闭时将同时停止 AI 共享。")
            return
        if WINDOWS and raise_windows_switcher():
            return
        folder = os.path.dirname(os.path.realpath(__file__))
        args = ([os.path.join(sys.base_prefix, "pythonw.exe"), "-E", "-B", "-X", "utf8",
                 os.path.join(folder, "serial_switch.py")] if WINDOWS else
                [os.path.join(folder, "switch.sh")])
        try:
            process = subprocess.Popen(args, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as exc:
            messagebox.showerror("切换器启动失败", str(exc))
            return
        self.switch_btn.configure(text="正在打开…", state="disabled")
        self.after(150, self._check_switch, process, 75)

    def _check_switch(self, process, retries):
        shown = raise_windows_switcher() if WINDOWS else process.poll() in (None, 0)
        if not shown and retries and process.poll() in (None, 0):
            self.after(200, self._check_switch, process, retries - 1)
            return
        self.switch_btn.configure(text="串口切换器", state="normal")
        if not shown:
            messagebox.showerror("未能显示串口切换器",
                                 "请检查串口助手目录中的 serial_switch.py 和 Python 环境。")

    # ---------------------------------------------------------------- 端口列表
    def refresh_ports(self):
        if WINDOWS and self._scanning:
            return
        self._list_ports()
        if WINDOWS:
            self._scan_usb()

    def _list_ports(self, linux=(), preferred=None):
        ports, self._port_desc = [], {}
        try:
            for p in sorted(list_ports.comports(), key=lambda x: x.device):
                ports.append(p.device)
                self._port_desc[p.device] = p.description or ""
        except Exception:
            pass
        for pat in (() if WINDOWS else ("/dev/ttyUSB*", "/dev/ttyACM*", "/dev/ttyS*")):
            for d in sorted(glob.glob(pat)):
                if d not in self._port_desc:
                    ports.append(d)
                    self._port_desc[d] = ""
        if WINDOWS:
            ports = sorted(set(ports), key=lambda d: int(d[3:]) if d[3:].isdigit() else 9999)
            ports.extend(sorted(set(linux)))
        else:
            ports = sorted(set(ports),
                           key=lambda d: (not d.startswith(("/dev/ttyUSB", "/dev/ttyACM")), d))
        self.port_cb["values"] = ports
        if not self.ser:
            if preferred is not None:
                self.port_var.set(preferred)
            elif ports and not self.port_var.get():
                self.port_var.set(ports[0])
        self._on_port_selected()

    def _notice(self, text="", error=False):
        if not text:
            self.switch_notice.pack_forget()
            return
        self.switch_notice.configure(text=text, foreground=COL_ERR if error else ACCENT)
        self.switch_notice.pack(fill="x", padx=8, pady=(0, 6))

    def _scan_usb(self, operation=None):
        from serial_switch import unified_ports, run_switch
        self._scanning = True
        self._switching = bool(operation)
        self.refresh_btn.state(["disabled"])
        if operation:
            self.open_btn.state(["disabled"])
            self.port_cb.configure(state="disabled")
            self._notice("切换中，请留意 Windows 管理员授权提示…")
        else:
            self._notice()
        self._on_port_selected()

        def scan():
            result, error, mapped = None, "", None
            try:
                result = unified_ports()
                if operation:
                    target, port = operation
                    if port not in result[0 if target == "wsl" else 1]:
                        raise RuntimeError("设备已变更，请刷新后重选。")
                    run_switch(target, port)
                    for _ in range(5):
                        result = unified_ports()
                        destination = result[1 if target == "wsl" else 0]
                        mapped = next((p.name for p in destination
                                       if p.instance_id == port.instance_id), None)
                        if mapped:
                            break
                        time.sleep(.45)
                    if not mapped:
                        error = "原设备尚未出现在目标系统，请稍后刷新。"
            except Exception as exc:
                error = str(exc)[:240]
                if operation:
                    try:
                        result = unified_ports()
                    except Exception:
                        result = None
            self.q.put(("ports", (result, error, mapped, operation)))

        threading.Thread(target=scan, daemon=True).start()

    def _ports_ready(self, result, error, mapped, operation):
        self._scanning = self._switching = False
        self.refresh_btn.state(["!disabled"])
        self.open_btn.state(["!disabled"])
        if not self.ser:
            self.port_cb.configure(state="normal")
        win, linux, extra = result or ([], [], [])
        self._usb_ports = {p.name: p for p in win + linux}
        preferred = mapped
        current = self.port_var.get().strip()
        if not self.ser and not mapped and operation and current not in self._usb_ports:
            preferred = ""
        self._list_ports(extra, preferred)
        if error:
            self._notice(("切换失败：" if operation else "WSL 端口扫描失败，Windows 端口仍可使用：") + error, True)
        elif mapped:
            self._notice(f"已从 {operation[1].name} 切换到 {mapped}，点击「打开串口」继续。")
        elif not self.port_var.get() and self.port_cb["values"]:
            self._notice("请从列表选择端口。")

    def _on_port_selected(self, _evt=None):
        d = self.port_var.get().strip()
        desc = self._port_desc.get(d, "")
        if WINDOWS:
            is_wsl = d.startswith("/dev/")
            port = self._usb_ports.get(d)
            system = "WSL" if is_wsl else "Windows"
            if port:
                desc = f"{system}  ·  USB {port.bus_id}  ·  {port.description}"
            elif d:
                desc = f"{system}  ·  {desc or d}"
            if self._scanning:
                label = "切换中…" if self._switching else "扫描中…"
            elif self.ser:
                label = "关闭串口后可切换"
            else:
                label = ("切换到 Windows" if is_wsl else "切换到 WSL") if port else "切换系统"
            self.switch_btn.configure(text=label)
            available = port and not self._scanning and not self.ser
            self.switch_btn.state(["!disabled" if available else "disabled"])
        elif not desc and d and os.path.exists(d):
            desc = "已存在"
        self.desc_lbl.configure(text=desc[:70])
        if self.ser is None:
            self._update_status()

    # ---------------------------------------------------------------- 打开/关闭
    def _new_window(self):
        try:
            subprocess.Popen([sys.executable, '-E', '-B', '-X', 'utf8',
                              os.path.abspath(__file__), '--new-window'],
                             creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        except OSError as exc:
            messagebox.showerror("启动串口助手失败", str(exc))

    def toggle_port(self):
        if self.ser:
            self.close_port()
        else:
            self.open_port()

    def open_port(self, *, share_read=False):
        if self._switching or self.ser:
            return
        port = self.port_var.get().strip()
        if not port:
            messagebox.showwarning("提示", "请先选择或输入串口，例如 " + ("COM3" if WINDOWS else "/dev/ttyUSB0"))
            return
        try:
            baud = int(self.baud_var.get())
            bits = int(self.bits_var.get())
            par = PARITIES.get(self.parity_var.get(), "N")
            stop = STOPBITS.get(self.stop_var.get(), 1)
        except ValueError:
            messagebox.showerror("参数错误", "波特率/数据位 必须是数字")
            return

        use_wsl = WINDOWS and port.startswith("/dev/")
        mode = self.profile_var.get()
        if mode == AUTO:
            baud = CAT_BAUD
        elif mode == CAT or baud == CAT_BAUD:
            baud, mode = CAT_BAUD, CAT
        if mode in (CAT, AUTO) and self._db is None:
            self._db = load_db()
        try:
            if use_wsl:
                from serial_wsl import WslSerial
                self.ser = WslSerial(port, baud, bits, par, stop)
            else:
                self.ser = serial.Serial(port=port, baudrate=baud, bytesize=bits,
                                         parity=par, stopbits=stop, timeout=0.1,
                                         write_timeout=1.0, exclusive=True)
        except (PermissionError, OSError) as e:
            self.ser = None
            msg = str(e)
            if use_wsl:
                messagebox.showerror("WSL 串口打开失败", f"{msg}\n请刷新端口并检查 WSL 设备权限。")
                return
            if WINDOWS:
                messagebox.showerror("打开失败", f"{msg}\n请确认串口已切回 Windows，且未被其他程序占用。")
                return
            if "Permission" in msg or "denied" in msg.lower():
                if self._offer_fix_permission(port):
                    return self.open_port(share_read=share_read)
                return
            if "No such file" in msg or "could not open port" in msg:
                messagebox.showerror("打开失败", f"{msg}\n\n设备没插上 / 没直通?\n"
                                     "Windows 侧执行:\n"
                                     "  usbipd list\n"
                                     "  usbipd attach --wsl --busid <BUSID>\n"
                                     "然后点 ⟳ 刷新。")
            else:
                messagebox.showerror("打开失败", msg)
            return
        except serial.SerialException as e:
            self.ser = None
            messagebox.showerror("打开失败", str(e))
            return

        self._stop.clear()
        self.ser.profile = mode
        self.ser.rx_only = mode != DVR
        self.ser.waiting_for_dvr = False
        self.ser.manual_dvr = False
        self._manual_dvr.clear()
        self._probe_bytes = 0
        self._trace = TraceDecoder(self._db or {})
        self._skipped = self._rx_ui_bytes = 0
        self._rx_line_started = False
        self.rx_bytes = self.tx_bytes = 0
        self._pbuf = b""
        self._ai_send_wanted = not share_read
        self._start_sharing()
        self.reader = threading.Thread(target=self._read_loop, args=(self.ser, self._trace), daemon=True)
        self.reader.start()

        self.title(APP_TITLE + " · " + port)
        self.open_btn.configure(text="关闭串口", style="Danger.TButton")
        self.state_lbl.configure(text="● 已连接", foreground="#98c379")
        self.port_cb.configure(state="disabled")
        self._notice()
        self._on_port_selected()
        self._apply_mode()
        self._sys(f"已打开 {port} {baud} {bits}{par}{stop:g} · {mode}\n")
        if self.terminal_var.get():
            self.rx_text.focus_set()
        self._update_status()

    def close_port(self):
        self._ai_send_wanted = False
        self.ai_local.set(False)
        self.ai_remote.set(False)
        self._stop_share()
        self._stop.set()
        if self.reader and self.reader.is_alive():
            self.reader.join(timeout=1.0)
        self.reader = None
        try:
            if self.ser:
                self.ser.close()
        except Exception:
            pass
        self.ser = None
        self._apply_mode()
        self.ai_error.pack_forget()
        if self._flush_job:
            try:
                self.after_cancel(self._flush_job)
            except Exception:
                pass
            self._flush_job = None
        self._flush_partial()
        self.title(APP_TITLE)
        self.open_btn.configure(text="打开串口", style="Accent.TButton")
        self.state_lbl.configure(text="● 未连接", foreground=FG_DIM)
        self.port_cb.configure(state="normal")
        self._on_port_selected()
        self._sys("已关闭串口\n")
        self._update_status()

    def _stop_share(self):
        share, self.share = self.share, None
        if share:
            share.close()
        self.ai_write.set(False)

    def _ensure_share(self):
        if self.share is None:
            self.share = SerialShare(self.ser, self._lock, self.q)
        return self.share

    def _start_sharing(self):
        self.ai_remote.set(False)
        self._remote_state = ""
        self.ai_local.set(True)
        self._toggle_share()

    def _toggle_share(self):
        if self.ai_local.get():
            try:
                self._ensure_share().start_local()
            except OSError as exc:
                self.ai_local.set(False)
                self._share_status(f"本机共享失败：{exc}")
                return
        elif self.share:
            self.share.stop_local()
        self._share_status("")

    def _share_status(self, error=None):
        for btn in (self.share_btn, self.remote_btn, self.write_btn):
            btn.state(["!disabled" if self.ser else "disabled"])
        if self._readonly():
            self.write_btn.state(["disabled"])
        self.remote_entry.state(["disabled" if self.ai_remote.get() else "!disabled"])
        targets = []
        if self.ai_local.get():
            targets.append("本机")
        if self.ai_remote.get():
            targets.append(self._remote_state)
        if not targets:
            self._stop_share()
            text = "未共享 · 可直接选择本机或远程" if self.ser else "打开后仅本机共享 · DVR 可写"
        else:
            self.share.allow_write(self._ai_send_wanted and not self._readonly())
            self.ai_write.set(self.share.enabled)
            mode = "可读写" if self.ai_write.get() else "只读"
            text = " + ".join(targets) + " · " + mode
        self.ai_status.configure(text=text, foreground=ACCENT if self.ai_write.get() else FG_DIM)
        if error:
            self.ai_error.configure(text=error)
            self.ai_error.pack(fill="x", padx=8, pady=(0, 6))
        elif error == "":
            self.ai_error.pack_forget()

    def _toggle_write(self):
        if not self.ser or self._readonly():
            self.ai_write.set(False)
            return
        self._ai_send_wanted = self.ai_write.get()
        if self.ai_write.get() and not (self.ai_local.get() or self.ai_remote.get()):
            self.ai_local.set(True)
            self._toggle_share()
        elif self.share:
            self._share_status()

    def _toggle_remote(self):
        if self.ai_remote.get():
            self._remote_state = "SSH 连接中"
            try:
                self._ensure_share().connect_remote(self.remote_target.get().strip())
            except (OSError, ValueError) as exc:
                self.ai_remote.set(False)
                self._share_status(f"远程共享失败：{exc}")
                return
        elif self.share:
            self.share.disconnect_remote()
        self._share_status("")

    def _share_event(self, kind, payload):
        share = payload[0]
        if share is not self.share:
            return
        if kind == "ai_tx":
            _, origin, data = payload
            self.tx_bytes += len(data)
            preview = repr(data[:100]) + ("…" if len(data) > 100 else "")
            self._append(f"{self._ts()}[AI {origin} TX {len(data)} B] {preview}\n", ("tx",))
        elif kind == "ai_error":
            self._sys(f"[AI] 发送失败：{payload[1]}\n")
        elif kind == "wsl_error":
            if payload[1] is share.local and share.local is not None:
                self._share_status(f"WSL 本机接口未连接，Windows 本机接口仍可用：{payload[2]}")
        elif kind == "share_error":
            if payload[1] is share.local:
                share.stop_local()
                self.ai_local.set(False)
                self._share_status(f"本机共享已停止：{payload[2]}")
        elif payload[1] is share.remote:
            if kind == "remote_ready":
                self._remote_state = "SSH 已连接"
                self._share_status()
            elif kind == "remote_done":
                share.disconnect_remote()
                self.ai_remote.set(False)
                self._share_status(f"远程共享已断开：{payload[2]}")

    def _offer_fix_permission(self, port):
        if not os.path.exists("/mnt/c"):
            messagebox.showerror("权限不足", f"没有权限打开 {port}。\n"
                                 f"请执行: sudo chmod 666 {port}\n"
                                 f"或把用户加入 dialout 组后重新登录。")
            return False
        # WSL 环境: 每次 usbipd attach 后权限都会回到 660, 直接静默修好
        try:
            subprocess.run(["wsl.exe", "-u", "root", "-e", "chmod", "666", port],
                           capture_output=True, timeout=20)
            if os.access(port, os.R_OK | os.W_OK):
                self._sys(f"[权限] 已自动修复 {port} 的权限 (chmod 666)\n")
                return True
        except Exception:
            pass
        if not messagebox.askyesno("权限不足", f"没有权限打开 {port}, 自动修复也没成功。\n\n"
                                   "是否再试一次 (chmod 666)?"):
            return False
        try:
            r = subprocess.run(["wsl.exe", "-u", "root", "-e", "chmod", "666", port],
                               capture_output=True, timeout=20)
            if os.access(port, os.R_OK | os.W_OK):
                return True
            messagebox.showerror("修复失败", f"返回码 {r.returncode}\n"
                                 f"{r.stderr.decode('utf-8', 'replace')[:400]}")
        except Exception as e:
            messagebox.showerror("修复失败", str(e))
        return False

    def _schedule_terminal_cursor(self, _event=None):
        if self._cursor_job is None:
            self._cursor_job = self.after_idle(self._update_terminal_cursor)

    def _update_terminal_cursor(self):
        self._cursor_job = None
        if self.ser and not self._readonly() and self.terminal_var.get() and self.focus_get() is self.rx_text:
            index = "end-1c"
            if self._rx_line_started and not self.hex_var.get():
                index = "terminal_cursor"
            bounds = self.rx_text.bbox(index)
            if bounds:
                x, y, _, height = bounds
                # Text.bbox 已包含内边距，place 不应再次加入边距。
                self.terminal_caret.place(bordermode="ignore", x=x, y=y + 2,
                                          width=3, height=max(1, height - 4))
                return
        self.terminal_caret.place_forget()

    # ---------------------------------------------------------------- 收发
    def _read_loop(self, ser, decoder):
        detector = Detector(ser.baudrate) if ser.profile == AUTO else None
        while not self._stop.is_set() and self.ser is ser:
            try:
                if hasattr(ser, "read_chunk"):
                    data = ser.read_chunk()
                else:
                    data = ser.read(min(16384, ser.in_waiting or 1))
                if detector:
                    result = detector.sample(data)
                    self._probe_bytes = detector.received
                    if self._manual_dvr.is_set():
                        self._manual_dvr.clear()
                        if result is None and detector.waiting and ser.baudrate == DVR_BAUD:
                            result = DVR
                            ser.manual_dvr = True
                    changed = ser.waiting_for_dvr != detector.waiting
                    ser.waiting_for_dvr = detector.waiting
                    if isinstance(result, int):
                        if hasattr(ser, "probe_baud"):
                            ser.probe_baud(result)
                        else:
                            ser.baudrate = result
                            ser.reset_input_buffer()
                        self.q.put(("profile", ser))
                        continue
                    if result is None:
                        if changed:
                            self.q.put(("profile", ser))
                        continue
                    ser.profile = result
                    ser.rx_only = result != DVR
                    data = bytes(detector.buf)
                    detector = None
                    self.q.put(("profile", ser))
                if not data:
                    continue
                share = self.share
                if share and share.port is ser:
                    share.receive(data)
                lines = decoder.feed(data) if ser.profile == CAT else None
                with self._pending_lock:
                    if self._rx_ui_bytes + len(data) > 1048576 or self.q.qsize() >= 4096:
                        self._skipped += len(data)
                        continue
                    self._rx_ui_bytes += len(data)
                self.q.put(("rx", (ser, data, lines)))
            except Exception as e:
                self.q.put(("err", (ser, f"{type(e).__name__}: {e}")))
                break

    def _terminal_key(self, event):
        if self._readonly() or not self.terminal_var.get():
            return None
        ctrl = bool(event.state & 0x4)
        if ctrl and event.keysym.lower() in ("o", "l", "s"):
            return None  # 应用快捷键
        if ctrl and event.keysym.lower() == "c" and self.rx_text.tag_ranges("sel"):
            return None  # 有选区时保留复制功能
        if not self.ser:
            self.status.configure(text="串口未打开，请先打开串口")
            return "break"
        special = {
            "Return": EOLS.get(self.eol_var.get(), b""),
            "KP_Enter": EOLS.get(self.eol_var.get(), b""),
            "BackSpace": b"\x7f", "Tab": b"\t", "Escape": b"\x1b",
            "Up": b"\x1b[A", "Down": b"\x1b[B", "Right": b"\x1b[C",
            "Left": b"\x1b[D", "Delete": b"\x1b[3~", "Home": b"\x1b[H",
            "End": b"\x1b[F",
        }
        try:
            if ctrl and event.keysym.lower() == "v":
                text = self.clipboard_get()
                encoding = self.enc_var.get()
                data = text.encode("utf-8" if encoding == "自动" else encoding, "replace")
            elif ctrl and len(event.keysym) == 1 and event.keysym.isalpha():
                data = bytes([ord(event.keysym.lower()) - ord("a") + 1])
            elif event.keysym in special:
                data = special[event.keysym]
            elif event.char and event.char.isprintable():
                encoding = self.enc_var.get()
                data = event.char.encode("utf-8" if encoding == "自动" else encoding, "replace")
            else:
                return "break"
            if data:
                with self._lock:
                    self.ser.write(data)
                self.tx_bytes += len(data)
                self._update_status()
        except tk.TclError:
            self.status.configure(text="剪贴板没有可发送的文本")
        except Exception as e:
            messagebox.showerror("发送失败", str(e))
            self.close_port()
        return "break"

    def send(self):
        if self._readonly():
            return
        raw = self.tx_text.get("1.0", "end-1c")
        if not raw:
            return
        if self.hexsend_var.get():
            try:
                clean = raw.replace(",", " ").replace("0x", " ").replace("\\x", " ")
                data = bytes(int(t, 16) for t in clean.split())
            except ValueError:
                messagebox.showerror("HEX 格式错误",
                                     "请用空格分隔十六进制字节, 例如:\n41 54 0D 0A")
                return
        else:
            enc = self.enc_var.get()
            enc = "utf-8" if enc == "自动" else enc
            data = raw.encode(enc, "replace")
        data += EOLS.get(self.eol_var.get(), b"")

        if not self.ser:
            messagebox.showwarning("提示", "串口未打开")
            return
        try:
            with self._lock:
                self.ser.write(data)
            self.tx_bytes += len(data)
            if self.echo_var.get():
                shown = data[:-len(EOLS.get(self.eol_var.get(), b""))] \
                    if EOLS.get(self.eol_var.get()) else data
                self._append(self._ts() + shown.decode("utf-8", "replace") + "\n", ("tx",))
            self._update_status()
        except Exception as e:
            messagebox.showerror("发送失败", str(e))
            self.close_port()

    def _on_return(self, event):
        if event.state & 0x0001:      # Shift+Enter 换行
            return None
        self.send()
        return "break"

    def _poll_queue(self):
        got = False
        raw, lines = bytearray(), []
        def flush():
            if not raw:
                return
            if self.hex_var.get() or not self.ser or self.ser.profile != CAT:
                self._show_rx(bytes(raw))
            elif lines:
                stamp = self._ts()
                self._append("".join(stamp + line + "\n" for line in lines), ("rx",))
            raw.clear()
            lines.clear()

        for _ in range(128):
            try:
                kind, payload = self.q.get_nowait()
            except queue.Empty:
                break
            got = True
            if kind == "rx":
                source, data, decoded = payload
                if source is not self.ser:
                    continue
                with self._pending_lock:
                    self._rx_ui_bytes -= len(data)
                self.rx_bytes += len(data)
                raw.extend(data)
                if decoded:
                    lines.extend(decoded)
                if len(raw) >= 16384:
                    break
                continue
            flush()
            if kind == "ports":
                self._ports_ready(*payload)
            elif kind == "profile":
                if payload is self.ser:
                    self._apply_mode()
                    if self.ser.profile != AUTO:
                        source = "手动选择" if self.ser.manual_dvr else "自动识别"
                        self._sys(f"[{source}] {self.ser.profile} · {self.ser.baudrate}\n")
            elif kind == "err":
                if payload[0] is self.ser:
                    self._append(f"\n[错误] {payload[1]}\n", ("err",))
                    self.close_port()
            else:
                self._share_event(kind, payload)
        flush()
        if got or (self.ser and self.ser.profile == AUTO):
            self._update_status()
        interval = 100 if self.ser and self.ser.profile == CAT else 35
        self.after(10 if not self.q.empty() else interval, self._poll_queue)

    # ---- 接收: 按字节缓冲到整行, 解决多字节字符被拆开; 支持 ANSI 着色
    def _ts(self):
        if not self.ts_var.get():
            return ""
        return datetime.datetime.now().strftime("[%H:%M:%S.%f")[:-3] + "] "

    def _decode(self, raw):
        enc = self.enc_var.get()
        if enc == "自动":
            try:
                return raw.decode("utf-8")
            except UnicodeDecodeError:
                try:
                    return raw.decode("gbk")
                except UnicodeDecodeError:
                    return raw.decode("utf-8", "replace")
        return raw.decode("utf-8" if enc == "UTF-8" else enc, "replace")

    def _show_rx(self, data):
        if self.hex_var.get():
            stamp = self._ts()
            self._append("".join(stamp + data[i:i+32].hex(" ").upper() + "\n"
                                 for i in range(0, len(data), 32)), ("rx",))
            return
        chunks = (self._pbuf + data).split(b"\n")
        self._pbuf = chunks.pop()
        plain = []
        for line in chunks:
            content = line.removesuffix(b"\r")
            if not self._rx_line_started and not any(b in content for b in (b"\b", b"\r", b"\x1b")):
                plain.append(self._ts() + re.sub(r"[\x00-\x08\x0b-\x1f]", "", self._decode(content)) + "\n")
            else:
                if plain:
                    self._append("".join(plain), ("rx",))
                    plain.clear()
                self._emit_line(line)
        if plain:
            self._append("".join(plain), ("rx",))
        if len(self._pbuf) > 8192:
            self._emit_line(self._pbuf)
            self._pbuf = b""
        if self._flush_job:
            try:
                self.after_cancel(self._flush_job)
            except Exception:
                pass
        self._flush_job = self.after(150, self._flush_partial)

    def _flush_partial(self):
        self._flush_job = None
        if self._pbuf:
            line, self._pbuf = self._pbuf, b""
            self._emit_line(line, complete=False)

    def _emit_line(self, raw, complete=True):
        text = self._decode(raw[:-1] if complete and raw.endswith(b"\r") else raw)
        if self.ansi_var.get():
            parts = self._ansi_parts(text)
        else:
            parts = [(ANSI_SEQ.sub("", text), ("rx",))]
        if not self._rx_line_started and (parts or complete):
            self._append(self._ts(), ("rx",), no_newline=True)
            self.rx_text.mark_set("terminal_start", "end-1c")
            self.rx_text.mark_set("terminal_cursor", "end-1c")
            self._rx_line_started = True
        self.rx_text.configure(state="normal")
        for chunk, tag in parts:
            for char in re.findall(r"[\b\r]|[^\x00-\x08\x0a-\x1f]+", chunk):
                if char == "\b":
                    if self.rx_text.compare("terminal_cursor", ">", "terminal_start"):
                        self.rx_text.mark_set("terminal_cursor", "terminal_cursor-1c")
                elif char == "\r":
                    self.rx_text.mark_set("terminal_cursor", "terminal_start")
                else:
                    cursor = self.rx_text.index("terminal_cursor")
                    if self.rx_text.compare(cursor, "<", "terminal_cursor lineend"):
                        end = f"{cursor}+{len(char)}c"
                        if self.rx_text.compare(end, ">", "terminal_cursor lineend"):
                            end = "terminal_cursor lineend"
                        self.rx_text.delete(cursor, end)
                    self.rx_text.insert(cursor, char, tag)
        if complete:
            self.rx_text.insert("terminal_cursor lineend", "\n", ("rx",))
            self._rx_line_started = False
        self.rx_text.configure(state="disabled")
        if self.scroll_var.get():
            self.rx_text.see("end")
        self._schedule_terminal_cursor()

    def _ansi_parts(self, line):
        """把 ANSI SGR 序列解析成 [(文本, tag元组)], 其它控制序列直接丢弃"""
        parts, pos, state = [], 0, []
        for m in ANSI_SEQ.finditer(line):
            if m.start() > pos:
                parts.append((line[pos:m.start()], tuple(["rx"] + state)))
            seq = m.group()
            if seq.endswith("m") and seq.startswith("\x1b["):
                body = seq[2:-1]
                for p in (body.split(";") if body else ["0"]):
                    n = int(p) if p.isdigit() else 0
                    if n == 0:
                        state = []
                    elif n == 1:
                        state = [t for t in state if t != "bold"] + ["bold"]
                    elif n == 22:
                        state = [t for t in state if t != "bold"]
                    elif n in ANSI_COLORS:
                        state = [t for t in state if not t.startswith("c")] + [f"c{n}"]
            pos = m.end()
        if pos < len(line):
            parts.append((line[pos:], tuple(["rx"] + state)))
        return parts

    def _append(self, text, tags=("sys",), no_newline=False):
        if not text:
            return
        self.rx_text.configure(state="normal")
        self.rx_text.insert("end", text, tags)
        limit = 5000 if self.ser and self.ser.profile == CAT else 20000
        if int(self.rx_text.index("end-1c").split(".")[0]) > limit:
            self.rx_text.delete("1.0", f"{limit // 5 + 1}.0")
        self.rx_text.configure(state="disabled")
        if self.scroll_var.get():
            self.rx_text.see("end")
        self._schedule_terminal_cursor()

    def _sys(self, text):
        self._append(text, ("sys",))

    def clear_rx(self):
        self.rx_text.configure(state="normal")
        self.rx_text.delete("1.0", "end")
        self.rx_text.configure(state="disabled")
        self._pbuf = b""
        self._rx_line_started = False
        self.rx_bytes = 0
        self._schedule_terminal_cursor()
        self._update_status()

    def save_log(self):
        content = self.rx_text.get("1.0", "end-1c")
        if not content.strip():
            messagebox.showinfo("提示", "接收区是空的")
            return
        name = datetime.datetime.now().strftime("serial_%Y%m%d_%H%M%S.log")
        path = filedialog.asksaveasfilename(title="保存日志", initialfile=name,
                                            defaultextension=".log",
                                            filetypes=[("日志文件", "*.log"),
                                                       ("所有文件", "*.*")])
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
            self.status.configure(text=f"日志已保存: {path}")
        except Exception as e:
            messagebox.showerror("保存失败", str(e))

    def _update_status(self):
        port = self.port_var.get().strip() or "-"
        cfg = f"{self.baud_var.get()} {self.bits_var.get()}" \
              f"{PARITIES.get(self.parity_var.get(), 'N')}{self.stop_var.get()}"
        state = "已连接" if self.ser else "未连接"
        if self.ser and self.ser.profile == AUTO:
            self.status.configure(text=f"监听中   {port}  {cfg}   探测已收 {self._probe_bytes} B   只读")
            return
        detail = ""
        if self.ser and self.ser.profile == CAT:
            d = self._trace
            detail = f"   CAT1 只读 · {d.frames} 帧 · 帧异常 {d.bad} · 未匹配 {d.unknown+d.mismatch}"
        if self._skipped:
            detail += f"   显示跳过 {self._skipped} B"
        self.status.configure(
            text=f"{state}   {port}  {cfg}     收 {self.rx_bytes + self._skipped} B   发 {self.tx_bytes} B{detail}")

    def on_close(self):
        try:
            if self.ser:
                self.close_port()
        finally:
            self.destroy()

    def present(self):
        self.deiconify()
        self.lift()
        self.attributes("-topmost", True)
        self.focus_force()
        self.after(350, lambda: self.attributes("-topmost", False))


def main():
    if not WINDOWS and not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        sys.exit("没有显示环境 (WSLg 未就绪?)")
    import argparse
    ap = argparse.ArgumentParser(description="串口调试助手")
    ap.add_argument("--port", help="启动时预选端口, 例如 /dev/ttyUSB0")
    ap.add_argument("--baud", help="启动时预选波特率, 例如 115200")
    ap.add_argument("--profile", choices=("auto", "cat1", "dvr"))
    ap.add_argument("--share-read", action="store_true", help="本次打开即使是 DVR 也先只读共享")
    ap.add_argument("--open", action="store_true", help="启动后自动打开串口")
    ap.add_argument("--send", help="打开串口后自动发送一条命令 (用于脚本化验证)")
    ap.add_argument("--new-window", action="store_true", help="另开窗口调试其他串口")
    a = ap.parse_args()

    if WINDOWS and not a.new_window and (a.open or a.share_read or not (a.port or a.baud or a.send or a.profile)):
        from serial_switch import run_single_window
        run_single_window("SerialTool.Console.Show", lambda: configured_app(a))
        return
    configured_app(a).mainloop()


def configured_app(a):
    app = SerialApp()
    if a.port:
        app.port_var.set(a.port)
        app._on_port_selected()
    if a.profile:
        app.profile_var.set({"auto":AUTO, "cat1":CAT, "dvr":DVR}[a.profile])
        app._preset()
    if a.baud and a.profile not in ("auto", "cat1"):
        app.baud_var.set(a.baud)
        app._baud_selected()
    if a.open:
        def _open():
            app.open_port(share_read=a.share_read)
            if app.ser and a.send and not app._readonly():
                app.after(500, lambda: (app.tx_text.insert("1.0", a.send), app.send()))
        app.after(600, _open)
    return app


if __name__ == "__main__":
    main()
