"""Stop barriers through production command paths; no hardware I/O."""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from functools import wraps
import json
from io import BytesIO
from pathlib import Path
import threading
import unittest
from unittest.mock import patch

import supervisor_core as core
from motion_order import MotionOrder, MotionSupersededError
import test_backend_boundary as boundary
from dashboard_app.http import build_handler


class MotionOrderTests(unittest.TestCase):
    def runtime(self):
        fixture = boundary.BackendTests('test_direction_mapping_and_move_identity_survive_poll')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        runtime = fixture.runtime()
        return runtime, fixture.stepper

    def test_stop_cancels_a_delayed_run_move_and_home_before_transmission(self):
        for kind in ('run', 'move', 'home'):
            with self.subTest(kind=kind):
                runtime, controller = self.runtime()
                controller.payload.update(m=0 if kind == 'run' else 1, hc=1, st=0, mv=0, csps=295,
                                          d6=1, d8=1, lppin=67, lnpin=66)
                controller.refresh()
                blocked, release = threading.Event(), threading.Event()
                original = controller._write_command
                def delay(command, description):
                    if command.startswith((b'V1 R1', b'V1 G', b'V1 H')):
                        blocked.set()
                        if not release.wait(3):
                            raise TimeoutError('test did not release motion dispatch')
                    return original(command, description)
                controller._write_command = delay
                call = {
                    'run': lambda: runtime.set_stepper_local_run({'direction': 1}),
                    'move': lambda: runtime.move_stepper({'distance_mm': 1, 'speed_mm_s': 1, 'direction': 'forward'}),
                    'home': lambda: runtime.home_stepper({'speed_mm_s': 1}),
                }[kind]
                with ThreadPoolExecutor(max_workers=1) as pool:
                    pending = pool.submit(call)
                    self.assertTrue(blocked.wait(2))
                    try:
                        result = runtime.stop_stepper()
                        self.assertFalse(result['stepper']['stepper_moving'])
                    finally:
                        release.set()
                    with self.assertRaises(MotionSupersededError):
                        pending.result(timeout=2)
                self.assertEqual(controller.commands, [b'V1 X\n'])
                self.assertFalse(controller.status()['stepper_moving'])

    def test_browser_request_created_before_stop_or_another_session_is_rejected(self):
        runtime, controller = self.runtime()
        controller.payload.update(m=0, st=0)
        controller.refresh()
        token = runtime.devices.motion.token
        runtime.stop_stepper()
        for old in (token, MotionOrder().token):
            with self.assertRaises(MotionSupersededError):
                runtime.set_stepper_local_run({'direction': 1, 'motion_token': old})
        self.assertEqual(controller.commands, [b'V1 X\n'])
        result = runtime.set_stepper_local_run({'direction': 1, 'motion_token': runtime.devices.motion.token})
        self.assertTrue(result['stepper']['stepper_moving'])
        self.assertEqual(controller.commands[-1], b'V1 R1|2\n')

    def test_stop_remains_available_without_firmware_motion_capability(self):
        runtime, controller = self.runtime()
        controller.payload.pop('mg')
        controller.payload.update(m=0, st=0)
        controller.refresh()
        with self.assertRaisesRegex(RuntimeError, 'Update Controllino firmware'):
            runtime.set_stepper_local_run({'direction': 1})
        self.assertEqual(controller.commands, [])
        runtime.stop_stepper()
        self.assertEqual(controller.commands, [b'V1 X\n'])

    def test_http_rejects_a_late_browser_request_and_requires_motion_metadata(self):
        runtime, controller = self.runtime()
        controller.payload.update(m=0, st=0)
        controller.refresh()
        old = {'direction': 1, 'motion_token': runtime.devices.motion.token, 'motion_epoch': 1}
        handler = build_handler(runtime)
        def post(path, values):
            payload = json.dumps(values).encode()
            class Connection:
                response = bytearray()
                def makefile(self, *args):
                    return BytesIO(f'POST {path} HTTP/1.0\r\nContent-Type: application/json\r\nContent-Length: {len(payload)}\r\n\r\n'.encode() + payload)
                def sendall(self, data):
                    self.response.extend(data)
            connection = Connection()
            handler(connection, ('127.0.0.1', 123), None)
            headers, body = bytes(connection.response).split(b'\r\n\r\n', 1)
            return int(headers.split()[1]), json.loads(body)
        self.assertEqual(post('/api/stepper/stop', {})[0], 200)
        status, body = post('/api/stepper/local-run', old)
        self.assertEqual((status, body.get('outcome')), (409, 'superseded'))
        self.assertEqual(post('/api/stepper/local-run', {'direction': 1})[0], 400)
        self.assertEqual(controller.commands, [b'V1 X\n'])
        self.assertEqual(post('/api/stepper/local-run', {'direction': 0})[0], 200)
        runtime.devices.motion.flush()
        events = [json.loads(line) for line in runtime.devices.motion.log_path.read_text().splitlines()]
        self.assertTrue(any(e['origin'] == 'http:127.0.0.1' for e in events))

    def test_queued_old_motion_is_discarded_but_a_partial_line_stays_before_stop(self):
        order = MotionOrder()
        old = order.capture(epoch=1)
        stop = order.capture(stop=True)
        source = core.TcpStepperSource()
        unsent = core._StreamRequest(1, b'@1 V1 R1|1\n', motion=old)
        partial = core._StreamRequest(2, b'@2 V1 R1|1\n', offset=3, motion=old)
        halt = core._StreamRequest(3, b'@3 V1 X\n', motion=stop)
        source._outbound = deque((unsent, partial, halt))
        source._discard_superseded_locked()
        self.assertEqual(list(source._outbound), [partial, halt])
        for future in (unsent.sent, unsent.acknowledged):
            with self.assertRaises(MotionSupersededError):
                future.result()
        self.assertFalse(partial.sent.done())

    def test_reconnect_invalidates_motion_even_if_firmware_reuses_a_boot_token(self):
        runtime, controller = self.runtime()
        ticket = runtime.devices.motion.capture(epoch=1, connection=controller)
        controller._motion_connection += 1
        with self.assertRaisesRegex(MotionSupersededError, 'controller connection'):
            with runtime.devices.motion.use(ticket):
                controller._write_motion_command(b'V1 G197,197,1\n', 'move', controller.status())
        self.assertEqual(controller.commands, [])

    def test_stop_response_has_the_fresh_firmware_token_without_waiting_for_a_poll(self):
        runtime, controller = self.runtime()
        controller.payload.update(m=0, st=0)
        controller.refresh()
        result = runtime.set_stepper_local_run({'direction': 0})
        self.assertEqual(result['sample']['stepper_motion_epoch'], 2)
        self.assertEqual(result['sample']['stepper_motion_token'], runtime.devices.motion.token)

    def test_directional_stop_is_allowed_after_a_concurrent_mode_change(self):
        runtime, controller = self.runtime()
        controller.payload.update(m=1, st=4, mv=1, sps=295)
        controller.refresh()
        result = runtime.set_stepper_local_run({'direction': 0})
        self.assertFalse(result['stepper']['stepper_moving'])
        self.assertEqual(controller.commands, [b'V1 R0\n'])

    def test_usb_reports_a_stale_motion_ack_as_superseded(self):
        source = core.ControllinoUsbStepperSource()
        source.pending_command_error = 'motion_stale'
        receipt = core.CommandReceipt(source, 1, 'move', lambda p: True)
        with self.assertRaises(MotionSupersededError):
            receipt.confirmed({'stepper_status_sequence': 2})

    def test_limit_or_completion_cannot_refresh_a_delayed_browser_start(self):
        runtime, controller = self.runtime()
        controller.payload.update(m=0, st=0)
        controller.refresh()
        old = {'direction': 1, 'motion_token': runtime.devices.motion.token, 'motion_epoch': 1}
        controller.payload['mg'] = 2  # Firmware limit/completion without a dashboard Stop.
        controller.refresh()
        with self.assertRaises(MotionSupersededError):
            runtime.set_stepper_local_run(old)
        self.assertFalse(controller.status()['stepper_moving'])

    def test_motion_is_captured_before_waiting_for_the_runtime_poll_lock(self):
        runtime, controller = self.runtime()
        controller.payload.update(m=0, st=0)
        controller.refresh()
        captured = threading.Event()
        original = runtime.devices.motion.capture
        @wraps(original)
        def capture(**values):
            ticket = original(**values)
            if not ticket.stop:
                captured.set()
            return ticket
        runtime.devices.motion.capture = capture
        with ThreadPoolExecutor(max_workers=1) as pool:
            with runtime._condition:
                pending = pool.submit(runtime.set_stepper_local_run, {'direction': 1})
                self.assertTrue(captured.wait(2))
                # The same Stop barrier used by all stop entry points, while
                # telemetry still owns the runtime lock.
                runtime.devices.motion.capture(stop=True)
            with self.assertRaises(MotionSupersededError):
                pending.result(timeout=2)
        self.assertEqual(controller.commands, [])

    def test_recorded_intent_is_timestamped_and_a_full_disk_cannot_block_stop(self):
        runtime, controller = self.runtime()
        runtime.stop_stepper()
        path = runtime.devices.motion.log_path
        runtime.devices.motion.flush()
        events = [json.loads(line) for line in path.read_text().splitlines()]
        self.assertEqual([e['event'] for e in events], ['requested', 'completed'])
        self.assertTrue(all(e['timestamp_iso'] and e['session'] and e['stop'] for e in events))
        with patch.object(Path, 'open', side_effect=OSError('disk full')):
            with self.assertLogs('motion_order', level='WARNING'):
                runtime.stop_stepper()
                runtime.devices.motion.flush()
        self.assertEqual(controller.commands, [b'V1 X\n', b'V1 X\n'])

    def test_a_slow_audit_disk_does_not_delay_the_stop_command(self):
        runtime, controller = self.runtime()
        entered, release = threading.Event(), threading.Event()
        original = Path.open
        def blocked_open(path, *args, **kwargs):
            if path == runtime.devices.motion.log_path:
                entered.set()
                if not release.wait(3):
                    raise OSError('test audit disk remained blocked')
            return original(path, *args, **kwargs)
        with patch.object(Path, 'open', blocked_open), ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(runtime.stop_stepper)
            try:
                self.assertTrue(entered.wait(1))
                self.assertFalse(result.result(timeout=.3)['stepper']['stepper_moving'])
                self.assertEqual(controller.commands, [b'V1 X\n'])
            finally:
                release.set()
                runtime.devices.motion.flush()
