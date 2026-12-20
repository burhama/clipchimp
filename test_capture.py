"""Windows regression tests. No real hooks, input, windows, desktop grabs or clipboard access."""
import ctypes
import queue
import time
import unittest
from unittest.mock import Mock, patch

import clipchimp as c


DOWN, UP = c.WM_MBUTTONDOWN, c.WM_MBUTTONUP
PRESS, RELEASE = c.MOUSEEVENTF_MIDDLEDOWN, c.MOUSEEVENTF_MIDDLEUP
BOX = (10, 20, 50, 60)


class CaptureTests(unittest.TestCase):
    def setUp(self):
        api = patch.object(c, "user32")
        self.api = api.start()
        self.addCleanup(api.stop)
        self.api.GetAsyncKeyState.return_value = 0
        self.api.CallNextHookEx.return_value = 0
        self.hook = c.HookThread()
        self.now = time.monotonic()
        self.sent = []

        def send(*flags):
            self.assertFalse(self.hook.lock.locked())
            self.sent.extend(flags)
            return len(flags)
        self.hook.send_middle = send

        self.app = app = c.ClipChimpApp.__new__(c.ClipChimpApp)
        app.root, app.outline = Mock(), Mock()
        app.root.winfo_children.return_value = []
        app.hook, app.watchdog = self.hook, c.OverlayWatchdog()
        app.selftest = app.escape_down = False
        app.last_drag_revision = -1
        app.annotator = app.pending_rect = None
        app.actions = queue.Queue()

    def event(self, message, point=(10, 20), delay=0):
        return self.hook.consume(message, point, self.now + delay)

    def drag(self):
        for message in (DOWN, UP, DOWN):
            self.assertTrue(self.event(message))
        self.assertTrue(self.hook.dragging)

    def test_bounce_is_not_a_double_click(self):
        self.event(DOWN)
        self.event(DOWN)
        self.assertFalse(self.hook.dragging)
        self.event(UP)
        self.hook.service_once(self.now + 1)
        self.assertEqual(self.sent, [PRESS, RELEASE])

    def test_late_worker_does_not_start_a_drag(self):
        self.event(DOWN)
        self.event(UP)
        self.assertFalse(self.event(DOWN, delay=0.5))
        self.assertFalse(self.event(UP, delay=0.6))
        self.assertFalse(self.hook.dragging)
        self.hook.service_once(self.now + 1)
        self.assertEqual(self.sent, [PRESS, RELEASE])

    def test_release_racing_with_replay(self):
        def send(*flags):
            if flags == (PRESS,):
                self.assertTrue(self.event(UP))  # release before the replayed down arrives
            self.sent.extend(flags)
            return len(flags)
        self.hook.send_middle = send
        self.event(DOWN)
        self.hook.service_once(self.now + 1)
        self.assertEqual(self.sent, [PRESS, RELEASE])
        self.assertIsNone(self.hook.held_since)

    def test_partial_replay_releases_button(self):
        self.event(DOWN)
        self.event(UP)
        self.hook.send_middle = Mock(return_value=1)
        self.hook.service_once(self.now + 1)
        self.assertEqual(self.hook.send_middle.call_args_list[-1].args, (RELEASE,))

    def test_long_press_preserves_normal_release(self):
        self.event(DOWN)
        self.hook.service_once(self.now + 1)
        self.assertFalse(self.event(UP))
        self.hook.service_once(self.now + c.HOLD_TIMEOUT + 2)
        self.assertEqual(self.sent, [PRESS])

    def test_lost_hold_release_is_bounded(self):
        self.event(DOWN)
        self.hook.service_once(self.now + 1)
        self.hook.service_once(self.now + c.HOLD_TIMEOUT + 2)
        self.assertEqual(self.sent, [PRESS, RELEASE])

    def test_quit_releases_own_hold(self):
        self.event(DOWN)
        self.hook.service_once(self.now + 1)
        self.hook.stop()
        self.hook.service_once(self.now + 2)
        self.assertEqual(self.sent, [PRESS, RELEASE])

    def test_small_drag_and_stale_replay(self):
        self.drag()
        self.event(UP, (13, 60))
        self.assertFalse(self.hook.busy)
        self.event(DOWN, delay=0.3)
        self.hook.service_once(self.now + 0.5)
        self.assertEqual(self.sent, [])

    def test_interruption_passes_other_buttons(self):
        for message in (c.WM_LBUTTONDOWN, c.WM_RBUTTONDOWN, DOWN):
            self.drag()
            self.assertFalse(self.event(message))
            self.assertFalse(self.hook.dragging)
            self.assertFalse(self.event(UP))
            self.assertIsNone(self.hook.pop_completed())

    def test_late_release_cannot_capture(self):
        self.drag()
        self.assertFalse(self.event(UP, (50, 60), c.DRAG_TIMEOUT + 1))
        self.assertIsNone(self.hook.pop_completed())

    def test_pause_clears_outline(self):
        self.drag()
        self.app.poll_capture()
        self.hook.paused.set()
        self.app.poll_capture()
        self.app.outline.hide.assert_called_once()
        self.assertFalse(self.event(DOWN))
        self.assertFalse(self.hook.dragging)

    def test_escape_clears_drag_and_pending_capture(self):
        self.drag()
        self.api.GetAsyncKeyState.return_value = 0x8000
        self.app.poll_capture()
        self.assertFalse(self.hook.dragging)
        self.api.GetAsyncKeyState.return_value = 0
        self.drag()
        self.event(UP, (50, 60))
        self.app.poll_capture()
        self.assertEqual(self.app.pending_rect, BOX)
        delayed = self.app.root.after.call_args.args[1]
        self.api.GetAsyncKeyState.return_value = 0x8000
        self.app.poll_capture()
        with patch.object(c, "capture_region") as capture:
            delayed()
            capture.assert_not_called()
        self.assertFalse(self.hook.busy)

    def test_capture_and_dialog_block_reentry(self):
        self.drag()
        self.event(UP, (50, 60))
        self.assertFalse(self.event(DOWN))
        self.assertEqual(self.hook.pop_completed(), BOX)
        self.app.update_regions(BOX, (0, 0, 100, 15))
        self.app.suspend_clickaway(True)
        self.assertFalse(self.event(DOWN))
        self.assertFalse(self.event(c.WM_LBUTTONDOWN, (80, 70)))
        self.app.suspend_clickaway(False)
        self.assertFalse(self.event(c.WM_LBUTTONDOWN, (5, 5)))
        self.assertFalse(self.event(c.WM_LBUTTONDOWN, (30, 40)))
        self.assertTrue(self.event(c.WM_LBUTTONDOWN, (80, 70)))
        self.app.update_regions(BOX, (0, 0, 100, 15))
        self.assertFalse(self.event(c.WM_LBUTTONDOWN, (80, 70)))
        self.app.close_annotation()
        self.assertFalse(self.hook.finalize_event.is_set())
        self.drag()

    def test_unfocused_escape_respects_modal_and_recording(self):
        self.app.update_regions(BOX, None)
        self.app.annotator = editor = Mock()
        self.app.root.focus_displayof.return_value = None
        for dialog, recording in ((True, None), (False, Mock()), (False, None)):
            self.app.suspend_clickaway(dialog)
            editor.recorder = recording
            self.api.GetAsyncKeyState.return_value = 0
            self.app.poll_capture()
            self.api.GetAsyncKeyState.return_value = 0x8000
            self.app.poll_capture()
            if dialog or recording:
                editor.escape.assert_not_called()
        editor.escape.assert_called_once()

    def test_partial_editor_removed_before_error(self):
        self.app.pending_rect = BOX
        window = Mock(spec=c.tk.Toplevel)
        self.app.root.winfo_children.return_value = [window]
        self.app.update_regions(BOX, None)
        def report(exc):
            window.withdraw.assert_called_once()
            window.destroy.assert_called_once()
            self.assertFalse(self.hook.busy)
        self.app.report_error = Mock(side_effect=report)
        with patch.object(c, "capture_region"), patch.object(c, "FrameAnnotator", side_effect=ValueError):
            self.app.open_pending_region(BOX)
        self.app.report_error.assert_called_once()
        self.assertIsNone(self.app.watchdog.beat)

    def test_save_error_cannot_leave_a_frozen_frame(self):
        self.app.annotator = editor = Mock()
        self.app.update_regions(BOX, None)
        self.app.report_error = Mock()
        def storage():
            editor.destroy.assert_called_once()
            self.assertFalse(self.hook.busy)
            raise OSError
        with patch.object(c, "unique_output_path", storage):
            self.app.finish(Mock())
        self.app.report_error.assert_called_once()

    def test_exception_in_poll_does_not_stop_polling(self):
        self.app.poll_capture = Mock(side_effect=ValueError)
        with self.assertRaises(ValueError):
            self.app.poll()
        self.app.root.after.assert_called_once_with(25, self.app.poll)

    def test_replays_bypass_recognition_and_next_hook_runs_unlocked(self):
        info = c.HookThread.MSLLHOOKSTRUCT()
        info.flags, info.dwExtraInfo = c.LLMHF_INJECTED, c.REPLAY_TAG
        self.api.CallNextHookEx.side_effect = lambda *_: int(self.hook.lock.locked())
        with patch.object(c, "ACCEPT_INJECTED", True):
            self.assertEqual(self.hook.callback(0, DOWN, ctypes.addressof(info)), 0)
        self.assertIsNone(self.hook.first_down)
        self.drag()
        info.flags = 0
        self.assertEqual(self.hook.callback(0, c.WM_MOUSEMOVE, ctypes.addressof(info)), 0)

    def test_watchdog_only_trips_on_stalled_overlay(self):
        guard = self.app.watchdog
        for beat in (None, 1):
            guard.beat = beat
            guard.done.wait = Mock(side_effect=[False] * (c.OVERLAY_STALL_SECONDS + 1) + [True])
            with patch.object(c.os, "_exit") as leave:
                guard.run()
                self.assertEqual(leave.call_count, int(beat is not None))
