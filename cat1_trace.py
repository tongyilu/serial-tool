"""Passive UART identification and streaming 8850 DIAG trace decoding."""
import json
import os
from pathlib import Path
import re
import struct
import time

CAT_BAUD = 2000000
DVR_BAUD = 115200
CAT = 'CAT1'
DVR = 'DVR'
AUTO = '自动'
SPEC = re.compile(r'%([-+ #0]*)(\d{0,4}|\*)(?:\.(\d{0,4}|\*))?(hh|ll|h|l|z|t|j)?([diuoxXpcsfFeEgG%])')
PROMPT = re.compile(rb'(?:^|[\r\n])[ \t]*(?:fh-linux|root@[^ \r\n]{1,80}|/[\w./-]* *|[\w.-]+:[~\w/.-]*)[#$][ \t]*(?=[\r\n]|$)')
DVR_LOG = re.compile(rb'(?:^|[\r\n])(?:\[WM\]tick\s+hb\s+dt=\d+ms|\[\s*\d+\.\d+\]\s+mmc host \d+\s+(?:send|read|write)\b)')
CONTROL = re.compile(r'[\x00-\x1f\x7f-\x9f]+')


def load_db():
    paths = [Path(__file__).with_name('trace_server.yaml')]
    if os.environ.get('SERIAL_TRACE_DB'):
        paths.insert(0, Path(os.environ['SERIAL_TRACE_DB']))
    result = {}
    for path in paths:
        try:
            with path.open(encoding='utf-8', errors='replace') as file:
                for line in file:
                    if line.startswith('0x') and line[10:11] == ':':
                        try:
                            fmt = json.loads(line[11:])
                            if isinstance(fmt, str):
                                result[int(line[:10], 16)] = fmt
                        except ValueError:
                            continue
            if result:
                break
        except OSError:
            continue
    return result


def text(raw):
    try:
        return raw.decode('utf-8')
    except UnicodeError:
        return raw.decode('gb18030', 'backslashreplace')


def cstring(data, offset):
    end = data.index(b'\0', offset)
    return text(data[offset:end]), (end + 4) & ~3


def expand(fmt, packet, offset):
    """Read aligned OSI arguments. Never execute a device-provided format string."""
    def arg(match):
        nonlocal offset
        flags, width, precision, length, kind = match.groups()
        if kind == '%':
            return '%'
        if kind == 's':
            if '*' in (width, precision):
                size = struct.unpack_from('<H', packet, offset + 4)[0]
                end = offset + 6 + size
                if end > len(packet):
                    raise ValueError('short dump')
                value = packet[offset + 6:end]
                offset = (end + 3) & ~3
                return text(value) if value.isascii() else value[:64].hex(' ')
            value, offset = cstring(packet, offset)
            return value
        floating = kind in 'fFeEgG'
        layout = 'd' if floating else ('Q' if length == 'll' else 'I')
        value = struct.unpack_from('<' + layout, packet, offset)[0]
        offset += struct.calcsize('<' + layout)
        if kind == 'p':
            return f'0x{value:08x}'
        if kind == 'c':
            if width == '4':
                return value.to_bytes(4, 'little').decode('ascii', 'backslashreplace')
            return chr(value & 255)
        if not floating:
            bits = {'hh': 8, 'h': 16, 'll': 64}.get(length, 32)
            value &= (1 << bits) - 1
            if kind in 'di' and value >= 1 << (bits - 1):
                value -= 1 << bits
        width = min(int(width or 0), 64)
        prec = '' if precision is None else '.' + str(min(int(precision or 0), 16))
        return ('%' + flags[:5] + str(width) + prec + kind) % value

    result = SPEC.sub(arg, fmt)
    if offset != len(packet):
        raise ValueError('argument length mismatch')
    return result


def unframe(chunk):
    raw = chunk.replace(b'\x7d\x5e', b'~').replace(b'\x7d\x5d', b'}')
    if len(raw) < 12 or len(raw) > 65535 or raw[6:8] != b'\x98\x00':
        return None
    if int.from_bytes(raw[4:6], 'little') != len(raw):
        return None
    if int.from_bytes(raw[10:12], 'little') != len(raw) - 8:
        return None
    return raw


class TraceDecoder:
    def __init__(self, db):
        self.db = db
        self.partial = None
        self.frames = self.bad = self.unknown = self.mismatch = self.other = 0

    def render(self, packet):
        if packet[8:10] != b'\x98\x91' or len(packet) < 24:
            self.other += 1
            return ''
        tick, tag = struct.unpack_from('<II', packet, 12)
        module = ''.join(chr((tag >> shift) & 127) for shift in (0, 7, 14, 21)).strip()
        level = '?EWIDV??'[(tag >> 28) & 7]
        prefix = f'[{tick:>9}ms] {module or "APP"}/{level} '
        trace_id = None
        try:
            if tag & 0x80000000:
                trace_id = struct.unpack_from('<I', packet, 20)[0]
                fmt = self.db.get(trace_id)
                offset = 24
                if fmt is None:
                    self.unknown += 1
                    return prefix + f'[未匹配 ID 0x{trace_id:08X}]'
            else:
                fmt, offset = cstring(packet, 20)
            result = expand(fmt, packet, offset)
        except (ValueError, TypeError, OverflowError, struct.error):
            self.mismatch += 1
            result = (f'[参数不匹配 ID 0x{trace_id:08X}]' if trace_id is not None
                      else '[参数不匹配] ' + text(packet[20:].split(b'\0', 1)[0][:160]))
        return CONTROL.sub(' ', prefix + result).strip()[:2048]

    def feed(self, data):
        frames = data.split(b'~')
        if self.partial is not None:
            frames[0] = self.partial + frames[0]
        else:
            frames.pop(0)
        self.partial = frames.pop() if frames else None
        if self.partial and len(self.partial) > 131072:
            self.partial = None
            self.bad += 1
        lines = []
        for part in frames:
            if not part:
                continue
            packet = unframe(part)
            if packet is None:
                self.bad += 1
                continue
            self.frames += 1
            line = self.render(packet)
            if line:
                lines.append(line)
        return lines


class Detector:
    """Use only received bytes. Silence is never permission to write."""
    def __init__(self, baud, now=None):
        self.baud = baud
        self.since = time.monotonic() if now is None else now
        self.buf = bytearray()
        self.tries = 0
        self.received = 0
        self.waiting = False
        self.plain = True

    def sample(self, data, now=None):
        now = time.monotonic() if now is None else now
        self.received += len(data)
        if data and not self.buf and self.baud == DVR_BAUD:
            self.since = now
        self.buf.extend(data)
        if len(self.buf) > 65536:
            del self.buf[:-65536]
        if self.baud == CAT_BAUD:
            if b'~' in data:
                count = 0
                for part in self.buf.split(b'~')[1:-1]:
                    if part and (frame := unframe(part)) and frame[8:10] in (b'\x98\x91', b'\x96\x91'):
                        count += 1
                        if count >= 2:
                            return CAT
        elif data and len(self.buf) >= 3:
            clean = re.sub(rb'\x1b\[[0-9;?]*[a-zA-Z]', b'', bytes(self.buf[-4096:]))
            readable = sum(b in (9, 10, 13) or 32 <= b < 127 for b in clean)
            if clean and readable >= len(clean) * .94 and b'\0' not in clean:
                if PROMPT.search(clean) or DVR_LOG.search(clean) or (len(clean) >= 96 and clean.count(b'\n') >= 2):
                    return DVR
        if self.baud == DVR_BAUD:
            if data and self.plain:
                self.plain = all(b in (9, 10, 13, 27) or 32 <= b < 127 for b in data)
            if self.plain:
                self.waiting = now - self.since >= 2
                return None
        self.waiting = False
        delay = .4 if self.baud == CAT_BAUD and not self.buf else 1.5
        if now - self.since >= (delay if self.tries < 5 else 6):
            self.tries += 1
            self.baud = DVR_BAUD if self.baud == CAT_BAUD else CAT_BAUD
            self.buf.clear()
            self.plain = True
            self.since = now
            return self.baud
        return None
