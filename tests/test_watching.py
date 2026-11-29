"""Watching one channel: refreshes keep the same line and do not re-warm the next channel."""
import unittest
from unittest import mock

from iptv_qa.playback import service as service_mod
from iptv_qa.playback.service import TVPlugin


class _Lib:
    def __init__(self, rows):
        self._rows = rows

    def view(self, scope):
        return self._rows


def _rows():
    return [{'id': cid, 'name': cid, 'group_name': 'g',
             'lines': [{'url': 'http://u/%s/%d.m3u8' % (cid, n), 'headers': {}} for n in range(3)]}
            for cid in ('c1', 'c2', 'c3')]


class _Handler:
    def __init__(self, ip='10.0.0.2', command='GET', token='tok'):
        self.path = '/tv/race/main/x?token=' + token
        self.command = command
        self.client_address = (ip, 5000)
        self.headers = {}


class WatchingTests(unittest.TestCase):
    def setUp(self):
        self.races = []

        def race(lines):
            self.races.append(len(self.races))
            # each race picks a different line, so a re-race is visible
            line = lines[len(self.races) % len(lines)]
            return {'index': line.get('slot', 0), 'url': line['url'], 'headers': {},
                    'final_url': line['url']}

        with mock.patch.dict('os.environ', {'IPTV_TV_TOKENS': 'tok'}):
            self.plugin = TVPlugin(b'pw', library=_Lib(_rows()), race_func=race)
        self.prefetched = []
        self.plugin._prefetch_next = lambda view, cid, rows=None: self.prefetched.append(cid)
        self.served = []

        def serve_url(handler, url, headers, template=None, **kw):
            self.served.append((url, kw.get('on_upstream_error')))
            return True
        self.plugin.serve_url = serve_url
        self.now = [1000.0]
        patcher = mock.patch.object(service_mod.time, 'time', lambda: self.now[0])
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.plugin.close)

    def open(self, cid, **kw):
        self.assertTrue(self.plugin.serve_token_race(_Handler(**kw), 'main', cid))
        return self.served[-1][0]

    def test_an_hour_on_one_channel_warms_next_once_and_keeps_its_line(self):
        first = self.open('c1')
        for _ in range(600):                     # 6-second refreshes for an hour
            self.now[0] += 6
            self.assertEqual(self.open('c1'), first)
        self.assertEqual(self.prefetched, ['c1'])
        self.assertEqual(len(self.races), 1)

    def test_switching_channels_warms_each_time(self):
        self.open('c1')
        self.now[0] += 5
        self.open('c2')
        self.now[0] += 5
        self.open('c1')
        self.assertEqual(self.prefetched, ['c1', 'c2', 'c1'])

    def test_returning_after_a_long_gap_counts_as_a_switch(self):
        self.open('c1')
        self.now[0] += 120
        self.open('c1')
        self.assertEqual(self.prefetched, ['c1', 'c1'])

    def test_two_tvs_are_tracked_separately(self):
        self.open('c1', ip='10.0.0.2')
        self.open('c1', ip='10.0.0.3')
        self.assertEqual(self.prefetched, ['c1', 'c1'])

    def test_head_probes_do_not_warm_or_change_what_is_watched(self):
        self.open('c1')
        self.open('c2', command='HEAD')
        self.open('c3', command='HEAD')
        self.now[0] += 5
        self.open('c1')
        self.assertEqual(self.prefetched, ['c1'])

    def test_head_probe_does_not_race_or_consume_cached_manifest(self):
        self.plugin.prefetcher.max_bytes = 100000
        self.plugin.prefetcher._store_bytes('http://u/c2/0.m3u8', 200,
                                            'application/vnd.apple.mpegurl',
                                            b'#EXTM3U\n#EXTINF:6,\ns.ts\n',
                                            'http://u/c2/0.m3u8', once=True)

        class _BufHandler(_Handler):
            def __init__(self, command):
                super().__init__(command=command)
                import io
                self.wfile = io.BytesIO()

            def send_response(self, code):
                self.status = code

            def send_header(self, k, v):
                pass

            def end_headers(self):
                pass

        # Restore real serve_url for this test
        real_serve_url = TVPlugin.serve_url.__get__(self.plugin, TVPlugin)
        self.plugin.serve_url = real_serve_url
        h_head = _BufHandler('HEAD')
        self.assertTrue(self.plugin.serve_token_race(h_head, 'main', 'c2'))
        self.assertEqual(h_head.status, 200)
        self.assertEqual(self.races, [])
        self.assertIsNotNone(self.plugin.prefetcher.get_bytes('http://u/c2/0.m3u8'))

    def test_token_stream_upstream_error_forgets_winner(self):
        first = self.open('c1')
        rid = self.plugin.registry.register('http://u/c1/seg1.ts', {},
                                            {'view': 'main', 'ch_id': 'c1', 'ch': 'c1', 'name': 'c1'})
        real_serve_url = TVPlugin.serve_url.__get__(self.plugin, TVPlugin)
        self.plugin.serve_url = real_serve_url

        class _StreamHandler(_Handler):
            def __init__(self):
                super().__init__()
                import io
                self.wfile = io.BytesIO()

            def send_response(self, code):
                self.status = code

            def send_header(self, k, v):
                pass

            def end_headers(self):
                pass

        with mock.patch('iptv_qa.playback.service.fetch_upstream', side_effect=OSError('boom')):
            h = _StreamHandler()
            h.path = '/tv/rstream/%d?token=tok' % rid
            self.plugin.serve_token_stream(h, rid)
            self.assertEqual(h.status, 502)
        self.plugin.serve_url = lambda handler, url, headers, template=None, **kw: self.served.append((url, kw.get('on_upstream_error'))) or True
        self.now[0] += 6
        second = self.open('c1')
        self.assertEqual(len(self.races), 2)
        self.assertNotEqual(first, second)

    def test_failed_line_is_forgotten_and_the_next_request_races_again(self):
        first = self.open('c1')
        self.served[-1][1]()                     # upstream failed on this line
        self.now[0] += 6
        second = self.open('c1')
        self.assertEqual(len(self.races), 2)
        self.assertNotEqual(first, second)

    def test_prewarmed_winner_sticks_after_the_prewarm_expires(self):
        winner = {'index': 2, 'url': 'http://u/c2/2.m3u8', 'headers': {}, 'final_url': 'http://u/c2/2.m3u8'}
        self.plugin.prefetcher.get = lambda view, cid: winner if self.now[0] < 1030 else None
        self.assertEqual(self.open('c2'), winner['url'])
        for _ in range(30):
            self.now[0] += 6
            self.assertEqual(self.open('c2'), winner['url'])
        self.assertEqual(self.races, [])


if __name__ == '__main__':
    unittest.main()
