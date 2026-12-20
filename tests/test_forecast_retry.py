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

    def follow_fixture(self):
        self.config['weather_video']['sre_followup_seconds'] = 1200
        path = self.folder/'config.json'
        path.write_text(json.dumps(self.config))
        now = self.attempt+1205000
        self.clock.return_value = now/1000
        watch = dict(contract='sre.observer-watch/v1', status='fresh',
                     checked=video.dt.datetime.fromtimestamp(now/1000, video.dt.timezone.utc).isoformat(),
                     broadcast=dict(revision=7, checkedAt=now-20000, status='selected_source_expired',
                                    recovery=dict(next='suggest_source_refresh', lastAttempt=self.attempt,
                                                  recommendedAttempt=self.attempt, validUntil=now+300000,
                                                  recommendationID='wyff-refresh-'+str(self.attempt))))
        return path, watch

    def follow_output(self, watch):
        record = dict(revision=11, data=dict(recordJSON=json.dumps(watch)))
        return json.dumps(dict(data=dict(sreData=dict(watch=dict(records=[record]))))).encode()

    def test_ambiguous_video_requires_matching_advice_and_only_one_new_selection(self):
        path, watch = self.follow_fixture()
        video.atomic_json(self.health, dict(self.original, reason='forecast_video_ambiguous'))
        with patch.object(video.subprocess, 'run') as query:
            query.return_value.stdout = self.follow_output(watch)
            self.assertEqual(video.follow_attempt(path, self.attempt)['status'], 'retry_declined')
            self.run_refresh.assert_not_called()
            watch['broadcast']['status'] = 'video_selection_ambiguous'
            query.return_value.stdout = self.follow_output(watch)
            def still_ambiguous(config, prepare_only, folder, health):
                health.update(stage='selection')
                raise ValueError('forecast_video_ambiguous')
            self.run_refresh.side_effect = still_ambiguous
            with self.assertRaisesRegex(ValueError, 'forecast_video_ambiguous'):
                video.follow_attempt(path, self.attempt)
            self.assertEqual(video.follow_attempt(path, self.attempt)['status'], 'retry_declined')
            self.run_refresh.assert_called_once()
            self.assertEqual(video.private_receipt(self.health)['retryOf'], self.attempt)

    def test_owner_followup_once_and_normal_job_unchanged(self):
        path, watch = self.follow_fixture()
        with patch.object(video.subprocess, 'run') as query:
            query.return_value.stdout = self.follow_output(watch)
            self.assertEqual(video.follow_attempt(path, self.attempt)['status'], 'published')
            self.assertEqual(video.follow_attempt(path, self.attempt)['status'], 'retry_declined')
            query.assert_called_once()
            self.assertEqual(query.call_args.args[0][1:3], ['data', 'query'])
        self.run_refresh.assert_called_once()
        self.assertEqual(video.private_receipt(self.health)['retryOf'], self.attempt)

    def test_followup_requires_live_matching_advice_and_unchanged_config(self):
        with patch.object(video.subprocess, 'run') as query:
            for field, value in [('status', 'partial'), ('checked', '2020-01-01T00:00:00Z'),
                                 ('validUntil', self.attempt), ('lastAttempt', self.attempt+1),
                                 ('recommendationID', 'another'), ('next', 'inspect_owner')]:
                path, watch = self.follow_fixture()
                target = watch if field in watch else watch['broadcast']['recovery']
                target[field] = value
                query.return_value.stdout = self.follow_output(watch)
                self.assertEqual(video.follow_attempt(path, self.attempt)['status'], 'retry_declined')
            path, watch = self.follow_fixture()
            query.return_value.stdout = self.follow_output(watch)
            with patch.object(video.time, 'sleep', side_effect=lambda _: path.write_text('{}')):
                self.assertEqual(video.follow_attempt(path, self.attempt)['status'], 'retry_declined')
        self.run_refresh.assert_not_called()

    def test_only_eligible_normal_failure_starts_one_continuation(self):
        path, _ = self.follow_fixture()
        def fail(config, prepare_only, folder, health):
            health['stage'] = 'selection'
            raise ValueError('forecast_stale')
        self.run_refresh.side_effect = fail
        with patch.object(video.subprocess, 'Popen') as launch:
            for prepare_only in (True, False):
                with self.assertRaisesRegex(ValueError, 'forecast_stale'):
                    video.refresh(self.config, prepare_only, follow_config=path)
            launch.assert_called_once()
            self.assertEqual(launch.call_args.args[0][-2], '--follow-attempt-ms')

    def device_fixture(self):
        self.config.update(adb='synthetic', device_service='adb-fixture')
        self.config['weather_video'].update(allow_source_retry=False, allow_device_recheck=True)
        path, watch = self.follow_fixture()
        a = self.attempt
        digest = video.hashlib.sha256(b'abc').hexdigest()
        name = 'forecast_'+digest+'.mp4'
        (self.folder/name).write_bytes(b'abc')
        edition = dict(publishedAt=a, expiresAt=a+43200000)
        video.atomic_json(self.folder/'forecast.json', dict(edition, source='WYFF', version=1, file=name, bytes=3))
        video.atomic_json(self.health, dict(edition, contract='forecast.health/v1', attemptedAt=a,
                                          finishedAt=a+5000, status='tv_offline', stage='connection', digest=digest))
        watch['gaps'] = 0
        b = watch['broadcast']
        b.update(edition, status='tv_offline')
        b['recovery'] = dict(next='reconcile_device', lastAttempt=a, validUntil=a+1505000,
                             device=dict(id='wyff-device-'+str(a), attempt=a, revision=7, checkedAt=b['checkedAt'],
                                         recommendedAt=a+900000, until=a+1505000, publishedAt=a, digest=digest))
        return path, watch

    def test_device_recheck_requires_matching_current_evidence(self):
        path, watch = self.device_fixture()
        with patch.object(video.subprocess, 'run') as query:
            for field, bad in [('revision', 6), ('attempt', 1), ('digest', 'invalid'), ('until', 1)]:
                device = watch['broadcast']['recovery']['device']
                original = device[field]
                device[field] = bad
                query.return_value.stdout = self.follow_output(watch)
                self.assertEqual(video.follow_attempt(path, self.attempt)['status'], 'retry_declined')
                device[field] = original
            watch['gaps'] = 1
            query.return_value.stdout = self.follow_output(watch)
            self.assertEqual(video.follow_attempt(path, self.attempt)['status'], 'retry_declined')
            watch['gaps'] = 0
            query.return_value.stdout = self.follow_output(watch)
            next(self.folder.glob('*.mp4')).write_bytes(b'bad')
            self.assertEqual(video.follow_attempt(path, self.attempt)['status'], 'retry_declined')
        self.assertFalse((self.folder/'retry.json').exists())

    def test_device_claim_once_without_acquisition(self):
        from unittest.mock import MagicMock
        path, watch = self.device_fixture()
        sync = MagicMock()
        adb = sync.ADB.return_value
        manifest = video.hashlib.sha256((self.folder/'forecast.json').read_bytes()).hexdigest()
        digest = video.private_receipt(self.health)['digest']
        adb.call.side_effect = [' mWakefulness=Awake', 'missing', manifest, digest]
        with patch.dict('sys.modules', sync=sync), patch.object(video.subprocess, 'run') as query, patch.object(video, 'publish') as publish:
            query.return_value.stdout = self.follow_output(watch)
            self.assertEqual(video.follow_attempt(path, self.attempt)['status'], 'published')
            self.assertEqual(video.follow_attempt(path, self.attempt)['status'], 'retry_declined')
            publish.assert_called_once()
        self.run_refresh.assert_not_called()
        result = video.private_receipt(self.health)
        self.assertEqual(result['retryOf'], self.attempt)
        self.assertEqual(video.private_receipt(self.folder/'retry.json')['claimedAt'], result['attemptedAt'])

    def test_device_standby_unknown_and_superseded_are_never_written(self):
        from unittest.mock import MagicMock
        self.device_fixture()
        value = video.private_receipt(self.folder/'forecast.json')
        adb = MagicMock()
        with patch.object(video, 'publish') as publish:
            for state in ['Asleep', 'Dozing', 'Dreaming', 'Other']:
                adb.call.return_value = 'mWakefulness='+state
                health = {}
                result = video.reconcile_cache(adb, self.folder, value, health, self.attempt+2000000)
                self.assertEqual(result['status'], 'tv_offline')
                self.assertEqual(health['deviceState'], 'unknown' if state == 'Other' else 'standby')
            adb.call.side_effect = ['mWakefulness=Awake', json.dumps(dict(publishedAt=self.attempt+1))]
            with self.assertRaises(RuntimeError):
                video.reconcile_cache(adb, self.folder, value, {}, self.attempt+2000000)
            publish.assert_not_called()

    def test_watch_timestamp_variable_fraction(self):
        for digits in ('1', '12', '123', '1234', '12345', '123456', '123456789'):
            stamp = '2026-12-20T00:58:05.' + digits + 'Z'
            self.assertEqual(video.watch_time(stamp).microsecond, int((digits+'000000')[:6]))
        for stamp in ('2026-12-20T00:58:05.12345', '2026-12-20T00:58:05.1234567890Z'):
            with self.assertRaises(ValueError):
                video.watch_time(stamp)

    def test_decline_receipt_without_claim_or_private_text(self):
        path, watch = self.device_fixture()
        watch['checked'] = 'private-invalid-time'
        with patch.object(video.subprocess, 'run') as query:
            query.return_value.stdout = self.follow_output(watch)
            self.assertEqual(video.follow_attempt(path, self.attempt)['status'], 'retry_declined')
        row = video.private_receipt(self.folder/'followup.json')
        self.assertEqual(row['attempt'], self.attempt)
        self.assertEqual(row['stage'], 'watch_time')
        self.assertNotIn('private', json.dumps(row))
        self.assertFalse((self.folder/'retry.json').exists())

    def test_offline_expiry_refresh_requires_same_edition_and_single_claim(self):
        path, watch = self.follow_fixture()
        a = self.attempt
        edition = dict(publishedAt=a-39600000, expiresAt=a+3600000)
        prior = dict(edition, contract='forecast.health/v1', status='tv_offline', stage='connection',
                     attemptedAt=a, finishedAt=a+5000, digest='b'*64)
        video.atomic_json(self.health, prior)
        watch['gaps'] = 0
        b = watch['broadcast']
        b.update(edition, status='expiry_risk')
        b['recovery']['recommendedFor'] = 'expiry_risk'
        with patch.object(video.subprocess, 'run') as query:
            for obj, key in [(watch, 'gaps'), (b, 'publishedAt'), (b['recovery'], 'recommendedAttempt')]:
                obj[key] += 1
                query.return_value.stdout = self.follow_output(watch)
                self.assertEqual(video.follow_attempt(path, a)['status'], 'retry_declined')
                obj[key] -= 1
            self.run_refresh.assert_not_called()
            query.return_value.stdout = self.follow_output(watch)
            self.assertEqual(video.follow_attempt(path, a)['status'], 'published')
            self.assertEqual(video.private_receipt(self.health)['retryOf'], a)
            video.atomic_json(self.health, prior)
            self.assertEqual(video.follow_attempt(path, a)['status'], 'retry_declined')
            self.run_refresh.assert_called_once()

    def test_published_followup_bounded_to_near_expiry(self):
        path, _ = self.follow_fixture()
        a = self.attempt
        prior = dict(status='published', stage='delivery', attemptedAt=a, digest='b'*64)
        with patch.object(video.subprocess, 'Popen') as launch:
            for remaining in (43200000, 3600000):
                video.start_followup(self.config, path, dict(prior, publishedAt=a+remaining-43200000,
                                                             expiresAt=a+remaining))
            launch.assert_called_once()
