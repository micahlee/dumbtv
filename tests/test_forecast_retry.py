"""Offline source retry checks with synthetic receipts."""
import json
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch

from test_weather_video import video


class ForecastRetryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)/'weather-video'
        self.folder.mkdir()
        self.config = dict(state_dir=temp.name, owner_host=socket.gethostname(),
                           weather_video=dict(enabled=True, allow_source_retry=True))
        self.attempt = 1800000000000
        self.original = dict(contract='forecast.health/v1', status='failed', stage='selection',
                             reason='forecast_stale', attemptedAt=self.attempt,
                             finishedAt=self.attempt+5000)
        self.health = self.folder/'health.json'
        video.atomic_json(self.health, self.original)
        self.clock = patch.object(video.time, 'time', return_value=self.attempt/1000+700).start()
        self.run_refresh = patch.object(video, 'refresh_locked', return_value=dict(status='published')).start()
        self.addCleanup(patch.stopall)

    def retry(self):
        return video.refresh(self.config, retry_attempt=self.attempt)['status']

    def test_claim_precedes_effect_even_when_health_records_lost(self):
        def interrupted(*args):
            self.assertEqual(video.private_receipt(self.folder/'retry.json')['attempt'], self.attempt)
            raise TimeoutError()
        self.run_refresh.side_effect = interrupted
        with patch.object(video, 'record_health'), self.assertRaises(TimeoutError):
            self.retry()
        self.assertEqual(self.retry(), 'retry_declined')
        self.run_refresh.assert_called_once()

    def test_only_exact_current_attempt_and_explicit_enablement(self):
        for change in [dict(status='running'), dict(attemptedAt=self.attempt+1),
                       dict(reason='forecast_page_format_changed'), dict(stage='delivery', reason='timeout'),
                       dict(finishedAt=self.attempt+500000), dict(retryOf=self.attempt-1)]:
            video.atomic_json(self.health, dict(self.original, **change))
            self.assertEqual(self.retry(), 'retry_declined')
        video.atomic_json(self.health, self.original)
        self.clock.return_value = self.attempt/1000+3600
        self.assertEqual(self.retry(), 'retry_declined')
        self.clock.return_value -= 2700
        del self.config['weather_video']['allow_source_retry']
        self.assertEqual(self.retry(), 'retry_declined')
        self.run_refresh.assert_not_called()

    def test_linked_receipt_and_no_retry_chain(self):
        self.run_refresh.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.retry()
        result = json.loads(self.health.read_text())
        self.assertEqual(result['retryOf'], self.attempt)
        self.attempt = result['attemptedAt']
        self.clock.return_value += 700
        video.atomic_json(self.health, dict(result, stage='download'))
        self.assertEqual(self.retry(), 'retry_declined')
        self.run_refresh.assert_called_once()

    def test_invalid_journal_blocks_retry_but_not_hourly_refresh(self):
        (self.folder/'retry.json').symlink_to(self.health)
        with self.assertRaises(OSError):
            self.retry()
        self.run_refresh.assert_not_called()
        self.assertEqual(video.refresh(self.config)['status'], 'published')

    def test_transient_timeout(self):
        video.atomic_json(self.health, dict(self.original, stage='download', reason='forecast_download_timeout'))
        self.assertEqual(self.retry(), 'published')
        self.assertEqual(video.private_receipt(self.health)['retryOf'], self.attempt)
        self.run_refresh.assert_called_once()
