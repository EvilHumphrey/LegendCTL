"""One fresh real-render child per font-pressure proxy screen-matrix cell."""

from __future__ import annotations

import unittest

from tests.isolated_font_scale_proxy_common import (
    SCREEN_CELLS,
    MatrixCell,
    assert_diagnostics_anchor,
    assert_every_controller_page_fits,
    assert_page_fits,
    assert_restore_points_scroll_discipline,
    boot_cell,
    switch_and_settle,
)
from zd_app.ui.screens import live_input


class IsolatedFontScaleProxyScreenTest(unittest.TestCase):
    """Opens the controller's pages and the fullest other ones in one real window."""

    def _run_cell(self, cell: MatrixCell) -> None:
        with boot_cell(cell, title="font-pressure screen matrix") as (shell, _temp_root):
            assert_every_controller_page_fits(self, shell, case=cell)
            cell.announce("Live Input")
            switch_and_settle(shell, "live_input")
            assert_page_fits(self, live_input.ROOT, case=cell, surface="Live Input")
            assert_diagnostics_anchor(self, shell, case=cell)
            switch_and_settle(shell, "restore_points")
            assert_restore_points_scroll_discipline(self, case=cell)


def _install_cell_methods() -> None:
    for cell in SCREEN_CELLS:
        def test_method(self, cell=cell) -> None:
            self._run_cell(cell)

        test_method.__name__ = cell.child_method
        test_method.__qualname__ = f"{IsolatedFontScaleProxyScreenTest.__name__}.{cell.child_method}"
        setattr(IsolatedFontScaleProxyScreenTest, cell.child_method, test_method)


_install_cell_methods()


if __name__ == "__main__":
    unittest.main()
