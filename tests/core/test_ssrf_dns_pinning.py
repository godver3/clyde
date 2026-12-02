"""The torrent-URL SSRF guard connects to the address it validated, so a
resolver that answers public first and private second can't redirect the fetch."""
from unittest import mock

import pytest
import database  # noqa: F401  (app import order)
import urllib3.util.connection as u3conn

PUBLIC, PRIVATE = '93.184.216.34', '10.0.0.5'


@pytest.fixture
def atd():
    pytest.importorskip('bencodepy')
    from routes.scraper_routes import add_to_debrid
    return add_to_debrid


def _rebinding_resolver(calls):
    """Public the first time it is asked, private every time after."""
    def resolve(host, port, **kw):
        calls.append(host)
        addr = PUBLIC if len(calls) == 1 else PRIVATE
        return [(2, 1, 6, '', (addr, port))]
    return resolve


def _record_connections(connected):
    def create_connection(address, *a, **kw):
        connected.append(address)
        raise OSError('stop here')   # nothing real to talk to
    return create_connection


def _fetch_and_collect(atd, url):
    calls, connected = [], []
    with mock.patch.object(atd, '_configured_scraper_hosts', return_value=set()), \
            mock.patch.object(atd.socket, 'getaddrinfo', _rebinding_resolver(calls)), \
            mock.patch.object(u3conn, 'create_connection', _record_connections(connected)):
        with pytest.raises(Exception):   # the fake connect fails; only the address matters
            atd._fetch_torrent_url(url)
    return calls, connected


def test_http_connects_to_the_validated_public_ip(atd):
    calls, connected = _fetch_and_collect(atd, 'http://rebind.example.com/x.torrent')
    assert calls == ['rebind.example.com']            # resolved once, not again by requests
    assert connected == [(PUBLIC, 80)]


def test_https_connects_to_the_validated_ip_with_original_sni(atd):
    wrapped = []

    def fake_wrap(*a, **kw):
        wrapped.append(kw.get('server_hostname'))
        raise OSError('stop here')

    sock = mock.MagicMock()
    connected = []

    def create_connection(address, *a, **kw):
        connected.append(address)
        return sock

    calls = []
    with mock.patch.object(atd, '_configured_scraper_hosts', return_value=set()), \
            mock.patch.object(atd.socket, 'getaddrinfo', _rebinding_resolver(calls)), \
            mock.patch.object(u3conn, 'create_connection', create_connection), \
            mock.patch('urllib3.connection.ssl_wrap_socket', fake_wrap):
        with pytest.raises(Exception):
            atd._fetch_torrent_url('https://rebind.example.com:8443/x.torrent')
    assert connected == [(PUBLIC, 8443)]
    assert wrapped == ['rebind.example.com']          # SNI / cert check use the hostname
    assert calls == ['rebind.example.com']


def test_host_header_keeps_the_original_hostname(atd):
    captured = []

    class Sock:
        def sendall(self, data):
            captured.append(data)
            raise OSError('stop here')

        def settimeout(self, *a): pass
        def setsockopt(self, *a): pass
        def close(self): pass

    with mock.patch.object(atd, '_configured_scraper_hosts', return_value=set()), \
            mock.patch.object(atd.socket, 'getaddrinfo', _rebinding_resolver([])), \
            mock.patch.object(u3conn, 'create_connection', lambda *a, **kw: Sock()):
        with pytest.raises(Exception):
            atd._fetch_torrent_url('http://rebind.example.com/x.torrent')
    assert b'Host: rebind.example.com' in b''.join(captured)


def test_falls_back_to_the_next_validated_address(atd):
    tried = []

    def create_connection(address, *a, **kw):
        tried.append(address[0])
        raise OSError('unreachable')

    infos = [(2, 1, 6, '', (PUBLIC, 80)), (2, 1, 6, '', ('93.184.216.35', 80))]
    with mock.patch.object(atd, '_configured_scraper_hosts', return_value=set()), \
            mock.patch.object(atd.socket, 'getaddrinfo', lambda *a, **kw: infos), \
            mock.patch.object(u3conn, 'create_connection', create_connection):
        with pytest.raises(Exception):
            atd._fetch_torrent_url('http://multi.example.com/x')
    assert tried == [PUBLIC, '93.184.216.35']          # never anything unvalidated


def test_every_redirect_hop_is_resolved_validated_and_pinned(atd):
    """Hop 1 is public and redirects to a name that now resolves privately."""
    connected = []

    class Sock:
        """Answers hop 1 with a redirect."""
        def __init__(self):
            self.buf = b''
        def sendall(self, data): pass
        def settimeout(self, *a): pass
        def setsockopt(self, *a): pass
        def close(self): pass
        def makefile(self, *a, **kw):
            import io
            return io.BytesIO(b'HTTP/1.1 302 Found\r\nLocation: http://second.example.com/y\r\nContent-Length: 0\r\n\r\n')

    def create_connection(address, *a, **kw):
        connected.append(address)
        return Sock()

    def resolve(host, port, **kw):
        return [(2, 1, 6, '', (PUBLIC if host == 'first.example.com' else PRIVATE, port))]

    with mock.patch.object(atd, '_configured_scraper_hosts', return_value=set()), \
            mock.patch.object(atd.socket, 'getaddrinfo', resolve), \
            mock.patch.object(u3conn, 'create_connection', create_connection):
        with pytest.raises(atd.UnsafeTorrentURL):
            atd._fetch_torrent_url('http://first.example.com/x')
    assert connected == [(PUBLIC, 80)]                 # the private hop was never connected to


def test_configured_scraper_host_is_not_pinned_or_resolved_by_the_guard(atd):
    connected = []
    with mock.patch.object(atd, 'get_setting', return_value={'1': {'url': 'http://jackett:9117/'}}), \
            mock.patch.object(atd.socket, 'getaddrinfo', side_effect=AssertionError('no guard DNS')), \
            mock.patch.object(u3conn, 'create_connection', _record_connections(connected)):
        assert atd._check_fetch_url('http://jackett:9117/dl/x.torrent') is None
        with pytest.raises(Exception):
            atd._fetch_torrent_url('http://jackett:9117/dl/x.torrent')
    assert connected == [('jackett', 9117)]            # normal connect, hostname as configured
