#!/usr/bin/env python3
"""Switch USB serial ports between Windows and WSL."""
import base64
from dataclasses import dataclass
import errno
import json
import os
import queue
import re
import shutil
import signal
import socket
import subprocess
import sys
from tempfile import NamedTemporaryFile
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import ttk
from uuid import uuid4

WINDOWS = os.name == 'nt'
if not WINDOWS:
    import fcntl

TITLE = '串口切换器 · Windows / WSL'
WSL = ['wsl.exe']
if os.environ.get('SERIAL_WSL_DISTRO'):
    WSL.extend(['-d', os.environ['SERIAL_WSL_DISTRO']])
if os.environ.get('SERIAL_WSL_USER'):
    WSL.extend(['-u', os.environ['SERIAL_WSL_USER']])
WSL.extend(['--cd', '~', '--exec'])
LINUX_DIR = os.environ.get('SERIAL_WSL_DIR', 'serial-tool')
BACKEND = [*WSL, 'python3', '-B', LINUX_DIR + '/serial_switch.py']
NO_CONSOLE = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
USBIPD = '/mnt/c/Program Files/usbipd-win/usbipd.exe'
PS = '/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe'
REMOTE_HOSTS = tuple(x.strip() for x in os.environ.get('SERIAL_SSH_HOSTS', '').split(',')
                     if re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9.-]*', x.strip())) or ('localhost',)
REMOTE_PORT = 17003
REMOTE_CONFIG_DIR = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config') / 'serial-tool'
if WINDOWS:
    REMOTE_CONFIG_DIR = Path(os.environ['LOCALAPPDATA']) / 'SerialTool'
    PS = os.path.join(os.environ['SystemRoot'], 'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe')

REMOTE_SETTINGS = REMOTE_CONFIG_DIR / 'remote.json'
SSH_CONTROL = REMOTE_CONFIG_DIR / 'ssh' / 'control'
WINDOWS_PORTS = r'''
$ports = @(Get-PnpDevice -PresentOnly -Class Ports -ErrorAction SilentlyContinue | ForEach-Object {
    $name = [regex]::Match($_.FriendlyName, '\((COM\d+)\)$').Groups[1].Value
    if ($name) {
        $ids = @($_.InstanceId)
        $parent = $_.InstanceId
        while ($parent -and $parent -notmatch '^USB\\VID_[0-9A-F]{4}&PID_[0-9A-F]{4}\\') {
            $parent = (Get-PnpDeviceProperty -InstanceId $parent -KeyName DEVPKEY_Device_Parent -ErrorAction SilentlyContinue).Data
            if (!$parent -or $parent -in $ids) { break }
            $ids += $parent
        }
        [pscustomobject]@{ Name = $name; Description = $_.FriendlyName; Ids = $ids }
    }
})
ConvertTo-Json -InputObject $ports -Depth 3 -Compress
'''
USB_ID = re.compile(r'^USB\\VID_([0-9A-F]{4})&PID_([0-9A-F]{4})\\(.+)$', re.IGNORECASE)


@dataclass(frozen=True)
class Port:
    name: str
    description: str
    instance_id: str
    bus_id: str

    @property
    def label(self):
        description = self.description.removesuffix(f' ({self.name})')
        return f'{self.name}  ·  {description}  ·  USB {self.bus_id}'


def powershell(command, timeout=None):
    command = '[Console]::OutputEncoding = [Text.Encoding]::UTF8; ' + command
    encoded = base64.b64encode(command.encode('utf-16-le')).decode('ascii')
    return subprocess.run([PS, '-NoProfile', '-EncodedCommand', encoded],
                          capture_output=True, timeout=timeout, creationflags=NO_CONSOLE)


def read_json(result):
    if result.returncode:
        raise RuntimeError(result.stderr.decode('utf-8', 'replace').strip() or
                           f'读取设备失败（退出码 {result.returncode}）')
    return json.loads(result.stdout.decode('utf-8-sig'))


def read_text(path):
    try:
        return path.read_text(encoding='utf-8').strip()
    except OSError:
        return ''


def windows_ports(devices):
    by_id = {d['InstanceId'].upper(): d for d in devices if not d.get('ClientIPAddress')}
    ports = []
    for item in read_json(powershell(WINDOWS_PORTS, timeout=20)):
        device = next((by_id[id.upper()] for id in item['Ids'] if id.upper() in by_id), None)
        if device:
            ports.append(Port(item['Name'], item['Description'], device['InstanceId'], device['BusId']))
    return sorted(ports, key=lambda port: int(port.name[3:]))


def wsl_ports(devices):
    attached = {d['BusId']: d for d in devices if d.get('ClientIPAddress')}
    ports = []
    tty_root = Path('/sys/class/tty')
    for node in sorted([*tty_root.glob('ttyUSB[0-9]*'), *tty_root.glob('ttyACM[0-9]*')]):
        path = Path('/dev') / node.name
        if not path.exists():
            continue
        usb = next((p for p in node.resolve().parents if (p / 'idVendor').is_file()), None)
        if usb is None:
            continue
        controller = next((p for p in usb.parents if p.name.startswith('vhci_hcd.')), None)
        if controller is None:
            continue
        # USB/IP records the Windows BUSID for each active virtual USB port.
        device = None
        for line in read_text(controller / 'status').splitlines()[1:]:
            fields = line.split()
            if len(fields) < 7 or fields[-1] != usb.name:
                continue
            record = read_text(Path('/run/vhci_hcd') / f'port{int(fields[1])}').split()
            if len(record) == 3:
                device = attached.get(record[2])
            break
        vid = read_text(usb / 'idVendor').upper()
        pid = read_text(usb / 'idProduct').upper()
        if device is None:
            # Older usbip clients can omit the record. Require an exact, unique USB identity.
            serial = read_text(usb / 'serial').upper()
            if serial:
                matches = [d for d in attached.values()
                           if d['InstanceId'].upper() == f'USB\\VID_{vid}&PID_{pid}\\{serial}']
                if len(matches) == 1:
                    device = matches[0]
        if device:
            identity = USB_ID.fullmatch(device['InstanceId'].upper())
            if identity and identity.group(1, 2) == (vid, pid):
                ports.append(Port(str(path), device['Description'], device['InstanceId'], device['BusId']))
    return ports


def unified_ports():
    """Fast USB identity lookup. Use the PnP parent chain for ambiguous adapters."""
    from serial.tools.list_ports import comports
    result = subprocess.run([*BACKEND, '--attached'], capture_output=True,
                            creationflags=NO_CONSOLE, timeout=25)
    linux, devices, extra = read_json(result)
    win = []
    for p in comports():
        if p.vid is None or p.pid is None:
            continue
        prefix = f'USB\\VID_{p.vid:04X}&PID_{p.pid:04X}\\'
        matches = []
        for device in devices:
            identity = device['InstanceId'].upper()
            if device.get('ClientIPAddress') or not identity.startswith(prefix):
                continue
            sn = identity[len(prefix):]
            actual = (p.serial_number or '').upper()
            if sn and (actual == sn or (p.vid == 0x0403 and actual == sn + 'A')):
                matches.append(device)
        if len(matches) != 1:
            win = windows_ports(devices)
            break
        dev = matches[0]
        win.append(Port(p.device, p.description, dev['InstanceId'], dev['BusId']))
    return win, [Port(**p) for p in linux], extra


def scan_ports():
    if WINDOWS:
        result = subprocess.run([*BACKEND, '--scan'], capture_output=True,
                                creationflags=NO_CONSOLE, timeout=45)
        win, linux, devices = read_json(result)
        return [Port(**row) for row in win], [Port(**row) for row in linux], devices
    devices = read_json(subprocess.run([USBIPD, 'state'], capture_output=True, timeout=15))['Devices']
    connected = [d for d in devices if d.get('BusId')]
    return windows_ports(connected), wsl_ports(connected), connected


def windows_app():
    if WINDOWS:
        return REMOTE_CONFIG_DIR
    local = powershell('[Console]::Write($env:LOCALAPPDATA)', 5).stdout.decode('utf8').strip()
    return Path(subprocess.check_output(['wslpath', '-u', local], text=True).strip()) / 'SerialTool'


def win_path(path):
    return str(path) if WINDOWS else subprocess.check_output(['wslpath', '-w', str(path)], text=True).strip()


def run_switch(target, port):
    request_id = uuid4().hex
    LOG_DIR = windows_app()
    SCRIPT = '"' + win_path(LOG_DIR / 'manual-switch.ps1').replace("'", "''") + '"'
    # Encode the identity as data. USB instance IDs can contain shell metacharacters.
    identity = base64.b64encode(port.instance_id.encode('utf-8')).decode('ascii')
    if not re.fullmatch(r'\d+-\d+(\.\d+)*', port.bus_id):
        raise RuntimeError('USB BUSID 格式异常，请刷新状态。')
    command = (
        "$ErrorActionPreference='Stop'; try { "
        "$p=Start-Process -FilePath (Join-Path $PSHOME 'powershell.exe') -Verb RunAs "
        "-ArgumentList @('-NoProfile','-ExecutionPolicy','Bypass','-File',"
        f"'{SCRIPT}','-Target','{target}','-EncodedDeviceId','{identity}',"
        f"'-ExpectedBusId','{port.bus_id}','-RequestId','{request_id}') -Wait -PassThru; "
        "exit $p.ExitCode } catch { [Console]::Error.WriteLine($_.Exception.Message); exit 1 }"
    )
    result = powershell(command)
    log_path = LOG_DIR / f'manual-switch-{request_id}.log'
    log = read_text(log_path).splitlines()
    try:
        log_path.unlink(missing_ok=True)
    except OSError:
        pass
    if result.returncode:
        errors = [line.replace('\x00', '') for line in log if re.search('error|warning', line, re.I)]
        detail = '\n'.join(errors[-3:]) or result.stderr.decode('utf-8', 'replace').strip()
        raise RuntimeError(detail or f'切换命令失败（退出码 {result.returncode}）')


def valid_ssh_user(user):
    return bool(user) and all(char.isprintable() and not char.isspace() for char in user)


def read_remote_settings():
    try:
        settings = json.loads(REMOTE_SETTINGS.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    if not isinstance(settings, dict):
        return {}
    return {key: value for key, value in settings.items()
            if key in (*REMOTE_HOSTS, 'last_host') and isinstance(value, str)}


def save_remote_settings(host, user):
    REMOTE_SETTINGS.parent.mkdir(parents=True, exist_ok=True)
    with REMOTE_SETTINGS.with_suffix('.lock').open('a') as lock:
        if not WINDOWS:
            fcntl.flock(lock, fcntl.LOCK_EX)
        settings = read_remote_settings()
        settings['last_host'] = host
        if user is not None:
            settings[host] = user
        with NamedTemporaryFile(mode='w', encoding='utf-8', dir=REMOTE_SETTINGS.parent, delete=False) as output:
            temporary = Path(output.name)
            try:
                json.dump(settings, output, ensure_ascii=False, indent=2)
                output.close()
                temporary.replace(REMOTE_SETTINGS)
            finally:
                temporary.unlink(missing_ok=True)


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(TITLE)
        width, height = 1020, 710
        x = max(0, (self.winfo_screenwidth() - width) // 2)
        y = max(0, (self.winfo_screenheight() - height) // 2)
        self.geometry(f'{width}x{height}+{x}+{y}')
        self.minsize(880, 640)
        if not WINDOWS:
            self.tk.call('tk', 'scaling', 2.0)
        self.configure_styles()
        self.events = queue.Queue()
        self.busy = False
        self.forward_process = None
        self.forward_port = None
        self.forward_stopping = False
        self.forward_ready_process = None
        self.ports = {'wsl': [], 'windows': []}
        self.known_serials = set()
        self.build_controls()
        self.drain_job = self.after(100, self.drain)
        self.refresh()

    def present(self):
        self.deiconify()
        self.lift()
        self.attributes('-topmost', True)
        self.focus_force()
        self.after(450, lambda: self.attributes('-topmost', False))

    def configure_styles(self):
        background, panel = '#181b20', '#22262d'
        field, border = '#14171c', '#414956'
        text, muted = '#e4e8ee', '#a3adbc'
        family = 'Microsoft YaHei UI' if WINDOWS else 'WenQuanYi Micro Hei'
        font = (family, 11)
        self.configure(background=background)
        style = ttk.Style(self)
        style.theme_use('clam')
        style.configure('.', font=font, background=background, foreground=text)
        style.configure('Title.TLabel', font=(family, 17, 'bold'))
        style.configure('Status.TLabel', foreground=muted)
        style.configure('Panel.TFrame', background=panel, borderwidth=1, relief='solid', bordercolor=border,
                        lightcolor=border, darkcolor=border)
        style.configure('Port.TLabel', background=panel, font=(family, 11, 'bold'))
        style.configure('Port.TCombobox', padding=(12, 7), arrowsize=17, arrowcolor=text,
                        fieldbackground=field, background=field, bordercolor=border,
                        lightcolor=field, darkcolor=field, selectbackground=field, selectforeground=text)
        style.map('Port.TCombobox',
                  fieldbackground=[('disabled', panel), ('readonly', field)],
                  foreground=[('disabled', muted), ('readonly', text)],
                  background=[('disabled', panel), ('active', '#2d3747')],
                  bordercolor=[('focus', '#7caaff')], arrowcolor=[('disabled', '#687383')],
                  selectbackground=[('readonly', field)], selectforeground=[('readonly', text)])
        style.configure('Remote.TEntry', padding=(12, 7), fieldbackground=field, bordercolor=border,
                        lightcolor=field, darkcolor=field, insertcolor=text,
                        selectbackground='#304d7d', selectforeground='#ffffff')
        style.map('Remote.TEntry', fieldbackground=[('disabled', panel)],
                  foreground=[('disabled', muted)], bordercolor=[('focus', '#7caaff')])
        style.configure('TButton', padding=(14, 7), background=panel, bordercolor=border,
                        lightcolor=panel, darkcolor=panel, focusthickness=2, focuscolor='#7caaff')
        style.map('TButton', background=[('active', '#303844')], foreground=[('disabled', muted)])
        style.configure('Switch.TButton', font=(family, 11, 'bold'),
                        background='#2e5fc4', bordercolor='#4a7bdf', lightcolor='#2e5fc4', darkcolor='#2e5fc4')
        style.map('Switch.TButton',
                  background=[('disabled', '#2a3039'), ('pressed', '#274fa2'), ('active', '#3b70d4')],
                  bordercolor=[('disabled', border)], foreground=[('disabled', muted)])
        for option, value in (('background', field), ('foreground', text), ('font', font),
                              ('selectBackground', '#304d7d'), ('selectForeground', '#ffffff'),
                              ('selectBorderWidth', 0), ('highlightThickness', 0), ('borderWidth', 0)):
            self.option_add(f'*TCombobox*Listbox.{option}', value)

    def build_controls(self):
        frame = ttk.Frame(self, padding=(26, 22))
        frame.pack(fill='both', expand=True)
        header = ttk.Frame(frame)
        header.pack(fill='x', pady=(0, 16))
        ttk.Label(header, text='串口切换器', style='Title.TLabel').pack(side='left')
        self.refresh_button = ttk.Button(header, text='刷新端口', command=self.refresh)
        self.refresh_button.pack(side='right')
        panel = ttk.Frame(frame, padding=(18, 14), style='Panel.TFrame')
        panel.pack(fill='x')
        panel.columnconfigure(0, weight=1)
        panel.columnconfigure(1, minsize=190)
        self.selectors = {}
        self.buttons = {}
        for row, (target, title, button) in enumerate((
            ('wsl', 'Windows COM 口', '切换到 WSL'),
            ('windows', 'WSL 串口', '切换到 Windows'),
        )):
            ttk.Label(panel, text=title, style='Port.TLabel').grid(
                row=2 * row, column=0, sticky='w', pady=(14 if row else 0, 5))
            selector = ttk.Combobox(panel, width=1, state='readonly', style='Port.TCombobox')
            selector.bind('<<ComboboxSelected>>', lambda event: self.set_busy(self.busy))
            selector.grid(row=2 * row + 1, column=0, sticky='ew', padx=(0, 14))
            action = ttk.Button(panel, text=button, style='Switch.TButton',
                                command=lambda target=target: self.switch(target))
            action.grid(row=2 * row + 1, column=1, sticky='nsew')
            self.selectors[target] = selector
            self.buttons[target] = action
        row = ttk.Frame(frame)
        row.pack(fill='x', pady=(16, 12))
        self.win_button = ttk.Button(row, text='打开 Windows 助手', command=self.open_windows)
        self.win_button.pack(side='left', padx=(0, 10))
        self.tool_button = ttk.Button(row, text='打开 WSL 助手', command=self.open_tool)
        self.tool_button.pack(side='left')
        self.status = ttk.Label(row, text='正在读取端口…', style='Status.TLabel')
        self.status.pack(side='right')
        self.message = ttk.Label(frame, style='Status.TLabel', justify='left',
                                 text='与 AI 共用串口请打开对应助手，在助手内开启共享。切换系统前请先关闭串口。')
        self.message.pack(fill='x')
        frame.bind('<Configure>', self.wrap_status)
        self.build_remote_controls(frame)

    def build_remote_controls(self, frame):
        panel = ttk.Frame(frame, padding=(18, 14), style='Panel.TFrame')
        panel.pack(fill='x', pady=(18, 0))
        panel.columnconfigure((0, 1, 2), weight=1, uniform='remote')
        panel.columnconfigure(3, minsize=180)
        panel.columnconfigure(4, minsize=180)
        ttk.Label(panel, text='独占转发（仅 WSL，不能与助手共用）', style='Port.TLabel').grid(row=0, column=0, columnspan=5, sticky='w')
        self.remote_settings = read_remote_settings()
        host = self.remote_settings.get('last_host')
        self.account_host = host if host in REMOTE_HOSTS else REMOTE_HOSTS[0]
        self.forward_host = ttk.Combobox(panel, width=1, style='Port.TCombobox', state='readonly', values=REMOTE_HOSTS)
        self.forward_host.set(self.account_host)
        self.forward_host.bind('<<ComboboxSelected>>', self.select_forward_host)
        self.forward_user = ttk.Entry(panel, width=1, style='Remote.TEntry')
        self.forward_user.insert(0, self.remote_settings.get(self.account_host, ''))
        self.forward_user.bind('<FocusOut>', self.save_forward_account)
        self.forward_user.bind('<Return>', lambda event: self.forward_button.invoke())
        self.forward_baud = ttk.Combobox(panel, width=1, style='Port.TCombobox', state='readonly',
                                        values=('9600', '19200', '38400', '57600', '115200', '230400', '460800', '921600'))
        self.forward_baud.set('115200')
        for column, (label, field) in enumerate((
            ('服务器地址', self.forward_host), ('SSH 账号', self.forward_user), ('波特率', self.forward_baud),
        )):
            ttk.Label(panel, text=label, style='Port.TLabel').grid(row=1, column=column, sticky='w', pady=(8, 3))
            field.grid(row=2, column=column, sticky='ew', padx=(0, 14))
        self.forward_button = ttk.Button(panel, text='启动转发', style='Switch.TButton', command=self.toggle_forward)
        self.forward_button.grid(row=2, column=3, sticky='nsew', padx=(0, 12))
        self.remote_button = ttk.Button(panel, text='连接远程串口', style='Switch.TButton',
                                        command=self.open_remote, state='disabled')
        self.remote_button.grid(row=2, column=4, sticky='nsew')
        self.forward_status = ttk.Label(panel, style='Port.TLabel', text='先在上方选择 WSL 串口。', justify='left')
        self.forward_status.grid(row=3, column=0, columnspan=5, sticky='ew', pady=(10, 0))

    def select_forward_host(self, _event):
        self.save_forward_account()
        self.account_host = self.forward_host.get()
        self.remote_settings = read_remote_settings()
        self.forward_user.delete(0, 'end')
        self.forward_user.insert(0, self.remote_settings.get(self.account_host, ''))
        self.save_forward_account()

    def save_forward_account(self, _event=None):
        host = self.account_host
        user = self.forward_user.get().strip()
        if user and not valid_ssh_user(user):
            return
        previous_user = self.remote_settings.get(host, '')
        if user == previous_user and host == self.remote_settings.get('last_host', REMOTE_HOSTS[0]):
            return
        try:
            save_remote_settings(host, user if user != previous_user else None)
        except OSError as error:
            self.forward_status.configure(text=f'保存 SSH 账号失败：{error}')
        else:
            self.remote_settings.update({host: user, 'last_host': host})

    def wrap_status(self, event):
        self.message.configure(wraplength=max(1, event.width - 52))
        self.forward_status.configure(wraplength=max(1, event.width - 90))

    def destroy(self):
        self.save_forward_account()
        self.terminate_forward()
        self.after_cancel(self.drain_job)
        super().destroy()

    def drain(self):
        try:
            while True:
                self.events.get_nowait()()
        except queue.Empty:
            pass
        self.drain_job = self.after(100, self.drain)

    def selected(self, target):
        index = self.selectors[target].current()
        ports = self.ports[target]
        return ports[index] if 0 <= index < len(ports) else None

    def set_busy(self, value):
        self.busy = value
        port = self.selected('windows')
        forwarding = self.forward_process is not None
        for target, selector in self.selectors.items():
            selector.configure(state='disabled' if value or not self.ports[target] else 'readonly')
            selected = self.selected(target)
            locked = forwarding and selected and selected.instance_id == self.forward_port.instance_id
            self.buttons[target].state(['disabled' if value or not selected or locked else '!disabled'])
        self.refresh_button.state(['disabled' if value else '!disabled'])
        self.win_button.state(['disabled' if value else '!disabled'])
        self.tool_button.state(['disabled' if value or (forwarding and port == self.forward_port) else '!disabled'])
        for combo in (self.forward_host, self.forward_baud):
            combo.configure(state='disabled' if forwarding else 'readonly')
        self.forward_user.configure(state='disabled' if forwarding else 'normal')
        can_start = not value and port and port.name.startswith(('/dev/ttyUSB', '/dev/ttyACM'))
        self.forward_button.state(['!disabled' if forwarding or can_start else 'disabled'])
        ready = self.forward_process is not None and self.forward_ready_process is self.forward_process
        self.remote_button.state(['!disabled' if ready and not value else 'disabled'])
        if can_start and not forwarding and self.forward_status['text'] == '先在上方选择 WSL 串口。':
            self.forward_status.configure(text='启动后，可直接点击「连接远程串口」。')

    def refresh(self):
        if self.busy:
            return
        self.set_busy(True)
        self.status.configure(text='正在读取端口…')
        self.start_scan()

    def start_scan(self, operation=None):
        def work():
            error = ''
            switched = None
            if operation:
                target, port = operation
                try:
                    current = self.available_ports(scan_ports())
                    if port not in current[target]:
                        raise RuntimeError('所选串口已变更，请刷新后重新选择。')
                    run_switch(target, port)
                    switched = operation
                except Exception as exc:
                    error = str(exc)
            try:
                snapshot = scan_ports()
                if switched:
                    target, port = switched
                    destination = snapshot[1 if target == 'wsl' else 0]
                    for _ in range(3):
                        if any(row.instance_id == port.instance_id for row in destination):
                            break
                        time.sleep(.4)
                        snapshot = scan_ports()
                        destination = snapshot[1 if target == 'wsl' else 0]
                self.events.put(lambda: self.show_ports(snapshot, switched, error))
            except Exception as exc:
                message = '\n'.join(filter(None, (error, str(exc))))
                self.events.put(lambda: self.show_error(message))
        threading.Thread(target=work, daemon=True).start()

    def available_ports(self, snapshot):
        windows, wsl, devices = snapshot
        listed = {p.instance_id for p in wsl}
        recovery = [Port('已共享', d['Description'], d['InstanceId'], d['BusId'])
                    for d in devices if not d.get('ClientIPAddress')
                    and (d.get('PersistedGuid') or d.get('IsForced'))
                    and d['InstanceId'] in self.known_serials and d['InstanceId'] not in listed]
        return {'wsl': windows, 'windows': wsl + recovery}

    def show_ports(self, snapshot, switched, error):
        self.known_serials.update(p.instance_id for p in snapshot[0] + snapshot[1])
        for target, ports in self.available_ports(snapshot).items():
            previous = self.selected(target)
            selector = self.selectors[target]
            self.ports[target] = ports
            selector['values'] = [port.label for port in ports]
            if switched and target != switched[0]:
                index = next((i for i, p in enumerate(ports) if p.instance_id == switched[1].instance_id), None)
            elif previous:
                index = next((i for i, p in enumerate(ports)
                              if (p.name, p.instance_id) == (previous.name, previous.instance_id)), None)
            else:
                index = 0 if len(ports) == 1 else None
            if index is not None:
                selector.current(index)
            elif ports:
                selector.set('请选择要切换的串口')
            else:
                selector.set('没有可切换的 USB COM 口' if target == 'wsl' else '没有已直通的 WSL 串口')
        self.status.configure(text=f'Windows {len(snapshot[0])} 个 · WSL {len(snapshot[1])} 个')
        if error:
            self.message.configure(text='切换失败\n' + error[:560])
        elif switched:
            target, port = switched
            destination = snapshot[1 if target == 'wsl' else 0]
            names = '、'.join(p.name for p in destination if p.instance_id == port.instance_id)
            text = f'已切换到 {"WSL" if target == "wsl" else "Windows"}。'
            self.message.configure(text=text + (f' 设备端口为 {names}。' if names else ' 串口节点尚未出现，可以刷新确认。'))
        self.set_busy(False)

    def show_error(self, text):
        for target, selector in self.selectors.items():
            self.ports[target] = []
            selector['values'] = []
            selector.set('状态不可用')
        self.status.configure(text='读取端口失败')
        self.message.configure(text=text[:560])
        self.set_busy(False)

    def switch(self, target):
        port = self.selected(target)
        if self.busy or not port:
            return
        self.set_busy(True)
        self.message.configure(text=f'正在切换 {port.name}，请留意 Windows 管理员授权弹窗。')
        self.start_scan((target, port))

    def toggle_forward(self):
        if self.forward_process:
            self.forward_stopping = True
            self.forward_ready_process = None
            self.remote_button.state(['disabled'])
            self.terminate_forward()
            return
        port = self.selected('windows')
        if self.busy or not port or not port.name.startswith(('/dev/ttyUSB', '/dev/ttyACM')):
            return
        user = self.forward_user.get().strip()
        if not valid_ssh_user(user):
            self.forward_status.configure(text='请输入有效的 SSH 账号。')
            self.forward_user.focus_set()
            return
        self.save_forward_account()
        server = f'{user}@{self.forward_host.get()}'
        command = ([*BACKEND, '--forward', port.name, server, self.forward_baud.get()]
                   if WINDOWS else forward_command(port.name, server, self.forward_baud.get()))
        try:
            process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                       stdin=subprocess.PIPE if WINDOWS else None, creationflags=NO_CONSOLE,
                                       text=True, encoding='utf-8', errors='replace', start_new_session=True)
        except OSError as error:
            self.forward_status.configure(text=f'启动转发失败：{error}')
            return
        self.forward_process = process
        self.forward_port = port
        self.forward_ready_process = None
        self.forward_button.configure(text='停止转发')
        self.forward_status.configure(text=f'正在连接 {server}，请留意 SSH 登录窗口。')
        self.set_busy(self.busy)
        threading.Thread(target=self.watch_forward, args=(process,), daemon=True).start()

    def terminate_forward(self):
        if self.forward_process and self.forward_process.poll() is None:
            if WINDOWS:
                self.forward_process.stdin.close()
                return
            try:
                os.killpg(self.forward_process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass

    def watch_forward(self, process):
        detail = ''
        with process.stdout as output:
            for line in output:
                line = line.strip()
                if line.startswith(f'debug1: remote forward success for: listen 127.0.0.1:{REMOTE_PORT},'):
                    self.events.put(lambda: self.forward_ready(process))
                elif line and not line.startswith(('debug', '远端', 'SSH 登录成功后', '/dev/')):
                    detail = line
        process.wait()
        self.events.put(lambda: self.forward_done(process, detail))

    def remote_command(self):
        return f'nc 127.0.0.1 {REMOTE_PORT}'

    def forward_ready(self, process):
        if self.forward_process is process and not self.forward_stopping:
            self.forward_ready_process = process
            host = self.forward_host.get()
            self.forward_status.configure(
                text=f'{self.forward_port.name} 已就绪。点击「连接远程串口」运行：{self.remote_command()}')
            self.set_busy(self.busy)

    def forward_done(self, process, detail):
        if self.forward_process is not process:
            return
        text = '远程转发已停止。'
        if not self.forward_stopping:
            text = f'远程转发已结束：{detail[:240] or f"SSH 退出码 {process.returncode}"}'
        self.forward_process = None
        self.forward_port = None
        self.forward_stopping = False
        self.forward_ready_process = None
        self.forward_button.configure(text='启动转发')
        self.forward_status.configure(text=text)
        self.set_busy(self.busy)

    def open_remote(self):
        if self.forward_process is None or self.forward_ready_process is not self.forward_process:
            return
        host = self.forward_host.get()
        user = self.forward_user.get().strip()
        if not valid_ssh_user(user) or host not in REMOTE_HOSTS:
            self.forward_status.configure(text='请选择服务器并填写有效的 SSH 账号。')
            return
        command = self.remote_command()
        ssh_args = ['ssh', '-tt', '-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=3']
        if WINDOWS or SSH_CONTROL.exists():
            control = '~/.config/serial-tool/ssh/control' if WINDOWS else SSH_CONTROL
            ssh_args += ['-o', f'ControlPath={control}', '-o', 'ControlMaster=no']
        ssh_args += [f'{user}@{host}', command]
        wt = shutil.which('wt.exe') or ('wt.exe' if WINDOWS else '/mnt/c/Windows/System32/wt.exe')
        try:
            subprocess.Popen([wt, '-w', '-1', 'new-tab', '--title', f'串口 {host} · {user}',
                              *WSL, *ssh_args], start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as error:
            self.forward_status.configure(text=f'打开远程串口窗口失败：{error}')
        else:
            self.forward_status.configure(
                text=f'已在终端运行 {host} 上的 {command}。关闭终端窗口即可断开远程串口。')

    def open_windows(self):
        port = self.selected('wsl')
        args = ['--port', port.name] if port and re.fullmatch(r'COM\d+', port.name) else []
        app = windows_app()
        executable = app / 'python' / 'Scripts' / 'pythonw.exe'
        gui_script = win_path(app / 'serial_gui.py')
        try:
            subprocess.Popen([str(executable), '-E', '-B', '-X', 'utf8', gui_script, *args],
                             cwd=str(app), start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as exc:
            self.message.configure(text=f'Windows 助手启动失败：{exc}')

    def open_tool(self):
        port = self.selected('windows')
        args = ['--port', port.name] if port and port.name.startswith('/dev/') else []
        launch = [*WSL, LINUX_DIR + '/run.sh'] if WINDOWS else [str(Path(__file__).with_name('run.sh'))]
        try:
            subprocess.Popen([*launch, *args], start_new_session=True, creationflags=NO_CONSOLE,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as exc:
            self.message.configure(text=f'WSL 助手启动失败：{exc}')


def forward_command(device, server, baud):
    return [sys.executable, str(Path(__file__).with_name('serial_forward.py')), device, server,
            '--baud', baud, '--remote-port', str(REMOTE_PORT), '--gui',
            '--owner-pid', str(os.getpid()), '--control-path', str(SSH_CONTROL)]


def supervise_forward(device, server, baud):
    import select
    with subprocess.Popen(forward_command(device, server, baud), start_new_session=True,
                          stdin=subprocess.DEVNULL) as proc:
        while proc.poll() is None:
            if select.select([sys.stdin], [], [], .3)[0]:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                break
        return proc.wait()


def run_single_window(name, create):
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateEventW.restype = wintypes.HANDLE
    kernel.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.SetEvent.argtypes = [wintypes.HANDLE]
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    event = kernel.CreateEventW(None, False, False, 'Local\\' + name)
    if not event:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            kernel.SetEvent(event)
            return
        app = create()

        def activate():
            if kernel.WaitForSingleObject(event, 0) == 0:
                app.present()
            app.after(100, activate)

        app.after_idle(app.present)
        activate()
        app.mainloop()
    finally:
        kernel.CloseHandle(event)


def main():
    if WINDOWS:
        return run_single_window('SerialTool.Switch.Show', App)
    if sys.argv[1:] == ['--scan']:
        win, linux, devices = scan_ports()
        print(json.dumps([[vars(p) for p in win], [vars(p) for p in linux], devices]))
        return
    if sys.argv[1:] == ['--attached']:
        devices = read_json(subprocess.run([USBIPD, 'state'], capture_output=True, timeout=15))['Devices']
        connected = [d for d in devices if d.get('BusId')]
        extra = [str(node) for pat in ('ttyUSB[0-9]*', 'ttyACM[0-9]*')
                 for node in Path('/dev').glob(pat)]
        print(json.dumps([[vars(p) for p in wsl_ports(connected)], connected, extra]))
        return
    if sys.argv[1:2] == ['--forward']:
        return supervise_forward(*sys.argv[2:])
    address = f'\0serial-tool-switch-{os.getuid()}-{os.environ.get("DISPLAY", ":0")}'
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as activation:
        activation.settimeout(1)
        try:
            activation.bind(address)
        except OSError as exc:
            if exc.errno != errno.EADDRINUSE:
                raise
            activation.sendto(b'show', address)
            return
        app = App()

        def activate(sock, _mask):
            if sock.recv(32) == b'show':
                app.present()

        app.tk.createfilehandler(activation, tk.READABLE, activate)
        app.after(120, app.present)
        try:
            app.mainloop()
        finally:
            app.tk.deletefilehandler(activation)


if __name__ == '__main__':
    sys.exit(main())
