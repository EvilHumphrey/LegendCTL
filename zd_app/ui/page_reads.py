"""Reads a page needs when it opens, kept off the window's thread."""

from __future__ import annotations

from typing import Any, Callable, Optional

from zd_app.services.settings_service import profile_number


def read_for_page(
    shell, read: Callable[[], Any], done: Callable[[Any], None], *, rebuild: bool = True
) -> bool | None:
    """Run ``read`` as a HID job and hand what it returned or raised to ``done``.

    Meant to be called while the page is being built. Returns whether ``done`` was
    called already, which it is without a worker thread. Otherwise the page shows
    that it's reading, and is built again once the answer is there and it's still
    open. ``None`` if another controller job is running: then ``done`` isn't called.
    """

    screen = getattr(shell, "current_screen", None)
    building = True
    answered = False

    def on_done(outcome: Any) -> None:
        nonlocal answered
        answered = True
        done(outcome)
        if rebuild and not building and getattr(shell, "current_screen", None) == screen:
            shell.rebuild_current_screen()

    run_job = getattr(shell, "_run_hid_job", None)
    if callable(run_job):
        if run_job(read, on_done) is False:
            return None
    else:
        try:
            outcome = read()
        except Exception as exc:  # noqa: BLE001 - `done` tells the page
            outcome = exc
        on_done(outcome)
    building = False
    return answered


def writes_begun(shell) -> Optional[int]:
    """How many times this app began to send the controller a setting."""

    return getattr(getattr(shell, "settings_service", None), "setting_writes_begun", None)


def last_sent(shell) -> tuple[object, object]:
    """Changes when this app sends a setting. A page's read is outdated after.

    It changes again when the send is done, because one that hangs can still arrive.
    """

    service = getattr(shell, "settings_service", None)
    return writes_begun(shell), getattr(service, "last_setting_sent_at", None)


def as_of(shell, sent: Optional[tuple[object, object]] = None) -> tuple[object, ...]:
    """To keep with a page's read when it's done, and compare later. Not the same: outdated.

    ``sent`` is ``last_sent`` from before that read. The other part changes when a
    later read finds something else, because then another app changed it, the next
    when the connection was lost and came back too quickly to see, and the last one
    with the controller's profile, which a new connection picks by itself.
    """

    service = getattr(shell, "settings_service", None)
    return (
        sent or last_sent(shell),
        getattr(service, "answers_changed", None),
        getattr(shell, "connections_lost", 0),
        profile_number(service),
    )


__all__ = ["as_of", "last_sent", "read_for_page", "writes_begun"]
