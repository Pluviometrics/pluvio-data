import os
import tempfile
import unittest
from unittest import mock

import mhl_mirror as mirror
import mhl_mirror_store as store
from mhl_kiwis import ChallengeError, FetchError, classify, parse_headers


def row(ts, v=0.0):
    return [ts, v]


class TestClassify(unittest.TestCase):
    def test_json_ok(self):
        self.assertEqual(classify(200, {'content-type': 'application/json'}, b'[1]'), [1])

    def test_403_is_challenge(self):
        with self.assertRaises(ChallengeError):
            classify(403, {'content-type': 'text/html'}, b'<html>Just a moment...</html>')

    def test_cf_mitigated_header_is_challenge_even_on_200(self):
        with self.assertRaises(ChallengeError):
            classify(200, {'cf-mitigated': 'challenge'}, b'{}')

    def test_429_is_challenge(self):
        with self.assertRaises(ChallengeError):
            classify(429, {}, b'')

    def test_html_challenge_page_on_200(self):
        with self.assertRaises(ChallengeError):
            classify(200, {'content-type': 'text/html'}, b'<title>Just a moment...</title>')

    def test_500_is_fetch_error(self):
        with self.assertRaises(FetchError):
            classify(500, {}, b'oops')

    def test_500_reports_what_mhl_said(self):
        body = b'{"type": "error", "code": "TooManyResults", "message": "Limit is: 950000"}'
        with self.assertRaisesRegex(FetchError, 'HTTP 500 TooManyResults: Limit is: 950000'):
            classify(500, {'content-type': 'application/json'}, body)

    def test_bad_json_is_fetch_error(self):
        with self.assertRaises(FetchError):
            classify(200, {'content-type': 'application/json'}, b'not json')

    def test_parse_headers_takes_final_response(self):
        raw = 'HTTP/1.1 100 Continue\r\n\r\nHTTP/2 403\r\ncf-mitigated: challenge\r\n\r\n'
        self.assertEqual(parse_headers(raw), (403, {'cf-mitigated': 'challenge'}))


class TestStore(unittest.TestCase):
    def test_rows_for_year_drops_next_year_boundary(self):
        rows = [row('2025-12-31T23:55:00.000+11:00'), row('2026-01-01T00:00:00.000+11:00')]
        self.assertEqual(store.rows_for_year(rows, 2025), rows[:1])

    def test_merge_dedupes_and_sorts_across_dst(self):
        a = [row('2026-04-05T02:30:00.000+11:00', 1)]
        b = [row('2026-04-05T02:10:00.000+10:00', 2), row('2026-04-05T02:30:00.000+11:00', 3)]
        out = store.merge_rows(a, b)
        self.assertEqual(out, [row('2026-04-05T02:30:00.000+11:00', 3), row('2026-04-05T02:10:00.000+10:00', 2)])

    def test_document_round_trip_keeps_kiwis_shape(self):
        doc = store.year_document('1', [row('2025-01-01T00:00:00.000+11:00')])
        back = store.decode(store.encode(doc))
        self.assertEqual(back[0]['columns'], 'Timestamp,Value')
        self.assertEqual(back[0]['rows'], '1')
        self.assertEqual(back[0]['data'][0][0], '2025-01-01T00:00:00.000+11:00')

    def test_pending_and_fully_mirrored(self):
        e = {'first_year': 2024, 'coverage_to': '2026-10-16T11:00:00.000+11:00', 'years': [], 'complete_years': []}
        self.assertEqual(store.pending_years(e, 2026), [2024, 2025, 2026])
        store.record_year(e, 2024, [row('2024-06-01T00:00:00.000+10:00')], 2026)
        store.record_year(e, 2025, [], 2026)
        self.assertFalse(e['fully_mirrored'])
        self.assertEqual(store.pending_years(e, 2026), [2026])
        store.record_year(e, 2026, [row('2026-10-16T10:55:00.000+11:00')], 2026)
        self.assertTrue(e['fully_mirrored'])
        self.assertEqual(e['complete_years'], [2024, 2025])
        self.assertEqual(e['last_timestamp'], '2026-10-16T10:55:00.000+11:00')
        self.assertEqual(store.pending_years(e, 2026), [])

    def test_decommissioned_series_stops_at_coverage_end(self):
        e = {'first_year': 2010, 'coverage_to': '2012-03-01T00:00:00.000+11:00', 'years': [], 'complete_years': []}
        self.assertEqual(store.pending_years(e, 2026), [2010, 2011, 2012])

    def test_no_coverage_never_fully_mirrored(self):
        self.assertFalse(store.is_fully_mirrored({'first_year': None}, 2026))
        self.assertEqual(store.pending_years({'first_year': None}, 2026), [])


class TestYearWindows(unittest.TestCase):
    def test_one_window_inside_a_year(self):
        self.assertEqual(mirror.year_windows('2026-10-20T04:00:00', '2026-12-25T10:00:00'),
                         [('2026-10-20T04:00:00', '2026-12-25T10:00:00')])

    def test_split_at_each_new_year(self):
        self.assertEqual(mirror.year_windows('2024-06-01T00:00:00', '2026-02-01T00:00:00'),
                         [('2024-06-01T00:00:00', '2025-01-01T00:00:00'),
                          ('2025-01-01T00:00:00', '2026-01-01T00:00:00'),
                          ('2026-01-01T00:00:00', '2026-02-01T00:00:00')])


class FakeKiwis:
    """MHL holding {ts_id: rows}; a ts_id in `refuse` fails its values request."""

    def __init__(self, rows, refuse=(), coverage_fails=False):
        self.rows, self.refuse, self.coverage_fails = rows, set(refuse), coverage_fails
        self.asked, self.requests = [], 0

    def coverages(self, ts_ids):
        if self.coverage_fails:
            raise FetchError('HTTP 500 down')
        return {t: (self.rows[t][0][0], self.rows[t][-1][0]) for t in ts_ids}

    def values(self, ts_id, start, end):
        self.asked.append((ts_id, start[:4], end[:4]))
        if ts_id in self.refuse:
            raise FetchError('HTTP 500 refused')
        return [r for r in self.rows[ts_id] if start <= r[0][:19] <= end]


class FakeR2:
    def __init__(self, fail=False):
        self.fail, self.objects = fail, {}

    def put(self, key, blob, cache_control, gzip_encoded=True, local_path=None):
        if self.fail:
            raise RuntimeError('403 Authentication error')
        self.objects[key] = store.decode(blob)[0]['data']

    def publish_manifest(self, manifest):
        pass


class TestIncremental(unittest.TestCase):
    NOW = '2026-12-25T09:00:00.000+11:00'

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name, value in (('STATE', tmp.name), ('MANIFEST', os.path.join(tmp.name, 'manifest.json'))):
            p = mock.patch.object(mirror, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.log = []

    def runner(self, mirrored, kiwis, r2=None):
        """A Runner whose manifest and local files hold `mirrored` ({ts_id: rows})."""
        r = mirror.Runner('incremental', self.log.append)
        r.kiwis, r.r2, r.current_year = kiwis, r2 or FakeR2(), 2026
        for ts_id, rows in mirrored.items():
            e = r.entry(ts_id, f'gauge {ts_id}')
            e['first_year'], e['coverage_to'] = int(rows[0][0][:4]), rows[-1][0]
            for year in range(e['first_year'], int(rows[-1][0][:4]) + 1):
                part = store.rows_for_year(rows, year)
                mirror.write_live(ts_id, year, store.encode(store.year_document(ts_id, part)))
                store.record_year(e, year, part, 2026)
        p = mock.patch.object(mirror, 'catalogue_stations', lambda: {t: f'gauge {t}' for t in mirrored})
        p.start()
        self.addCleanup(p.stop)
        return r

    def logged(self, text):
        return [line for line in self.log if text in line]

    def test_gauge_that_ended_is_not_asked_for_values(self):
        rows = [row('2015-07-24T05:00:00.000+10:00')]
        r = self.runner({'1': rows}, FakeKiwis({'1': rows}))
        r.incremental()
        self.assertEqual(r.kiwis.asked, [])
        self.assertEqual(r.errors, 0)
        self.assertTrue(self.logged('1 nothing new'))

    def test_long_gap_is_fetched_one_year_at_a_time(self):
        old = [row('2024-06-01T00:00:00.000+10:00')]
        new = old + [row('2025-03-01T00:00:00.000+11:00'), row(self.NOW)]
        r = self.runner({'1': old}, FakeKiwis({'1': new}))
        r.incremental()
        self.assertEqual([a[1:] for a in r.kiwis.asked[:2]], [('2024', '2025'), ('2025', '2026')])
        self.assertEqual(sorted(r.r2.objects), ['mhl/1/2025.json', 'mhl/1/2026.json'])
        self.assertEqual(r.manifest['stations']['1']['last_timestamp'], self.NOW)

    def test_failed_upload_is_uploaded_by_the_next_run(self):
        old = [row('2026-10-20T04:00:00.000+11:00')]
        new = old + [row('2026-12-17T04:00:00.000+11:00')]
        r = self.runner({'1': old}, FakeKiwis({'1': new}), FakeR2(fail=True))
        r.incremental()
        self.assertEqual(r.errors, 1)
        self.assertEqual(r.manifest['stations']['1']['last_timestamp'], old[-1][0])
        r.r2 = FakeR2()  # the local file already holds the new row; R2 does not
        r.incremental()
        self.assertEqual(r.r2.objects['mhl/1/2026.json'], new)
        self.assertEqual(r.manifest['stations']['1']['last_timestamp'], new[-1][0])
        self.assertTrue(self.logged('+1 rows'))

    def test_refused_gauges_are_listed_and_the_rest_updated(self):
        old = [row('2026-10-20T04:00:00.000+11:00')]
        ids = [str(i) for i in range(12)]
        refuse = ids[0:4] + ids[5:9]  # eight refusals, never five in a row
        r = self.runner({i: old for i in ids}, FakeKiwis({i: old + [row(self.NOW)] for i in ids}, refuse))
        r.incremental()
        self.assertEqual(r.errors, 8)
        self.assertEqual(len(r.r2.objects), 4)
        self.assertEqual(len(self.logged('NOT UPDATED')), 8)

    def test_five_failures_in_a_row_end_the_run_and_name_the_rest(self):
        old = [row('2026-10-20T04:00:00.000+11:00')]
        ids = [str(i) for i in range(7)]
        r = self.runner({i: old for i in ids}, FakeKiwis({i: old + [row(self.NOW)] for i in ids}, ids))
        with self.assertRaisesRegex(RuntimeError, '5 consecutive errors'):
            r.incremental()
        self.assertEqual(len(self.logged(': failed')), 5)
        self.assertEqual(len(self.logged(': not reached')), 2)

    def test_gauges_are_still_asked_when_the_coverage_request_fails(self):
        old = [row('2026-10-20T04:00:00.000+11:00')]
        r = self.runner({'1': old}, FakeKiwis({'1': old + [row(self.NOW)]}, coverage_fails=True))
        r.incremental()
        self.assertEqual(r.manifest['stations']['1']['last_timestamp'], self.NOW)

    def test_gauge_with_no_data_at_mhl_is_listed_but_is_not_an_error(self):
        r = self.runner({}, FakeKiwis({}))
        r.entry('9', 'gauge 9')['first_year'] = None
        with mock.patch.object(mirror, 'catalogue_stations', lambda: {'9': 'gauge 9'}):
            r.incremental()
        self.assertEqual(r.errors, 0)
        self.assertTrue(self.logged('NOT UPDATED 9 gauge 9: no data at MHL'))


class TestExitCode(unittest.TestCase):
    def test_a_run_with_errors_exits_1(self):
        for errors, expected in ((0, 0), (2, 1)):
            with tempfile.TemporaryDirectory() as tmp, \
                    mock.patch.multiple(mirror, STATE=tmp, MANIFEST=os.path.join(tmp, 'manifest.json'),
                                        HALTED=os.path.join(tmp, 'HALTED'), LOCK=os.path.join(tmp, 'run.lock')), \
                    mock.patch.object(mirror.Runner, 'incremental', lambda self: setattr(self, 'errors', errors)), \
                    mock.patch('builtins.print'):
                self.assertEqual(mirror.main(['mhl_mirror.py', 'incremental']), expected)


if __name__ == '__main__':
    unittest.main()
