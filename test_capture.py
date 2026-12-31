"""Windows regression tests. No real hooks, input, windows, desktop grabs or clipboard access."""
import ctypes
import hashlib
import json
from pathlib import Path
import queue
import tempfile
import threading
import time
import unittest
import uuid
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

    def test_drag_press_commits_text_and_uses_full_resolution(self):
        editor = c.FrameAnnotator.__new__(c.FrameAnnotator)
        editor.tool, editor.recorder, editor.zoom = "rect", None, 3
        editor.toolbar_items = {"drag": (10, 10, 90, 54)}
        editor.base = c.Image.new("RGBA", (100, 66), "navy")
        editor.layer = c.Image.new("RGBA", editor.base.size)
        editor.drop_text = Mock(side_effect=lambda: editor.layer.putpixel((9, 12), (255, 0, 0, 255)))
        editor.on_finish = Mock()
        editor.toolbar_press(Mock(x=20, y=14))
        editor.drop_text.assert_called_once()
        image, = editor.on_finish.call_args.args
        self.assertTrue(editor.on_finish.call_args.kwargs["drag"])
        self.assertEqual(image.size, editor.base.size)
        self.assertEqual(image.getpixel((9, 12)), (255, 0, 0, 255))
        editor.recorder = Mock()
        editor.toolbar_press(Mock(x=20, y=14))
        editor.on_finish.assert_called_once()
        self.assertEqual(editor.tool, "rect")

    def test_drag_starts_before_encoding_and_preserves_clipboard_formats(self):
        event = "Local\\ClipTest-" + uuid.uuid4().hex
        self.app.annotator = editor = Mock()
        self.app.report_error = Mock()
        self.app.update_regions(BOX, None)
        self.api.GetAsyncKeyState.return_value = 0x8000
        image = c.Image.new("RGBA", (100, 66), "#4c3622")
        offers = []
        dragged = threading.Event()
        started = threading.Event()
        save = c.save_png
        def encode(image, level):
            self.assertTrue(started.wait(2))
            return save(image, level)
        def offer(data, source, effects):
            signal = c.win32event.OpenEvent(c.win32con.SYNCHRONIZE, False, event)
            self.assertEqual(c.win32event.WaitForSingleObject(signal, 0), 0)
            signal.Close()
            editor.destroy.assert_called_once()
            self.assertFalse(self.hook.busy)
            self.assertIsNone(self.app.watchdog.beat)
            self.assertEqual(effects, c.DROPEFFECT_COPY)
            fmt = (c.win32con.CF_HDROP, None, c.pythoncom.DVASPECT_CONTENT, -1, c.pythoncom.TYMED_HGLOBAL)
            data.QueryGetData(fmt)
            self.assertEqual(list(data.EnumFormatEtc(c.pythoncom.DATADIR_GET)), [fmt])
            started.set()
            buf = data.GetData(fmt).data
            offset = int.from_bytes(buf[:4], "little")
            paths = buf[offset:len(buf) & ~1].decode("utf-16-le").rstrip("\0").split("\0")
            self.assertEqual(len(paths), 1)
            with c.Image.open(paths[0]) as saved:
                self.assertEqual(saved.tobytes(), image.tobytes())
            offers.append(paths[0])
            dragged.set()
            return 0
        with tempfile.TemporaryDirectory() as temp, patch.object(c, "clips_directory", return_value=Path(temp)), \
                patch.object(c, "IMAGE_DRAG_EVENT", event), patch.object(c, "save_png", encode), \
                patch.object(c.pythoncom, "DoDragDrop", side_effect=offer) as ole, \
                patch.object(c, "win32clipboard") as clipboard:
            clipboard.RegisterClipboardFormat.return_value = 40000
            clipboard.OpenClipboard.side_effect = lambda: self.assertTrue(dragged.wait(2))
            self.app.finish(image, drag=True)
            self.app.report_error.assert_not_called()
            ole.assert_called_once()
            with self.assertRaises(c.win32api.error):
                c.win32event.OpenEvent(c.win32con.SYNCHRONIZE, False, event)
            record = json.loads((Path(temp) / "latest.json").read_text())
            self.assertEqual(offers, [record["path"]])
            png = Path(offers[0]).read_bytes()
            self.assertEqual(record["sha256"], hashlib.sha256(png).hexdigest())
            formats = dict(call.args for call in clipboard.SetClipboardData.call_args_list)
            self.assertEqual(formats[c.win32con.CF_UNICODETEXT], offers[0])
            self.assertEqual(formats[40000], png)
            self.assertTrue(formats[c.win32con.CF_DIB])
            self.assertEqual(len(list(Path(temp).glob("*.png"))), 1)
            self.app.finish(image)
            ole.assert_called_once()
            self.assertEqual(len(list(Path(temp).glob("*.png"))), 2)
            self.assertEqual(clipboard.CloseClipboard.call_count, 2)

    def test_native_drag_release_and_cancel(self):
        source = c.ImageDrag()
        left = c.win32con.MK_LBUTTON
        self.assertEqual(source.QueryContinueDrag(False, left), c.winerror.S_OK)
        self.assertEqual(source.QueryContinueDrag(False, 0), c.winerror.DRAGDROP_S_DROP)
        self.assertEqual(source.QueryContinueDrag(True, left), c.winerror.DRAGDROP_S_CANCEL)
        self.assertEqual(source.QueryContinueDrag(False, left | c.win32con.MK_RBUTTON), c.winerror.DRAGDROP_S_CANCEL)
        self.assertEqual(source.GiveFeedback(1), c.winerror.DRAGDROP_S_USEDEFAULTCURSORS)
        with patch.object(c.pythoncom, "DoDragDrop") as ole:
            c.drag_image_file(c.Future())
            ole.assert_not_called()

    def test_bad_save_never_returns_a_partial_drop(self):
        saved = c.Future()
        saved.set_exception(OSError("Storage unavailable"))
        data = c.wrap(c.DragFile(saved), c.pythoncom.IID_IDataObject)
        with self.assertRaises(c.pythoncom.com_error) as caught:
            data.GetData(c.DragFile.format)
        self.assertEqual(caught.exception.hresult, c.winerror.STG_E_READFAULT)
        with self.assertRaises(c.pythoncom.com_error) as caught:
            data.QueryGetData((c.win32con.CF_TEXT,) + c.DragFile.format[1:])
        self.assertEqual(caught.exception.hresult, c.winerror.DV_E_FORMATETC)

    def lasso_editor(self):
        editor = c.FrameAnnotator.__new__(c.FrameAnnotator)
        editor.tool, editor.zoom, editor.recorder, editor.placing = "lasso", 1.0, None, None
        editor.base = c.Image.new("RGBA", (100, 80), "navy")
        editor.layer = c.Image.new("RGBA", editor.base.size)
        editor.layer.paste((255, 0, 0, 255), (10, 10, 30, 20))
        editor.layer.paste((0, 255, 0, 95), (60, 10, 70, 20))
        editor.history, editor.future, editor.offset = [], [], (0, 0)
        editor.start = editor.last = editor.loop = editor.picked = editor.moving = None
        editor.set_cursor = editor.refresh = editor.draw_overlays = Mock()
        return editor

    def lasso(self, editor, *points):
        with patch.object(c.ImageTk, "PhotoImage"):
            editor.press(Mock(x=points[0][0], y=points[0][1]))
            for x, y in points[1:]:
                editor.move(Mock(x=x, y=y))
            editor.release(Mock(x=points[-1][0], y=points[-1][1]))

    def test_lasso_moves_a_piece_and_undoes_in_one_step(self):
        editor = self.lasso_editor()
        before, base = editor.layer.copy(), editor.base.tobytes()
        self.lasso(editor, (20, 5), (40, 5), (40, 25), (20, 25))
        self.assertEqual((editor.layer.tobytes(), editor.history), (before.tobytes(), []))
        self.lasso(editor, (25, 15), (25, 45))
        want = before.copy()
        want.paste((0, 0, 0, 0), (20, 10, 30, 20))
        want.paste((255, 0, 0, 255), (20, 40, 30, 50))
        self.assertEqual(editor.layer.tobytes(), want.tobytes())
        self.assertEqual(editor.base.tobytes(), base)
        self.assertEqual(len(editor.history), 1)
        self.assertEqual(editor.history[0][1].tobytes(), before.tobytes())
        self.lasso(editor, (25, 45), (25, 15))
        self.assertEqual(editor.layer.tobytes(), before.tobytes())

    def test_lasso_never_takes_what_it_passes_over(self):
        editor = self.lasso_editor()
        self.lasso(editor, (5, 5), (40, 5), (40, 25), (5, 25))
        self.lasso(editor, (20, 15), (65, 15))
        self.lasso(editor, (65, 15), (20, 60))
        self.assertEqual(editor.layer.getpixel((65, 15)), (0, 255, 0, 95))
        self.assertEqual(editor.layer.crop((10, 55, 30, 65)).getcolors(), [(200, (255, 0, 0, 255))])

    def test_lasso_can_be_called_off(self):
        editor = self.lasso_editor()
        before = editor.layer.tobytes()
        self.lasso(editor, (80, 50), (90, 50), (90, 60))
        self.assertIsNone(editor.picked)
        self.lasso(editor, (5, 5), (40, 5), (40, 25), (5, 25))
        with patch.object(c.ImageTk, "PhotoImage"):
            editor.press(Mock(x=20, y=15))
        editor.move(Mock(x=50, y=50))
        editor.on_cancel = Mock()
        editor.escape()
        editor.release(Mock(x=50, y=50))
        self.assertEqual((editor.layer.tobytes(), editor.history), (before, []))
        editor.on_cancel.assert_not_called()
        editor.escape()
        editor.on_cancel.assert_called_once()

    def test_loop_drawn_past_its_start_has_no_hole(self):
        mask = c.loop_mask((50, 50), [(10, 10), (40, 10), (40, 40), (10, 40), (10, 5), (30, 5), (30, 45)])
        self.assertEqual(mask.getpixel((20, 20)), 255)
        self.assertEqual(mask.getpixel((45, 20)), 0)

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
