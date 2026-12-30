"""Windows GUI to WSL serial transport over the child process's private pipes."""
import json
import os
import queue
import re
import select
import subprocess
import sys
import threading

import serial
from cat1_trace import CAT_BAUD, DVR_BAUD


def serve(port):
    source, sink = sys.stdin.buffer, sys.stdout.buffer
    sink.write(b'READY\n')
    sink.flush()
    while True:
        ready = select.select([source, port], [], [])[0]
        if source in ready:
            line = source.readline(131075)
            if not line:
                break
            if not line.endswith(b'\n'):
                raise ValueError('不完整的发送数据')
            if line.startswith(b'@'):
                baud = int(line[1:])
                if baud not in (DVR_BAUD, CAT_BAUD):
                    raise ValueError('无效的识别波特率')
                port.baudrate = baud
                port.reset_input_buffer()
                sink.write(b'W0\n')
                sink.flush()
                continue
            if port.baudrate == CAT_BAUD:
                raise PermissionError('CAT1 日志口只读')
            data = bytes.fromhex(line.decode('ascii'))
            count = port.write(data)
            sink.write(b'W' + str(count).encode() + b'\n')
            sink.flush()
        if port in ready:
            data = port.read(min(16384, port.in_waiting or 1))
            if data:
                sink.write(b'R' + data.hex().encode() + b'\n')
                sink.flush()


def main():
    try:
        config = json.loads(sys.stdin.buffer.readline(4096))
        if not re.fullmatch(r'/dev/tty(?:USB|ACM|S)\d+', config['port']):
            raise ValueError('请输入有效的 WSL 串口设备路径')
        with serial.Serial(config['port'], config['baudrate'], bytesize=config['bytesize'],
                           parity=config['parity'], stopbits=config['stopbits'],
                           timeout=0, write_timeout=1, exclusive=True) as port:
            serve(port)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print('E' + str(exc).replace('\n', ' '), flush=True)
        return 1


class WslSerial:
    """One pipe reader separates device data and write acknowledgments."""
    def __init__(self, port, baudrate, bytesize, parity, stopbits):
        from serial_switch import WSL, LINUX_DIR, NO_CONSOLE
        self.port = port
        self.baudrate = baudrate
        self._acks = queue.Queue()
        self._rx = queue.Queue()
        self._pending = b''
        self._error = None
        self._proc = subprocess.Popen(
            [*WSL, 'python3', '-u', '-B', LINUX_DIR + '/serial_wsl.py'],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=NO_CONSOLE)
        self._reader = threading.Thread(target=self._pump, daemon=True)
        self._reader.start()
        try:
            config = dict(port=port, baudrate=baudrate, bytesize=bytesize,
                          parity=parity, stopbits=stopbits)
            self._proc.stdin.write(json.dumps(config).encode() + b'\n')
            self._proc.stdin.flush()
            self._ack(10)
        except Exception:
            self.close()
            raise

    def _pump(self):
        try:
            for line in self._proc.stdout:
                if line == b'READY\n':
                    self._acks.put(True)
                elif line.startswith(b'R'):
                    self._rx.put(bytes.fromhex(line[1:].decode('ascii')))
                elif line.startswith(b'W'):
                    self._acks.put(int(line[1:]))
                else:
                    reason = line[1:] if line.startswith(b'E') else line
                    raise OSError(reason.decode('utf-8', 'replace').strip()[:240])
        except (ValueError, OSError) as exc:
            self._error = str(exc)
        finally:
            self._error = self._error or 'WSL 串口进程已退出，请检查设备和 Ubuntu-24.04'
            self._acks.put(None)
            self._rx.put(None)

    def _ack(self, timeout):
        try:
            result = self._acks.get(timeout=timeout)
        except queue.Empty:
            self._error = 'WSL 串口响应超时，请重新打开串口'
            self._proc.terminate()
            raise serial.SerialTimeoutException(self._error)
        if result is None:
            raise serial.SerialException(self._error)
        return result

    def probe_baud(self, baud):
        self._proc.stdin.write(f'@{baud}\n'.encode('ascii'))
        self._proc.stdin.flush()
        self._ack(3)
        self.baudrate = baud
        self._pending = b''
        while not self._rx.empty():
            if self._rx.get_nowait() is None:
                raise serial.SerialException(self._error)

    def write(self, data):
        if self.baudrate == CAT_BAUD:
            raise PermissionError('CAT1 日志口只读')
        if self._error:
            raise serial.SerialException(self._error)
        sent = 0
        for start in range(0, len(data), 65536):
            block = data[start:start+65536]
            self._proc.stdin.write(block.hex().encode('ascii') + b'\n')
            self._proc.stdin.flush()
            if self._ack(3) != len(block):
                raise serial.SerialException('WSL 串口写入不完整')
            sent += len(block)
        return sent

    @property
    def in_waiting(self):
        return len(self._pending)

    def read(self, size=1):
        if not self._pending:
            try:
                self._pending = self._rx.get(timeout=0.1)
            except queue.Empty:
                return b''
            if self._pending is None:
                raise serial.SerialException(self._error)
        data, self._pending = self._pending[:size], self._pending[size:]
        return data

    def read_chunk(self):
        try:
            data = self._rx.get(timeout=0.1)
        except queue.Empty:
            return b''
        if data is None:
            raise serial.SerialException(self._error)
        return data

    def close(self):
        try:
            self._proc.stdin.close()
        except OSError:
            pass
        try:
            self._proc.wait(timeout=1.5)
        except subprocess.TimeoutExpired:
            self._proc.kill()
            self._proc.wait()
        self._reader.join(timeout=1)
        self._proc.stdout.close()


if __name__ == '__main__':
    sys.exit(main())
