"""Bounded upstream retrieval with HTTP/1.1 keep-alive pooling and HLS URI rewriting."""
from collections import OrderedDict
import http.client
import io
import ssl
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from .constants import BLOCKED_HOSTS, BOM, USER_AGENT, UPSTREAM_TIMEOUT, URI_ATTR


def is_blocked_url(url):
    return (urlsplit(url).hostname or '').lower() in BLOCKED_HOSTS


READ_CHUNK = 65536
_REDIRECT_CODES = (301, 302, 303, 307, 308)
_POOL_MAX_IDLE = 64
_POOL_IDLE_TTL = 30.0
_MAX_REDIRECTS = 5


def read_capped(handle, limit):
    """Read at most ``limit`` bytes in small chunks.

    ``HTTPResponse.read(n)`` on Python 3.6 allocates ``bytearray(n)`` up
    front, so asking for the 64 MB segment cap reserved 64 MB per request
    even for a 5 MB segment. Reading in 64 KB chunks keeps memory
    proportional to the bytes actually received.
    """
    parts = []
    total = 0
    while total < limit:
        chunk = handle.read(min(READ_CHUNK, limit - total))
        if not chunk:
            break
        parts.append(chunk)
        total += len(chunk)
    return b''.join(parts)


class NotHls(Exception):
    """The upstream answered with content that is not an HLS playlist."""


def _ssl_context():
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


class _ConnectionPool:
    """Thread-safe HTTP/HTTPS keep-alive connection pool using stdlib http.client."""

    def __init__(self, max_idle=_POOL_MAX_IDLE, idle_ttl=_POOL_IDLE_TTL):
        self._lock = threading.Lock()
        self._idle = OrderedDict()  # (scheme, host, port) -> list of (last_used, conn)
        self._max_idle = max_idle
        self._idle_ttl = idle_ttl
        self._total = 0

    def _key(self, parts):
        scheme = parts.scheme.lower()
        host = parts.hostname
        port = parts.port or (443 if scheme == 'https' else 80)
        return (scheme, host, port)

    def acquire(self, parts):
        key = self._key(parts)
        now = time.monotonic()
        with self._lock:
            bucket = self._idle.get(key)
            while bucket:
                last_used, conn = bucket.pop()
                self._total -= 1
                if now - last_used <= self._idle_ttl and conn.sock is not None:
                    if not bucket:
                        self._idle.pop(key, None)
                    return key, conn, True
                try:
                    conn.close()
                except Exception:
                    pass
            if bucket is not None and not bucket:
                self._idle.pop(key, None)
        scheme, host, port = key
        if scheme == 'https':
            conn = http.client.HTTPSConnection(host, port, timeout=UPSTREAM_TIMEOUT,
                                               context=_ssl_context())
        else:
            conn = http.client.HTTPConnection(host, port, timeout=UPSTREAM_TIMEOUT)
        return key, conn, False

    def release(self, key, conn):
        if conn.sock is None:
            try:
                conn.close()
            except Exception:
                pass
            return
        now = time.monotonic()
        evicted = []
        with self._lock:
            bucket = self._idle.get(key)
            if bucket is None:
                bucket = []
            self._idle[key] = bucket
            self._idle.move_to_end(key)
            bucket.append((now, conn))
            self._total += 1
            while self._total > self._max_idle and self._idle:
                oldest_key, oldest_bucket = next(iter(self._idle.items()))
                old_conn = oldest_bucket.pop(0)[1]
                self._total -= 1
                if not oldest_bucket:
                    self._idle.pop(oldest_key, None)
                evicted.append(old_conn)
        for old_conn in evicted:
            try:
                old_conn.close()
            except Exception:
                pass


_POOL = _ConnectionPool()


def _request_headers(headers, range_header=None):
    request_headers = {
        'User-Agent': headers.get('user_agent') or USER_AGENT,
        'Accept': '*/*',
        'Connection': 'keep-alive',
    }
    if headers.get('referer'):
        request_headers['Referer'] = headers['referer']
    if range_header:
        request_headers['Range'] = range_header
    return request_headers


class _StreamHandle:
    """Wraps an http.client response so clean EOF returns its connection to the pool."""

    def __init__(self, key, conn, resp, final_url):
        self._key = key
        self._conn = conn
        self._resp = resp
        self._final_url = final_url
        self._done = False
        self._eof = False

    @property
    def headers(self):
        return self._resp.headers

    def getcode(self):
        return self._resp.status

    def geturl(self):
        return self._final_url

    def read(self, n=-1):
        chunk = self._resp.read(n)
        if not chunk:
            self._eof = True
        return chunk

    def finish(self, drained=False):
        if self._done:
            return
        self._done = True
        if drained or self._eof:
            conn_hdr = (self._resp.getheader('Connection') or '').lower()
            if 'close' not in conn_hdr and not getattr(self._resp, 'will_close', True):
                _POOL.release(self._key, self._conn)
                return
        try:
            self._conn.close()
        except Exception:
            pass

    def close(self):
        self.finish(drained=False)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.finish(drained=(exc_type is None and self._eof))


def open_upstream(url, headers, range_header=None):
    """Open an upstream URL over the keep-alive pool, following redirects."""
    req_headers = _request_headers(headers, range_header)
    current = url
    for _ in range(_MAX_REDIRECTS + 1):
        parts = urlsplit(current)
        if parts.scheme.lower() not in ('http', 'https') or not parts.hostname:
            raise ValueError('unsupported_scheme')
        if is_blocked_url(current):
            raise ValueError('blocked_url')
        target = parts.path or '/'
        if parts.query:
            target += '?' + parts.query
        resp = None
        key = None
        conn = None
        for attempt in range(2):
            key, conn, reused = _POOL.acquire(parts)
            try:
                conn.request('GET', target, headers=req_headers)
                resp = conn.getresponse()
                break
            except (http.client.HTTPException, OSError, ssl.SSLError):
                try:
                    conn.close()
                except Exception:
                    pass
                if not reused or attempt == 1:
                    raise
        if resp.status in _REDIRECT_CODES:
            location = resp.getheader('Location')
            try:
                resp.read(65536)
            except Exception:
                pass
            if not location:
                try:
                    conn.close()
                except Exception:
                    pass
                raise HTTPError(current, resp.status, resp.reason, resp.headers, io.BytesIO(b''))
            conn_hdr = (resp.getheader('Connection') or '').lower()
            if 'close' not in conn_hdr and not getattr(resp, 'will_close', True):
                _POOL.release(key, conn)
            else:
                try:
                    conn.close()
                except Exception:
                    pass
            current = urljoin(current, location)
            continue
        if resp.status >= 400:
            try:
                conn.close()
            except Exception:
                pass
            raise HTTPError(current, resp.status, resp.reason, resp.headers, io.BytesIO(b''))
        return _StreamHandle(key, conn, resp, current)
    raise URLError('too_many_redirects')


def fetch_upstream(url, headers, max_bytes, range_header=None, require_playlist=False):
    with open_upstream(url, headers, range_header) as handle:
        # Playlist requests sniff the first block and abort immediately on
        # non-HLS content (e.g. endless FLV live streams), instead of
        # buffering the whole segment-size cap into memory.
        if require_playlist:
            data = read_capped(handle, 65537)
            probe = data[3:] if data[:3] == BOM else data
            if probe.lstrip(b'\r\n \t')[:7] != b'#EXTM3U':
                raise NotHls('not_hls')
            if len(data) == 65537:
                data += read_capped(handle, max(0, max_bytes + 1 - len(data)))
        else:
            data = read_capped(handle, max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError('upstream object too large')
        # If read_capped hit EOF naturally (len < limit), finish() returns conn to pool.
        if not handle._eof:
            tail = handle.read(1)
            if tail:
                if len(data) + len(tail) > max_bytes:
                    raise ValueError('upstream object too large')
                data += tail
        return handle.getcode(), handle.headers, data, handle.geturl()


def rewrite_playlist(text, base_url, headers, register, url_template=None, meta=None):
    """Rewrite child URIs to local ids; ``meta`` (e.g. the channel) is attached
    to every registered child, plus ``dur`` for media segments, so later
    segment requests can be logged against their channel and play length."""
    if url_template is None:
        url_template = '/tv/stream/%d'

    def reg(url, dur=None):
        if meta is None:
            return register(url, headers)
        info = dict(meta)
        if dur is not None:
            info['dur'] = dur
        return register(url, headers, info)

    lines = []
    duration = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            lines.append(raw)
        elif line.startswith('#'):
            if line.startswith('#EXTINF:'):
                try:
                    duration = float(line[8:].split(',')[0])
                except ValueError:
                    duration = None

            def sub(match):
                return 'URI="%s"' % (url_template % reg(urljoin(base_url, match.group(1))))
            lines.append(URI_ATTR.sub(sub, raw))
        else:
            lines.append(url_template % reg(urljoin(base_url, line), duration))
            duration = None
    return '\n'.join(lines) + '\n'
