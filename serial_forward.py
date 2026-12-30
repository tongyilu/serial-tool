#!/usr/bin/env python3
"""Forward a WSL serial port through an SSH reverse tunnel."""
import argparse
import errno
import os
from pathlib import Path
import select
import signal
import socket
import subprocess
import sys

import serial
from cat1_trace import CAT_BAUD


def relay(client, port, active):
    client.settimeout(3)
    while active():
        ready, _, _ = select.select([client, port], [], [], 0.5)
        if client in ready:
            data = client.recv(4096)
            if not data:
                return
            if port.baudrate != CAT_BAUD:
                port.write(data)
        if port in ready:
            data = port.read(port.in_waiting or 1)
            if data:
                client.sendall(data)


def askpass(prompt):
    import tkinter as tk
    from tkinter import ttk

    confirm = os.environ.get('SSH_ASKPASS_PROMPT') == 'confirm' or '(yes/no' in prompt
    root = tk.Tk()
    root.tk.call('tk', 'scaling', 2.0)
    root.option_add('*Font', ('WenQuanYi Micro Hei', 11))
    root.title('确认 SSH 服务器' if confirm else 'SSH 登录')
    position = '+120+120'
    root.geometry(position)
    root.after(300, lambda: root.geometry(position))
    root.resizable(False, False)
    frame = ttk.Frame(root, padding=20)
    frame.pack(fill='both', expand=True)
    ttk.Label(frame, text=prompt, justify='left', wraplength=560).pack(anchor='w')
    value = tk.StringVar(value='yes' if confirm else '')
    if not confirm:
        entry = ttk.Entry(frame, textvariable=value, show='*')
        entry.pack(fill='x', pady=(8, 0))
        entry.focus_set()
    buttons = ttk.Frame(frame)
    buttons.pack(anchor='e', pady=(12, 0))
    result = None

    def accept(_event=None):
        nonlocal result
        result = value.get()
        root.destroy()

    ttk.Button(buttons, text='取消', command=root.destroy).pack(side='left', padx=(0, 8))
    ttk.Button(buttons, text='确认' if confirm else '登录', command=accept).pack(side='left')
    root.bind('<Return>', accept)
    root.bind('<Escape>', lambda event: root.destroy())
    root.mainloop()
    if result is None:
        return 1
    print(result)
    return 0


def start_ssh(server, forward, gui, control_path=None):
    options = ['ssh', '-N', '-T', '-o', 'ExitOnForwardFailure=yes',
               '-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=3']
    env = None
    if gui:
        env = dict(os.environ, LC_ALL='C', SSH_ASKPASS_REQUIRE='force',
                   SSH_ASKPASS=str(Path(__file__).resolve()))
        options += ['-v', '-o', 'NumberOfPasswordPrompts=1', '-o', 'BatchMode=no',
                    '-o', 'PreferredAuthentications=password,keyboard-interactive']
        if control_path:
            control_path.parent.mkdir(parents=True, exist_ok=True)
            os.chmod(control_path.parent, 0o700)
            control_path.unlink(missing_ok=True)
            options += ['-o', 'ControlMaster=yes', '-o', f'ControlPath={control_path}',
                        '-o', 'ControlPersist=no']
        else:
            options += ['-o', 'ControlMaster=no', '-o', 'ControlPath=none']
    return subprocess.Popen([*options, '-R', forward, '--', server], env=env)


def main():
    if len(sys.argv) == 2 and os.environ.get('SSH_ASKPASS') == str(Path(__file__).resolve()):
        return askpass(sys.argv[1])
    parser = argparse.ArgumentParser(description='通过 SSH 反向隧道转发 WSL 串口')
    parser.add_argument('device', help='WSL 串口设备，例如 /dev/ttyUSB0')
    parser.add_argument('server', help='SSH 登录目标，例如 user@server')
    parser.add_argument('--baud', type=int, default=115200)
    parser.add_argument('--remote-port', type=int, default=17003)
    parser.add_argument('--gui', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--owner-pid', type=int, help=argparse.SUPPRESS)
    parser.add_argument('--control-path', help=argparse.SUPPRESS)
    args = parser.parse_args()
    def owner_alive():
        return args.owner_pid is None or os.getppid() == args.owner_pid

    if not owner_alive():
        return 0
    if not 1 <= args.remote_port <= 65535:
        parser.error('--remote-port 必须在 1 到 65535 之间')
    control_path = Path(args.control_path) if args.control_path else None

    try:
        with serial.Serial(args.device, args.baud, timeout=0, write_timeout=3, exclusive=True) as port, \
                socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            listener.listen(1)
            listener.settimeout(0.5)
            local_port = listener.getsockname()[1]
            forward = f'127.0.0.1:{args.remote_port}:127.0.0.1:{local_port}'
            print(f'{port.name} · {port.baudrate} 8N1', flush=True)
            print(f'SSH 登录成功后在服务器运行 nc 127.0.0.1 {args.remote_port}', flush=True)
            ssh = start_ssh(args.server, forward, args.gui, control_path)

            def active():
                return owner_alive() and ssh.poll() is None

            try:
                while active():
                    try:
                        client, _ = listener.accept()
                    except socket.timeout:
                        continue
                    print('远端已连接串口', flush=True)
                    with client:
                        try:
                            relay(client, port, active)
                        except serial.SerialException:
                            raise
                        except (ConnectionError, socket.timeout) as error:
                            print(f'远端连接已断开：{error}', file=sys.stderr)
                return ssh.returncode or 0
            finally:
                if not owner_alive() and os.getpgrp() == os.getpid():
                    # Include any SSH password dialog still running in this group.
                    os.killpg(os.getpgrp(), signal.SIGTERM)
                if ssh.poll() is None:
                    ssh.terminate()
                    ssh.wait()
                if control_path:
                    control_path.unlink(missing_ok=True)
    except KeyboardInterrupt:
        return 0
    except serial.SerialException as error:
        if error.errno in (errno.EAGAIN, errno.EBUSY):
            print(f'{args.device} 正被其他转发或串口工具占用，请先停止占用该串口的程序。', file=sys.stderr)
        else:
            print(error, file=sys.stderr)
        return 1
    except (OSError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
