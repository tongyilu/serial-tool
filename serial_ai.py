#!/usr/bin/env python3
"""Account-local serial client and SSH stdio relay. Also runs on Python 3.4."""
import argparse
import binascii
import contextlib
import hmac
import hashlib
import re
import json
import os
import select
import socket
import stat
import sys
import time

if os.name == 'nt':
    import msvcrt
    import secrets
else:
    import fcntl


MAX_LINE = 160 * 1024
MAX_WRITE = 4096
EOL = {'none': b'', 'cr': b'\r', 'lf': b'\n', 'crlf': b'\r\n'}


def socket_path():
    if os.name == 'nt':
        return os.path.join(os.environ['LOCALAPPDATA'], 'SerialTool', 'ipc.json')
    return os.path.expanduser('~/.cache/serial-ai/port.sock')


def port_key(port):
    if not isinstance(port, str) or not port.strip():
        raise ValueError('需要串口名称')
    port = port.strip()
    if re.fullmatch(r'COM[0-9]+', port, re.I):
        port = port.upper()
    # The same short ID is safe as a filename and as an SSH argument.
    return hashlib.sha256(port.encode('utf-8')).hexdigest()[:24]


def interface_path(key):
    path = socket_path()
    if key is None:  # Older, single-port relay
        return path
    if not re.fullmatch('[a-f0-9]{24}', key):
        raise ValueError('共享接口编号无效')
    root, ext = os.path.splitext(path)
    return root + '-' + key + ext


def interfaces():
    base = socket_path()
    folder, name = os.path.split(base)
    root, ext = os.path.splitext(name)
    try:
        entries = os.listdir(folder)
    except FileNotFoundError:
        return
    for item in sorted(entries):
        if item == name or re.fullmatch(re.escape(root) + '-[0-9a-f]{24}' + re.escape(ext), item):
            yield os.path.join(folder, item)


def encode(obj):
    return json.dumps(obj, ensure_ascii=True, separators=(',', ':')).encode('ascii') + b'\n'


def decode(stream):
    line = stream.readline(MAX_LINE)
    if not line.endswith(b'\n'):
        raise IOError('共享连接已关闭或数据不完整')
    obj = json.loads(line.decode('ascii'))
    if not isinstance(obj, dict):
        raise ValueError('请求格式错误')
    return obj


@contextlib.contextmanager
def endpoint(key=None):
    if os.name == 'nt':
        with windows_endpoint(key) as pair:
            yield pair
    else:
        with unix_endpoint(key) as server:
            yield server, None


@contextlib.contextmanager
def windows_endpoint(key=None):
    path = interface_path(key)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + '.lock', 'a+b') as lock, socket.socket() as server:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise IOError('该端口已共享，请检查是否重复连接同一端口')
        server.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        server.bind(('127.0.0.1', 0))
        server.listen(16)
        secret = secrets.token_hex(32)
        with open(path + '.tmp', 'wb') as state:
            state.write(encode(dict(port=server.getsockname()[1], secret=secret)))
        os.replace(path + '.tmp', path)
        try:
            yield server, secret
        finally:
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass


@contextlib.contextmanager
def unix_endpoint(key=None):
    path = interface_path(key)
    folder = os.path.dirname(path)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    info = os.lstat(folder)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise IOError('共享目录必须由当前用户私有 (0700): ' + folder)
    with open(path + '.lock', 'a') as lock, socket.socket(socket.AF_UNIX) as server:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise IOError('该端口已共享，请检查是否重复连接同一端口')
        if os.path.lexists(path):
            if not stat.S_ISSOCK(os.lstat(path).st_mode):
                raise IOError('接口路径已被文件占用')
            os.unlink(path)
        server.bind(path)
        try:
            os.chmod(path, 0o600)
            server.listen(16)
            yield server
        finally:
            if os.path.exists(path):
                os.unlink(path)


def serve(server, handle, stopped=lambda: False, parent=None, secret=None):
    readers = [server] if parent is None else [server, parent]
    while not stopped():
        ready = select.select(readers, [], [], 0.2)[0]
        if parent in ready:
            return
        if server not in ready:
            continue
        with server.accept()[0] as client:
            client.settimeout(2)
            try:
                with client.makefile('rb') as stream:
                    req = decode(stream)
                if secret and not hmac.compare_digest(secret, req.pop('secret', '')):
                    continue
                reply = handle(req)
            except (ValueError, OSError, TypeError) as exc:
                reply = {'error': str(exc)}
            try:
                client.sendall(encode(reply))
            except OSError:
                pass


def relay(key=None):
    incoming, outgoing = sys.stdin.buffer, sys.stdout.buffer

    def forward(req):
        outgoing.write(encode(req))
        outgoing.flush()
        return decode(incoming)

    with unix_endpoint(key) as server:
        outgoing.write(encode({'ready': True}))
        outgoing.flush()
        serve(server, forward, parent=incoming)


def exchange(path, **params):
    with socket.socket(socket.AF_INET if os.name == 'nt' else socket.AF_UNIX) as conn:
        conn.settimeout(6)
        try:
            if os.name == 'nt':
                with open(path, 'rb') as state:
                    details = decode(state)
                params['secret'] = details['secret']
                conn.connect(('127.0.0.1', details['port']))
            else:
                conn.connect(path)
        except (FileNotFoundError, ConnectionRefusedError):
            raise IOError('未连接。请在串口助手打开端口并勾选对应的 AI 共享。')
        conn.sendall(encode(params))
        with conn.makefile('rb') as stream:
            reply = decode(stream)
    if 'error' in reply:
        raise IOError(reply['error'])
    return reply


def active_ports():
    # A crashed owner can leave a stale socket or JSON file. Never unlink a
    # peer's files here; only the owner holding its port lock can replace them.
    active = []
    for path in interfaces():
        try:
            state = exchange(path, op='status')
            key = port_key(state['port'])
            if path in (socket_path(), interface_path(key)) and state['session']:
                active.append((path, state))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return sorted(active, key=lambda row: row[1]['port'])


def request(port=None, **params):
    if params.get('op') == 'send' and not params.get('session'):
        raise IOError('发送前请先取得该端口的会话')
    if port is not None:
        key = port_key(port)
        path = interface_path(key)
        if os.path.exists(path):
            return exchange(path, **params)
        # Old assistants can stay open while upgrading. Verify the actual
        # port and pin the legacy session before reading or writing.
        if os.path.exists(socket_path()):
            path = socket_path()
            state = exchange(path, op='status')
            if port_key(state['port']) == key:
                if params.get('op') == 'status':
                    return state
                params.setdefault('session', state['session'])
                return exchange(path, **params)
        raise IOError('端口未共享: ' + port)
    rows = active_ports()
    if not rows:
        raise IOError('未连接。请在串口助手打开端口并勾选对应的 AI 共享。')
    if len(rows) != 1:
        raise IOError('多个端口已共享，请用 --port 指定端口 (' +
                      ', '.join(s['port'] for _, s in rows) + ')')
    path, state = rows[0]
    if params.get('op') == 'status':
        return state
    params.setdefault('session', state['session'])
    return exchange(path, **params)


def output(data, as_hex):
    if as_hex:
        print(' '.join('%02X' % byte for byte in data), flush=True)
    else:
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()


def follow(reply, seconds, as_hex, port):
    deadline = time.monotonic() + seconds if seconds else None
    session, cursor = reply['session'], reply['cursor']
    while deadline is None or time.monotonic() < deadline:
        result = request(port=port, op='read', session=session, cursor=cursor)
        if result['lost']:
            print('缓冲区已覆盖 %d 字节' % result['lost'], file=sys.stderr)
        if result['data']:
            output(bytes.fromhex(result['data']), as_hex)
        else:
            time.sleep(0.15)
        cursor = result['cursor']


def terminal(port):
    import termios
    import tty
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise IOError('需要交互终端，SSH 连接请用 ssh -t')
    status = request(port=port, op='status')
    port = status['port']
    session, cursor = status['session'], status['cursor']
    print('串口 %s @ %s，按 Ctrl+] 退出。%s' %
          (status['port'], status['baud'], '允许发送' if status['writable'] else '当前只读'), flush=True)
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        while True:
            result = request(port=port, op='read', session=session, cursor=cursor)
            if result['lost']:
                sys.stderr.write('\r\n[缓冲区覆盖 %d 字节]\r\n' % result['lost'])
            if result['data']:
                output(bytes.fromhex(result['data']), False)
            cursor = result['cursor']
            if not select.select([fd], [], [], 0 if result['data'] else 0.06)[0]:
                continue
            data = os.read(fd, MAX_WRITE)
            if not data or b'\x1d' in data:
                return
            request(port=port, op='send', session=session, data=binascii.hexlify(data).decode())
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
        print()


def main():
    parser = argparse.ArgumentParser(description='共享本地串口助手正在使用的串口')
    parser.add_argument('--port', help='指定 COM3、COM8 或 /dev/ttyUSB0 等端口')
    actions = parser.add_subparsers(dest='action')
    actions.add_parser('list', help='列出当前账号的所有共享串口')
    actions.add_parser('status', help='查看端口、权限和本次共享的接收字节数')
    if os.name != 'nt':
        actions.add_parser('terminal', help='交互式串口终端，按 Ctrl+] 退出')
    read = actions.add_parser('read', help='读取最近的接收数据，不消耗其他客户端的数据')
    read.add_argument('--bytes', type=int, default=4096, metavar='N')
    read.add_argument('--hex', action='store_true')
    watch = actions.add_parser('follow', help='从现在开始持续读取，Ctrl+C 退出')
    watch.add_argument('--seconds', type=float, default=0)
    watch.add_argument('--hex', action='store_true')
    send = actions.add_parser('send', help='发送一次，可在发送后持续读取回显')
    send.add_argument('data')
    send.add_argument('--hex', action='store_true', help='按十六进制原样发送，默认不追加行尾')
    send.add_argument('--eol', choices=sorted(EOL), help='文本默认 crlf')
    send.add_argument('--encoding', choices=['utf-8', 'gbk', 'latin-1'], default='utf-8')
    send.add_argument('--wait', type=float, default=0, help='发送后继续读取的秒数')
    send.add_argument('--rx-hex', action='store_true', help='用十六进制显示回显')
    for name, sub in actions.choices.items():
        if name != 'list':
            sub.add_argument('--port', default=argparse.SUPPRESS, help='多端口时必填')
    args = parser.parse_args()
    port = args.port
    if args.action == 'list':
        print(json.dumps([state for _, state in active_ports()], sort_keys=True))
        return
    if not args.action:
        parser.error('请选择子命令，用 --help 查看用法')
    if args.action == 'terminal':
        return terminal(port)
    if args.action == 'read':
        if not 1 <= args.bytes <= 65536:
            parser.error('--bytes 范围 1 至 65536')
        return output(bytes.fromhex(request(port=port, op='read', tail=args.bytes)['data']), args.hex)
    if args.action == 'status':
        print(json.dumps(request(port=port, op='status'), sort_keys=True))
    elif args.action == 'follow':
        if not 0 <= args.seconds < float('inf'):
            parser.error('--seconds 必须为非负数')
        status = request(port=port, op='status')
        follow(status, args.seconds, args.hex, status['port'])
    else:
        if not 0 <= args.wait < float('inf'):
            parser.error('--wait 必须为非负数')
        data = bytes.fromhex(args.data) if args.hex else args.data.encode(args.encoding)
        data += EOL[args.eol or ('none' if args.hex else 'crlf')]
        if not 1 <= len(data) <= MAX_WRITE:
            parser.error('单次发送范围 1 至 4096 字节，含行尾')
        status = request(port=port, op='status')
        reply = request(port=status['port'], op='send', session=status['session'], data=binascii.hexlify(data).decode())
        print('TX %d bytes' % reply['sent'], file=sys.stderr)
        if args.wait:
            follow(reply, args.wait, args.rx_hex, status['port'])


if __name__ == '__main__':
    try:
        if sys.argv[1:2] == ['_relay'] and len(sys.argv) in (2, 3):
            relay(sys.argv[2] if len(sys.argv) == 3 else None)
        else:
            main()
    except KeyboardInterrupt:
        sys.exit(130)
    except (OSError, ValueError) as error:
        print('serial-ai: ' + str(error), file=sys.stderr)
        sys.exit(1)
