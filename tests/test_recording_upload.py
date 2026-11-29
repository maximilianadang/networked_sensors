"""Upload queue tests use temporary recordings and never contact cloud storage."""
import json
import os
import shutil
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from dashboard_app.recording_upload import RECEIPT, RecordingUploader, validate_remote
from dashboard_app.system_config import SystemConfig
from dashboard_app.experiment import parse_worksheet
from recorder import resolve_artifact
import supervisor_core as core
import test_backend_boundary as boundary


MAIN_CSV = '''action,source,device,max_age_ms,health,timeout_s,set_point,duration_s,min_mbar,max_mbar
requested_state,recording,,,,10,on,,,
reading_state,controllino,AI10,,,10,on,,0,17
wait,,,,,,,1,,
reading_state,controllino,AI10,,,10,off,,,
requested_state,recording,,,,10,off,,,
'''
FAIL_SAFE_CSV = '''action,source,device,max_age_ms,health,timeout_s,set_point
requested_state,recording,,,,10,off
'''


class UploadTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name).resolve() / 'recordings'
        self.root.mkdir()

    def finalized(self, name='test-1'):
        directory = self.root / name
        directory.mkdir()
        for name, text in (('export.csv', 'time,value\n0,1\n'), ('merged_samples.csv', 'time,value\n0,1\n'),
                           ('metadata.json', '{}'), ('summary.json', '{"stopped_iso":"2026-11-16"}')):
            (directory / name).write_text(text)
        return directory

    def test_disabled_and_unfinished_recordings_are_never_queued(self):
        directory = self.finalized()
        uploader = RecordingUploader(self.root, '')
        uploader.enqueue(directory)
        uploader.start()
        self.assertIsNone(uploader._thread)
        self.assertFalse((directory / RECEIPT).exists())
        (directory / 'export.csv').unlink()
        with self.assertRaisesRegex(ValueError, 'finalized'):
            RecordingUploader(self.root, 'drive:folder').enqueue(directory)

    def test_persistent_retry_recovers_after_restart_and_uploaded_runs_are_not_repeated(self):
        directory = self.finalized()
        uploader = RecordingUploader(self.root, 'drive:folder')
        uploader.enqueue(directory)
        with patch.object(uploader, '_copy', side_effect=OSError('offline')):
            uploader._process_once()
        receipt = json.loads((directory / RECEIPT).read_text())
        self.assertEqual(receipt['state'], 'pending')
        self.assertEqual(receipt['attempts'], 1)
        self.assertEqual(receipt['error'], 'offline')
        self.assertEqual(uploader.status()['state'], 'retry')
        first_retry = receipt['next_attempt']
        receipt['next_attempt'] = 0
        uploader._save(directory / RECEIPT, receipt)
        with patch.object(uploader, '_copy', side_effect=OSError('offline')):
            uploader._process_once()
        receipt = json.loads((directory / RECEIPT).read_text())
        self.assertGreaterEqual(receipt['next_attempt'] - first_retry, 29)
        uploader = RecordingUploader(self.root, 'drive:folder')
        with patch.object(uploader, '_copy') as copy:
            uploader._process_once()
            copy.assert_not_called()  # Backoff survives a dashboard restart.
            receipt['next_attempt'] = 0
            uploader._save(directory / RECEIPT, receipt)
            uploader._process_once()
            copy.assert_called_once_with(directory)
            uploader._process_once()
            copy.assert_called_once()
        self.assertEqual(json.loads((directory / RECEIPT).read_text())['attempts'], 3)
        self.assertEqual(uploader.status()['pending'], 0)
        self.assertEqual(uploader.status()['state'], 'uploaded')

    def test_only_queued_runs_for_the_configured_destination_are_uploaded(self):
        unqueued = self.finalized('old-recording')
        other = self.finalized('other-destination')
        RecordingUploader(self.root, 'other:').enqueue(other)
        directory = self.finalized()
        uploader = RecordingUploader(self.root, 'drive:')
        uploader.enqueue(directory)
        with patch.object(uploader, '_copy') as copy:
            uploader._process_once()
            copy.assert_called_once_with(directory)
        self.assertFalse((unqueued / RECEIPT).exists())
        self.assertEqual(json.loads((other / RECEIPT).read_text())['state'], 'pending')

    def test_failed_or_damaged_job_does_not_block_other_recordings(self):
        bad = self.finalized('a-bad')
        (bad / RECEIPT).write_text('incomplete json')
        directories = [self.finalized('b-offline'), self.finalized('c-uploadable')]
        uploader = RecordingUploader(self.root, 'drive:')
        for directory in directories:
            uploader.enqueue(directory)
        with patch.object(uploader, '_copy', side_effect=[OSError('offline'), None]) as copy:
            uploader._process_once()
            self.assertEqual(copy.call_count, 2)
        self.assertEqual(json.loads((directories[0] / RECEIPT).read_text())['state'], 'pending')
        self.assertEqual(json.loads((directories[1] / RECEIPT).read_text())['state'], 'uploaded')
        self.assertEqual(uploader.status()['pending'], 1)

    def test_shutdown_terminates_upload_process_and_preserves_retry_receipt(self):
        directory = self.finalized()
        uploader = RecordingUploader(self.root, 'drive:')
        uploader.enqueue(directory)
        started = threading.Event()
        real_popen = subprocess.Popen
        processes = []
        def process(*args, **kwargs):
            child = real_popen([sys.executable, '-c', 'import time; time.sleep(60)'], **kwargs)
            processes.append(child)
            started.set()
            return child
        with patch('dashboard_app.recording_upload.subprocess.Popen', side_effect=process):
            try:
                uploader.start()
                self.assertTrue(started.wait(1))
            finally:
                uploader.close()
        self.assertFalse(uploader._thread.is_alive())
        self.assertIsNotNone(processes[0].poll())
        self.assertEqual(json.loads((directory / RECEIPT).read_text())['state'], 'pending')

    def test_real_rclone_copies_to_local_test_remote_and_excludes_receipt(self):
        if shutil.which('rclone') is None:
            self.skipTest('rclone is optional; install it to exercise the local transfer')
        config = Path(self.directory.name) / 'rclone.conf'
        config.write_text('[local_test]\ntype = local\n')
        destination = Path(self.directory.name) / 'destination'
        directory = self.finalized()
        (directory / 'main_sequence.csv').write_text(MAIN_CSV)
        (directory / 'fail_safe.csv').write_text(FAIL_SAFE_CSV)
        uploader = RecordingUploader(self.root, f'local_test:{destination}')
        uploader.enqueue(directory)
        with patch.dict(os.environ, {'RCLONE_CONFIG': str(config)}):
            uploader._process_once()
        copied = destination / directory.name
        self.assertEqual((copied / 'export.csv').read_bytes(), (directory / 'export.csv').read_bytes())
        self.assertEqual(sorted(p.name for p in copied.iterdir()),
                         ['export.csv', 'fail_safe.csv', 'main_sequence.csv', 'merged_samples.csv', 'metadata.json', 'summary.json'])
        self.assertEqual((copied / 'main_sequence.csv').read_text(), MAIN_CSV)
        self.assertEqual((copied / 'fail_safe.csv').read_text(), FAIL_SAFE_CSV)
        self.assertEqual(uploader.status()['state'], 'uploaded')

    def test_config_rejects_invalid_remote_without_exposing_credentials(self):
        self.assertEqual(validate_remote(' mars_recordings: '), 'mars_recordings:')
        for invalid in (True, None, '/local/path', '-remote:path', 'drive:path\nother'):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                validate_remote(invalid)
        path = Path(self.directory.name) / 'system.json'
        settings = SystemConfig(None).snapshot()
        settings['recording_upload_remote'] = 'mars_recordings:'
        path.write_text(json.dumps(settings))
        self.assertEqual(SystemConfig(path).recording_upload_remote, 'mars_recordings:')


class UploadRuntimeTests(unittest.TestCase):
    setUp = boundary.BackendTests.setUp
    runtime = boundary.BackendTests.runtime

    def test_recording_freezes_loaded_spreadsheets_and_retains_them_after_later_edits(self):
        runtime = self.runtime()
        runtime.load_experiment({'csv': MAIN_CSV, 'fail_safe_csv': FAIL_SAFE_CSV, 'name': 'custom-pressure.csv'})
        original = runtime.experiment.program_id
        runtime.set_recording(True)
        first = runtime.recorder.paths
        runtime.load_experiment({'csv': MAIN_CSV.replace(',0,17', ',0,19'), 'fail_safe_csv': '', 'name': 'later.csv'})
        runtime.set_recording(False)
        saved = parse_worksheet((first.directory / 'main_sequence.csv').read_text(),
                                (first.directory / 'fail_safe.csv').read_text())
        self.assertEqual(saved, parse_worksheet(MAIN_CSV, FAIL_SAFE_CSV))
        metadata = json.loads(first.metadata_json.read_text())
        self.assertEqual(metadata['experiment'], {'name': 'custom-pressure.csv', 'program_id': original,
                                                  'state_at_recording_start': 'ready'})
        self.assertEqual(set(metadata['paths']['experiment_csvs']), {'main_sequence.csv', 'fail_safe.csv'})
        for name in ('main_sequence.csv', 'fail_safe.csv'):
            self.assertEqual(resolve_artifact(Path(self.directory.name), first.run_id, name),
                             (first.directory / name).resolve())
        runtime.set_recording(True)
        second = runtime.recorder.paths
        runtime.set_recording(False)
        saved_second = parse_worksheet((second.directory / 'main_sequence.csv').read_text(),
                                       (second.directory / 'fail_safe.csv').read_text())
        self.assertEqual(saved_second.main[1].maximum, 19)
        self.assertFalse(saved_second.fail_safe)
        self.assertEqual(parse_worksheet((first.directory / 'main_sequence.csv').read_text()).main[1].maximum, 17)

    def test_automated_recording_captures_running_experiment_before_any_later_row(self):
        runtime = self.runtime()
        runtime.load_experiment({'csv': MAIN_CSV, 'fail_safe_csv': FAIL_SAFE_CSV})
        runtime.start_experiment({})
        with runtime._condition:
            runtime._poll_locked(.1)  # Dispatches the real Recording On row with fake sources.
        self.assertTrue(runtime.recording)
        paths = runtime.recorder.paths
        snapshot = json.loads(paths.metadata_json.read_text())['experiment']
        self.assertEqual(snapshot['state_at_recording_start'], 'running')
        self.assertEqual(parse_worksheet((paths.directory / 'main_sequence.csv').read_text(),
                                        (paths.directory / 'fail_safe.csv').read_text()),
                         parse_worksheet(MAIN_CSV, FAIL_SAFE_CSV))
        runtime.set_recording(False)

    def test_disabled_sources_create_neither_raw_files_nor_merged_export_columns(self):
        self.sources[0] = core.DisabledSource('esp32', .1, core.SimulatedEsp32Source.expected_fields)
        runtime = self.runtime()
        runtime.set_recording(True)
        recorder = runtime.recorder
        runtime.set_recording(False)
        self.assertNotIn('esp32', recorder.paths.source_csvs)
        self.assertNotIn('ed593', recorder.paths.source_csvs)  # Also configured off in this fixture.
        self.assertFalse((recorder.directory / 'esp32_raw.csv').exists())
        self.assertFalse((recorder.directory / 'ed593_raw.csv').exists())
        for path in (recorder.paths.merged_csv, recorder.paths.export_csv):
            lines = [line for line in path.read_text().splitlines() if not line.startswith('#')]
            self.assertFalse(any(column.startswith(('esp32_', 'ed593_')) for column in lines[0].split(',')))
            self.assertIn('stepper_mode', lines[0])
        self.assertTrue((recorder.directory / 'stepper_raw.csv').exists())

    def test_ed593_raw_and_historical_esp32_files_remain_downloadable(self):
        root = Path(self.directory.name).resolve()
        run = root / 'saved-run'
        run.mkdir()
        for name in ('ed593_raw.csv', 'esp32_raw.csv'):
            path = run / name
            path.write_text('timestamp,value\n')
            self.assertEqual(resolve_artifact(root, run.name, name), path)

    def test_recording_stop_queues_final_files_and_does_not_wait_for_upload(self):
        runtime = self.runtime()
        runtime.recording_uploader = RecordingUploader(Path(self.directory.name), 'drive:')
        uploader = runtime.recording_uploader
        entered, release = threading.Event(), threading.Event()
        def copy(directory):
            self.assertTrue((directory / 'export.csv').is_file())
            saved = parse_worksheet((directory / 'main_sequence.csv').read_text(),
                                    (directory / 'fail_safe.csv').read_text())
            self.assertEqual(saved.main, runtime.experiment.program)
            self.assertEqual(saved.fail_safe, runtime.experiment.fail_safe_program)
            self.assertIsNotNone(json.loads((directory / 'metadata.json').read_text())['stopped_iso'])
            self.assertTrue((directory / 'summary.json').is_file())
            entered.set()
            if not release.wait(2):
                raise RuntimeError('test did not release the upload')
        with patch.object(uploader, '_copy', side_effect=copy):
            uploader.start()
            try:
                runtime.set_recording(True)
                result = runtime.set_recording(False)
                self.assertFalse(result['recording'])
                self.assertTrue(entered.wait(1))
                runtime.set_recording(True)  # A new test can record during upload.
                with runtime._condition:
                    runtime._poll_locked(.1)
                self.assertTrue(runtime.recording)
                self.assertEqual(runtime.run_state_locked()['recording_upload']['state'], 'uploading')
            finally:
                release.set()
                uploader.close()
