# Linux counterpart of helper.ps1: same state.txt / cmd.txt files, but Spotify is
# read and controlled over MPRIS (D-Bus). Python 3 standard library only, because
# the Steam runtime that Proton games run in has python3 but no D-Bus tools.
import argparse
import os
import re
import socket
import struct
import time
from urllib.parse import unquote_to_bytes

MPRIS = 'org.mpris.MediaPlayer2.'
MPRIS_PATH = '/org/mpris/MediaPlayer2'
PLAYER_IFACE = MPRIS + 'Player'
COMMANDS = {'next': 'Next', 'prev': 'Previous', 'toggle': 'PlayPause'}


class CallError(Exception):
    """The other side answered with a D-Bus error (the connection is fine)."""


class Reader:
    """Decodes D-Bus values from one message."""
    ALIGN = {'y': 1, 'g': 1, 'v': 1, 'n': 2, 'q': 2, 'b': 4, 'i': 4, 'u': 4, 'h': 4,
             's': 4, 'o': 4, 'a': 4, 'x': 8, 't': 8, 'd': 8, '(': 8, '{': 8}
    FIXED = {'y': 'B', 'n': 'h', 'q': 'H', 'b': 'I', 'i': 'i', 'u': 'I', 'h': 'I',
             'x': 'q', 't': 'Q', 'd': 'd'}

    def __init__(self, data, endian):
        self.data, self.endian, self.at = data, endian, 0

    def align(self, n):
        self.at = (self.at + n - 1) // n * n

    def fixed(self, code):
        fmt = self.endian + self.FIXED[code]
        self.align(self.ALIGN[code])
        value, = struct.unpack_from(fmt, self.data, self.at)
        self.at += struct.calcsize(fmt)
        return value

    def text(self, length):
        raw = self.data[self.at:self.at + length]
        self.at += length + 1
        return raw.decode('utf-8', 'replace')

    @staticmethod
    def split(sig):
        """Split a signature into its first complete type and the rest."""
        if sig[0] == 'a':
            first, _ = Reader.split(sig[1:])
            return 'a' + first, sig[1 + len(first):]
        if sig[0] not in '({':
            return sig[0], sig[1:]
        depth = 0
        for i, c in enumerate(sig):
            depth += (c in '({') - (c in ')}')
            if depth == 0:
                return sig[:i + 1], sig[i + 1:]
        raise ValueError('bad signature')

    def many(self, sig):
        values = []
        while sig:
            first, sig = self.split(sig)
            values.append(self.value(first))
        return values

    def value(self, sig):
        code = sig[0]
        if code in self.FIXED:
            return self.fixed(code)
        if code in 'so':
            return self.text(self.fixed('u'))
        if code == 'g':
            return self.text(self.fixed('y'))
        if code == 'v':
            return self.value(self.value('g'))
        if code == 'a':
            size = self.fixed('u')
            self.align(self.ALIGN[sig[1]])
            end, items = self.at + size, []
            while self.at < end:
                items.append(self.value(sig[1:]))
            return dict(items) if sig[1] == '{' else items
        self.align(8)
        return self.many(sig[1:-1])


class Bus:
    """Minimal D-Bus session bus client: method calls with string arguments."""

    def __init__(self):
        self.serial = 0
        self.sock = self.connect()
        try:
            self.sock.sendall(b'\0AUTH EXTERNAL ' + str(os.getuid()).encode().hex().encode() + b'\r\n')
            line = b''
            while not line.endswith(b'\r\n'):
                line += self.receive(1)
            if not line.startswith(b'OK '):
                raise OSError('D-Bus login refused')
            self.sock.sendall(b'BEGIN\r\n')
            self.dbus('Hello')
        except Exception:
            self.close()
            raise

    @staticmethod
    def connect():
        addresses = os.environ.get('DBUS_SESSION_BUS_ADDRESS', '').split(';')
        runtime = os.environ.get('XDG_RUNTIME_DIR') or '/run/user/%d' % os.getuid()
        addresses.append('unix:path=%s/bus' % runtime)
        for address in addresses:
            kind, _, rest = address.partition(':')
            opts = dict(o.split('=', 1) for o in rest.split(',') if '=' in o)
            if kind != 'unix':
                continue
            if 'path' in opts:
                target = unquote_to_bytes(opts['path'])
            elif 'abstract' in opts:
                target = b'\0' + unquote_to_bytes(opts['abstract'])
            else:
                continue
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(2)
            try:
                sock.connect(target)
                return sock
            except OSError:
                sock.close()
        raise OSError('no D-Bus session bus')

    def close(self):
        self.sock.close()

    def receive(self, count):
        data = b''
        while len(data) < count:
            chunk = self.sock.recv(count - len(data))
            if not chunk:
                raise OSError('D-Bus connection closed')
            data += chunk
        return data

    def dbus(self, member, *args):
        return self.call('org.freedesktop.DBus', '/org/freedesktop/DBus',
                         'org.freedesktop.DBus', member, *args)

    def call(self, dest, path, iface, member, *args):
        def string(s):
            raw = s.encode()
            return struct.pack('<I', len(raw)) + raw + b'\0'

        def pad(data, n):
            return data + b'\0' * (-len(data) % n)

        self.serial += 1
        body = b''
        for arg in args:
            body = pad(body, 4) + string(arg)
        fields = b''
        for code, sig, value in ((1, b'o', path), (2, b's', iface), (3, b's', member), (6, b's', dest)):
            fields = pad(fields, 8) + bytes((code, 1)) + sig + b'\0' + string(value)
        if args:
            fields = pad(fields, 8) + bytes((8, 1)) + b'g\0' + bytes((len(args),)) + b's' * len(args) + b'\0'
        # Method call, flag 2 = do not start the destination if it is not running
        head = struct.pack('<cBBBIII', b'l', 1, 2, 1, len(body), self.serial, len(fields))
        self.sock.sendall(pad(head + fields, 8) + body)

        while True:
            kind, header, body, endian = self.message()
            if header.get(5) == self.serial:
                break
        values = Reader(body, endian).many(header.get(8, ''))
        if kind == 3:
            raise CallError(header.get(4), *values)
        return values

    def message(self):
        start = self.receive(16)
        endian = '<' if start[:1] == b'l' else '>'
        body_len, _, fields_len = struct.unpack(endian + 'III', start[4:])
        rest = self.receive((fields_len + 7) // 8 * 8 + body_len)
        header = Reader(start + rest, endian)
        header.at = 12
        fields = dict(header.value('a(yv)'))
        return start[1], fields, rest[len(rest) - body_len:], endian


class Spotify:
    def __init__(self):
        self.bus = None
        self.name = None
        self.retry_at = 0

    def request(self, iface, member, *args):
        """Call Spotify. Returns None when it (or the bus) is not there."""
        try:
            if not self.bus:
                if time.monotonic() < self.retry_at:
                    return None
                self.bus = Bus()
            if not self.name:
                names = [n for n in self.bus.dbus('ListNames')[0]
                         if n.startswith(MPRIS) and 'spotify' in n.lower()]
                if not names:
                    return None
                self.name = min(names, key=len)
            return self.bus.call(self.name, MPRIS_PATH, iface, member, *args)
        except CallError:
            self.name = None
        except (OSError, ValueError, LookupError, struct.error):
            if self.bus:
                self.bus.close()
            self.bus = self.name = None
            self.retry_at = time.monotonic() + 2
        return None

    def command(self, cmd):
        if cmd in COMMANDS:
            self.request(PLAYER_IFACE, COMMANDS[cmd])

    def state(self):
        state = {'status': 'none', 'app': '', 'title': '', 'artist': '', 'pos': 0, 'dur': 0}
        reply = self.request('org.freedesktop.DBus.Properties', 'GetAll', PLAYER_IFACE)
        if not reply:
            return state
        meta = reply[0].get('Metadata') or {}
        artist = meta.get('xesam:artist') or ''
        state['status'] = 'playing' if reply[0].get('PlaybackStatus') == 'Playing' else 'paused'
        state['app'] = self.name
        state['title'] = meta.get('xesam:title') or ''
        state['artist'] = ', '.join(artist) if isinstance(artist, list) else artist
        state['dur'] = max(0, (meta.get('mpris:length') or 0) / 1e6)
        state['pos'] = max(0, (reply[0].get('Position') or 0) / 1e6)
        if state['dur']:
            state['pos'] = min(state['pos'], state['dur'])
        return state


def start_time(pid):
    """Start time of a running process, None if it is gone. Guards against reused PIDs."""
    try:
        with open('/proc/%d/stat' % pid, 'rb') as f:
            fields = f.read().rpartition(b')')[2].split()
    except OSError:
        return None
    return None if fields[0] in (b'Z', b'X') else int(fields[19])


def find_game(exe):
    """Wine PIDs mean nothing to Linux, so find the newest process with the game's name."""
    want = os.fsencode(exe)[:15].lower()
    found = []
    for entry in os.listdir('/proc'):
        if entry.isdigit():
            try:
                with open('/proc/%s/comm' % entry, 'rb') as f:
                    name = f.read().rstrip(b'\n').lower()
            except OSError:
                continue
            started = start_time(int(entry)) if name == want else None
            if started is not None:
                found.append((started, int(entry)))
    return max(found)[1] if found else None


def take_command(path):
    try:
        with open(path, encoding='utf-8', errors='replace') as f:
            cmd = f.read().strip()
        if cmd:  # empty: the game is still writing it, look again next time
            os.remove(path)
        return cmd
    except OSError:
        return ''


def write_state(directory, state):
    lines = ['ts=%d' % time.time()]
    for key, value in state.items():
        if isinstance(value, str):
            value = re.sub(r'[\r\n=]', ' ', value).strip()
        else:
            value = round(value, 1)
        lines.append('%s=%s' % (key, value))
    tmp = os.path.join(directory, 'state.tmp')
    with open(tmp, 'w', encoding='utf-8', errors='replace', newline='\n') as f:
        f.write('\n'.join(lines) + '\n')
    os.replace(tmp, os.path.join(directory, 'state.txt'))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--dir', required=True)
    game = parser.add_mutually_exclusive_group(required=True)
    game.add_argument('--pid', type=int, help='Linux PID of the game')
    game.add_argument('--exe', help='file name of the game when it runs in Wine/Proton')
    args = parser.parse_args()

    pid = args.pid or find_game(args.exe)
    started = pid and start_time(pid)
    if not started:
        raise SystemExit('game process not found')

    cmd_file = os.path.join(args.dir, 'cmd.txt')
    spotify = Spotify()
    while start_time(pid) == started:
        spotify.command(take_command(cmd_file))
        try:
            write_state(args.dir, spotify.state())
        except OSError:
            pass
        time.sleep(0.25)


if __name__ == '__main__':
    main()
