"""Offline regression tests for Europe PMC and the refresh exit codes."""
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, call, patch
from urllib.error import HTTPError, URLError

from scripts import update_literature as updater


def http_error(code, retry_after=None):
    headers = {} if retry_after is None else {'Retry-After': retry_after}
    return HTTPError(updater.ENDPOINT, code, 'test response', headers, None)


def response(*papers):
    body = {'hitCount': len(papers), 'resultList': {'result': papers}}
    return io.BytesIO(json.dumps(body).encode())


class RetryTests(unittest.TestCase):
    def setUp(self):
        self.sleep = self.enterContext(patch.object(updater.time, 'sleep'))

    def test_read_timeout_then_wrapped_timeout_then_success(self):
        fetch = Mock(side_effect=[TimeoutError('read timed out'), URLError(TimeoutError()), ([], 0)])
        self.assertEqual(updater.fetch_with_retries(fetch, 'TMEM143'), ([], 0))
        self.assertEqual(fetch.call_args_list, [call('TMEM143')] * 3)
        self.assertEqual(self.sleep.call_args_list, [call(2), call(4)])

    def test_503_respects_retry_after_before_recovery(self):
        fetch = Mock(side_effect=[http_error(503, '7'), ([], 0)])
        self.assertEqual(updater.fetch_with_retries(fetch, 'LETM2'), ([], 0))
        self.sleep.assert_called_once_with(7)
        self.assertEqual(fetch.call_count, 2)

    def test_permanent_errors_and_long_cooldown_do_not_retry(self):
        for error in (http_error(400), http_error(404), http_error(429, '3600'), ValueError()):
            with self.subTest(error=error):
                fetch = Mock(side_effect=error)
                with self.assertRaises(type(error)):
                    updater.fetch_with_retries(fetch, 'LETM2')
                fetch.assert_called_once_with('LETM2')
        self.sleep.assert_not_called()


class RefreshTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(updater, 'ROOT', root))
        self.sleep = self.enterContext(patch.object(updater.time, 'sleep'))
        self.request = self.enterContext(patch.object(updater, 'urlopen'))
        self.summary = root / 'summary.md'
        self.enterContext(patch.dict(os.environ, GITHUB_STEP_SUMMARY=str(self.summary)))
        data = root / 'data'
        data.mkdir()
        self.registry = data / 'targets.json'
        self.references = data / 'curated_references.json'
        self.snapshot = data / 'literature.json'
        targets = [{'gene': gene, 'status': 'curated', 'priority': 'High', 'review_status': 'reviewed'}
                   for gene in ('LETM2', 'TMEM143', 'SLC35F1')]
        self.registry.write_text(json.dumps({'targets': targets}))
        self.references.write_text('{"references":[{"gene":"TMEM143","note":"manual"}]}')
        self.old = {
            'last_full_run': '2026-11-24T01:01:40+00:00',
            'last_attempted_run': '2026-12-08T03:02:24+00:00',
            'sync_failures': [{'gene': 'TMEM143', 'error': 'timed out'}],
            'per_target': {'TMEM143': {'last_checked': '2026-11-24', 'hit_count': 1, 'items_indexed': 1}},
            'papers': [{'gene': 'TMEM143', 'key': 'MED:123', 'title': 'Saved paper',
                        'pmid': '123', 'doi': '10.1000/example', 'first_seen': '2026-11-15'}],
        }
        self.snapshot.write_text(json.dumps(self.old))

    def test_partial_recovery_preserves_stale_target_and_continues(self):
        before = self.registry.read_bytes(), self.references.read_bytes()
        self.request.side_effect = [
            TimeoutError(), response({'id': '42', 'title': 'New paper'}),
            http_error(503), http_error(503), http_error(503),
            response(),
        ]
        self.assertEqual(updater.main(['--no-sleep']), 3)
        self.assertEqual(self.request.call_count, 6)
        self.assertEqual(self.sleep.call_args_list, [call(2), call(2), call(4)])
        saved = json.loads(self.snapshot.read_text())
        self.assertEqual([e['gene'] for e in saved['sync_failures']], ['TMEM143'])
        self.assertIn('503', saved['sync_failures'][0]['error'])
        self.assertEqual(saved['per_target']['TMEM143'], self.old['per_target']['TMEM143'])
        self.assertEqual([p for p in saved['papers'] if p['gene'] == 'TMEM143'], self.old['papers'])
        self.assertEqual(saved['per_target']['SLC35F1']['hit_count'], 0)
        self.assertIn('New paper', [p['title'] for p in saved['papers']])
        self.assertEqual(saved['last_full_run'], self.old['last_full_run'])
        self.assertNotEqual(saved['last_attempted_run'], self.old['last_attempted_run'])
        self.assertEqual(before, (self.registry.read_bytes(), self.references.read_bytes()))
        self.assertIn('PARTIAL — 2/3', self.summary.read_text())
        self.assertIn('TMEM143', self.summary.read_text())

    def test_success_clears_failures_without_losing_existing_metadata(self):
        self.request.side_effect = [response(), http_error(503), response({'id': '123'}), response()]
        self.assertEqual(updater.main(['--no-sleep']), 0)
        saved = json.loads(self.snapshot.read_text())
        self.assertEqual(saved['last_full_run'], saved['last_attempted_run'])
        self.assertEqual(saved['sync_failures'], [])
        self.assertEqual(saved['per_target']['TMEM143']['last_checked'], saved['last_full_run'][:10])
        self.assertTrue(self.old['papers'][0].items() <= saved['papers'][0].items())
        self.assertIn('COMPLETE — 3/3', self.summary.read_text())

    def test_bad_payload_does_not_count_as_zero_hits(self):
        self.request.side_effect = [response(), io.BytesIO(b'{"hitCount":1}'), response()]
        self.assertEqual(updater.main(['--no-sleep']), 3)
        saved = json.loads(self.snapshot.read_text())
        self.assertEqual(saved['papers'], self.old['papers'])
        self.assertEqual(saved['sync_failures'][0]['gene'], 'TMEM143')
        self.sleep.assert_not_called()

    def test_outage_keeps_original_file_byte_for_byte(self):
        before = self.snapshot.read_bytes()
        self.request.side_effect = TimeoutError('read timed out')
        with self.assertRaisesRegex(RuntimeError, 'All literature lookups failed'):
            updater.main(['--no-sleep'])
        self.assertEqual(self.request.call_count, 9)
        self.assertEqual(self.snapshot.read_bytes(), before)
        self.assertIn('FAILED — 0/3', self.summary.read_text())
        self.assertIn('LETM2, TMEM143, SLC35F1', self.summary.read_text())

    def test_interrupted_write_keeps_the_last_good_snapshot(self):
        before = self.snapshot.read_bytes()
        self.request.side_effect = [response(), response(), response()]
        with patch.object(Path, 'replace', side_effect=OSError('simulated write failure')):
            with self.assertRaisesRegex(OSError, 'simulated write failure'):
                updater.main(['--no-sleep'])
        self.assertEqual(self.snapshot.read_bytes(), before)
        self.assertFalse(self.summary.exists())
