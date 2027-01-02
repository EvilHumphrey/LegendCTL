"""Real-window check that Dear PyGui's callbacks run on the window's own thread.

Runs outside unittest discovery (no ``test_`` prefix), in a process of its own,
from ``test_app_shell_settings_integration``. The mocked tests can't see whether
Dear PyGui itself respects ``manual_callback_management``.
"""

from __future__ import annotations

import threading
import unittest
from unittest.mock import patch

import dearpygui.dearpygui as dpg

from tests.r2_shell_test_helpers import make_shell
from zd_app.models import AppSettings


class IsolatedClicksOnWindowThreadTest(unittest.TestCase):
    def test_callbacks_run_between_frames(self) -> None:
        shell = make_shell(
            settings_service=None, settings=AppSettings(first_run_acknowledged=True)
        )
        ran: list[tuple[int, bool]] = []
        rendering = [False]
        render = dpg.render_dearpygui_frame

        def one_frame() -> None:
            rendering[0] = True
            render()
            rendering[0] = False

        def called(*_args) -> None:
            ran.append((threading.get_ident(), rendering[0]))
            if len(ran) < 3:
                dpg.set_frame_callback(dpg.get_frame_count() + 1, called)
            else:
                dpg.stop_dearpygui()

        def opened() -> None:
            dpg.set_frame_callback(dpg.get_frame_count() + 5, called)

        with patch.object(shell, "_emit_session_start_event", opened), patch.object(
            dpg, "render_dearpygui_frame", one_frame
        ):
            shell.run()
        self.assertEqual(ran, [(threading.get_ident(), False)] * 3)


if __name__ == "__main__":
    unittest.main()
