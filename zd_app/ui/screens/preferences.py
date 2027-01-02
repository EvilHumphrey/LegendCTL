"""Application preferences screen."""

from __future__ import annotations

import os
from pathlib import Path

import dearpygui.dearpygui as dpg

from zd_app.i18n import DEFAULT_LOCALE, SUPPORTED_LOCALES, t
from zd_app.models import VALID_LOGGING_VERBOSITIES
from zd_app.storage._output_guards import expand_output_path, lexical_output_path
from zd_app.storage.settings_store import _default_user_data_dir
from zd_app.ui.fonts import font_for
from zd_app.ui.pages.kit import CONTROL_WIDTH, Page
from zd_app.ui.typography import screen_title


# Canonical logging-verbosity values, in display order. The settings.json
# stores the canonical value (e.g. "Normal"); the combo shows the localized
# label via t(LOGGING_VERBOSITY_KEY_FOR[value]).
LOGGING_VERBOSITY_VALUES: tuple[str, ...] = VALID_LOGGING_VERBOSITIES
LOGGING_VERBOSITY_KEY_FOR: dict[str, str] = {
    "Off": "settings.logging_verbosity.off",
    "Quiet": "settings.logging_verbosity.quiet",
    "Normal": "settings.logging_verbosity.normal",
    "Verbose": "settings.logging_verbosity.verbose",
}


def diagnostics_bundle_dir_display_value(path_value: str) -> str:
    try:
        expanded = lexical_output_path(path_value)
        default_root = lexical_output_path(_default_user_data_dir())
        env_root = _env_root_for_default(default_root)
        if env_root is None:
            return path_value
        env_name, env_base = env_root
        relative_to_default = expanded.relative_to(default_root)
        default_relative_to_env = default_root.relative_to(env_base)
    except ValueError:
        return path_value

    parts = [f"%{env_name}%", *default_relative_to_env.parts, *relative_to_default.parts]
    return "\\".join(parts)


def diagnostics_bundle_dir_storage_value(display_value: str) -> str:
    return os.path.expandvars(display_value)


COLOR_CHOICES = ("system", "light", "dark")
COLORS_TAG = "preferences_colors_combo"


def diagnostics_bundle_dir_open_target(path_value: str) -> Path:
    return Path(expand_output_path(path_value))


def _env_root_for_default(default_root: Path) -> tuple[str, Path] | None:
    default_resolved = lexical_output_path(default_root)
    for env_name in ("APPDATA", "LOCALAPPDATA"):
        env_value = os.environ.get(env_name)
        if not env_value:
            continue
        try:
            env_root = lexical_output_path(env_value)
            default_resolved.relative_to(env_root)
        except ValueError:
            continue
        return env_name, env_root
    return None


def _color_label(colors: str) -> str:
    return t(f"settings.app.colors.{colors}")


def refresh_colors(shell) -> None:
    """After the switch at the top was used while this page is open."""

    if dpg.does_item_exist(COLORS_TAG):
        dpg.set_value(COLORS_TAG, _color_label(shell.settings.colors))


def build(shell, parent: str) -> None:
    settings = shell.settings
    page = Page(None, lambda: None)
    languages = {t(f"language.{locale}"): locale for locale in SUPPORTED_LOCALES}
    language = settings.language if settings.language in SUPPORTED_LOCALES else DEFAULT_LOCALE
    colors = {_color_label(choice): choice for choice in COLOR_CHOICES}
    amounts = {t(LOGGING_VERBOSITY_KEY_FOR[value]): value for value in LOGGING_VERBOSITY_VALUES}
    with dpg.child_window(parent=parent, autosize_x=True, autosize_y=True, border=False):
        screen_title(t("preferences.title"))
        dpg.add_spacer(height=4)
        with page.rows():
            with page.row(t("settings.app.language_label")):
                picker = dpg.add_combo(
                    items=list(languages), default_value=t(f"language.{language}"),
                    width=CONTROL_WIDTH,
                    callback=lambda _s, value: shell.update_language(languages.get(value, "en")),
                )
                # Each language is in its own letters, whichever one is used now.
                if (font := font_for("body", "zh-CN")) is not None:
                    dpg.bind_item_font(picker, font)
            with page.row(t("settings.app.colors_label")):
                dpg.add_combo(
                    items=list(colors), default_value=_color_label(settings.colors),
                    width=CONTROL_WIDTH, tag=COLORS_TAG,
                    callback=lambda _s, value: shell.update_colors(colors[value]),
                )
            with page.row(t("settings.app.logging_verbosity_label"), t("settings.app.logging.about")):
                dpg.add_combo(
                    items=list(amounts), width=CONTROL_WIDTH,
                    default_value=t(
                        LOGGING_VERBOSITY_KEY_FOR.get(
                            settings.logging_verbosity, "settings.logging_verbosity.normal"
                        )
                    ),
                    tag="preferences_logging_verbosity_combo",
                    callback=lambda _s, value: shell.update_setting(
                        "logging_verbosity", amounts.get(value, "Normal")
                    ),
                )
            with page.row(
                t("settings.app.diagnostic_bundle_location"), t("settings.app.bundle.about")
            ):
                dpg.add_input_text(
                    default_value=diagnostics_bundle_dir_display_value(
                        settings.diagnostics_bundle_dir
                    ),
                    width=CONTROL_WIDTH, tag="preferences_diagnostics_bundle_dir_input",
                    callback=lambda _s, value: shell.update_setting(
                        "diagnostics_bundle_dir", diagnostics_bundle_dir_storage_value(value)
                    ),
                )
                dpg.add_button(
                    label=t("settings.app.diagnostic_bundle_open_folder"), height=32,
                    tag="preferences_diagnostics_bundle_open_folder_button",
                    callback=lambda: shell.open_diagnostics_bundle_folder(),
                )
            with page.row(
                t("settings.app.restore_defaults"), t("settings.app.restore_defaults.about")
            ):
                dpg.add_button(
                    label=t("settings.app.restore_defaults.button"), height=32,
                    callback=lambda: shell.restore_app_defaults(),
                )
