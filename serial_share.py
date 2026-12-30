"""Share an already-open pyserial handle without a second UART reader."""
import os
import secrets
import re
import subprocess
import threading
from contextlib import ExitStack

from serial_ai import MAX_WRITE, decode, encode, endpoint, port_key, serve
from cat1_trace import CAT_BAUD, DVR


class SerialShare:
    LIMIT = 1024 * 1024

    def __init__(self, port, write_lock, events):
        self.port = port
        self.key = port_key(port.port)
        self.write_lock = write_lock
        self.events = events
        self.session = secrets.token_hex(12)
        self.buffer = bytearray()
        self.cursor = 0
        self.rx_lock = threading.Lock()
        self.enabled = False
        self.closed = threading.Event()
        self.remote = None
        self.wsl = None
        self.local = None
        self.worker = None

    def start_local(self):
        if self.local is not None:
            return
        stop = threading.Event()
        with ExitStack() as stack:
            server, secret = stack.enter_context(endpoint(self.key))
            self.local = stop
            self.worker = threading.Thread(target=self._listen,
                                           args=(server, secret, stop, stack.pop_all()), daemon=True)
            self.worker.start()
        if os.name == 'nt' and (self.port.port.startswith('/dev/') or re.fullmatch(r'COM[0-9]+', self.port.port, re.I)):
            from serial_switch import WSL, LINUX_DIR, NO_CONSOLE
            try:
                self.wsl = subprocess.Popen(
                    [*WSL, 'python3', '-B', LINUX_DIR + '/serial_ai.py', '_relay', self.key],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    creationflags=NO_CONSOLE)
                threading.Thread(target=self._bridge, args=(self.wsl,), daemon=True).start()
            except OSError as exc:
                self.events.put(('wsl_error', (self, stop, str(exc))))

    def _listen(self, server, secret, stop, resources):
        with resources:
            try:
                serve(server, lambda req: self.handle(req, stop), stop.is_set, secret=secret)
            except Exception as exc:
                self.events.put(('share_error', (self, stop, str(exc))))

    def stop_local(self):
        with self.write_lock:
            stop, self.local = self.local, None
            proc, self.wsl = self.wsl, None
        if proc and proc.poll() is None:
            proc.terminate()
        if stop is not None:
            stop.set()
            self.worker.join(timeout=0.3)
            self.worker = None

    def receive(self, data):
        with self.rx_lock:
            self.cursor += len(data)
            self.buffer.extend(data)
            if len(self.buffer) > self.LIMIT:
                del self.buffer[:-self.LIMIT]

    def allow_write(self, enabled):
        with self.write_lock:
            self.enabled = enabled and self.writable()

    def writable(self):
        return (not self.closed.is_set() and getattr(self.port, 'profile', None) == DVR
                and self.port.baudrate != CAT_BAUD and not getattr(self.port, 'rx_only', True))

    def _active(self, source):
        return (not self.closed.is_set() and source is not None
                and (source is self.local or source is self.remote or source is self.wsl))

    def handle(self, req, source):
        if not self._active(source):
            return {'error': '共享已停止'}
        op = req.get('op')
        if req.get('session', self.session) != self.session:
            return {'error': '串口会话已切换，请重新连接'}
        if op == 'status':
            return dict(session=self.session, cursor=self.cursor, port=self.port.port,
                        baud=self.port.baudrate, writable=self.enabled and self.writable(),
                        profile=getattr(self.port, 'profile', ''))
        if op == 'read':
            with self.rx_lock:
                tail = req.get('tail', 0)
                if type(tail) is not int or not 0 <= tail <= 65536:
                    return {'error': '读取长度无效'}
                start = req.get('cursor', max(0, self.cursor - tail))
                if type(start) is not int or not 0 <= start <= self.cursor:
                    return {'error': '接收位置无效'}
                oldest = self.cursor - len(self.buffer)
                offset = max(0, start - oldest)
                data = self.buffer[offset:offset + 65536]
                return dict(data=data.hex(), cursor=oldest + offset + len(data),
                            lost=max(0, oldest - start))
        if op != 'send' or req.get('session') != self.session:
            return {'error': '无效操作或会话'}
        try:
            data = bytes.fromhex(req.get('data', ''))
        except (ValueError, TypeError):
            return {'error': 'HEX 数据无效'}
        if not 1 <= len(data) <= MAX_WRITE:
            return {'error': '单次发送限制 1 至 4096 字节'}
        with self.write_lock:
            if not self.writable():
                return {'error': 'CAT1 或识别中，禁止发送'}
            if not self.enabled or not self._active(source):
                return {'error': '写入未授权。请在串口助手勾选「允许 AI 发送」。'}
            cursor = self.cursor
            try:
                sent = self.port.write(data)
                if sent != len(data):
                    raise IOError('只写入了 %s 字节' % sent)
            except (OSError, ValueError) as exc:
                self.events.put(('ai_error', (self, str(exc))))
                return {'error': '写入异常，请先核实设备状态：' + str(exc)}
            origin = source.args[-2] if source is self.remote else ('本机 WSL' if source is self.wsl else '本机')
            self.events.put(('ai_tx', (self, origin, data)))
            return dict(sent=sent, cursor=cursor, session=self.session)

    def connect_remote(self, target):
        if not re.fullmatch(r'(?:[a-zA-Z0-9_][\w.-]*@)?[a-zA-Z0-9][a-zA-Z0-9.-]*', target):
            raise ValueError('SSH 目标应为用户名@服务器地址或已配置的主机别名')
        ssh = (os.path.join(os.environ['SystemRoot'], 'System32', 'OpenSSH', 'ssh.exe')
               if os.name == 'nt' else '/mnt/c/Windows/System32/OpenSSH/ssh.exe')
        proc = subprocess.Popen(
            [ssh, '-T', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
             '-o', 'ConnectTimeout=8', '-o', 'ServerAliveInterval=15',
             '-o', 'ServerAliveCountMax=3', target, '~/.local/bin/serial-ai _relay ' + self.key],
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.remote = proc
        threading.Thread(target=self._bridge, args=(proc,), daemon=True).start()

    def _bridge(self, proc):
        reason = '连接已断开'
        try:
            if not decode(proc.stdout).get('ready'):
                raise IOError('远程接口未就绪')
            if self.remote is proc:
                self.events.put(('remote_ready', (self, proc)))
            while self._active(proc):
                reply = self.handle(decode(proc.stdout), proc)
                proc.stdin.write(encode(reply))
                proc.stdin.flush()
        except (ValueError, OSError) as exc:
            reason = str(exc)
        finally:
            if proc.poll() is None:
                proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            detail = proc.stderr.read().decode('utf-8', 'replace').strip()
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                pipe.close()
            if proc is self.wsl:
                self.events.put(('wsl_error', (self, self.local, detail[-200:] or reason)))
            elif proc is self.remote:
                self.events.put(('remote_done', (self, proc, detail[-200:] or reason)))

    def disconnect_remote(self):
        with self.write_lock:
            proc, self.remote = self.remote, None
        if proc and proc.poll() is None:
            proc.terminate()

    def close(self):
        self.closed.set()
        self.allow_write(False)
        self.disconnect_remote()
        self.stop_local()
