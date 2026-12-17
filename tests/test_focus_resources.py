"""Only simulated AppKit calls and a disposable, non-GUI pipe peer."""
from contextlib import ExitStack
import io
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import mac_focus_lite as lite


class TestResources(unittest.TestCase):
    def test_closed_session_does_not_hold_pipes_or_timers(self):
        command = [sys.executable, '-B', '-c',
                   'import sys; sys.stdin.readline()']
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              text=True) as proc:
            session = lite.Session(proc, {})
            session.schedule_finish(30)
            session.schedule_finish(60)
            timers = list(session._timers)
            with mock.patch.object(session, '_talk_locked', return_value={'ok': True}):
                self.assertTrue(session.finish()['ok'])
                self.assertTrue(session.abort()['ok'])
            self.assertTrue(proc.stdin.closed)
            self.assertTrue(proc.stdout.closed)
            self.assertIsNotNone(proc.poll())
            for timer in timers:
                timer.join(timeout=2)
                self.assertFalse(timer.is_alive())

    def test_ipc_error_after_write_is_not_safe_to_replay(self):
        proc = mock.Mock(stdin=io.StringIO(), stdout=io.StringIO())
        writer = mock.Mock(return_value=True)
        with mock.patch.object(sys, 'platform', 'darwin'), \
                mock.patch.object(lite, 'pace'), mock.patch.object(lite, 'mark_finished'), \
                mock.patch.object(lite, '_spawn_helper', return_value=proc), \
                mock.patch.object(lite.Session, '_talk_locked', side_effect=[
                    {'ok': True}, OSError('activate'), OSError('abort')]):
            with self.assertRaises(lite.FocusLiteError) as error:
                lite.begin_frame('#PI#req#test', writer)
        self.assertTrue(error.exception.frame_written)
        writer.assert_called_once()
        proc.wait.assert_called_once()
        self.assertTrue(proc.stdout.closed)

    def test_app_references_are_balanced(self):
        focus = lite._Focus.__new__(lite._Focus)
        focus.k = mock.Mock()
        focus._retained = []
        focus.keep(33)
        focus.keep(33)
        focus.release_apps()
        focus.release_apps()
        self.assertEqual(focus.k.send.call_args_list.count(
            mock.call(33, 'release', result=None)), 2)


class TestActivation(unittest.TestCase):
    def simulate(self, front=11, disabled=8, changed=False, idle=60):
        focus = mock.Mock(policy_ok=True)
        focus.pid_of.return_value = 42
        focus.frontmost_identity.return_value = {'pid': front, 'bundle': 'test'}
        focus.frontmost_pid.return_value = 99 if changed else front
        focus.wait_frontmost.return_value = True
        messages = ''.join(json.dumps({'op': op}) + '\n' for op in ('arm', 'activate'))
        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(sys, 'stdin', io.StringIO(messages)))
            stack.enter_context(mock.patch.object(lite, '_Focus', return_value=focus))
            stack.enter_context(mock.patch.object(lite, '_disabled_keyboard_taps',
                                                  return_value=disabled))
            stack.enter_context(mock.patch.object(lite, 'host_idle_seconds', return_value=idle))
            stack.enter_context(mock.patch.object(lite, 'load_remembered', return_value={}))
            for name in ('save_remembered', 'clear_left_front'):
                stack.enter_context(mock.patch.object(lite, name))
            reply = stack.enter_context(mock.patch.object(lite, '_reply'))
            lite._helper_loop()
        focus.release_apps.assert_called_once()
        armed = reply.call_args_list[0].args[0]
        if armed['ok']:
            self.assertEqual(armed['disabled_taps'], disabled)
        return focus, reply.call_args.args[0]

    def test_recent_input_before_handoff_does_not_delay_delivery(self):
        with mock.patch.object(lite.time, 'sleep', side_effect=AssertionError('unexpected idle wait')):
            focus, result = self.simulate(idle=0.1)
        self.assertTrue(result['ok'])
        focus.activate.assert_called_once()

    def test_new_input_during_handoff_still_stops_activation(self):
        with mock.patch.object(lite.time, 'sleep', side_effect=AssertionError('unexpected idle wait')):
            focus, result = self.simulate(idle=0)
        self.assertEqual(result['stage'], 'interrupted')
        focus.activate.assert_not_called()

    def test_background_client_needs_no_accessory_activation(self):
        focus, result = self.simulate()
        self.assertTrue(result['ok'])
        focus.take_focus.assert_not_called()
        focus.activate.assert_called_once()

    def test_foreground_client_still_needs_an_inactive_edge(self):
        with mock.patch.object(lite.os, 'getpid', return_value=11):
            focus, _ = self.simulate(front=42, changed=True)
        focus.take_focus.assert_called_once()

    def test_client_already_front_is_not_a_failed_restore(self):
        focus = mock.Mock()
        focus.pid_of.return_value = 42
        focus.frontmost_pid.return_value = 42
        state = {'target': object(), 'client_was_front': True, 'previous': {}}
        with mock.patch.object(lite, 'clear_left_front') as clear, \
                mock.patch.object(lite, 'mark_left_front') as mark:
            result = lite._restore(focus, state)
        self.assertEqual(result['stage'], 'unchanged')
        clear.assert_called_once()
        mark.assert_not_called()
        focus.activate.assert_not_called()

    def test_changed_foreground_prevents_activation(self):
        focus, result = self.simulate(changed=True)
        self.assertEqual(result['stage'], 'interrupted')
        focus.activate.assert_not_called()

    def test_tap_warning_and_stop_boundaries(self):
        self.assertEqual(lite.MAX_DISABLED_KEYBOARD_TAPS, 128)
        for count in (63, 64, 127):
            with self.subTest(count=count):
                focus, result = self.simulate(disabled=count)
                self.assertTrue(result['ok'])
                focus.activate.assert_called_once()
                with mock.patch.object(sys, 'stderr', io.StringIO()) as output:
                    lite._warn_keyboard_taps(count)
                self.assertEqual(bool(output.getvalue()), count >= 64)

    def test_stop_before_arming_at_tap_limit(self):
        focus, result = self.simulate(front=42, disabled=lite.MAX_DISABLED_KEYBOARD_TAPS)
        self.assertEqual(result['stage'], 'tap_limit')
        focus.take_focus.assert_not_called()
        focus.activate.assert_not_called()
