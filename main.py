from __future__ import annotations

import configparser
import json
import logging
from logging.handlers import RotatingFileHandler
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from copy import deepcopy
from datetime import datetime
from io import BytesIO
from pathlib import Path
from queue import Empty, SimpleQueue
from tkinter import BOTH, END, LEFT, RIGHT, X, BooleanVar, Canvas, DoubleVar, Event, Frame, Label, Menu, Misc, StringVar, TclError, Tk, Toplevel, filedialog, font, simpledialog, ttk
from tkinter.scrolledtext import ScrolledText
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones
from uuid import uuid4
from urllib.parse import quote, urlsplit

from PIL import Image, ImageDraw, ImageFont, ImageTk

import avatars
import credentials
import defaults
import dialogs as messagebox
import issue_detail_fields
import notifications
import themes
from jira import Jira, JiraAuthorizationCancelled, JiraError, decode_resources, validate_oauth_callback
from stopwatch import Stopwatch, format_duration, format_work_duration


CONFIG_PATH = Path(__file__).with_name("config.ini")
WORLD_CLOCKS = (
    ("Brisbane", "Australia/Brisbane"),
    ("Melbourne", "Australia/Melbourne"),
    ("Perth", "Australia/Perth"),
    ("Memphis", "America/Chicago"),
    ("New Zealand", "Pacific/Auckland"),
)
REFRESH_INTERVAL = 10.0
SYSTEM_THEME_INTERVAL = 5
MAX_SYSTEM_THEME_INTERVAL = 86400
HOME_CLOCK_WIDTH = 124
CLOCK_CARD_WIDTH = 220
CLOCK_DROP_COLOUR = "#ff9f1c"
DEFAULT_ALWAYS_ON_TOP_SHORTCUT = "Ctrl+Shift+T"
RESERVED_SHORTCUTS = frozenset(
    {f"Ctrl+{key}" for key in "1234RACVXZY"}
)
MIN_UNFOCUSED_OPACITY = 30
MIN_WINDOW_WIDTH = 800
MIN_WINDOW_HEIGHT = 560
ISSUE_HEADINGS = (
    ("#0", "type", "Type"),
    ("key", "key", "Key"),
    ("summary", "summary", "Summary"),
    ("status", "status", "Status"),
    ("priority", "priority", "Priority"),
)


class SafeLogFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        safe = logging.makeLogRecord(record.__dict__.copy())
        if safe.args:
            safe.msg = str(safe.msg).split("%", 1)[0].rstrip() + " [details omitted]"
            safe.args = ()
        safe.exc_info = None
        safe.exc_text = None
        return super().format(safe)


def configure_logging(path: Path, debug: bool) -> None:
    root = logging.getLogger()
    for handler in root.handlers[:]:
        if handler.get_name() == "pyjira-file":
            root.removeHandler(handler)
            handler.close()
    handler = RotatingFileHandler(path, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    handler.set_name("pyjira-file")
    handler.addFilter(lambda record: record.name == "root")
    handler.setFormatter(SafeLogFormatter("%(asctime)s - %(levelname)s - %(message)s"))
    root.addHandler(handler)
    root.setLevel(logging.DEBUG if debug else logging.INFO)


class LiteralPercentInterpolation(configparser.Interpolation):
    def before_get(
        self, parser: configparser.RawConfigParser, section: str, option: str,
        value: str, defaults: dict[str, str],
    ) -> str:
        del parser, section, option, defaults
        # Older configurations escape literal percent signs as %%.
        return value.replace("%%", "%")


class ToolTip:
    def __init__(self, widget: Misc, text: Callable[[], str]) -> None:
        self.widget = widget
        self.text = text
        self.job: str | None = None
        self.window: Toplevel | None = None
        widget.bind("<Enter>", self.schedule, add="+")
        widget.bind("<Leave>", self.hide, add="+")
        widget.bind("<ButtonPress>", self.hide, add="+")
        widget.bind("<Destroy>", self.hide, add="+")

    def schedule(self, _event: Event) -> None:
        self.hide()
        self.job = self.widget.after(600, self.show)

    def show(self) -> None:
        self.job = None
        text = self.text()
        if not text:
            return
        self.window = Toplevel(self.widget)
        self.window.overrideredirect(True)
        ttk.Label(self.window, text=text, relief="solid", padding=5, wraplength=320).pack()
        self.window.update_idletasks()
        x = self.widget.winfo_rootx()
        y = self.widget.winfo_rooty() + self.widget.winfo_height()
        x_offset = x if x >= 0 else x - self.window.winfo_screenwidth() + self.window.winfo_reqwidth()
        y_offset = y if y >= 0 else y - self.window.winfo_screenheight() + self.window.winfo_reqheight()
        self.window.geometry(f"{x_offset:+d}{y_offset:+d}")

    def hide(self, _event: Event | None = None) -> None:
        if self.job is not None:
            self.widget.after_cancel(self.job)
            self.job = None
        if self.window is not None:
            self.window.destroy()
            self.window = None


class AnalogClock(Canvas):
    def __init__(self, parent: ttk.Frame, size: int, background: str) -> None:
        super().__init__(
            parent, width=size, height=size, background=background,
            highlightthickness=0, borderwidth=0,
        )
        self.size = size
        self.scale = 4
        self.center = size * self.scale / 2
        self.radius = self.center - 2 * self.scale
        self.face = Image.new("RGBA", (size * self.scale, size * self.scale))
        draw = ImageDraw.Draw(self.face)
        center, radius = self.center, self.radius
        draw.ellipse(
            (center - radius, center - radius, center + radius, center + radius),
            fill="#161c25", outline="#a6b1c2", width=self.scale,
        )
        inner = radius - 2 * self.scale
        draw.ellipse(
            (center - inner, center - inner, center + inner, center + inner),
            fill="#252d39", outline="#4e5b6d", width=self.scale,
        )
        for mark in range(12):
            angle = mark * math.tau / 12
            outer = radius * 0.79
            inner = radius * (0.62 if mark % 3 == 0 else 0.68)
            draw.line(
                (center + math.sin(angle) * inner, center - math.cos(angle) * inner,
                 center + math.sin(angle) * outer, center - math.cos(angle) * outer),
                fill="#edf1f8" if mark % 3 == 0 else "#a5b0c1",
                width=2 * self.scale if mark % 3 == 0 else self.scale,
            )
        self.photo = ImageTk.PhotoImage(
            self.face.resize((size, size), Image.Resampling.LANCZOS), master=self
        )
        self.image_item = self.create_image(0, 0, image=self.photo, anchor="nw")

    @staticmethod
    def hand_angles(value: datetime) -> tuple[float, float, float]:
        seconds = value.second + value.microsecond / 1_000_000
        minutes = value.minute + seconds / 60
        hours = value.hour % 12 + minutes / 60
        return hours * math.tau / 12, minutes * math.tau / 60, seconds * math.tau / 60

    def set_time(self, value: datetime) -> None:
        image = self.face.copy()
        draw = ImageDraw.Draw(image)
        center, radius = self.center, self.radius
        hour, minute, second = self.hand_angles(value)
        for angle, length, width, color in (
            (hour, 0.46, 0.075, "#f2f5fa"),
            (minute, 0.68, 0.045, "#f2f5fa"),
        ):
            dx, dy = math.sin(angle), -math.cos(angle)
            draw.polygon(
                (center - dy * radius * width, center + dx * radius * width,
                 center + dx * radius * length, center + dy * radius * length,
                 center + dy * radius * width, center - dx * radius * width),
                fill=color,
            )
        dx, dy = math.sin(second), -math.cos(second)
        draw.line(
            (center - dx * radius * 0.16, center - dy * radius * 0.16,
             center + dx * radius * 0.73, center + dy * radius * 0.73),
            fill="#ff7777", width=self.scale,
        )
        cap = 1.5 * self.scale
        draw.ellipse((center - cap, center - cap, center + cap, center + cap), fill="#ff7777")
        self.photo = ImageTk.PhotoImage(
            image.resize((self.size, self.size), Image.Resampling.LANCZOS), master=self
        )
        self.itemconfigure(self.image_item, image=self.photo)


def parse_shortcut(text: str) -> tuple[str, list[str]]:
    """Validate a shortcut such as Ctrl+Shift+T and return its display text and Tk sequences."""
    parts = [part.strip() for part in text.split("+")]
    if len(parts) < 2 or not all(parts):
        raise ValueError("Enter a shortcut such as Ctrl+Shift+T.")
    *modifier_names, key = parts
    known = {"ctrl": "Ctrl", "control": "Ctrl", "alt": "Alt", "shift": "Shift"}
    modifiers: set[str] = set()
    for name in modifier_names:
        modifier = known.get(name.casefold())
        if modifier is None:
            raise ValueError(f"Unknown modifier '{name}'. Use Ctrl, Alt or Shift.")
        modifiers.add(modifier)
    if not modifiers & {"Ctrl", "Alt"}:
        raise ValueError("Include Ctrl or Alt in the shortcut.")
    if re.fullmatch(r"[A-Za-z0-9]|[Ff](?:[1-9]|1[0-2])", key):
        key = key.upper()
    else:
        raise ValueError("The last part must be a letter, a digit or F1 to F12.")
    if "Shift" in modifiers and key.isdigit():
        raise ValueError("Shift cannot be combined with a digit.")
    ordered = [modifier for modifier in ("Ctrl", "Alt", "Shift") if modifier in modifiers]
    display = "+".join([*ordered, key])
    if display in RESERVED_SHORTCUTS:
        raise ValueError(f"{display} is already used by PyJira or text editing.")
    prefix = "-".join({"Ctrl": "Control"}.get(modifier, modifier) for modifier in ordered)
    keys = sorted({key, key.lower()}) if len(key) == 1 else [key]
    return display, [f"<{prefix}-Key-{item}>" for item in keys]


def describe_clock_offset(local_time: datetime, now: datetime) -> str:
    """Describe a clock's day and UTC offset relative to the local time zone."""
    difference = local_time.utcoffset() - now.utcoffset()
    minutes = int(difference.total_seconds() // 60)
    if minutes == 0:
        return "Your time zone"
    days = (local_time.date() - now.date()).days
    day = {0: "Today", 1: "Tomorrow", -1: "Yesterday"}.get(days, local_time.strftime("%a %d %b"))
    hours, remainder = divmod(abs(minutes), 60)
    amount = f"{hours}h" + (f" {remainder}m" if remainder else "") if hours else f"{remainder}m"
    return f"{day} · {'+' if minutes > 0 else '-'}{amount}"


class PyJira:
    def __init__(self) -> None:
        self.config_lock = threading.RLock()
        self.config = configparser.ConfigParser(interpolation=LiteralPercentInterpolation())
        self.config.read(CONFIG_PATH, encoding="utf-8")
        for section, values in defaults.config.items():
            if not self.config.has_section(section):
                self.config.add_section(section)
            for key, value in values.items():
                if not self.config.has_option(section, key):
                    self.config.set(section, key, value)
        self.credential_store: credentials.CredentialStore | None = None
        self.credential_error: str | None = None
        self.saved_credentials = {key: "" for key in credentials.SECRET_FIELDS}
        try:
            self.credential_store = credentials.CredentialStore(CONFIG_PATH)
            self.credential_store.check_available()
            jira_config = self.config["Jira"]
            legacy = {key: jira_config.get(key, "") for key in credentials.SECRET_FIELDS}
            reference = jira_config.get("credentialref", "")
            if reference:
                self.saved_credentials = self.credential_store.load(reference)
                for key, value in self.saved_credentials.items():
                    jira_config[key] = value.replace("%", "%%")
            if not CONFIG_PATH.exists() or any(legacy.values()):
                self.save_config()
        except OSError as error:
            self.credential_error = str(error)

        self.stopwatch = Stopwatch()
        self.issues: dict[str, dict[str, Any]] = {}
        self.issue_type_icons: dict[str, bytes] = {}
        self.issue_type_images: dict[tuple[str, str], ImageTk.PhotoImage] = {}
        self.issue_context = 0
        self.settings_generation = 0
        self.last_issues_updated: datetime | None = None
        self.issue_detail_canvases: list[Canvas] = []
        self.issue_detail_windows: dict[Toplevel, str] = {}
        self.issue_detail_window_icons: dict[Toplevel, ImageTk.PhotoImage] = {}
        self.system_avatar: bytes | None = None
        self.user_avatar_image: ImageTk.PhotoImage | None = None
        self.user_avatar_source = ""
        self.avatar_results: SimpleQueue[tuple[int | None, bytes | None]] = SimpleQueue()
        self.notification_errors: SimpleQueue[str] = SimpleQueue()
        self.selected_issue_key: str | None = None
        self.issue_sorts: dict[str, tuple[str, bool] | None] = {"Home": None, "Jira": None}
        self.issue_filters: dict[str, set[str]] = {"key": set(), "issuetype": set(), "status": set()}
        self.busy = False
        self.connection_cancel_event: threading.Event | None = None
        self.closed = False
        self.async_results: SimpleQueue[
            tuple[Any, Exception | None, Callable[[Any], None], Callable[[Exception], None] | None]
        ] = SimpleQueue()
        self.worklog_pending = False
        self.worklog_completed = False
        self.cleared_timer_snapshot: tuple[tuple[float, datetime | None], bool] | None = None
        self.timer_clear_undone = False
        self.current_page = "Home"
        self.last_auto_refresh: float | None = None
        self.last_manual_refresh: float | None = None
        self.auto_refresh_job: str | None = None
        self.clock_displays: list[tuple[ttk.Label, AnalogClock, ZoneInfo]] = []
        self.clock_cards: list[dict[str, Any]] = []
        self.clock_card_by_label: dict[Misc, dict[str, Any]] = {}
        self.resources = decode_resources(self.config["Jira"].get("cloudresources", "[]"))
        self.resource_labels: dict[str, str] = {}

        self.main = Tk()
        try:
            self.debug_logging = self.config.getboolean("General", "debuglogging", fallback=False)
        except ValueError:
            self.debug_logging = False
            messagebox.showwarning("Invalid logging setting", "Debug logging is disabled.", parent=self.main)
        try:
            configure_logging(CONFIG_PATH.with_name("pyjira.log"), self.debug_logging)
        except OSError as error:
            messagebox.showwarning("Logging unavailable", str(error), parent=self.main)
        self.connection_status = StringVar(master=self.main, value="")
        self.connection_state = "Not verified"
        self.connection_state_var = StringVar(master=self.main, value=self.connection_state)
        self.home_filters, self.default_worklog_message = self.load_home_settings()
        self.issue_custom_fields = self.load_issue_custom_fields()
        self.issue_type_fields = self.load_issue_type_fields()
        self.system_theme_interval = self.load_system_theme_interval()
        if self.credential_error:
            logging.error("Credential storage unavailable: %s", self.credential_error)
            messagebox.showerror(
                "Credential storage unavailable",
                "PyJira cannot save settings or connect to Jira until the operating-system "
                "credential store is available. Existing settings have not been replaced. "
                f"Restart PyJira after resolving the problem.\n\n{self.credential_error}",
                parent=self.main,
            )
        self.clocks = self.load_clocks()
        self.recent_timezones = self.load_recent_timezones()
        self.time_format, self.initial_window_size = self.load_general_settings()
        self.load_window_behaviour()
        self.worklog_sound = self.config.get("General", "worklogsound", fallback="System")
        if self.worklog_sound not in ("System", "Custom", "Off"):
            logging.warning("Invalid saved worklog sound setting: %s", self.worklog_sound)
            messagebox.showwarning("Invalid notification setting", "System sound will be used.", parent=self.main)
            self.worklog_sound = "System"
        self.worklog_sound_file = self.config.get("General", "worklogsoundfile", fallback="")
        try:
            self.worklog_desktop_notification = self.config.getboolean(
                "General", "worklogdesktopnotification", fallback=True
            )
        except ValueError as error:
            logging.warning("Invalid saved desktop notification setting: %s", error)
            messagebox.showwarning("Invalid notification setting", "Desktop notifications will be enabled.", parent=self.main)
            self.worklog_desktop_notification = True
        self.saved_theme = self.load_theme()
        self.applied_theme = ("Dark", "Default")
        self.palette_name = "Default"
        self.palette_mode = "Dark"
        self.palette = themes.PALETTES["Default"]["Dark"]
        self.system_theme_results: SimpleQueue[tuple[int, str | themes.SystemThemeError]] = SimpleQueue()
        self.system_theme_check_running = False
        self.theme_generation = 0
        self.last_system_theme_check = time.monotonic()
        self.last_system_theme_error = ""
        self.home_clock_font = font.Font(root=self.main, family="Segoe UI", size=8)
        self.home_clock_12_hour_font = font.Font(root=self.main, family="Segoe UI", size=10)
        self.home_clock_width = max(HOME_CLOCK_WIDTH, self.home_clock_font.measure("0") * 19 + 8)
        self.main.title("PyJira")
        self.main.minsize(MIN_WINDOW_WIDTH, MIN_WINDOW_HEIGHT)
        position = self.config.get("General", "windowposition", fallback="")
        if not re.fullmatch(r"[+-]\d+[+-]\d+", position):
            position = ""
        self.main.geometry(f"{self.initial_window_size[0]}x{self.initial_window_size[1]}{position}")
        self.main.protocol("WM_DELETE_WINDOW", self.close)
        self.main.bind("<Configure>", self.update_window_resolution, add="+")
        self.styles_init()
        self.apply_theme(*self.saved_theme, fallback=True)
        self.frame_create_main()
        self.create_menu_and_shortcuts()
        avatar_results = self.avatar_results
        threading.Thread(
            target=lambda: avatar_results.put((None, avatars.system_avatar())),
            daemon=True,
        ).start()
        self.show_page("Home")
        self.tick()
        self.main.mainloop()

    def save_config(self, config: configparser.ConfigParser | None = None) -> None:
        """Store secrets separately, then atomically replace the sanitized configuration."""
        with self.config_lock:
            if self.credential_error or self.credential_store is None:
                raise credentials.CredentialStoreError(
                    self.credential_error or "The operating-system credential store is unavailable."
                )
            self.credential_store.check_available()
            sanitized = deepcopy(self.config if config is None else config)
            jira_config = sanitized["Jira"]
            secrets = {key: jira_config.get(key, "") for key in credentials.SECRET_FIELDS}
            old_reference = self.config["Jira"].get("credentialref", "")
            new_reference = old_reference
            created_reference = ""
            if secrets != self.saved_credentials:
                new_reference = uuid4().hex
                self.credential_store.save(new_reference, secrets)
                created_reference = new_reference
            for key in credentials.SECRET_FIELDS:
                jira_config[key] = ""
            jira_config["credentialref"] = new_reference
            temporary_path: Path | None = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", dir=CONFIG_PATH.parent,
                    prefix=CONFIG_PATH.name + ".", suffix=".tmp", delete=False,
                ) as config_file:
                    temporary_path = Path(config_file.name)
                    sanitized.write(config_file)
                os.replace(temporary_path, CONFIG_PATH)
            except OSError:
                if created_reference:
                    try:
                        self.credential_store.delete(created_reference)
                    except credentials.CredentialStoreError as error:
                        logging.warning("Could not remove unused credentials: %s", error)
                raise
            finally:
                if temporary_path is not None:
                    temporary_path.unlink(missing_ok=True)
            self.config["Jira"]["credentialref"] = new_reference
            self.saved_credentials = secrets
            if created_reference and old_reference:
                try:
                    self.credential_store.delete(old_reference)
                except credentials.CredentialStoreError as error:
                    logging.warning("Could not remove old credentials: %s", error)

    def load_clocks(self) -> list[tuple[str, str]]:
        try:
            saved = self.config.get("General", "worldclocks", fallback=None)
            if saved is None:
                return list(WORLD_CLOCKS)
            entries = json.loads(saved)
            if not isinstance(entries, list):
                raise ValueError("Clock list must be a list.")
            clocks = []
            for entry in entries:
                if (
                    not isinstance(entry, list) or len(entry) != 2
                    or not all(isinstance(item, str) and item.strip() for item in entry)
                ):
                    raise ValueError("Each clock needs a location name and time zone.")
                name, zone_name = entry
                ZoneInfo(zone_name)
                clocks.append((name, zone_name))
            return clocks
        except (ValueError, ZoneInfoNotFoundError, configparser.InterpolationError) as error:
            logging.warning("Invalid saved clocks: %s", error)
            messagebox.showwarning(
                "Invalid clock settings",
                "Saved clock settings could not be loaded. Default clocks will be shown; "
                "changing them will replace the invalid settings.",
                parent=self.main,
            )
            return list(WORLD_CLOCKS)

    def load_recent_timezones(self) -> list[str]:
        try:
            recent = json.loads(self.config.get("General", "recenttimezones", fallback="[]"))
            if not isinstance(recent, list) or not all(isinstance(item, str) for item in recent):
                raise ValueError("Recent time zones must be a list of names.")
            known = available_timezones()
            return list(dict.fromkeys(item for item in recent if item in known))[:10]
        except (ValueError, configparser.InterpolationError) as error:
            logging.warning("Invalid recent time zones: %s", error)
            messagebox.showwarning("Invalid recent time zones", str(error), parent=self.main)
            return []

    def save_clocks(
        self, clocks: list[tuple[str, str]], parent: Toplevel | None = None,
        recent: list[str] | None = None,
    ) -> bool:
        value = json.dumps(clocks, ensure_ascii=False).replace("%", "%%")
        with self.config_lock:
            updated_config = deepcopy(self.config)
            updated_config.set("General", "worldclocks", value)
            if recent is not None:
                updated_config.set("General", "recenttimezones", json.dumps(recent).replace("%", "%%"))
            try:
                self.save_config(updated_config)
            except OSError as error:
                logging.error("Could not save clocks: %s", error)
                messagebox.showerror("Could not save clocks", str(error), parent=parent or self.main)
                return False
            self.config.set("General", "worldclocks", value)
            if recent is not None:
                self.config.set("General", "recenttimezones", json.dumps(recent).replace("%", "%%"))
        self.clocks = clocks
        if recent is not None:
            self.recent_timezones = recent
        return True

    def load_theme(self) -> tuple[str, str]:
        try:
            name = self.config.get("General", "theme", fallback="Dark")
            mode = self.config.get("General", "thememode", fallback=None)
            if mode is None:
                if name in ("Dark", "Light", "System"):
                    mode, name = name, "Default"
                else:
                    mode = {
                        "Omolon": "Dark", "Purple Love": "Dark",
                        "Windy": "Light", "Mango": "Light",
                    }.get(name, "Dark")
            if mode not in ("Light", "Dark", "System") or name not in themes.PALETTES:
                raise ValueError(f"Unknown theme or mode: {name}, {mode}")
            return mode, name
        except (ValueError, configparser.InterpolationError) as error:
            logging.warning("Invalid saved theme: %s", error)
            messagebox.showwarning(
                "Invalid theme settings",
                "The saved theme could not be loaded. Dark will be used until you save a valid theme.",
                parent=self.main,
            )
            return "Dark", "Default"

    @staticmethod
    def parse_window_size(width: str, height: str) -> tuple[int, int]:
        try:
            if not width.strip().isdecimal() or not height.strip().isdecimal():
                raise ValueError
            size = int(width), int(height)
            if not (MIN_WINDOW_WIDTH <= size[0] <= 32767 and MIN_WINDOW_HEIGHT <= size[1] <= 32767):
                raise ValueError
            return size
        except ValueError as error:
            raise ValueError(
                f"Enter a width from {MIN_WINDOW_WIDTH} to 32767 and a height from "
                f"{MIN_WINDOW_HEIGHT} to 32767 pixels."
            ) from error

    def load_general_settings(self) -> tuple[str, tuple[int, int]]:
        try:
            time_format = self.config.get("General", "timeformat")
            if time_format not in ("12", "24"):
                raise ValueError("Time format must be 12 or 24.")
        except (ValueError, configparser.InterpolationError) as error:
            logging.warning("Invalid saved time format: %s", error)
            messagebox.showwarning(
                "Invalid time format", "The saved time format is invalid. 24-hour time will be used.",
                parent=self.main,
            )
            time_format = "24"
        try:
            size = self.parse_window_size(
                self.config.get("General", "windowwidth"),
                self.config.get("General", "windowheight"),
            )
        except (ValueError, configparser.InterpolationError) as error:
            logging.warning("Invalid saved window size: %s", error)
            messagebox.showwarning(
                "Invalid window size", "The saved window size is invalid. 800 × 560 will be used.",
                parent=self.main,
            )
            size = MIN_WINDOW_WIDTH, MIN_WINDOW_HEIGHT
        return time_format, size

    def load_system_theme_interval(self) -> int:
        try:
            value = int(self.config.get("General", "systemthemeinterval", fallback=str(SYSTEM_THEME_INTERVAL)))
            if not 0 <= value <= MAX_SYSTEM_THEME_INTERVAL:
                raise ValueError("Interval is out of range.")
            return value
        except (ValueError, configparser.InterpolationError) as error:
            logging.warning("Invalid system theme interval: %s", error)
            messagebox.showwarning(
                "Invalid theme interval", "The system theme interval will use 5 seconds.", parent=self.main
            )
            return SYSTEM_THEME_INTERVAL

    def styles_init(self) -> None:
        style = ttk.Style(self.main)
        if "clam" in style.theme_names():
            style.theme_use("clam")
        style.configure("Header.TLabel", font=("Segoe UI", 18, "bold"), padding=12)
        style.configure("Section.TLabel", font=("Segoe UI", 13, "bold"), padding=(0, 8))
        style.configure("Navbar.TButton", padding=12, anchor="w")
        style.configure("TButton", padding=7)
        style.configure("Treeview", rowheight=26)
        self.update_styles()

    def update_styles(self) -> None:
        style = ttk.Style(self.main)
        palette = self.palette
        self.main.configure(background=palette.background)
        style.configure("TFrame", background=palette.background)
        style.configure("TLabel", background=palette.background, foreground=palette.foreground)
        style.configure("Header.TLabel", background=palette.header, foreground=palette.foreground)
        style.configure("Navbar.TFrame", background=palette.navigation)
        style.configure("Navbar.TLabel", background=palette.navigation)
        style.configure(
            "Navbar.TButton", background=palette.navigation, foreground=palette.foreground
        )
        style.map(
            "Navbar.TButton",
            background=[("active", palette.active), ("pressed", palette.active)],
            foreground=[("active", palette.foreground)],
        )
        style.configure("TButton", background=palette.button, foreground=palette.foreground)
        style.map(
            "TButton", background=[("active", palette.active)],
            foreground=[("active", palette.foreground), ("disabled", "#888888")],
        )
        style.configure(
            "Treeview", background=palette.tree, fieldbackground=palette.tree,
            foreground=palette.foreground,
        )
        style.map(
            "Treeview", background=[("selected", palette.selection)],
            foreground=[("selected", palette.selection_text)],
        )
        style.configure("Treeview.Heading", background=palette.heading, foreground=palette.foreground)
        style.map("Treeview.Heading", background=[("active", palette.active)])
        style.configure("TEntry", fieldbackground=palette.field, foreground=palette.field_text)
        style.configure("TCombobox", fieldbackground=palette.field, foreground=palette.field_text)
        style.configure("TScale", background=palette.background, troughcolor=palette.button)
        style.map(
            "TCombobox", fieldbackground=[("readonly", palette.field)],
            foreground=[("readonly", palette.field_text)],
        )
        style.configure("TNotebook", background=palette.background, borderwidth=0)
        style.configure("TNotebook.Tab", background=palette.button, foreground=palette.foreground, padding=(12, 6))
        style.map(
            "TNotebook.Tab", background=[("selected", palette.heading), ("active", palette.active)],
            foreground=[("selected", palette.foreground)],
        )
        style.configure(
            "TScrollbar", background=palette.button, troughcolor=palette.background,
            arrowcolor=palette.foreground,
        )
        style.map(
            "TScrollbar",
            background=[
                ("disabled", palette.button), ("pressed", palette.active), ("active", palette.active),
            ],
        )
        self.main.option_add("*TCombobox*Listbox.background", palette.field)
        self.main.option_add("*TCombobox*Listbox.foreground", palette.field_text)
        self.main.option_add("*TCombobox*Listbox.selectBackground", palette.selection)
        self.main.option_add("*TCombobox*Listbox.selectForeground", palette.selection_text)

    def set_palette(self, name: str, mode: str) -> None:
        self.palette_name = name
        self.palette_mode = mode
        self.palette = themes.PALETTES[name][mode]
        self.update_styles()
        for _, clock, _ in self.clock_displays:
            clock.configure(background=self.palette.background)
        for card in self.clock_cards:
            self.style_clock_card(card)
        if self.current_page == "Clock" and hasattr(self, "clock_canvas"):
            self.clock_canvas.configure(background=self.palette.background)
        if self.current_page == "Settings" and hasattr(self, "connection_canvas"):
            self.connection_canvas.configure(background=self.palette.background)
            self.general_canvas.configure(background=self.palette.background)
        for canvas in self.issue_detail_canvases:
            if canvas.winfo_exists():
                canvas.configure(background=self.palette.background)
        for child in self.main.winfo_children():
            if isinstance(child, Toplevel):
                child.configure(background=self.palette.background)
        self.issue_type_images.clear()
        if self.current_page in ("Home", "Jira") and hasattr(self, "issue_tree"):
            self.populate_issues()

    def apply_theme(self, mode: str, name: str, fallback: bool = False) -> bool:
        if mode not in ("Light", "Dark", "System") or name not in themes.PALETTES:
            messagebox.showwarning("Invalid theme", "Choose a valid theme and mode.", parent=self.main)
            return False
        try:
            palette_mode = themes.system_theme() if mode == "System" else mode
        except themes.SystemThemeError as error:
            logging.warning("Could not detect system theme: %s", error)
            messagebox.showwarning("System theme unavailable", str(error), parent=self.main)
            if not fallback:
                return False
            palette_mode = "Dark"
        self.applied_theme = mode, name
        self.theme_generation += 1
        self.last_system_theme_check = time.monotonic()
        self.set_palette(name, palette_mode)
        return True

    def check_system_theme(self) -> None:
        try:
            generation, result = self.system_theme_results.get_nowait()
        except Empty:
            pass
        else:
            self.system_theme_check_running = False
            if self.applied_theme[0] == "System" and self.system_theme_interval and generation == self.theme_generation:
                if isinstance(result, themes.SystemThemeError):
                    if str(result) != self.last_system_theme_error:
                        logging.warning("Could not detect system theme: %s", result)
                        self.last_system_theme_error = str(result)
                else:
                    self.last_system_theme_error = ""
                    if result != self.palette_mode:
                        self.set_palette(self.applied_theme[1], result)
        if (
            self.applied_theme[0] != "System" or not self.system_theme_interval or self.system_theme_check_running
            or time.monotonic() - self.last_system_theme_check < self.system_theme_interval
        ):
            return
        self.system_theme_check_running = True
        self.last_system_theme_check = time.monotonic()
        generation = self.theme_generation

        def check() -> None:
            try:
                self.system_theme_results.put((generation, themes.system_theme()))
            except themes.SystemThemeError as error:
                self.system_theme_results.put((generation, error))

        threading.Thread(target=check, daemon=True).start()

    def frame_create_main(self) -> None:
        self.main.columnconfigure(1, weight=1)
        self.main.rowconfigure(1, weight=1)
        self.navbar = ttk.Frame(self.main, width=170, style="Navbar.TFrame")
        self.navbar.grid(row=0, column=0, rowspan=2, sticky="ns")
        self.navbar.grid_propagate(False)
        ttk.Label(self.navbar, text="PyJira", style="Header.TLabel").pack(fill=X, pady=(0, 14))
        for page in ("Home", "Clock", "Jira", "Settings"):
            button = ttk.Button(
                self.navbar,
                text=page,
                style="Navbar.TButton",
                command=lambda selected=page: self.show_page(selected),
            )
            button.pack(fill=X, padx=8, pady=3)
            ToolTip(button, lambda selected=page: f"Open {selected}")
        self.user_avatar_label = ttk.Label(self.navbar, style="Navbar.TLabel")
        self.avatar_loading_label = ttk.Label(self.navbar, text="Loading avatar…", style="Navbar.TLabel")

        self.header = ttk.Label(self.main, text="PyJira", style="Header.TLabel")
        self.header.grid(row=0, column=1, sticky="ew")
        self.content = ttk.Frame(self.main, padding=18)
        self.content.grid(row=1, column=1, sticky="nsew")
        self.content.columnconfigure(0, weight=1)
        self.content.rowconfigure(0, weight=1)

    def show_page(self, page: str) -> None:
        logging.debug("Opening page: %s", page)
        if self.current_page == "Settings":
            self.reset_theme_preview()
        if self.auto_refresh_job is not None:
            self.main.after_cancel(self.auto_refresh_job)
            self.auto_refresh_job = None
        self.current_page = page
        self.header.configure(text=page)
        if page == "Home":
            self.content.configure(padding=(18, 0, 18, 8))
        elif page == "Jira":
            self.content.configure(padding=(18, 18, 18, 8))
        else:
            self.content.configure(padding=18)
        for child in self.content.winfo_children():
            child.destroy()
        self.clock_displays = []
        self.clock_cards = []
        self.clock_card_by_label = {}
        if page == "Home":
            self.render_home()
        elif page == "Clock":
            self.render_clocks()
        elif page == "Settings":
            self.render_settings()
        else:
            self.render_jira()
        if page in ("Home", "Jira") and self.has_jira_connection():
            self.refresh_issues("auto")

    def load_window_behaviour(self) -> None:
        """Load always-on-top and fade-when-unfocused preferences, falling back to defaults."""
        general = self.config["General"]
        try:
            self.always_on_top = general.getboolean("alwaysontop", fallback=False)
        except ValueError:
            logging.warning("Invalid saved always-on-top setting")
            self.always_on_top = False
        try:
            self.fade_unfocused = general.getboolean("fadewhenunfocused", fallback=False)
        except ValueError:
            logging.warning("Invalid saved fade setting")
            self.fade_unfocused = False
        try:
            opacity = int(general.get("unfocusedopacity", "70"))
            if not MIN_UNFOCUSED_OPACITY <= opacity <= 100:
                raise ValueError
        except ValueError:
            logging.warning("Invalid saved unfocused opacity")
            opacity = 70
        self.unfocused_opacity = opacity
        try:
            self.always_on_top_shortcut = parse_shortcut(
                general.get("alwaysontopshortcut", DEFAULT_ALWAYS_ON_TOP_SHORTCUT)
            )[0]
        except ValueError as error:
            logging.warning("Invalid saved always-on-top shortcut: %s", error)
            self.always_on_top_shortcut = DEFAULT_ALWAYS_ON_TOP_SHORTCUT
        self.always_on_top_var = BooleanVar(value=self.always_on_top)
        self.always_on_top_sequences: list[str] = []
        self.window_alpha = 1.0

    def apply_always_on_top(self) -> None:
        try:
            self.main.attributes("-topmost", self.always_on_top)
        except TclError as error:
            logging.warning("Always on top is unavailable: %s", error)

    def apply_focus_opacity(self) -> None:
        """Fade the window while no PyJira window has focus."""
        faded = self.fade_unfocused and self.main.focus_displayof() is None
        alpha = self.unfocused_opacity / 100 if faded else 1.0
        if alpha == self.window_alpha:
            return
        try:
            self.main.attributes("-alpha", alpha)
        except TclError as error:
            logging.warning("Window transparency is unavailable: %s", error)
            self.fade_unfocused = False
            return
        self.window_alpha = alpha

    def bind_always_on_top_shortcut(self, shortcut: str) -> None:
        for sequence in self.always_on_top_sequences:
            self.main.unbind(sequence)
        self.always_on_top_sequences = parse_shortcut(shortcut)[1]
        for sequence in self.always_on_top_sequences:
            self.main.bind(sequence, self.shortcut_always_on_top)
        self.always_on_top_shortcut = shortcut
        if hasattr(self, "view_menu"):
            self.view_menu.entryconfigure(self.view_menu.index("Always on Top"), accelerator=shortcut)

    def persist_general(self, values: dict[str, str]) -> bool:
        with self.config_lock:
            updated_config = deepcopy(self.config)
            for key, value in values.items():
                updated_config.set("General", key, value.replace("%", "%%"))
            try:
                self.save_config(updated_config)
            except OSError as error:
                logging.error("Could not save general settings: %s", error)
                messagebox.showerror("Could not save general settings", str(error), parent=self.main)
                return False
            for key, value in values.items():
                self.config.set("General", key, value.replace("%", "%%"))
        return True

    def set_always_on_top(self, enabled: bool) -> None:
        previous = self.always_on_top
        if not self.persist_general({"alwaysontop": str(enabled).lower()}):
            self.always_on_top_var.set(self.always_on_top)
            return
        self.always_on_top = enabled
        self.always_on_top_var.set(enabled)
        if (
            self.current_page == "Settings" and hasattr(self, "settings_always_on_top_var")
            and self.settings_always_on_top_var.get() == previous
        ):
            self.settings_always_on_top_var.set(enabled)
        self.apply_always_on_top()

    def toggle_always_on_top(self) -> None:
        self.set_always_on_top(self.always_on_top_var.get())

    def shortcut_always_on_top(self, _event: Event) -> str:
        self.set_always_on_top(not self.always_on_top)
        return "break"

    def create_menu_and_shortcuts(self) -> None:
        menu = Menu(self.main)
        file_menu = Menu(menu, tearoff=False)
        file_menu.add_command(label="Preferences", command=lambda: self.show_page("Settings"))
        file_menu.add_separator()
        file_menu.add_command(label="Exit", command=self.close)
        menu.add_cascade(label="File", menu=file_menu)
        view_menu = Menu(menu, tearoff=False)
        view_menu.add_command(label="Refresh", accelerator="Ctrl+R", command=self.refresh_current_page)
        view_menu.add_command(label="Clear Cache", command=self.clear_cache)
        view_menu.add_separator()
        view_menu.add_checkbutton(
            label="Always on Top", accelerator=self.always_on_top_shortcut,
            variable=self.always_on_top_var, command=self.toggle_always_on_top,
        )
        self.view_menu = view_menu
        menu.add_cascade(label="View", menu=view_menu)
        help_menu = Menu(menu, tearoff=False)
        help_menu.add_command(label="About", command=lambda: messagebox.showinfo(
            "About PyJira", "PyJira is a desktop companion for Jira Cloud.", parent=self.main
        ))
        help_menu.add_command(label="Documentation", command=lambda: self.open_link(
            "https://github.com/YoshiJosh2001/PyJira"
        ))
        help_menu.add_command(label="Report Issue", command=lambda: self.open_link(
            "https://github.com/YoshiJosh2001/PyJira/issues"
        ))
        menu.add_cascade(label="Help", menu=help_menu)
        self.main.configure(menu=menu)
        for index, page in enumerate(("Home", "Clock", "Jira", "Settings"), 1):
            self.main.bind(
                f"<Control-Key-{index}>",
                lambda event, selected=page: self.shortcut_page(event, selected),
            )
        self.main.bind("<Control-Key-r>", self.shortcut_refresh)
        self.bind_always_on_top_shortcut(self.always_on_top_shortcut)
        self.apply_always_on_top()

    def shortcut_page(self, _event: Event, page: str) -> str:
        if self.main.grab_current() is None:
            self.show_page(page)
        return "break"

    def shortcut_refresh(self, _event: Event) -> str:
        if self.main.grab_current() is None:
            self.refresh_current_page()
        return "break"

    def refresh_current_page(self) -> None:
        if self.current_page in ("Home", "Jira"):
            self.refresh_issues()
        else:
            messagebox.showinfo("Refresh", "Open Home or Jira to refresh issues.", parent=self.main)

    def clear_cache(self) -> None:
        if self.busy:
            messagebox.showinfo(
                "Request in progress", "Wait for the current Jira request to finish.", parent=self.main
            )
            return
        if not messagebox.askyesno(
            "Clear cache", "Clear the loaded issues, issue icons and avatar? Jira data is not deleted.",
            parent=self.main,
        ):
            return
        self.issues.clear()
        self.selected_issue_key = None
        self.clear_issue_type_icons()
        self.reset_user_avatar()
        if self.current_page in ("Home", "Jira"):
            self.populate_issues()
            if self.current_page == "Jira":
                self.update_issue_filter_options()
            if self.has_jira_connection():
                self.refresh_issues("auto")
        elif self.has_jira_connection():
            self.refresh_user_avatar()

    def open_link(self, url: str) -> None:
        if not webbrowser.open(url):
            messagebox.showerror("Could not open browser", "No browser could be opened.", parent=self.main)

    def render_home(self) -> None:
        frame = ttk.Frame(self.content)
        frame.grid(row=0, column=0, sticky="nsew")
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(2, weight=1)

        clocks = ttk.Frame(frame)
        clocks.grid(row=0, column=0, sticky="ew")
        ttk.Label(clocks, text="Clocks", style="Section.TLabel", padding=0).pack(anchor="w")
        self.home_clock_row = ttk.Frame(clocks)
        self.home_clock_row.pack(fill=X)
        self.home_clock_count = -1
        self.home_clock_row.bind("<Configure>", self.resize_home_clocks)
        self.render_home_clocks(5)

        timer = ttk.Frame(frame)
        timer.grid(row=1, column=0, sticky="ew")
        ttk.Label(timer, text="Stopwatch", style="Section.TLabel", padding=(0, 4)).pack(anchor="w")
        controls = ttk.Frame(timer)
        controls.pack(fill=X)
        self.timer_var = StringVar(value=format_duration(self.stopwatch.elapsed_seconds))
        ttk.Label(controls, textvariable=self.timer_var, font=("Consolas", 18, "bold")).pack(
            side=LEFT, padx=(0, 12)
        )
        self.timer_state_var = StringVar()
        ttk.Label(controls, textvariable=self.timer_state_var).pack(side=LEFT, padx=(0, 12))
        self.timer_toggle_button = ttk.Button(controls, text="Start", command=self.toggle_timer)
        self.timer_toggle_button.pack(side=LEFT, padx=(0, 4))
        ttk.Button(controls, text="Clear", command=self.clear_timer).pack(side=LEFT, padx=(0, 4))
        self.undo_clear_button = ttk.Button(controls, text="Undo clear", command=self.undo_timer_clear)
        self.undo_clear_button.pack(side=LEFT, padx=(0, 4))
        self.redo_clear_button = ttk.Button(controls, text="Redo clear", command=self.redo_timer_clear)
        self.redo_clear_button.pack(side=LEFT, padx=(0, 4))
        ToolTip(self.undo_clear_button, lambda: "Restore the last cleared time, paused.")
        ToolTip(self.redo_clear_button, lambda: "Clear the restored time again.")
        self.log_time_button = ttk.Button(controls, text="Log time", command=self.open_worklog)
        self.log_time_button.pack(side=LEFT, padx=(0, 4))
        ToolTip(self.log_time_button, lambda: (
            "Record at least one minute before logging time to Jira."
            if str(self.log_time_button["state"]) == "disabled"
            else "Log the recorded time to the selected issue."
        ))
        timer_details = ttk.Frame(timer)
        timer_details.pack(fill=X, pady=(4, 0))
        self.timer_issue_var = StringVar()
        ttk.Label(timer_details, textvariable=self.timer_issue_var, wraplength=350).pack(side=LEFT)
        self.update_timer_display()
        self.update_timer_issue()

        self.render_jira(frame, home=True)

    def resize_home_clocks(self, event: Event) -> None:
        count = min(len(self.clocks), max(5, event.width // self.home_clock_width))
        if count != self.home_clock_count:
            self.render_home_clocks(count)

    def render_home_clocks(self, count: int) -> None:
        for child in self.home_clock_row.winfo_children():
            child.destroy()
        for index in range(max(0, self.home_clock_count)):
            self.home_clock_row.columnconfigure(index, weight=0, uniform="")
        self.clock_displays = []
        self.home_clock_count = min(count, len(self.clocks))
        max_name_width = self.home_clock_font.measure("0") * 19
        for index, (city, zone_name) in enumerate(self.clocks[:self.home_clock_count]):
            self.home_clock_row.columnconfigure(index, weight=1, uniform="clock")
            cell = ttk.Frame(self.home_clock_row)
            cell.grid(row=0, column=index, sticky="ew", padx=2)
            display_name = city
            if self.home_clock_font.measure(city) > max_name_width:
                display_name = city[:19]
                while self.home_clock_font.measure(display_name + "…") > max_name_width:
                    display_name = display_name[:-1]
                display_name += "…"
            ttk.Label(
                cell, text=display_name, width=19, anchor="center", font=self.home_clock_font,
            ).pack()
            clock = AnalogClock(cell, 72, self.palette.background)
            clock.pack()
            label = ttk.Label(
                cell, text="", width=19 if self.time_format == "24" else 0,
                anchor="center", justify="center",
                font=self.home_clock_font if self.time_format == "24" else self.home_clock_12_hour_font,
            )
            label.pack()
            self.clock_displays.append((label, clock, ZoneInfo(zone_name)))
        self.update_clocks()

    def render_clocks(self) -> None:
        frame = ttk.Frame(self.content)
        frame.grid(row=0, column=0, sticky="nsew")
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(1, weight=1)
        header = ttk.Frame(frame)
        header.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        header.columnconfigure(0, weight=1)
        ttk.Label(header, text="World clocks", style="Section.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(header, text="Drag a clock to reorder it, or right-click for more options.").grid(
            row=1, column=0, sticky="w"
        )
        ttk.Button(header, text="Add clock", command=self.open_add_clock).grid(
            row=0, column=1, rowspan=2, sticky="e"
        )

        list_frame = ttk.Frame(frame)
        list_frame.grid(row=1, column=0, sticky="nsew")
        list_frame.rowconfigure(0, weight=1)
        list_frame.columnconfigure(0, weight=1)
        self.clock_canvas = Canvas(list_frame, background=self.palette.background, highlightthickness=0)
        scrollbar = ttk.Scrollbar(list_frame, orient="vertical", command=self.clock_canvas.yview)
        self.clock_canvas.configure(yscrollcommand=scrollbar.set)
        self.clock_canvas.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")
        rows = ttk.Frame(self.clock_canvas)
        window = self.clock_canvas.create_window(0, 0, window=rows, anchor="nw")
        rows.bind("<Configure>", self.update_clock_scrollregion)
        self.clock_canvas.bind("<Configure>", lambda event: self.on_clock_canvas_resized(window, event.width))
        self.clock_cards = []
        self.clock_columns = 0
        self.clock_drag = None
        self.clock_context_menu = Menu(self.clock_canvas, tearoff=False)
        if not self.clocks:
            ttk.Label(rows, text="No clocks yet. Use Add clock to create one.").grid(row=0, column=0, pady=12)
        for index, (city, zone_name) in enumerate(self.clocks):
            self.clock_cards.append(self.build_clock_card(rows, index, city, zone_name))
        self.layout_clock_cards(1)
        self.bind_clock_scrolling(self.clock_canvas)
        self.update_clocks()

    def build_clock_card(self, parent: ttk.Frame, index: int, city: str, zone_name: str) -> dict[str, Any]:
        card_frame = Frame(parent, highlightthickness=3, borderwidth=0)
        body = Frame(card_frame, borderwidth=0)
        body.pack(padx=12, pady=10, fill=BOTH, expand=True)
        name = Label(body, text=city, font=("Segoe UI", 16, "bold"), wraplength=CLOCK_CARD_WIDTH - 40)
        name.pack()
        face = AnalogClock(body, 110, self.palette.background)
        face.pack(pady=4)
        time_label = Label(body, text="", font=("Segoe UI", 13))
        time_label.pack()
        date_label = Label(body, text="", font=("Segoe UI", 10))
        date_label.pack()
        offset_label = Label(body, text="", font=("Segoe UI", 10))
        offset_label.pack()
        card = {
            "frame": card_frame, "body": body, "name": name, "face": face, "time": time_label,
            "date": date_label, "offset": offset_label, "zone": ZoneInfo(zone_name),
            "day": None, "local": False, "index": index,
        }
        for widget in (card_frame, body, name, face, time_label, date_label, offset_label):
            widget.bind("<ButtonPress-1>", lambda event, i=index: self.start_clock_drag(i, event), add="+")
            widget.bind("<B1-Motion>", self.drag_clock, add="+")
            widget.bind("<ButtonRelease-1>", self.drop_clock, add="+")
            widget.bind("<Button-3>", lambda event, i=index: self.show_clock_menu(i, event), add="+")
            if sys.platform == "darwin":
                widget.bind("<Button-2>", lambda event, i=index: self.show_clock_menu(i, event), add="+")
        menu_button = Label(card_frame, text="⋯", font=("Segoe UI", 14, "bold"), cursor="hand2", borderwidth=0)
        menu_button.place(relx=1.0, x=-6, y=2, anchor="ne")
        menu_button.bind("<Button-1>", lambda event, i=index: self.show_clock_menu(i, event))
        card["menu"] = menu_button
        self.clock_displays.append((time_label, face, card["zone"]))
        self.clock_card_by_label[time_label] = card
        self.style_clock_card(card)
        return card

    def clock_card_background(self, day: bool | None) -> str:
        if day is None:
            return self.palette.background
        return self.blend_colors(self.palette.background, "#f5c542" if day else "#3b5bdb", 0.10 if day else 0.16)

    def blend_colors(self, base: str, other: str, amount: float) -> str:
        first = self.main.winfo_rgb(base)
        second = self.main.winfo_rgb(other)
        mixed = [round((a + (b - a) * amount) / 257) for a, b in zip(first, second)]
        return "#{:02x}{:02x}{:02x}".format(*mixed)

    def style_clock_card(self, card: dict[str, Any]) -> None:
        background = self.clock_card_background(card["day"])
        muted = self.blend_colors(self.palette.foreground, background, 0.35)
        border = self.palette.foreground if card["local"] else background
        card["frame"].configure(background=background, highlightbackground=border, highlightcolor=border)
        card["body"].configure(background=background)
        card["face"].configure(background=background)
        for key, colour in (
            ("name", self.palette.foreground), ("time", self.palette.foreground),
            ("date", muted), ("offset", muted), ("menu", muted),
        ):
            card[key].configure(background=background, foreground=colour)

    def update_clock_card(self, card: dict[str, Any], local_time: datetime, now: datetime) -> None:
        day = 6 <= local_time.hour < 18
        is_local = local_time.utcoffset() == now.utcoffset()
        if day != card["day"] or is_local != card["local"]:
            card["day"], card["local"] = day, is_local
            self.style_clock_card(card)
        card["time"].configure(text=self.format_clock_time(local_time))
        card["date"].configure(text=("☀ " if day else "☾ ") + local_time.strftime("%a %d %b"))
        card["offset"].configure(text=describe_clock_offset(local_time, now))

    def on_clock_canvas_resized(self, window: int, width: int) -> None:
        self.clock_canvas.itemconfigure(window, width=width)
        columns = max(1, width // CLOCK_CARD_WIDTH)
        if columns != self.clock_columns:
            self.layout_clock_cards(columns)

    def layout_clock_cards(self, columns: int) -> None:
        if not self.clock_cards:
            return
        parent = self.clock_cards[0]["frame"].master
        for column in range(max(self.clock_columns, columns)):
            used = column < columns
            parent.columnconfigure(column, weight=1 if used else 0, uniform="clock-card" if used else "")
        self.clock_columns = columns
        for position, card in enumerate(self.clock_cards):
            card["frame"].grid(
                row=position // columns, column=position % columns, sticky="nsew", padx=6, pady=6
            )

    def start_clock_drag(self, index: int, event: Event) -> None:
        self.clock_drag = {"index": index, "target": index, "moved": False, "start": (event.x_root, event.y_root)}

    def drag_clock(self, event: Event) -> None:
        drag = self.clock_drag
        if drag is None:
            return
        if not drag["moved"]:
            if abs(event.x_root - drag["start"][0]) + abs(event.y_root - drag["start"][1]) < 8:
                return
            drag["moved"] = True
            self.clock_canvas.configure(cursor="fleur")
        target = self.clock_card_at(event.x_root, event.y_root)
        if target is not None and target != drag["target"]:
            drag["target"] = target
            for position, card in enumerate(self.clock_cards):
                self.style_clock_card(card)
                if position == target and target != drag["index"]:
                    card["frame"].configure(highlightbackground=CLOCK_DROP_COLOUR, highlightcolor=CLOCK_DROP_COLOUR)

    def drop_clock(self, _event: Event) -> None:
        drag, self.clock_drag = self.clock_drag, None
        if drag is None or not drag["moved"]:
            return
        self.clock_canvas.configure(cursor="")
        for card in self.clock_cards:
            self.style_clock_card(card)
        index, target = drag["index"], drag["target"]
        if target != index:
            clocks = self.clocks.copy()
            clocks.insert(target, clocks.pop(index))
            self.refresh_clocks_page(clocks)

    def clock_card_at(self, x: int, y: int) -> int | None:
        for position, card in enumerate(self.clock_cards):
            frame = card["frame"]
            left, top = frame.winfo_rootx(), frame.winfo_rooty()
            if left <= x < left + frame.winfo_width() and top <= y < top + frame.winfo_height():
                return position
        return None

    def show_clock_menu(self, index: int, event: Event) -> str:
        menu = self.clock_context_menu
        menu.delete(0, END)
        menu.add_command(label="Rename", command=lambda: self.rename_clock(index))
        menu.add_command(
            label="Move earlier", command=lambda: self.move_clock(index, -1),
            state="normal" if index > 0 else "disabled",
        )
        menu.add_command(
            label="Move later", command=lambda: self.move_clock(index, 1),
            state="normal" if index < len(self.clocks) - 1 else "disabled",
        )
        menu.add_separator()
        menu.add_command(label="Remove", command=lambda: self.remove_clock(index))
        menu.tk_popup(event.x_root, event.y_root)
        menu.grab_release()
        return "break"

    def format_clock_time(self, local_time: datetime) -> str:
        if self.time_format == "12":
            return local_time.strftime("%I:%M:%S %p").lstrip("0")
        return local_time.strftime("%H:%M:%S")

    def update_clock_scrollregion(self, event: Event) -> None:
        del event
        self.clock_canvas.configure(scrollregion=self.clock_canvas.bbox("all"))

    def bind_clock_scrolling(self, widget: Misc) -> None:
        self.bind_canvas_scrolling(widget, self.clock_canvas)

    def bind_canvas_scrolling(self, widget: Misc, canvas: Canvas) -> None:
        for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            widget.bind(sequence, lambda event: self.scroll_canvas(event, canvas), add="+")
        for child in widget.winfo_children():
            self.bind_canvas_scrolling(child, canvas)

    def scroll_clocks(self, event: Event) -> str:
        return self.scroll_canvas(event, self.clock_canvas)

    @staticmethod
    def scroll_canvas(event: Event, canvas: Canvas) -> str:
        if event.num == 4:
            amount = -1
        elif event.num == 5:
            amount = 1
        else:
            amount = max(1, abs(event.delta) // 120)
            if event.delta > 0:
                amount = -amount
        canvas.yview_scroll(amount, "units")
        return "break"

    def refresh_clocks_page(
        self, clocks: list[tuple[str, str]], parent: Toplevel | None = None,
        recent: list[str] | None = None,
    ) -> bool:
        position = self.clock_canvas.yview()[0]
        if not self.save_clocks(clocks, parent, recent):
            return False
        self.show_page("Clock")
        self.main.update_idletasks()
        self.clock_canvas.yview_moveto(position)
        return True

    def open_add_clock(self) -> None:
        dialog = Toplevel(self.main, background=self.palette.background)
        dialog.title("Add clock")
        dialog.transient(self.main)
        dialog.grab_set()
        dialog.columnconfigure(0, weight=1)
        ttk.Label(dialog, text="Time zone (e.g. Europe/London)").grid(
            row=0, column=0, sticky="w", padx=12, pady=(12, 4)
        )
        zones = sorted(available_timezones())
        ordered_zones = self.recent_timezones + [zone for zone in zones if zone not in self.recent_timezones]
        zone_var = StringVar()
        zone_selector = ttk.Combobox(dialog, textvariable=zone_var, values=ordered_zones, width=35)
        zone_selector.grid(row=1, column=0, sticky="ew", padx=12)
        def filter_zones(*_args: str) -> None:
            query = zone_var.get().casefold().strip()
            matching_aliases = {
                zone for name, zone in (*WORLD_CLOCKS, *self.clocks)
                if query in name.casefold()
            }
            zone_selector.configure(values=[
                zone for zone in ordered_zones
                if query.replace(" ", "_") in zone.casefold() or zone in matching_aliases
            ])

        zone_var.trace_add("write", filter_zones)
        ttk.Label(dialog, text="Nickname (optional)").grid(
            row=2, column=0, sticky="w", padx=12, pady=(12, 4)
        )
        nickname = ttk.Entry(dialog)
        nickname.grid(row=3, column=0, sticky="ew", padx=12)

        def submit() -> None:
            zone_name = zone_selector.get().strip()
            try:
                ZoneInfo(zone_name)
            except (ValueError, ZoneInfoNotFoundError):
                messagebox.showwarning("Invalid time zone", "Select a valid IANA time zone.", parent=dialog)
                return
            if any(existing_zone == zone_name for _, existing_zone in self.clocks):
                messagebox.showwarning(
                    "Clock already exists", f"A clock for {zone_name} has already been added.", parent=dialog
                )
                return
            name = nickname.get().strip() or zone_name.rsplit("/", 1)[-1].replace("_", " ")
            recent = [zone_name] + [zone for zone in self.recent_timezones if zone != zone_name]
            if self.refresh_clocks_page([*self.clocks, (name, zone_name)], parent=dialog, recent=recent[:10]):
                dialog.destroy()

        controls = ttk.Frame(dialog)
        controls.grid(row=4, column=0, sticky="e", padx=12, pady=12)
        ttk.Button(controls, text="Cancel", command=dialog.destroy).pack(side=LEFT, padx=(0, 8))
        ttk.Button(controls, text="Add clock", command=submit).pack(side=LEFT)
        self.center_dialog(dialog)
        zone_selector.focus_set()

    def rename_clock(self, index: int) -> None:
        name, zone_name = self.clocks[index]
        new_name = simpledialog.askstring("Rename clock", "Location name:", initialvalue=name, parent=self.main)
        if new_name is None:
            return
        new_name = new_name.strip()
        if not new_name:
            messagebox.showwarning("Location required", "Enter a location name.", parent=self.main)
            return
        clocks = self.clocks.copy()
        clocks[index] = (new_name, zone_name)
        self.refresh_clocks_page(clocks)

    def move_clock(self, index: int, direction: int) -> None:
        target = index + direction
        if 0 <= target < len(self.clocks):
            clocks = self.clocks.copy()
            clocks[index], clocks[target] = clocks[target], clocks[index]
            self.refresh_clocks_page(clocks)

    def remove_clock(self, index: int) -> None:
        clocks = self.clocks.copy()
        del clocks[index]
        self.refresh_clocks_page(clocks)

    def render_jira(self, parent: ttk.Frame | None = None, home: bool = False) -> None:
        self.content.columnconfigure(0, weight=1)
        self.content.rowconfigure(0, weight=1)
        frame = ttk.Frame(parent if parent is not None else self.content)
        frame.grid(row=2 if home else 0, column=0, sticky="nsew")
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(1, weight=1)
        header = ttk.Frame(frame)
        header.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        header.columnconfigure(0, weight=1)
        title = ttk.Label(
            header,
            text="Assigned to you · Home filters" if home else "All issues assigned to you",
            style="Section.TLabel",
        )
        if home:
            title.configure(padding=(0, 4))
        title.grid(row=0, column=0, sticky="w")
        self.issue_status = StringVar(value="Connect to Jira in Settings, then refresh.")
        ttk.Label(header, textvariable=self.issue_status).grid(row=1, column=0, sticky="w")
        refresh_button = ttk.Button(header, text="Refresh", command=self.refresh_issues)
        refresh_button.grid(row=0, column=1, rowspan=2, padx=4)
        ToolTip(refresh_button, lambda: "Refresh assigned Jira issues (Ctrl+R).")
        if not home:
            filters = ttk.Frame(header)
            filters.grid(row=2, column=0, columnspan=2, sticky="w")
            self.issue_filter_menus: dict[str, Menu] = {}
            self.issue_filter_buttons: dict[str, ttk.Menubutton] = {}
            self.issue_filter_vars: dict[str, dict[str, BooleanVar]] = {}
            for field in ("key", "issuetype", "status"):
                button = ttk.Menubutton(filters)
                menu = Menu(button, tearoff=False)
                button.configure(menu=menu)
                button.pack(side=LEFT, padx=(0, 8))
                self.issue_filter_buttons[field] = button
                self.issue_filter_menus[field] = menu
            self.issue_filter_count = StringVar()
            ttk.Label(filters, textvariable=self.issue_filter_count).pack(side=LEFT)
            self.update_issue_filter_options()

        list_frame = ttk.Frame(frame)
        list_frame.grid(row=1, column=0, sticky="nsew")
        list_frame.rowconfigure(0, weight=1)
        list_frame.columnconfigure(0, weight=1)
        columns = ("key", "summary", "type", "status", "priority")
        self.issue_tree = ttk.Treeview(
            list_frame,
            columns=columns,
            displaycolumns=("key", "summary", "status", "priority"),
            show="tree headings",
            selectmode="browse",
        )
        for heading, column, title in ISSUE_HEADINGS:
            self.issue_tree.heading(
                heading, text=title, command=lambda selected=column: self.sort_issues(selected)
            )
        self.issue_tree.column("#0", width=140, minwidth=100, anchor="w")
        for column, width in (
            ("key", 110),
            ("summary", 400),
            ("type", 100),
            ("status", 150),
            ("priority", 100),
        ):
            self.issue_tree.column(column, width=width, minwidth=70, anchor="w")
        scrollbar = ttk.Scrollbar(list_frame, orient="vertical", command=self.issue_tree.yview)
        horizontal_scrollbar = ttk.Scrollbar(list_frame, orient="horizontal", command=self.issue_tree.xview)
        self.issue_tree.configure(yscrollcommand=scrollbar.set, xscrollcommand=horizontal_scrollbar.set)
        self.issue_tree.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")
        horizontal_scrollbar.grid(row=1, column=0, sticky="ew")
        self.issue_tree.bind("<<TreeviewSelect>>", self.on_issue_selected)
        self.issue_tree.bind("<Button-3>", self.show_issue_context_menu)
        if sys.platform == "darwin":
            self.issue_tree.bind("<Button-2>", self.show_issue_context_menu)
        self.issue_context_menu = Menu(self.issue_tree, tearoff=False)

        self.issue_details = ttk.Label(frame, text="Select an issue to see its details.", wraplength=750)
        self.issue_details.grid(row=2, column=0, sticky="ew", pady=(10, 4))
        actions = ttk.Frame(frame)
        actions.grid(row=3, column=0, sticky="ew")
        self.comment_button = ttk.Button(actions, text="Add comment", command=self.open_comment)
        self.transition_button = ttk.Button(actions, text="Move to state", command=self.load_transitions)
        for button in (self.comment_button, self.transition_button):
            button.pack(side=LEFT, padx=(0, 8))
            button.configure(state="disabled")
        ToolTip(self.comment_button, lambda: "Add a comment to the selected issue.")
        ToolTip(self.transition_button, lambda: "Move the selected issue to an available state.")
        self.issue_last_updated_var = StringVar(value=self.format_refresh_time(self.last_issues_updated))
        ttk.Label(actions, textvariable=self.issue_last_updated_var).pack(side=RIGHT)
        self.populate_issues()

    @staticmethod
    def format_refresh_time(value: datetime | None) -> str:
        return "Last updated: " + (value.strftime("%d %b %Y %H:%M:%S") if value is not None else "Never")

    def show_issue_context_menu(self, event: Event) -> str:
        key = self.issue_tree.identify_row(event.y)
        if not key:
            return "break"
        self.issue_tree.selection_set(key)
        self.issue_tree.focus(key)
        self.on_issue_selected()
        menu = self.issue_context_menu
        menu.delete(0, END)
        menu.add_command(label="View Details", command=lambda: self.show_issue_details(key))
        menu.add_command(label="Change Status", command=self.load_transitions)
        menu.add_command(label="Add Comment", command=self.open_comment)
        if self.current_page == "Jira":
            menu.add_command(label="Log Work", command=lambda: self.open_manual_worklog(key))
        else:
            menu.add_command(
                label="Log Time", command=self.open_worklog,
                state="normal" if self.stopwatch.elapsed_seconds >= 60 and not self.worklog_pending
                and not self.worklog_completed and not self.busy else "disabled",
            )
        menu.add_separator()
        menu.add_command(label="Copy Key to Clipboard", command=lambda: self.copy_issue_key(key))
        menu.add_command(label="Open in Browser", command=lambda: self.open_issue_in_browser(key))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()
        return "break"

    def show_issue_details(self, key: str) -> None:
        issue = self.issues.get(key)
        if issue is None:
            messagebox.showwarning("Issue unavailable", f"{key} is no longer available.", parent=self.main)
            return
        dialog = Toplevel(self.main, background=self.palette.background)
        dialog.title(f"Issue details: {key}")
        dialog.transient(self.main)
        dialog.minsize(500, 400)
        dialog.geometry("650x550")
        issue_type = issue.get("fields", {}).get("issuetype") or {}
        self.issue_detail_windows[dialog] = str(issue_type.get("id", ""))
        self.update_issue_detail_icon(dialog)
        controls = ttk.Frame(dialog, padding=8)
        controls.pack(fill=X)
        status = StringVar(master=dialog, value="")
        updated = StringVar(master=dialog, value=self.format_refresh_time(None))
        area = ttk.Frame(dialog)
        area.pack(fill=BOTH, expand=True, padx=8)
        area.columnconfigure(0, weight=1)
        area.rowconfigure(0, weight=1)
        canvas = Canvas(area, background=self.palette.background, highlightthickness=0)
        self.issue_detail_canvases.append(canvas)
        canvas.grid(row=0, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(area, orient="vertical", command=canvas.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        canvas.configure(yscrollcommand=scrollbar.set)
        body = ttk.Frame(canvas, padding=8)
        window = canvas.create_window(0, 0, window=body, anchor="nw")
        body.bind("<Configure>", lambda event: canvas.configure(scrollregion=canvas.bbox("all")))
        footer = ttk.Frame(dialog, padding=8)
        footer.pack(fill=X)
        status_label = ttk.Label(footer, textvariable=status)
        status_label.pack(anchor="w")
        ttk.Label(footer, textvariable=updated).pack(anchor="e")
        value_labels: list[tuple[ttk.Label, bool]] = []

        def resize_content(width: int) -> None:
            canvas.itemconfigure(window, width=width)
            for label, half_width in value_labels:
                label.configure(wraplength=max(80, (width // 2 - 30) if half_width else width - 40))
            status_label.configure(wraplength=max(80, width - 16))

        canvas.bind("<Configure>", lambda event: resize_content(event.width))
        for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            canvas.bind(sequence, lambda event: self.scroll_canvas(event, canvas), add="+")
        def forget_canvas(event: Event) -> None:
            if event.widget == dialog:
                if canvas in self.issue_detail_canvases:
                    self.issue_detail_canvases.remove(canvas)
                self.issue_detail_windows.pop(dialog, None)
                self.issue_detail_window_icons.pop(dialog, None)
        dialog.bind("<Destroy>", forget_canvas)
        issue_data = issue
        context = self.issue_context
        request_generation = 0

        def display() -> None:
            fields = issue_data.get("fields", {})
            issue_type = fields.get("issuetype") or {}
            type_id = str(issue_type.get("id", "")) if isinstance(issue_type, dict) else ""
            standard, custom_fields = issue_detail_fields.fields_for_type(self.issue_type_fields, type_id)
            for child in body.winfo_children():
                child.destroy()
            value_labels.clear()
            body.columnconfigure((0, 1), weight=1, uniform="details")

            def value(field_id: str) -> str:
                return issue_detail_fields.format_field_value(fields[field_id]) if field_id in fields else "Unavailable"

            def field(row: int, column: int, label: str, content: str, span: int = 1) -> None:
                container = ttk.Frame(body)
                container.grid(row=row, column=column, columnspan=span, sticky="nsew", padx=(0, 12), pady=(0, 8))
                ttk.Label(container, text=f"{label}:", font=("Segoe UI", 9, "bold")).pack(anchor="w")
                item = ttk.Label(container, text=content, justify=LEFT, wraplength=260 if span == 1 else 540)
                item.pack(anchor="w", fill=X)
                value_labels.append((item, span == 1))

            row = 0
            if "summary" in standard:
                heading = ttk.Label(body, text=value("summary"), style="Section.TLabel", padding=(0, 4))
                heading.grid(row=row, column=0, columnspan=2, sticky="ew")
                value_labels.append((heading, False))
                row += 1
            if "status" in standard:
                ttk.Label(body, text=f'Status: {value("status")}').grid(
                    row=row, column=0, columnspan=2, sticky="w", pady=(0, 10)
                )
                row += 1
            for left, right in ((("key", "Key"), ("project", "Project")),
                                (("issuetype", "Type"), ("priority", "Priority"))):
                if left[0] in standard:
                    field(row, 0, left[1], key if left[0] == "key" else value(left[0]))
                if right[0] in standard:
                    field(row, 1, right[1], value(right[0]))
                if left[0] in standard or right[0] in standard:
                    row += 1
            for field_id, label in (("labels", "Labels"), ("description", "Description")):
                if field_id in standard:
                    field(row, 0, label, value(field_id), 2)
                    row += 1
            for custom in custom_fields:
                field(row, 0, custom["name"], value(custom["id"]), 2)
                row += 1
            if "updated" in standard:
                field(row, 0, "Last Updated", value("updated"), 2)
            self.bind_canvas_scrolling(body, canvas)
            resize_content(canvas.winfo_width() if canvas.winfo_width() > 1 else 600)

        def refresh() -> None:
            nonlocal request_generation
            request_generation += 1
            generation = request_generation
            display()
            if context != self.issue_context:
                status.set("The Jira connection has changed. Close and reopen this window.")
                return
            if not self.has_jira_connection():
                status.set("Connect to Jira to load full issue details.")
                return
            if self.busy:
                status.set("Wait for the current Jira request, then select Refresh.")
                return
            field_ids = [field_id for field_id, _ in issue_detail_fields.STANDARD_FIELDS]
            field_ids.extend(sorted({
                field["id"] for selection in self.issue_type_fields.values()
                for field in selection["custom_fields"]
            }))
            status.set("Loading issue details…")

            def loaded(result: dict[str, Any]) -> None:
                nonlocal issue_data
                if not dialog.winfo_exists() or generation != request_generation:
                    return
                if context != self.issue_context:
                    status.set("The Jira connection has changed. Close and reopen this window.")
                    return
                issue_data = result
                display()
                status.set("Issue details loaded.")
                updated.set(self.format_refresh_time(datetime.now().astimezone()))
                issue_type = result["fields"].get("issuetype") or {}
                type_id = str(issue_type.get("id", ""))
                self.issue_detail_windows[dialog] = type_id
                self.update_issue_detail_icon(dialog)
                if type_id and type_id not in self.issue_type_icons:
                    def icon_loaded(result: tuple[dict[str, bytes], list[str]]) -> None:
                        self.on_issue_type_icons_loaded(context, result)
                        if dialog.winfo_exists() and result[1]:
                            status.set(f"Issue details loaded. Icon unavailable: {'; '.join(result[1])}")
                    self.run_async(
                        lambda: self._jira_client().get_issue_type_icons({type_id}),
                        icon_loaded,
                        lambda error: status.set(f"Could not load issue type icon: {error}")
                        if dialog.winfo_exists() else None,
                    )

            def failed(error: Exception) -> None:
                if dialog.winfo_exists() and generation == request_generation:
                    status.set(f"Could not load issue details: {error}")

            self.run_async(lambda: self._jira_client().get_issue_details(key, field_ids), loaded, failed)

        ttk.Button(controls, text="Refresh", command=refresh).pack(side=LEFT)
        self.center_dialog(dialog)
        refresh()

    def update_issue_detail_icon(self, dialog: Toplevel) -> None:
        content = self.issue_type_icons.get(self.issue_detail_windows.get(dialog, ""))
        if not content:
            if dialog in self.issue_detail_window_icons:
                icon = ImageTk.PhotoImage(Image.new("RGBA", (16, 16)), master=dialog)
                dialog.iconphoto(False, icon)
                self.issue_detail_window_icons[dialog] = icon
            return
        with Image.open(BytesIO(content)) as image:
            icon = ImageTk.PhotoImage(image.convert("RGBA"), master=dialog)
        dialog.iconphoto(False, icon)
        self.issue_detail_window_icons[dialog] = icon

    def load_issue_custom_fields(self) -> list[dict[str, str]]:
        try:
            raw = self.config.get("General", "issuecustomfields", fallback='{"version": 1, "custom_fields": []}')
            return issue_detail_fields.parse_field_config(json.loads(raw))
        except (ValueError, configparser.InterpolationError) as error:
            logging.warning("Invalid issue field settings: %s", error)
            messagebox.showwarning(
                "Invalid issue field settings",
                "Custom issue fields could not be loaded. Changing them will replace the invalid settings.",
                parent=self.main,
            )
            return []

    def load_issue_type_fields(self) -> dict[str, dict[str, Any]]:
        try:
            raw = self.config.get("General", "issuefieldtypes", fallback='{"version": 2, "issue_types": []}')
            return issue_detail_fields.parse_type_config(json.loads(raw))
        except (ValueError, configparser.InterpolationError) as error:
            logging.warning("Invalid per-type issue field settings: %s", error)
            messagebox.showwarning(
                "Invalid issue field settings",
                "Per-type issue fields could not be loaded. Saving settings will replace the invalid settings.",
                parent=self.main,
            )
            return {}

    def save_issue_custom_fields(self, fields: list[dict[str, str]]) -> bool:
        validated = issue_detail_fields.parse_field_config(issue_detail_fields.field_config(fields))
        value = json.dumps(issue_detail_fields.field_config(validated), ensure_ascii=False)
        if not self.persist_general({"issuecustomfields": value}):
            return False
        self.issue_custom_fields = validated
        return True

    def choose_issue_fields(
        self, parent: Tk | Toplevel, on_change: Callable[[], None], staged: bool = False
    ) -> None:
        if not self.has_jira_connection():
            messagebox.showwarning("Jira not connected", "Connect to Jira to find custom fields.", parent=parent)
            return
        if not self.request_available_for_dialog(parent):
            return
        context = self.issue_context
        settings_generation = self.settings_generation

        def loaded(fields: list[dict[str, str]]) -> None:
            if not parent.winfo_exists():
                return
            if staged and (self.current_page != "Settings" or settings_generation != self.settings_generation):
                messagebox.showwarning("Settings closed", "Reopen Settings to change issue fields.", parent=parent)
                return
            if context != self.issue_context:
                messagebox.showwarning("Jira connection changed", "Reopen the field picker and try again.", parent=parent)
                return
            self.open_issue_field_picker(parent, fields, on_change, staged)

        def failed(error: Exception) -> None:
            if parent.winfo_exists():
                messagebox.showerror("Could not load custom fields", str(error), parent=parent)

        self.run_async(lambda: self._jira_client().get_custom_fields(), loaded, failed)

    def open_issue_field_picker(
        self, parent: Tk | Toplevel, fields: list[dict[str, str]], on_change: Callable[[], None],
        staged: bool = False,
    ) -> None:
        dialog = Toplevel(parent, background=self.palette.background)
        dialog.title("Choose custom fields")
        dialog.transient(parent)
        dialog.minsize(450, 350)
        dialog.geometry("550x500")
        ttk.Label(dialog, text="Select fields to show in issue details.").pack(anchor="w", padx=8, pady=8)
        area = ttk.Frame(dialog)
        area.pack(fill=BOTH, expand=True, padx=8)
        area.columnconfigure(0, weight=1)
        area.rowconfigure(0, weight=1)
        canvas = Canvas(area, background=self.palette.background, highlightthickness=0)
        scrollbar = ttk.Scrollbar(area, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")
        inner = ttk.Frame(canvas)
        window = canvas.create_window(0, 0, window=inner, anchor="nw")
        inner.bind("<Configure>", lambda event: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda event: canvas.itemconfigure(window, width=event.width))
        available = {field["id"]: field for field in fields}
        discovered = set(available)
        current_fields = self.issue_fields_draft if staged else self.issue_custom_fields
        selected = {field["id"] for field in current_fields}
        for field in current_fields:
            available.setdefault(field["id"], field)
        variables: dict[str, BooleanVar] = {}
        settings_generation = self.settings_generation
        if not available:
            ttk.Label(inner, text="Jira returned no custom fields.").pack(anchor="w")
        for field in sorted(available.values(), key=lambda item: (item["name"].casefold(), item["id"])):
            field_id = field["id"]
            variable = BooleanVar(master=dialog, value=field_id in selected)
            variables[field_id] = variable
            suffix = "" if field_id in discovered else " — not returned by Jira"
            ttk.Checkbutton(inner, text=f'{field["name"]} ({field_id}){suffix}', variable=variable).pack(anchor="w")
        self.bind_canvas_scrolling(canvas, canvas)

        def save() -> None:
            if staged and settings_generation != self.settings_generation:
                messagebox.showwarning("Settings changed", "Reopen the field picker and try again.", parent=dialog)
                return
            chosen = [available[field_id] for field_id, variable in variables.items() if variable.get()]
            if self.set_issue_field_selection(chosen, staged):
                dialog.destroy()
                on_change()

        ttk.Button(dialog, text="Save", command=save).pack(anchor="e", padx=8, pady=8)
        self.center_dialog(dialog)

    def set_issue_field_selection(self, fields: list[dict[str, str]], staged: bool) -> bool:
        if not staged:
            return self.save_issue_custom_fields(fields)
        if self.current_page != "Settings":
            messagebox.showwarning("Settings closed", "Reopen Settings to change issue fields.", parent=self.main)
            return False
        self.issue_fields_draft = issue_detail_fields.parse_field_config(issue_detail_fields.field_config(fields))
        return True

    def export_issue_fields(self, parent: Tk | Toplevel, staged: bool = False) -> None:
        path = filedialog.asksaveasfilename(
            parent=parent, title="Export issue field configuration",
            defaultextension=".json", filetypes=[("JSON files", "*.json")],
        )
        if not path:
            return
        try:
            Path(path).write_text(
                json.dumps(issue_detail_fields.field_config(
                    self.issue_fields_draft if staged else self.issue_custom_fields
                ), ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        except OSError as error:
            messagebox.showerror("Could not export issue fields", str(error), parent=parent)

    def import_issue_fields(
        self, parent: Tk | Toplevel, on_change: Callable[[], None], staged: bool = False
    ) -> None:
        path = filedialog.askopenfilename(
            parent=parent, title="Import issue field configuration", filetypes=[("JSON files", "*.json")]
        )
        if not path:
            return
        try:
            fields = issue_detail_fields.parse_field_config(json.loads(Path(path).read_text(encoding="utf-8")))
        except (OSError, UnicodeError, ValueError) as error:
            messagebox.showerror("Could not import issue fields", str(error), parent=parent)
            return
        dialog = Toplevel(parent, background=self.palette.background)
        dialog.title("Import issue fields")
        dialog.transient(parent)
        settings_generation = self.settings_generation
        ttk.Label(dialog, text="Replace existing custom fields or merge the imported fields?").pack(padx=16, pady=12)
        controls = ttk.Frame(dialog)
        controls.pack(padx=16, pady=(0, 12))

        def apply(merge: bool) -> None:
            if staged and settings_generation != self.settings_generation:
                messagebox.showwarning("Settings changed", "Import the fields again.", parent=dialog)
                return
            chosen = fields
            if merge:
                existing = self.issue_fields_draft if staged else self.issue_custom_fields
                combined = {field["id"]: field for field in existing}
                combined.update({field["id"]: field for field in fields})
                chosen = list(combined.values())
            if self.set_issue_field_selection(chosen, staged):
                dialog.destroy()
                on_change()

        ttk.Button(controls, text="Replace", command=lambda: apply(False)).pack(side=LEFT, padx=4)
        ttk.Button(controls, text="Merge", command=lambda: apply(True)).pack(side=LEFT, padx=4)
        ttk.Button(controls, text="Cancel", command=dialog.destroy).pack(side=LEFT, padx=4)
        self.center_dialog(dialog)

    def copy_issue_key(self, key: str) -> None:
        self.main.clipboard_clear()
        self.main.clipboard_append(key)

    def open_issue_in_browser(self, key: str) -> None:
        jira_config = self.config["Jira"]
        if jira_config.get("authstyle", Jira.OAUTH) == Jira.API_TOKEN:
            url = jira_config.get("siteurl", "")
        else:
            cloud_id = jira_config.get("cloudid", "")
            url = next(
                (resource.get("url", "") for resource in self.resources if resource["id"] == cloud_id),
                "",
            )
        try:
            parsed = urlsplit(url)
            valid = (
                parsed.scheme == "https" and parsed.hostname is not None
                and (parsed.hostname == "atlassian.net" or parsed.hostname.endswith(".atlassian.net"))
                and parsed.username is None and parsed.password is None and parsed.port in (None, 443)
                and parsed.path in ("", "/") and not parsed.query and not parsed.fragment
            )
        except ValueError:
            valid = False
        if not valid:
            messagebox.showerror("Could not open issue", "Select a valid Jira Cloud site in Settings.", parent=self.main)
            return
        self.open_link(f"{url.rstrip('/')}/browse/{quote(key, safe='')}")

    def render_settings(self) -> None:
        self.settings_generation += 1
        self.settings_notebook = ttk.Notebook(self.content)
        self.settings_notebook.grid(row=0, column=0, sticky="nsew")
        self.issue_fields_draft = deepcopy(self.issue_custom_fields)
        self.issue_type_fields_draft = deepcopy(self.issue_type_fields)
        general_frame = ttk.Frame(self.settings_notebook, padding=8)
        self.theme_settings_frame = ttk.Frame(self.settings_notebook, padding=8)
        jira_frame = ttk.Frame(self.settings_notebook)
        advanced_frame = ttk.Frame(self.settings_notebook, padding=8)
        notification_frame = ttk.Frame(self.settings_notebook, padding=8)
        self.settings_notebook.add(general_frame, text="General")
        self.settings_notebook.add(jira_frame, text="Jira")
        self.settings_notebook.add(self.theme_settings_frame, text="Theme")
        self.settings_notebook.add(notification_frame, text="Notifications")
        self.settings_notebook.add(advanced_frame, text="Advanced")
        general_inner = self.create_scrollable_frame(general_frame)
        self.render_general_settings(general_inner)
        self.bind_canvas_scrolling(general_inner, self.general_canvas)
        self.render_theme_settings(self.theme_settings_frame)
        self.render_notification_settings(notification_frame)
        self.jira_settings_notebook = ttk.Notebook(jira_frame)
        self.jira_settings_notebook.pack(fill=BOTH, expand=True)
        home_filters_frame = ttk.Frame(self.jira_settings_notebook, padding=8)
        worklog_frame = ttk.Frame(self.jira_settings_notebook, padding=8)
        issue_fields_frame = ttk.Frame(self.jira_settings_notebook, padding=8)
        self.jira_settings_notebook.add(home_filters_frame, text="Home filters")
        self.jira_settings_notebook.add(worklog_frame, text="Stopwatch worklog")
        self.jira_settings_notebook.add(issue_fields_frame, text="Issue fields")
        self.render_home_jira_settings(home_filters_frame)
        self.render_worklog_settings(worklog_frame)
        self.render_issue_field_settings(issue_fields_frame)
        settings_generation = self.settings_generation
        issue_fields_visible = False
        issue_fields_retry: str | None = None

        def load_visible_issue_types() -> None:
            nonlocal issue_fields_retry
            issue_fields_retry = None
            if (
                self.current_page != "Settings" or settings_generation != self.settings_generation
                or self.settings_notebook.select() != str(jira_frame)
                or self.jira_settings_notebook.select() != str(issue_fields_frame)
            ):
                return
            if not self.has_jira_connection():
                self.issue_field_type_status.set("Connect to Jira to load issue types.")
            elif self.busy:
                self.issue_field_type_status.set("Waiting for the current Jira request to finish...")
                issue_fields_retry = self.main.after(250, load_visible_issue_types)
            else:
                self.load_issue_field_types()

        def issue_fields_tab_changed(event: Event) -> None:
            nonlocal issue_fields_visible, issue_fields_retry
            visible = (
                self.settings_notebook.select() == str(jira_frame)
                and self.jira_settings_notebook.select() == str(issue_fields_frame)
            )
            if not visible and issue_fields_retry is not None:
                self.main.after_cancel(issue_fields_retry)
                issue_fields_retry = None
            if visible and not issue_fields_visible:
                load_visible_issue_types()
            issue_fields_visible = visible

        self.settings_notebook.bind("<<NotebookTabChanged>>", issue_fields_tab_changed, add="+")
        self.jira_settings_notebook.bind("<<NotebookTabChanged>>", issue_fields_tab_changed, add="+")
        advanced_notebook = ttk.Notebook(advanced_frame)
        advanced_notebook.pack(fill=BOTH, expand=True)
        connection_tab = ttk.Frame(advanced_notebook)
        other_frame = ttk.Frame(advanced_notebook, padding=8)
        advanced_notebook.add(connection_tab, text="Jira connection")
        advanced_notebook.add(other_frame, text="Other")
        connection_tab.columnconfigure(0, weight=1)
        connection_tab.rowconfigure(0, weight=1)
        self.connection_canvas = Canvas(connection_tab, background=self.palette.background, highlightthickness=0)
        connection_scrollbar = ttk.Scrollbar(connection_tab, orient="vertical", command=self.connection_canvas.yview)
        self.connection_canvas.configure(yscrollcommand=connection_scrollbar.set)
        self.connection_canvas.grid(row=0, column=0, sticky="nsew")
        connection_scrollbar.grid(row=0, column=1, sticky="ns")
        connection_frame = ttk.Frame(self.connection_canvas, padding=8)
        window = self.connection_canvas.create_window(0, 0, window=connection_frame, anchor="nw")
        connection_frame.bind(
            "<Configure>", lambda event: self.connection_canvas.configure(
                scrollregion=self.connection_canvas.bbox("all")
            )
        )
        self.connection_canvas.bind(
            "<Configure>", lambda event: self.connection_canvas.itemconfigure(window, width=event.width)
        )
        self.render_jira_settings(connection_frame)
        self.bind_canvas_scrolling(self.connection_canvas, self.connection_canvas)
        self.render_advanced_settings(other_frame)
        footer = ttk.Frame(self.content)
        footer.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        self.settings_save_button = ttk.Button(footer, text="Save", command=self.save_all_settings)
        self.settings_save_button.pack(side=RIGHT)
        self.settings_status = StringVar()
        ttk.Label(footer, textvariable=self.settings_status).pack(side=LEFT)

    def render_issue_field_settings(self, frame: ttk.Frame) -> None:
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(3, weight=1)
        ttk.Label(frame, text="Issue detail fields", style="Section.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(frame, text="Select an issue type to choose its standard and custom fields.", wraplength=600).grid(
            row=1, column=0, sticky="w", pady=(0, 8)
        )
        selector = ttk.Frame(frame)
        selector.grid(row=2, column=0, sticky="ew", pady=(0, 8))
        selector.columnconfigure(1, weight=1)
        ttk.Label(selector, text="Issue type:").grid(row=0, column=0, padx=(0, 6))
        self.issue_type_field_var = StringVar(master=self.main)
        self.issue_type_field_combo = ttk.Combobox(
            selector, textvariable=self.issue_type_field_var, state="readonly"
        )
        self.issue_type_field_combo.grid(row=0, column=1, sticky="ew")
        self.issue_type_field_combo.bind("<<ComboboxSelected>>", lambda event: self.refresh_issue_field_settings())
        ttk.Button(selector, text="Load issue types", command=self.load_issue_field_types).grid(
            row=0, column=2, padx=(6, 0)
        )
        self.issue_field_type_status = StringVar(master=self.main, value="Issue types load when this tab opens.")
        ttk.Label(selector, textvariable=self.issue_field_type_status).grid(row=1, column=0, columnspan=3, sticky="w")
        self.issue_field_type_options: dict[str, dict[str, str]] = {}
        area = ttk.Frame(frame)
        area.grid(row=3, column=0, sticky="nsew")
        area.rowconfigure(0, weight=1)
        area.columnconfigure(0, weight=1)
        self.issue_field_settings_tree = ttk.Treeview(area, columns=("name", "id"), show="headings", selectmode="extended")
        self.issue_field_settings_tree.heading("name", text="Field")
        self.issue_field_settings_tree.heading("id", text="Jira field ID")
        self.issue_field_settings_tree.column("name", width=250)
        self.issue_field_settings_tree.column("id", width=150)
        self.issue_field_settings_tree.grid(row=0, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(area, orient="vertical", command=self.issue_field_settings_tree.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        self.issue_field_settings_tree.configure(yscrollcommand=scrollbar.set)
        controls = ttk.Frame(frame)
        controls.grid(row=4, column=0, sticky="w", pady=(8, 0))
        ttk.Button(controls, text="Choose fields", command=self.choose_type_fields).pack(side=LEFT, padx=(0, 4))
        ttk.Button(controls, text="Remove selected", command=self.remove_issue_fields).pack(side=LEFT, padx=(0, 4))
        ttk.Button(controls, text="Import", command=self.import_type_fields).pack(side=LEFT, padx=(0, 4))
        ttk.Button(controls, text="Export", command=self.export_type_fields).pack(side=LEFT)
        self.update_issue_field_type_options([])
        self.refresh_issue_field_settings()

    def update_issue_field_type_options(self, discovered: list[dict[str, str]]) -> None:
        types = {item["id"]: item for item in discovered}
        for type_id, item in self.issue_type_fields_draft.items():
            types.setdefault(type_id, {"id": type_id, "name": item["name"]})
        previous = self.issue_type_field_var.get()
        self.issue_field_type_options = {
            f'{item["name"]} ({item["id"]})': item
            for item in sorted(types.values(), key=lambda item: (item["name"].casefold(), item["id"]))
        }
        self.issue_type_field_combo.configure(values=list(self.issue_field_type_options))
        if previous not in self.issue_field_type_options:
            self.issue_type_field_var.set(next(iter(self.issue_field_type_options), ""))
        self.refresh_issue_field_settings()

    def load_issue_field_types(self) -> None:
        if not self.has_jira_connection():
            messagebox.showwarning("Jira not connected", "Connect to Jira to load issue types.", parent=self.main)
            return
        if not self.request_available_for_dialog(self.main):
            return
        context, generation = self.issue_context, self.settings_generation
        self.issue_field_type_status.set("Loading issue types...")

        def loaded(types: list[dict[str, str]]) -> None:
            if self.current_page != "Settings" or generation != self.settings_generation:
                return
            if context != self.issue_context:
                self.issue_field_type_status.set("Jira connection changed. Load issue types again.")
                return
            self.update_issue_field_type_options(types)
            self.issue_field_type_status.set(f"Loaded {len(types)} issue type(s) from Jira.")

        def failed(error: Exception) -> None:
            if self.current_page == "Settings" and generation == self.settings_generation:
                self.issue_field_type_status.set(f"Could not load issue types: {error}")

        self.run_async(lambda: self._jira_client().get_issue_types(), loaded, failed)

    def selected_issue_field_type(self) -> dict[str, str] | None:
        item = self.issue_field_type_options.get(self.issue_type_field_var.get())
        if item is None:
            messagebox.showinfo("Select issue type", "Load and select an issue type first.", parent=self.main)
        return item

    def refresh_issue_field_settings(self) -> None:
        if self.current_page != "Settings" or not self.issue_field_settings_tree.winfo_exists():
            return
        tree = self.issue_field_settings_tree
        tree.delete(*tree.get_children())
        item = self.issue_field_type_options.get(self.issue_type_field_var.get())
        if item is None:
            return
        standard, custom = issue_detail_fields.fields_for_type(self.issue_type_fields_draft, item["id"])
        for field_id, name in issue_detail_fields.DETAIL_FIELDS:
            if field_id in standard:
                tree.insert("", END, iid=field_id, values=(name, field_id))
        for field in custom:
            tree.insert("", END, iid=field["id"], values=(field["name"], field["id"]))

    def remove_issue_fields(self) -> None:
        item = self.selected_issue_field_type()
        if item is None:
            return
        selected = set(self.issue_field_settings_tree.selection())
        if not selected:
            messagebox.showinfo("Select fields", "Select one or more fields to remove.", parent=self.main)
            return
        standard, custom = issue_detail_fields.fields_for_type(self.issue_type_fields_draft, item["id"])
        self.issue_type_fields_draft[item["id"]] = {
            **item, "standard_fields": [field_id for field_id, _ in issue_detail_fields.DETAIL_FIELDS
                                         if field_id in standard and field_id not in selected],
            "custom_fields": [field for field in custom if field["id"] not in selected],
        }
        self.refresh_issue_field_settings()

    def choose_type_fields(self) -> None:
        item = self.selected_issue_field_type()
        if item is None:
            return
        generation, context = self.settings_generation, self.issue_context
        if not self.has_jira_connection():
            self.open_type_field_picker(item, [], generation, context, False)
            return
        if not self.request_available_for_dialog(self.main):
            return

        def loaded(fields: list[dict[str, str]]) -> None:
            if self.current_page != "Settings" or generation != self.settings_generation:
                return
            if context != self.issue_context:
                messagebox.showwarning("Jira connection changed", "Choose fields again.", parent=self.main)
                return
            self.open_type_field_picker(item, fields, generation, context, True)

        def failed(error: Exception) -> None:
            if self.current_page == "Settings" and generation == self.settings_generation:
                messagebox.showerror("Could not load custom fields", str(error), parent=self.main)

        self.run_async(lambda: self._jira_client().get_custom_fields(), loaded, failed)

    def open_type_field_picker(
        self, item: dict[str, str], discovered: list[dict[str, str]], generation: int, context: int,
        connected: bool,
    ) -> None:
        dialog = Toplevel(self.main, background=self.palette.background)
        dialog.title(f'Fields for {item["name"]}')
        dialog.transient(self.main)
        dialog.minsize(450, 350)
        dialog.geometry("550x500")
        text = "Select fields for this issue type."
        if not connected:
            text += " Connect to Jira to discover additional custom fields."
        ttk.Label(dialog, text=text, wraplength=500).pack(anchor="w", padx=8, pady=8)
        area = ttk.Frame(dialog)
        area.pack(fill=BOTH, expand=True, padx=8)
        area.columnconfigure(0, weight=1)
        area.rowconfigure(0, weight=1)
        canvas = Canvas(area, background=self.palette.background, highlightthickness=0)
        scrollbar = ttk.Scrollbar(area, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")
        inner = ttk.Frame(canvas)
        window = canvas.create_window(0, 0, window=inner, anchor="nw")
        inner.bind("<Configure>", lambda event: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda event: canvas.itemconfigure(window, width=event.width))
        standard, custom = issue_detail_fields.fields_for_type(self.issue_type_fields_draft, item["id"])
        ttk.Label(inner, text="Standard fields", style="Section.TLabel").pack(anchor="w")
        standard_vars: dict[str, BooleanVar] = {}
        for field_id, name in issue_detail_fields.DETAIL_FIELDS:
            variable = BooleanVar(master=dialog, value=field_id in standard)
            standard_vars[field_id] = variable
            ttk.Checkbutton(inner, text=name, variable=variable).pack(anchor="w")
        ttk.Label(inner, text="Custom fields", style="Section.TLabel").pack(anchor="w", pady=(8, 0))
        available = {field["id"]: field for field in discovered}
        discovered_ids = set(available)
        for field in custom:
            available.setdefault(field["id"], field)
        selected_ids = {field["id"] for field in custom}
        custom_vars: dict[str, BooleanVar] = {}
        if not available:
            ttk.Label(inner, text="No custom fields available.").pack(anchor="w")
        for field in sorted(available.values(), key=lambda entry: (entry["name"].casefold(), entry["id"])):
            field_id = field["id"]
            variable = BooleanVar(master=dialog, value=field_id in selected_ids)
            custom_vars[field_id] = variable
            suffix = " — not returned by Jira" if connected and field_id not in discovered_ids else ""
            ttk.Checkbutton(inner, text=f'{field["name"]} ({field_id}){suffix}', variable=variable).pack(anchor="w")
        self.bind_canvas_scrolling(canvas, canvas)

        def apply() -> None:
            if self.current_page != "Settings" or generation != self.settings_generation:
                messagebox.showwarning("Settings changed", "Reopen the field picker.", parent=dialog)
                return
            if context != self.issue_context:
                messagebox.showwarning("Jira connection changed", "Reopen the field picker.", parent=dialog)
                return
            self.issue_type_fields_draft[item["id"]] = {
                **item, "standard_fields": [field_id for field_id, variable in standard_vars.items() if variable.get()],
                "custom_fields": [available[field_id] for field_id, variable in custom_vars.items() if variable.get()],
            }
            dialog.destroy()
            self.refresh_issue_field_settings()

        ttk.Button(dialog, text="Apply", command=apply).pack(anchor="e", padx=8, pady=8)
        self.center_dialog(dialog)

    def export_type_fields(self) -> None:
        path = filedialog.asksaveasfilename(
            parent=self.main, title="Export issue field configuration",
            defaultextension=".json", filetypes=[("JSON files", "*.json")],
        )
        if not path:
            return
        try:
            value = issue_detail_fields.type_config(self.issue_type_fields_draft)
            issue_detail_fields.parse_type_config(value)
            Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        except (OSError, ValueError) as error:
            messagebox.showerror("Could not export issue fields", str(error), parent=self.main)

    def import_type_fields(self) -> None:
        path = filedialog.askopenfilename(
            parent=self.main, title="Import issue field configuration", filetypes=[("JSON files", "*.json")]
        )
        if not path:
            return
        try:
            imported = issue_detail_fields.parse_type_config(json.loads(Path(path).read_text(encoding="utf-8")))
        except (OSError, UnicodeError, ValueError) as error:
            messagebox.showerror("Could not import issue fields", str(error), parent=self.main)
            return
        dialog = Toplevel(self.main, background=self.palette.background)
        dialog.title("Import issue fields")
        dialog.transient(self.main)
        generation = self.settings_generation
        ttk.Label(
            dialog, text="Replace all types, or merge? Imported types replace matching types.", wraplength=440
        ).pack(padx=16, pady=12)
        controls = ttk.Frame(dialog)
        controls.pack(padx=16, pady=(0, 12))

        def apply(merge: bool) -> None:
            if self.current_page != "Settings" or generation != self.settings_generation:
                messagebox.showwarning("Settings changed", "Import the fields again.", parent=dialog)
                return
            self.issue_type_fields_draft = {**self.issue_type_fields_draft, **imported} if merge else imported
            self.update_issue_field_type_options(list(self.issue_field_type_options.values()))
            dialog.destroy()

        ttk.Button(controls, text="Replace", command=lambda: apply(False)).pack(side=LEFT, padx=4)
        ttk.Button(controls, text="Merge", command=lambda: apply(True)).pack(side=LEFT, padx=4)
        ttk.Button(controls, text="Cancel", command=dialog.destroy).pack(side=LEFT, padx=4)
        self.center_dialog(dialog)

    def save_all_settings(self) -> None:
        if self.busy:
            messagebox.showinfo("Request in progress", "Wait for the current Jira request to finish.", parent=self.main)
            return
        try:
            width, height = self.parse_window_size(self.window_width_var.get(), self.window_height_var.get())
            time_format = self.time_format_var.get()
            if time_format not in ("12-hour", "24-hour"):
                raise ValueError("Choose 12-hour or 24-hour time.")
            shortcut = parse_shortcut(self.always_on_top_shortcut_var.get())[0]
            try:
                opacity = int(self.unfocused_opacity_var.get())
            except ValueError as error:
                raise ValueError("Enter an unfocused opacity from 30 to 100.") from error
            if not MIN_UNFOCUSED_OPACITY <= opacity <= 100:
                raise ValueError("Enter an unfocused opacity from 30 to 100.")
            sound = self.worklog_sound_var.get()
            sound_file = self.worklog_sound_file_var.get().strip()
            if sound not in ("System", "Custom", "Off"):
                raise ValueError("Choose System, Custom, or Off for notification sound.")
            if sound == "Custom":
                notifications.validate_sound_file(sound_file)
            try:
                interval = int(self.theme_interval_var.get())
            except ValueError as error:
                raise ValueError("Enter a whole theme interval from 0 to 86400 seconds.") from error
            if not 0 <= interval <= MAX_SYSTEM_THEME_INTERVAL:
                raise ValueError("Enter a whole theme interval from 0 to 86400 seconds.")
            theme = self.theme_mode_var.get(), self.theme_var.get()
            if theme[0] not in ("Light", "Dark", "System") or theme[1] not in themes.PALETTES:
                raise ValueError("Choose a valid theme and mode.")
            if self.auth_style_var.get() not in (Jira.OAUTH, Jira.API_TOKEN):
                raise ValueError("Choose a valid Jira authentication method.")
            callback = self.callback_url_var.get().strip()
            validate_oauth_callback(callback)
            custom_fields = issue_detail_fields.parse_field_config(
                issue_detail_fields.field_config(self.issue_fields_draft)
            )
            type_fields = issue_detail_fields.parse_type_config(
                issue_detail_fields.type_config(self.issue_type_fields_draft)
            )
            filters = {
                "category": {key for key, variable in self.home_category_vars.items() if variable.get()},
                **{
                    field: {value for value, variable in variables.items() if variable.get()}
                    for field, variables in self.home_filter_vars.items()
                },
            }
            palette_mode = self.palette_mode if theme == self.applied_theme else (
                themes.system_theme() if theme[0] == "System" else theme[0]
            )
        except (ValueError, JiraError, themes.SystemThemeError) as error:
            messagebox.showwarning("Invalid settings", str(error), parent=self.main)
            self.settings_status.set("Settings were not saved.")
            return

        worklog = self.default_worklog_text.get("1.0", "end-1c")
        jira_values = {"authstyle": self.auth_style_var.get()}
        jira_values.update({key: variable.get().strip() for key, variable in self.setting_vars.items()})
        selected_site = self.resource_labels.get(self.site_var.get())
        if selected_site is not None:
            jira_values["cloudid"] = selected_site
        jira_values["redirecturi"] = callback
        general_values = {
            "timeformat": time_format[:2], "windowwidth": str(width), "windowheight": str(height),
            "alwaysontop": str(self.settings_always_on_top_var.get()).lower(),
            "alwaysontopshortcut": shortcut, "fadewhenunfocused": str(self.fade_unfocused_var.get()).lower(),
            "unfocusedopacity": str(opacity), "worklogsound": sound, "worklogsoundfile": sound_file,
            "worklogdesktopnotification": str(self.worklog_desktop_var.get()).lower(),
            "debuglogging": str(self.debug_logging_var.get()).lower(),
            "thememode": theme[0], "theme": theme[1], "systemthemeinterval": str(interval),
            "homefilters": json.dumps({key: sorted(values) for key, values in filters.items()}, ensure_ascii=False),
            "defaultworklogmessage": json.dumps(worklog, ensure_ascii=False),
            "issuecustomfields": json.dumps(issue_detail_fields.field_config(custom_fields), ensure_ascii=False),
            "issuefieldtypes": json.dumps(issue_detail_fields.type_config(type_fields), ensure_ascii=False),
        }
        with self.config_lock:
            connection_keys = set(jira_values) - {"redirecturi"}
            connection_changed = any(
                self.config["Jira"].get(key, "") != jira_values[key] for key in connection_keys
            )
            updated_config = deepcopy(self.config)
            for section, values in (("General", general_values), ("Jira", jira_values)):
                for key, value in values.items():
                    updated_config[section][key] = value.replace("%", "%%")
            try:
                self.save_config(updated_config)
            except OSError as error:
                logging.error("Could not save settings: %s", error)
                messagebox.showerror("Could not save settings", str(error), parent=self.main)
                self.settings_status.set("Settings were not saved.")
                return
            for section, values in (("General", general_values), ("Jira", jira_values)):
                for key, value in values.items():
                    self.config[section][key] = value.replace("%", "%%")

        self.time_format, self.initial_window_size = time_format[:2], (width, height)
        self.always_on_top = self.settings_always_on_top_var.get()
        self.always_on_top_var.set(self.always_on_top)
        self.apply_always_on_top()
        self.fade_unfocused, self.unfocused_opacity = self.fade_unfocused_var.get(), opacity
        self.window_alpha = None
        self.apply_focus_opacity()
        self.always_on_top_shortcut_var.set(shortcut)
        if shortcut != self.always_on_top_shortcut:
            self.bind_always_on_top_shortcut(shortcut)
        self.home_filters, self.default_worklog_message = filters, worklog
        self.issue_custom_fields = custom_fields
        self.issue_type_fields = type_fields
        self.worklog_sound, self.worklog_sound_file = sound, sound_file
        self.worklog_desktop_notification = self.worklog_desktop_var.get()
        self.debug_logging = self.debug_logging_var.get()
        logging.getLogger().setLevel(logging.DEBUG if self.debug_logging else logging.INFO)
        self.saved_theme = theme
        self.system_theme_interval = interval
        if self.applied_theme != theme or self.palette_mode != palette_mode:
            self.applied_theme = theme
            self.theme_generation += 1
            self.last_system_theme_check = time.monotonic()
            self.set_palette(theme[1], palette_mode)
        self.theme_interval_var.set(str(interval))
        self.theme_interval_scale_var.set(interval)
        if connection_changed:
            self.set_connection_state("Not verified")
            self.issues.clear()
            self.clear_issue_type_icons()
            self.selected_issue_key = None
            self.last_auto_refresh = None
            self.reset_user_avatar()
            self.refresh_user_avatar()
        self.settings_status.set("Settings saved.")

    def create_scrollable_frame(self, parent: ttk.Frame) -> ttk.Frame:
        """Fill parent with a vertically scrollable canvas and return the frame inside it."""
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(0, weight=1)
        canvas = Canvas(parent, background=self.palette.background, highlightthickness=0)
        scrollbar = ttk.Scrollbar(parent, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")
        inner = ttk.Frame(canvas)
        window = canvas.create_window(0, 0, window=inner, anchor="nw")
        inner.bind("<Configure>", lambda event: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda event: canvas.itemconfigure(window, width=event.width))
        self.general_canvas = canvas
        return inner

    def load_home_settings(self) -> tuple[dict[str, set[str]], str]:
        default = {"category": {"indeterminate"}, "key": set(), "issuetype": set(), "status": set()}
        try:
            data = json.loads(self.config["General"]["homefilters"])
            message = json.loads(self.config["General"]["defaultworklogmessage"])
            if (
                not isinstance(data, dict) or set(data) != set(default)
                or any(not isinstance(values, list) or not all(isinstance(value, str) for value in values)
                       for values in data.values())
                or not set(data["category"]).issubset({"new", "indeterminate", "done"})
                or not isinstance(message, str)
            ):
                raise ValueError("Invalid Home filter or worklog message settings.")
            return {key: set(values) for key, values in data.items()}, message
        except (ValueError, KeyError) as error:
            logging.warning("Invalid Home Jira settings: %s", error)
            messagebox.showwarning("Invalid Home Jira settings", str(error), parent=self.main)
            return default, ""

    def render_home_jira_settings(self, frame: ttk.Frame) -> None:
        frame.columnconfigure(1, weight=1)
        ttk.Label(frame, text="Home issue filters", style="Section.TLabel").grid(
            row=0, column=0, columnspan=2, sticky="w"
        )
        ttk.Label(frame, text="Status categories").grid(row=1, column=0, sticky="w")
        categories = ttk.Frame(frame)
        categories.grid(row=1, column=1, sticky="w")
        self.home_category_vars = {}
        for key, label in (("new", "To Do"), ("indeterminate", "In Progress"), ("done", "Done")):
            variable = BooleanVar(value=key in self.home_filters["category"])
            self.home_category_vars[key] = variable
            ttk.Checkbutton(categories, text=label, variable=variable).pack(side=LEFT, padx=(0, 8))
        self.home_filter_vars = {}
        self.home_filter_buttons = {}
        for row, (field, label) in enumerate(
            (("key", "Project key"), ("issuetype", "Issue type"), ("status", "Status")), 2
        ):
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", pady=3)
            button = ttk.Menubutton(frame)
            menu = Menu(button, tearoff=False)
            button.configure(menu=menu)
            button.grid(row=row, column=1, sticky="ew", pady=3)
            values = {self.issue_filter_value(issue, field) for issue in self.issues.values()}
            values.update(self.home_filters[field])
            variables = {}
            for value in sorted(values, key=str.casefold):
                variable = BooleanVar(value=value in self.home_filters[field])
                variables[value] = variable
                menu.add_checkbutton(
                    label=value or "(Not set)", variable=variable,
                    command=lambda selected=field: self.update_home_filter_button(selected),
                )
            self.home_filter_vars[field] = variables
            self.home_filter_buttons[field] = button
            self.update_home_filter_button(field)
        ttk.Label(
            frame, text="Choices come from loaded assigned issues. No project, type or status selection means all; "
            "no status categories means no issues.",
            wraplength=600,
        ).grid(row=5, column=0, columnspan=2, sticky="w", pady=4)
        self.home_jira_status = StringVar()
        ttk.Label(frame, textvariable=self.home_jira_status, wraplength=600).grid(
            row=6, column=0, columnspan=2, sticky="w"
        )

    def render_worklog_settings(self, frame: ttk.Frame) -> None:
        frame.columnconfigure(0, weight=1)
        ttk.Label(frame, text="Stopwatch worklog", style="Section.TLabel").grid(
            row=0, column=0, sticky="w"
        )
        ttk.Label(frame, text="Default description (editable when logging time)").grid(
            row=1, column=0, sticky="w", pady=(0, 2)
        )
        self.default_worklog_text = ScrolledText(frame, width=50, height=3, wrap="word")
        self.default_worklog_text.grid(row=2, column=0, sticky="ew")
        self.default_worklog_text.insert("1.0", self.default_worklog_message)

    def update_home_filter_button(self, field: str) -> None:
        count = sum(variable.get() for variable in self.home_filter_vars[field].values())
        self.home_filter_buttons[field].configure(text=f"{count} selected" if count else "All")

    def save_home_jira_settings(self) -> None:
        filters = {
            "category": {key for key, variable in self.home_category_vars.items() if variable.get()},
            **{
                field: {value for value, variable in variables.items() if variable.get()}
                for field, variables in self.home_filter_vars.items()
            },
        }
        message = self.default_worklog_text.get("1.0", "end-1c")
        serialized = json.dumps({key: sorted(values) for key, values in filters.items()}, ensure_ascii=False)
        encoded_message = json.dumps(message, ensure_ascii=False)
        with self.config_lock:
            updated_config = deepcopy(self.config)
            updated_config["General"]["homefilters"] = serialized.replace("%", "%%")
            updated_config["General"]["defaultworklogmessage"] = encoded_message.replace("%", "%%")
            try:
                self.save_config(updated_config)
            except OSError as error:
                logging.error("Could not save Jira preferences: %s", error)
                messagebox.showerror("Could not save Jira preferences", str(error), parent=self.main)
                self.home_jira_status.set("Jira preferences were not saved.")
                return
            self.config["General"]["homefilters"] = serialized.replace("%", "%%")
            self.config["General"]["defaultworklogmessage"] = encoded_message.replace("%", "%%")
        self.home_filters = filters
        self.default_worklog_message = message
        self.home_jira_status.set("Jira preferences saved.")

    def render_general_settings(self, frame: ttk.Frame) -> None:
        ttk.Label(frame, text="General", style="Section.TLabel").grid(row=0, column=0, columnspan=2, sticky="w")
        ttk.Label(frame, text="Clock format").grid(row=1, column=0, sticky="w", pady=4)
        self.time_format_var = StringVar(value=f"{self.time_format}-hour")
        time_format = ttk.Combobox(
            frame, textvariable=self.time_format_var,
            values=("12-hour", "24-hour"), state="readonly",
        )
        time_format.grid(row=1, column=1, sticky="ew", padx=(12, 0), pady=4)
        ToolTip(time_format, lambda: "Choose how digital clock times are displayed.")
        ttk.Label(frame, text="Initial width (pixels)").grid(row=2, column=0, sticky="w", pady=4)
        self.window_width_var = StringVar(value=str(self.initial_window_size[0]))
        ttk.Entry(frame, textvariable=self.window_width_var).grid(row=2, column=1, sticky="ew", padx=(12, 0), pady=4)
        ttk.Label(frame, text="Initial height (pixels)").grid(row=3, column=0, sticky="w", pady=4)
        self.window_height_var = StringVar(value=str(self.initial_window_size[1]))
        ttk.Entry(frame, textvariable=self.window_height_var).grid(row=3, column=1, sticky="ew", padx=(12, 0), pady=4)
        self.settings_always_on_top_var = BooleanVar(value=self.always_on_top)
        ttk.Label(frame, text="Minimum: 800 × 560; maximum: 32767 × 32767 pixels.").grid(
            row=4, column=0, columnspan=2, sticky="w", pady=4
        )
        self.window_resolution_var = StringVar()
        ttk.Label(frame, textvariable=self.window_resolution_var).grid(
            row=5, column=0, columnspan=2, sticky="w", pady=4
        )
        self.update_window_resolution()
        ttk.Button(frame, text="Apply window size", command=self.apply_window_size).grid(
            row=6, column=0, columnspan=2, sticky="w", pady=(4, 8)
        )
        ttk.Separator(frame).grid(row=7, column=0, columnspan=2, sticky="ew", pady=4)
        ttk.Label(frame, text="Window behaviour", style="Section.TLabel").grid(
            row=8, column=0, columnspan=2, sticky="w"
        )
        always_on_top = ttk.Checkbutton(
            frame, text="Keep PyJira on top of other windows",
            variable=self.settings_always_on_top_var,
        )
        always_on_top.grid(row=9, column=0, columnspan=2, sticky="w", pady=4)
        ToolTip(always_on_top, lambda: "Applies when Settings are saved.")
        ttk.Label(frame, text="Always-on-top shortcut").grid(row=10, column=0, sticky="w", pady=4)
        self.always_on_top_shortcut_var = StringVar(value=self.always_on_top_shortcut)
        ttk.Entry(frame, textvariable=self.always_on_top_shortcut_var).grid(
            row=10, column=1, sticky="ew", padx=(12, 0), pady=4
        )
        self.fade_unfocused_var = BooleanVar(value=self.fade_unfocused)
        ttk.Checkbutton(
            frame, text="Make the window semi-transparent when it is not focused",
            variable=self.fade_unfocused_var,
        ).grid(row=11, column=0, columnspan=2, sticky="w", pady=4)
        ttk.Label(frame, text="Unfocused opacity (30–100%)").grid(row=12, column=0, sticky="w", pady=4)
        self.unfocused_opacity_var = StringVar(value=str(self.unfocused_opacity))
        ttk.Spinbox(
            frame, from_=MIN_UNFOCUSED_OPACITY, to=100, increment=5,
            textvariable=self.unfocused_opacity_var,
        ).grid(row=12, column=1, sticky="ew", padx=(12, 0), pady=4)
        self.general_status = StringVar(value="")
        ttk.Label(frame, textvariable=self.general_status, wraplength=700).grid(
            row=13, column=0, columnspan=2, sticky="w", pady=4
        )
        frame.columnconfigure(1, weight=1)

    def update_window_resolution(self, event: Event | None = None) -> None:
        if event is not None and event.widget != self.main:
            return
        if self.current_page == "Settings" and hasattr(self, "window_resolution_var"):
            self.window_resolution_var.set(
                f"Current window: {self.main.winfo_width()} × {self.main.winfo_height()} pixels. "
                f"Display: {self.main.winfo_screenwidth()} × {self.main.winfo_screenheight()} pixels."
            )

    def render_advanced_settings(self, frame: ttk.Frame) -> None:
        frame.columnconfigure(0, weight=1)
        ttk.Label(frame, text="Advanced", style="Section.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(
            frame, text="OAuth callback URL, including its localhost port. "
            "Register the same URL with Atlassian.", wraplength=650,
        ).grid(row=1, column=0, sticky="w", pady=(4, 6))
        self.callback_url_var = StringVar(value=self.config["Jira"].get("redirecturi", "http://localhost:3000"))
        ttk.Entry(frame, textvariable=self.callback_url_var).grid(row=2, column=0, sticky="ew")
        self.advanced_status = StringVar()
        ttk.Label(frame, textvariable=self.advanced_status, wraplength=650).grid(row=4, column=0, sticky="w")
        self.debug_logging_var = BooleanVar(value=self.debug_logging)
        ttk.Checkbutton(frame, text="Enable debug logging", variable=self.debug_logging_var).grid(
            row=5, column=0, sticky="w", pady=(12, 4)
        )
        ttk.Label(frame, text="Logs rotate locally; details that could contain credentials are omitted.").grid(
            row=6, column=0, sticky="w"
        )

    def save_debug_logging(self) -> None:
        enabled = self.debug_logging_var.get()
        with self.config_lock:
            updated_config = deepcopy(self.config)
            updated_config["General"]["debuglogging"] = str(enabled).lower()
            try:
                self.save_config(updated_config)
            except OSError as error:
                logging.error("Could not save logging setting: %s", error)
                messagebox.showerror("Could not save logging setting", str(error), parent=self.main)
                return
            self.config["General"]["debuglogging"] = str(enabled).lower()
        self.debug_logging = enabled
        logging.getLogger().setLevel(logging.DEBUG if enabled else logging.INFO)
        self.advanced_status.set("Logging setting saved.")

    def save_callback_url(self) -> None:
        if self.busy:
            messagebox.showinfo(
                "Request in progress", "Wait for the current Jira request to finish.", parent=self.main
            )
            return
        url = self.callback_url_var.get().strip()
        try:
            validate_oauth_callback(url)
        except JiraError as error:
            messagebox.showwarning("Invalid callback URL", str(error), parent=self.main)
            return
        with self.config_lock:
            updated_config = deepcopy(self.config)
            updated_config["Jira"]["redirecturi"] = url.replace("%", "%%")
            try:
                self.save_config(updated_config)
            except OSError as error:
                logging.error("Could not save callback URL: %s", error)
                messagebox.showerror("Could not save callback URL", str(error), parent=self.main)
                return
            self.config["Jira"]["redirecturi"] = url.replace("%", "%%")
        self.advanced_status.set("Callback URL saved. Register it with Atlassian before connecting.")

    def render_notification_settings(self, frame: ttk.Frame) -> None:
        frame.columnconfigure(1, weight=1)
        ttk.Label(frame, text="Worklog notifications", style="Section.TLabel").grid(
            row=0, column=0, columnspan=3, sticky="w"
        )
        ttk.Label(frame, text="Sound").grid(row=1, column=0, sticky="w", pady=4)
        self.worklog_sound_var = StringVar(value=self.worklog_sound)
        ttk.Combobox(
            frame, textvariable=self.worklog_sound_var, values=("System", "Custom", "Off"), state="readonly"
        ).grid(row=1, column=1, sticky="ew", padx=8, pady=4)
        ttk.Label(frame, text="Custom WAV file").grid(row=2, column=0, sticky="w", pady=4)
        self.worklog_sound_file_var = StringVar(value=self.worklog_sound_file)
        ttk.Entry(frame, textvariable=self.worklog_sound_file_var).grid(row=2, column=1, sticky="ew", padx=8, pady=4)
        ttk.Button(frame, text="Browse", command=self.choose_notification_sound).grid(row=2, column=2, pady=4)
        self.worklog_desktop_var = BooleanVar(value=self.worklog_desktop_notification)
        ttk.Checkbutton(frame, text="Show a desktop notification after logging time", variable=self.worklog_desktop_var).grid(
            row=3, column=0, columnspan=3, sticky="w", pady=8
        )
        self.notification_status = StringVar()
        ttk.Label(frame, textvariable=self.notification_status).grid(row=5, column=0, columnspan=3, sticky="w", pady=8)

    def choose_notification_sound(self) -> None:
        path = filedialog.askopenfilename(
            parent=self.main, title="Choose notification sound", filetypes=(("WAV audio", "*.wav"),)
        )
        if path:
            self.worklog_sound_file_var.set(path)
            self.worklog_sound_var.set("Custom")

    def save_notification_settings(self) -> None:
        mode = self.worklog_sound_var.get()
        path = self.worklog_sound_file_var.get().strip()
        try:
            if mode not in ("System", "Custom", "Off"):
                raise ValueError("Choose System, Custom, or Off.")
            if mode == "Custom":
                notifications.validate_sound_file(path)
        except ValueError as error:
            messagebox.showwarning("Invalid notification setting", str(error), parent=self.main)
            return
        desktop = self.worklog_desktop_var.get()
        with self.config_lock:
            updated_config = deepcopy(self.config)
            updated_config["General"]["worklogsound"] = mode
            updated_config["General"]["worklogsoundfile"] = path.replace("%", "%%")
            updated_config["General"]["worklogdesktopnotification"] = str(desktop).lower()
            try:
                self.save_config(updated_config)
            except OSError as error:
                logging.error("Could not save notification settings: %s", error)
                messagebox.showerror("Could not save notification settings", str(error), parent=self.main)
                return
            self.config["General"]["worklogsound"] = mode
            self.config["General"]["worklogsoundfile"] = path.replace("%", "%%")
            self.config["General"]["worklogdesktopnotification"] = str(desktop).lower()
        self.worklog_sound, self.worklog_sound_file = mode, path
        self.worklog_desktop_notification = desktop
        self.notification_status.set("Notification settings saved.")

    def apply_window_size(self) -> None:
        try:
            width, height = self.parse_window_size(self.window_width_var.get(), self.window_height_var.get())
        except ValueError as error:
            messagebox.showwarning("Invalid window size", str(error), parent=self.main)
            return
        if self.main.state() == "zoomed":
            self.main.state("normal")
        self.main.geometry(f"{width}x{height}")
        self.general_status.set("Window size applied. Save to use it on startup.")

    def save_general_settings(self) -> None:
        try:
            width, height = self.parse_window_size(self.window_width_var.get(), self.window_height_var.get())
            selected = self.time_format_var.get()
            if selected not in ("12-hour", "24-hour"):
                raise ValueError("Choose 12-hour or 24-hour time.")
            shortcut = parse_shortcut(self.always_on_top_shortcut_var.get())[0]
            try:
                opacity = int(self.unfocused_opacity_var.get())
            except ValueError:
                opacity = 0
            if not MIN_UNFOCUSED_OPACITY <= opacity <= 100:
                raise ValueError(f"Enter an unfocused opacity from {MIN_UNFOCUSED_OPACITY} to 100.")
        except ValueError as error:
            messagebox.showwarning("Invalid general settings", str(error), parent=self.main)
            return
        time_format = selected[:2]
        fade = self.fade_unfocused_var.get()
        with self.config_lock:
            updated_config = deepcopy(self.config)
            updated_config.set("General", "timeformat", time_format)
            updated_config.set("General", "windowwidth", str(width))
            updated_config.set("General", "windowheight", str(height))
            updated_config.set("General", "alwaysontopshortcut", shortcut)
            updated_config.set("General", "fadewhenunfocused", str(fade).lower())
            updated_config.set("General", "unfocusedopacity", str(opacity))
            try:
                self.save_config(updated_config)
            except OSError as error:
                logging.error("Could not save general settings: %s", error)
                messagebox.showerror("Could not save general settings", str(error), parent=self.main)
                self.general_status.set("General settings were not saved.")
                return
            self.config.set("General", "timeformat", time_format)
            self.config.set("General", "windowwidth", str(width))
            self.config.set("General", "windowheight", str(height))
            self.config.set("General", "alwaysontopshortcut", shortcut)
            self.config.set("General", "fadewhenunfocused", str(fade).lower())
            self.config.set("General", "unfocusedopacity", str(opacity))
        self.time_format = time_format
        self.initial_window_size = width, height
        self.fade_unfocused, self.unfocused_opacity = fade, opacity
        self.window_alpha = None
        self.always_on_top_shortcut_var.set(shortcut)
        if shortcut != self.always_on_top_shortcut:
            self.bind_always_on_top_shortcut(shortcut)
        self.update_clocks()
        self.general_status.set("General settings saved. The initial window size applies on startup.")

    def render_theme_settings(self, frame: ttk.Frame) -> None:
        ttk.Label(frame, text="Theme", style="Section.TLabel").pack(anchor="w")
        ttk.Label(frame, text="Mode").pack(anchor="w", pady=(0, 4))
        self.theme_mode_var = StringVar(value=self.saved_theme[0])
        self.theme_mode_selector = ttk.Combobox(
            frame, textvariable=self.theme_mode_var,
            values=("Light", "Dark", "System"), state="readonly",
        )
        self.theme_mode_selector.pack(anchor="w", fill=X)
        ttk.Label(frame, text="Palette").pack(anchor="w", pady=(8, 4))
        self.theme_var = StringVar(value=self.saved_theme[1])
        self.theme_selector = ttk.Combobox(
            frame, textvariable=self.theme_var,
            values=tuple(themes.PALETTES), state="readonly",
        )
        self.theme_selector.pack(anchor="w", fill=X)
        ttk.Label(frame, text="System theme polling interval (seconds)").pack(anchor="w", pady=(8, 4))
        interval_row = ttk.Frame(frame)
        interval_row.pack(fill=X)
        self.theme_interval_var = StringVar(value=str(self.system_theme_interval))
        self.theme_interval_scale_var = DoubleVar(value=self.system_theme_interval)
        ttk.Scale(
            interval_row, from_=0, to=MAX_SYSTEM_THEME_INTERVAL, variable=self.theme_interval_scale_var,
            command=lambda value: self.theme_interval_var.set(str(round(float(value)))),
        ).pack(side=LEFT, fill=X, expand=True, padx=(0, 8))
        interval_entry = ttk.Spinbox(
            interval_row, from_=0, to=MAX_SYSTEM_THEME_INTERVAL, textvariable=self.theme_interval_var, width=8
        )
        interval_entry.pack(side=LEFT)
        def sync_interval(_event: Event | None = None) -> None:
            try:
                value = int(self.theme_interval_var.get())
                if 0 <= value <= MAX_SYSTEM_THEME_INTERVAL:
                    self.theme_interval_scale_var.set(value)
            except ValueError:
                pass
        interval_entry.bind("<FocusOut>", sync_interval)
        interval_entry.bind("<Return>", sync_interval)
        interval_entry.configure(command=sync_interval)
        ttk.Label(frame, text="0 disables polling; System mode is still detected when applied.").pack(anchor="w", pady=(4, 0))
        controls = ttk.Frame(frame)
        controls.pack(anchor="w", pady=12)
        ttk.Button(controls, text="Apply theme", command=self.preview_theme).pack(side=LEFT, padx=(0, 8))
        ttk.Button(controls, text="Cancel", command=self.reset_theme_preview).pack(side=LEFT)
        self.theme_status = StringVar(value="")
        ttk.Label(frame, textvariable=self.theme_status).pack(anchor="w")

    def preview_theme(self) -> None:
        if self.apply_theme(self.theme_mode_var.get(), self.theme_var.get()):
            self.theme_status.set("Previewing theme. Save to keep it.")

    def save_theme(self) -> None:
        selected = self.theme_mode_var.get(), self.theme_var.get()
        try:
            interval = int(self.theme_interval_var.get())
            if not 0 <= interval <= MAX_SYSTEM_THEME_INTERVAL:
                raise ValueError
        except ValueError:
            messagebox.showwarning(
                "Invalid theme interval", "Enter a whole number from 0 to 86400 seconds.", parent=self.main
            )
            return
        if not self.apply_theme(*selected):
            return
        with self.config_lock:
            updated_config = deepcopy(self.config)
            updated_config.set("General", "thememode", selected[0])
            updated_config.set("General", "theme", selected[1])
            updated_config.set("General", "systemthemeinterval", str(interval))
            try:
                self.save_config(updated_config)
            except OSError as error:
                logging.error("Could not save theme: %s", error)
                messagebox.showerror("Could not save theme", str(error), parent=self.main)
                self.theme_status.set("Theme was not saved.")
                return
            self.config.set("General", "thememode", selected[0])
            self.config.set("General", "theme", selected[1])
            self.config.set("General", "systemthemeinterval", str(interval))
        self.system_theme_interval = interval
        self.theme_interval_var.set(str(interval))
        self.theme_interval_scale_var.set(interval)
        self.saved_theme = selected
        self.theme_status.set("Theme saved.")

    def reset_theme_preview(self) -> None:
        if self.applied_theme != self.saved_theme:
            self.apply_theme(*self.saved_theme, fallback=True)
        if hasattr(self, "theme_var"):
            self.theme_mode_var.set(self.saved_theme[0])
            self.theme_var.set(self.saved_theme[1])
            self.theme_interval_var.set(str(self.system_theme_interval))
            self.theme_interval_scale_var.set(self.system_theme_interval)
            self.theme_status.set("")

    def render_jira_settings(self, frame: ttk.Frame) -> None:
        frame.columnconfigure(1, weight=1)
        ttk.Label(frame, text="Jira connection", style="Section.TLabel").grid(
            row=0, column=0, columnspan=2, sticky="w"
        )
        jira_config = self.config["Jira"]
        self.auth_style_var = StringVar(
            value=jira_config.get("authstyle", Jira.OAUTH)
        )
        ttk.Label(frame, text="Authentication").grid(row=1, column=0, sticky="w", padx=(0, 12), pady=4)
        auth_style = ttk.Combobox(
            frame,
            textvariable=self.auth_style_var,
            values=(Jira.OAUTH, Jira.API_TOKEN),
            state="readonly",
        )
        auth_style.grid(row=1, column=1, sticky="ew", pady=4)

        self.setting_vars: dict[str, StringVar] = {}
        self.setting_rows: dict[str, tuple[ttk.Label, ttk.Entry]] = {}
        settings = (
            ("OAuth client ID", "clientid", False, 2),
            ("OAuth client secret", "clientsecret", True, 3),
            ("Atlassian account email", "email", False, 2),
            ("Jira API token", "apitoken", True, 3),
            ("Jira Cloud site URL", "siteurl", False, 4),
        )
        for label, key, secret, row in settings:
            title = ttk.Label(frame, text=label)
            title.grid(row=row, column=0, sticky="w", padx=(0, 12), pady=4)
            variable = StringVar(value=jira_config.get(key, ""))
            self.setting_vars[key] = variable
            entry = ttk.Entry(frame, textvariable=variable, show="*" if secret else "")
            entry.grid(row=row, column=1, sticky="ew", pady=4)
            self.setting_rows[key] = (title, entry)

        ttk.Label(
            frame,
            text="Credentials are saved in the operating-system credential store.",
            wraplength=700,
        ).grid(row=8, column=0, columnspan=2, sticky="w", pady=(8, 2))
        ttk.Button(frame, text="Connect / verify", command=self.connect_jira).grid(
            row=9, column=0, sticky="w", pady=8
        )
        self.cancel_connection_button = ttk.Button(
            frame, text="Cancel connection", command=self.cancel_jira_connection
        )
        self.cancel_connection_button.grid(row=9, column=1, sticky="e", pady=8)
        self.update_cancel_connection_button()

        self.site_label = ttk.Label(frame, text="OAuth Jira site", style="Section.TLabel")
        self.site_label.grid(row=10, column=0, columnspan=2, sticky="w", pady=(12, 2))
        self.site_var = StringVar()
        self.site_combo = ttk.Combobox(frame, textvariable=self.site_var, state="readonly")
        self.site_combo.grid(row=11, column=0, columnspan=2, sticky="ew")
        self.site_combo.bind(
            "<<ComboboxSelected>>", lambda _event: self.connection_status.set("Save settings to use this Jira site.")
        )
        ttk.Label(frame, textvariable=self.connection_status, wraplength=700).grid(
            row=12, column=0, columnspan=2, sticky="w", pady=8
        )
        indicator = ttk.Frame(frame)
        indicator.grid(row=13, column=0, columnspan=2, sticky="w")
        self.connection_indicator = ttk.Label(indicator, textvariable=self.connection_state_var)
        self.connection_indicator.pack(side=LEFT)
        self.connection_progress = ttk.Progressbar(indicator, mode="indeterminate", length=90)
        self.update_connection_indicator()
        ttk.Button(
            frame, text="Jira authentication help",
            command=lambda: self.open_link(
                "https://developer.atlassian.com/cloud/jira/platform/oauth-2-3lo-apps/"
                if self.auth_style_var.get() == Jira.OAUTH
                else "https://developer.atlassian.com/cloud/jira/platform/basic-auth-for-rest-apis/"
            ),
        ).grid(row=14, column=0, sticky="w", pady=4)
        ToolTip(auth_style, lambda: "Choose OAuth or an Atlassian API token.")
        for key, (_label, entry) in self.setting_rows.items():
            ToolTip(entry, lambda name=key: {
                "clientid": "The client ID from your Atlassian OAuth app.",
                "clientsecret": "The client secret from your Atlassian OAuth app.",
                "email": "The email address of your Atlassian account.",
                "apitoken": "An API token created for your Atlassian account.",
                "siteurl": "Your HTTPS Jira Cloud site URL.",
            }[name])
        self.populate_resource_selector()
        auth_style.bind("<<ComboboxSelected>>", self.update_auth_fields)
        self.update_auth_fields()

    def update_auth_fields(self, _event: object = None) -> None:
        del _event
        is_oauth = self.auth_style_var.get() == Jira.OAUTH
        oauth_keys = {"clientid", "clientsecret"}
        for key, widgets in self.setting_rows.items():
            for widget in widgets:
                if (key in oauth_keys) == is_oauth:
                    widget.grid()
                else:
                    widget.grid_remove()
        for widget in (self.site_label, self.site_combo):
            if is_oauth:
                widget.grid()
            else:
                widget.grid_remove()

    def save_settings(self, refresh_avatar: bool = True) -> bool:
        if self.busy:
            messagebox.showinfo(
                "Request in progress", "Wait for the current Jira request to finish.",
                parent=self.main,
            )
            return False
        values = {"authstyle": self.auth_style_var.get()}
        values.update({key: variable.get().strip() for key, variable in self.setting_vars.items()})
        with self.config_lock:
            jira_config = self.config["Jira"]
            changed = any(jira_config.get(key, "") != value for key, value in values.items())
            updated_config = deepcopy(self.config)
            for key, value in values.items():
                updated_config["Jira"][key] = value.replace("%", "%%")
            try:
                self.save_config(updated_config)
            except OSError as error:
                logging.error("Could not save Jira settings: %s", error)
                messagebox.showerror("Could not save Jira settings", str(error), parent=self.main)
                self.connection_status.set("Jira settings were not saved.")
                return False
            for key, value in values.items():
                jira_config[key] = value.replace("%", "%%")
        if changed:
            self.set_connection_state("Not verified")
            self.issues.clear()
            self.clear_issue_type_icons()
            self.selected_issue_key = None
            self.last_auto_refresh = None
            self.reset_user_avatar()
        self.connection_status.set("Settings saved.")
        if changed and refresh_avatar:
            self.refresh_user_avatar()
        return True

    def connect_jira(self) -> None:
        if not self.save_settings(refresh_avatar=False):
            return
        cancel_event = threading.Event()
        self.connection_cancel_event = cancel_event
        self.update_cancel_connection_button()
        self.set_connection_state("Connecting")
        self.connection_status.set("Connecting to Jira…")
        self.run_async(
            lambda: self._jira_client().authorize(cancel_event),
            self.finish_jira_connection,
            self.fail_jira_connection,
        )

    def update_cancel_connection_button(self) -> None:
        if self.current_page == "Settings" and hasattr(self, "cancel_connection_button"):
            event = self.connection_cancel_event
            self.cancel_connection_button.configure(
                state="normal" if event is not None and not event.is_set() else "disabled"
            )

    def cancel_jira_connection(self) -> None:
        event = self.connection_cancel_event
        if event is not None:
            event.set()
            self.set_connection_state("Cancelling")
            self.connection_status.set("Cancelling connection; waiting for the current request to finish…")
            self.update_cancel_connection_button()

    def finish_jira_connection(self, resources: list[dict[str, str]]) -> None:
        self.connection_cancel_event = None
        self.update_cancel_connection_button()
        self.on_jira_connected(resources)

    def fail_jira_connection(self, error: Exception) -> None:
        self.connection_cancel_event = None
        self.update_cancel_connection_button()
        if isinstance(error, JiraAuthorizationCancelled):
            self.set_connection_state("Not verified")
            self.connection_status.set("Jira connection cancelled.")
        else:
            self.set_connection_state("Connection failed")
            self.connection_status.set(str(error))

    def set_connection_state(self, state: str) -> None:
        self.connection_state = state
        self.connection_state_var.set(state)
        if self.current_page == "Settings" and hasattr(self, "connection_progress"):
            self.update_connection_indicator()

    def update_connection_indicator(self) -> None:
        colors = {"Connected": "#17873a", "Connection failed": "#c52c2c"}
        self.connection_indicator.configure(foreground=colors.get(self.connection_state, self.palette.foreground))
        if self.connection_state in ("Connecting", "Cancelling"):
            self.connection_progress.pack(side=LEFT, padx=8)
            self.connection_progress.start(75)
        else:
            self.connection_progress.stop()
            self.connection_progress.pack_forget()

    def on_jira_connected(self, resources: list[dict[str, str]]) -> None:
        with self.config_lock:
            updated_config = deepcopy(self.config)
            jira_config = updated_config["Jira"]
            jira_config["cloudresources"] = json.dumps(resources).replace("%", "%%")
            current_id = jira_config.get("cloudid", "")
            ids = {resource["id"] for resource in resources}
            if len(resources) == 1:
                jira_config["cloudid"] = resources[0]["id"].replace("%", "%%")
            elif current_id not in ids:
                jira_config["cloudid"] = ""
            try:
                self.save_config(updated_config)
            except OSError as error:
                logging.error("Could not save Jira connection: %s", error)
                self.set_connection_state("Connection failed")
                self.connection_status.set("Jira connection could not be saved.")
                messagebox.showerror("Could not save Jira connection", str(error), parent=self.main)
                return
            self.config["Jira"]["cloudresources"] = jira_config.get("cloudresources", "").replace("%", "%%")
            self.config["Jira"]["cloudid"] = jira_config.get("cloudid", "").replace("%", "%%")
        self.issues.clear()
        self.clear_issue_type_icons()
        self.selected_issue_key = None
        self.last_auto_refresh = None
        self.reset_user_avatar()
        self.resources = resources
        self.set_connection_state("Connected")
        if resources:
            self.connection_status.set("OAuth connected. Select the Jira site to use.")
        else:
            self.connection_status.set("Jira API-token connection verified.")
        if self.current_page == "Settings":
            self.populate_resource_selector()
            self.refresh_user_avatar()
        elif self.current_page in ("Home", "Jira") and self.has_jira_connection():
            self.refresh_issues("auto")

    def populate_resource_selector(self) -> None:
        if not hasattr(self, "site_combo"):
            return
        self.resource_labels = {}
        labels = []
        selected_label = ""
        selected_id = self.config["Jira"].get("cloudid", "")
        for resource in self.resources:
            label = resource["name"]
            if resource.get("url"):
                label = f"{label} — {resource['url']}"
            self.resource_labels[label] = resource["id"]
            labels.append(label)
            if resource["id"] == selected_id:
                selected_label = label
        self.site_combo.configure(values=labels)
        self.site_var.set(selected_label)

    def select_site(self, _event: object = None) -> None:
        del _event
        selected_id = self.resource_labels.get(self.site_var.get())
        if selected_id:
            if self.busy:
                self.populate_resource_selector()
                messagebox.showinfo(
                    "Request in progress", "Wait for the current Jira request to finish.",
                    parent=self.main,
                )
                return
            with self.config_lock:
                updated_config = deepcopy(self.config)
                updated_config["Jira"]["cloudid"] = selected_id.replace("%", "%%")
                try:
                    self.save_config(updated_config)
                except OSError as error:
                    logging.error("Could not save Jira site: %s", error)
                    self.populate_resource_selector()
                    messagebox.showerror("Could not save Jira site", str(error), parent=self.main)
                    return
                changed = selected_id != self.config["Jira"].get("cloudid", "")
                self.config["Jira"]["cloudid"] = selected_id.replace("%", "%%")
            if changed:
                self.issues.clear()
                self.clear_issue_type_icons()
                self.selected_issue_key = None
                self.last_auto_refresh = None
                self.reset_user_avatar()
            self.connection_status.set("Jira site selected.")
            self.refresh_user_avatar()

    def has_jira_connection(self) -> bool:
        if self.credential_error:
            return False
        config = self.config["Jira"]
        if config.get("authstyle", Jira.OAUTH) == Jira.API_TOKEN:
            return all(config.get(key, "").strip() for key in ("siteurl", "email", "apitoken"))
        if not config.get("cloudid", "").strip():
            return False
        try:
            valid_token = (
                bool(config.get("accesstoken", "").strip())
                and float(config.get("tokenexpiresat", "0")) > time.time() + 60
            )
        except ValueError:
            valid_token = False
        can_refresh = all(
            config.get(key, "").strip()
            for key in ("refreshtoken", "clientid", "clientsecret")
        )
        return valid_token or can_refresh

    def refresh_issues(self, source: str = "manual") -> None:
        """Refresh issues while keeping automatic and manual cooldowns independent."""
        if source == "auto" and self.current_page not in ("Home", "Jira"):
            return
        now = time.monotonic()
        last_refresh = self.last_auto_refresh if source == "auto" else self.last_manual_refresh
        if source in ("auto", "manual") and last_refresh is not None:
            remaining = REFRESH_INTERVAL - (now - last_refresh)
            if remaining > 0:
                if source == "manual":
                    messagebox.showinfo(
                        "Refresh delay",
                        f"Please wait {math.ceil(remaining)} more second(s) before refreshing again.",
                        parent=self.main,
                    )
                else:
                    self.auto_refresh_job = self.main.after(
                        max(1, math.ceil(remaining * 1000)), self.retry_auto_refresh
                    )
                return
        if self.busy:
            if source == "auto":
                self.auto_refresh_job = self.main.after(500, self.retry_auto_refresh)
            else:
                messagebox.showinfo(
                    "Request in progress",
                    "Wait for the current Jira request to finish.",
                    parent=self.main,
                )
            return
        if source == "auto":
            self.last_auto_refresh = now
        elif source == "manual":
            self.last_manual_refresh = now
        self.issue_status.set("Loading assigned issues…")
        self.set_avatar_loading(True)

        context = self.issue_context

        def load() -> tuple[str, list[dict[str, Any]]]:
            try:
                client = self._jira_client()
                user = client.get_current_user()
            except (JiraError, ValueError):
                self.avatar_results.put((context, None))
                raise
            self.load_jira_avatar(client, user, context)
            return user.get("displayName", "Connected user"), client.get_assigned_issues()

        self.run_async(
            load,
            lambda result: self.on_issues_loaded(result) if context == self.issue_context else None,
            lambda error: self.on_refresh_error(error) if context == self.issue_context else None,
        )

    def load_jira_avatar(self, client: Jira, user: dict[str, Any], context: int) -> None:
        try:
            image = client.get_user_avatar(user)
        except (JiraError, ValueError) as error:
            logging.warning("Could not load Jira user avatar: %s", error)
            image = None
        self.avatar_results.put((context, image))

    def refresh_user_avatar(self) -> None:
        if not self.has_jira_connection():
            return
        context = self.issue_context
        if self.busy:
            self.main.after(
                500,
                lambda: self.refresh_user_avatar() if context == self.issue_context else None,
            )
            return
        self.set_avatar_loading(True)

        def load() -> None:
            client = self._jira_client()
            self.load_jira_avatar(client, client.get_current_user(), context)

        self.run_async(
            load, lambda _: None,
            lambda error: self.on_user_avatar_error(context, error),
        )

    def on_user_avatar_error(self, context: int, error: Exception) -> None:
        logging.warning("Could not load Jira user avatar: %s", error)
        if context == self.issue_context:
            self.set_avatar_loading(False)
            self.show_user_avatar(self.system_avatar, "system")

    def set_avatar_loading(self, loading: bool) -> None:
        if loading:
            self.avatar_loading_label.pack(side="bottom", anchor="center", padx=12, pady=4)
        else:
            self.avatar_loading_label.pack_forget()

    def reset_user_avatar(self) -> None:
        self.set_avatar_loading(False)
        self.user_avatar_source = ""
        self.show_user_avatar(self.system_avatar, "system")

    def show_user_avatar(self, content: bytes | None, source: str) -> None:
        if content is None:
            self.user_avatar_label.pack_forget()
            self.user_avatar_image = None
            self.user_avatar_source = ""
            return
        with Image.open(BytesIO(content)) as image:
            self.user_avatar_image = ImageTk.PhotoImage(image, master=self.main)
        self.user_avatar_label.configure(image=self.user_avatar_image)
        self.user_avatar_label.pack(side="bottom", anchor="center", padx=12, pady=12)
        self.user_avatar_source = source

    def update_user_avatar(self) -> None:
        while True:
            try:
                context, image = self.avatar_results.get_nowait()
            except Empty:
                return
            if context is None:
                self.system_avatar = image
                if self.user_avatar_source != "jira":
                    self.show_user_avatar(image, "system")
            elif context == self.issue_context:
                self.set_avatar_loading(False)
                if image is not None:
                    self.show_user_avatar(image, "jira")
                else:
                    self.show_user_avatar(self.system_avatar, "system")

    def retry_auto_refresh(self) -> None:
        self.auto_refresh_job = None
        if self.current_page in ("Home", "Jira") and self.has_jira_connection():
            self.refresh_issues("auto")

    def on_refresh_error(self, error: Exception) -> None:
        self.set_avatar_loading(False)
        self.issue_status.set("Could not load assigned issues.")
        messagebox.showerror("Jira request failed", str(error), parent=self.main)

    def on_issues_loaded(self, result: tuple[str, list[dict[str, Any]]]) -> None:
        user, issues = result
        self.last_issues_updated = datetime.now().astimezone()
        if self.current_page in ("Home", "Jira"):
            self.issue_last_updated_var.set(self.format_refresh_time(self.last_issues_updated))
        self.issues = {issue["key"]: issue for issue in issues if issue.get("key")}
        self.update_issue_filter_options()
        if self.selected_issue_key not in self.issues:
            self.selected_issue_key = None
        if self.current_page in ("Home", "Jira"):
            self.populate_issues()
            count = len(self.issue_tree.get_children())
            description = "matching issue(s)" if self.current_page == "Home" else "issue(s)"
            self.issue_status.set(f"{count} {description} assigned to {user}.")
            if self.current_page == "Home":
                self.update_timer_issue()
        type_ids = {
            str(issue_type["id"])
            for issue in self.issues.values()
            if (issue_type := (issue.get("fields", {}).get("issuetype") or {}))
            and issue_type.get("id")
        }
        missing_ids = type_ids - self.issue_type_icons.keys()
        if missing_ids:
            context = self.issue_context
            self.run_async(
                lambda: self._jira_client().get_issue_type_icons(missing_ids),
                lambda result: self.on_issue_type_icons_loaded(context, result),
                self.on_issue_type_icons_error,
            )

    def clear_issue_type_icons(self) -> None:
        self.issue_context += 1
        self.last_issues_updated = None
        if self.current_page in ("Home", "Jira") and hasattr(self, "issue_last_updated_var"):
            self.issue_last_updated_var.set(self.format_refresh_time(None))
        self.issue_type_icons.clear()
        self.issue_type_images.clear()

    def on_issue_type_icons_loaded(
        self, context: int, result: tuple[dict[str, bytes], list[str]]
    ) -> None:
        if context != self.issue_context:
            return
        icons, errors = result
        self.issue_type_icons.update(icons)
        self.issue_type_images.clear()
        for dialog in tuple(self.issue_detail_windows):
            if dialog.winfo_exists():
                self.update_issue_detail_icon(dialog)
        if self.current_page in ("Home", "Jira"):
            self.populate_issues()
        if errors:
            message = f"Some issue type icons could not be loaded: {'; '.join(errors)}"
            logging.warning("Some issue type icons could not be loaded: %s", errors)
            self.issue_status.set(message)

    def on_issue_type_icons_error(self, error: Exception) -> None:
        logging.warning("Could not load issue type icons: %s", error)
        self.issue_status.set(f"Could not load issue type icons: {error}")

    def issue_type_image(self, type_id: str, name: str) -> ImageTk.PhotoImage | None:
        icon = self.issue_type_icons.get(type_id)
        if not icon:
            return None
        key = (type_id, name)
        if key not in self.issue_type_images:
            try:
                font = ImageFont.truetype("arial.ttf", 12)
            except OSError:
                font = ImageFont.load_default()
            with Image.open(BytesIO(icon)) as source:
                icon_image = source.convert("RGBA")
            bounds = font.getbbox(name)
            text_width = max(1, math.ceil(font.getlength(name)))
            height = max(18, bounds[3] - bounds[1], icon_image.height)
            image = Image.new("RGBA", (text_width + 5 + icon_image.width, height))
            draw = ImageDraw.Draw(image)
            draw.text((0, (height - (bounds[3] - bounds[1])) // 2 - bounds[1]), name, font=font, fill=self.palette.foreground)
            image.alpha_composite(icon_image, (text_width + 5, (height - icon_image.height) // 2))
            self.issue_type_images[key] = ImageTk.PhotoImage(image, master=self.main)
        return self.issue_type_images[key]

    @staticmethod
    def issue_filter_value(issue: dict[str, Any], field: str) -> str:
        if field == "key":
            return str(issue.get("key", "")).partition("-")[0]
        value = (issue.get("fields", {}).get(field) or {}).get("name")
        return value if isinstance(value, str) else ""

    def update_issue_filter_options(self) -> None:
        for field in ("key", "issuetype", "status"):
            values = {self.issue_filter_value(issue, field) for issue in self.issues.values()}
            self.issue_filters[field].intersection_update(values)
            if self.current_page != "Jira":
                continue
            menu = self.issue_filter_menus[field]
            menu.delete(0, END)
            menu.add_command(
                label="Show all", command=lambda selected=field: self.clear_issue_filter(selected)
            )
            if values:
                menu.add_separator()
            variables = {}
            for value in sorted(values, key=str.casefold):
                variable = BooleanVar(master=self.main, value=value in self.issue_filters[field])
                variables[value] = variable
                menu.add_checkbutton(
                    label=value or "(Not set)",
                    variable=variable,
                    command=lambda selected=field, name=value, var=variable:
                        self.set_issue_filter(selected, name, var.get()),
                )
            self.issue_filter_vars[field] = variables
            self.update_issue_filter_button(field)

    def update_issue_filter_button(self, field: str) -> None:
        title = {"key": "Key", "issuetype": "Type", "status": "Status"}[field]
        count = len(self.issue_filters[field])
        self.issue_filter_buttons[field].configure(
            text=f"{title}: {count} selected" if count else f"{title}: All"
        )

    def clear_issue_filter(self, field: str) -> None:
        self.issue_filters[field].clear()
        for variable in self.issue_filter_vars[field].values():
            variable.set(False)
        self.update_issue_filter_button(field)
        self.populate_issues()

    def set_issue_filter(self, field: str, value: str, selected: bool) -> None:
        if selected:
            self.issue_filters[field].add(value)
        else:
            self.issue_filters[field].discard(value)
        self.update_issue_filter_button(field)
        self.populate_issues()

    def populate_issues(self) -> None:
        if not hasattr(self, "issue_tree"):
            return
        for item in self.issue_tree.get_children():
            self.issue_tree.delete(item)
        type_width = 140
        for key, issue in self.issues.items():
            fields = issue.get("fields", {})
            status = fields.get("status") or {}
            category = status.get("statusCategory") or {}
            if self.current_page == "Home":
                if category.get("key") not in self.home_filters["category"]:
                    continue
                if any(
                    selected and self.issue_filter_value(issue, field) not in selected
                    for field, selected in self.home_filters.items() if field != "category"
                ):
                    continue
            if self.current_page == "Jira" and any(
                selected and self.issue_filter_value(issue, field) not in selected
                for field, selected in self.issue_filters.items()
            ):
                continue
            priority = fields.get("priority") or {}
            issue_type = fields.get("issuetype") or {}
            type_name = issue_type.get("name", "")
            type_image = self.issue_type_image(str(issue_type.get("id", "")), type_name)
            if type_image:
                type_width = max(type_width, type_image.width() + 12)
            self.issue_tree.insert(
                "",
                END,
                iid=key,
                text="" if type_image else type_name,
                image=type_image or "",
                values=(
                    key,
                    fields.get("summary", ""),
                    type_name,
                    status.get("name", ""),
                    priority.get("name", ""),
                ),
            )
        self.issue_tree.column("#0", minwidth=type_width, width=type_width, stretch=False)
        self.apply_issue_sort()
        if self.selected_issue_key and self.issue_tree.exists(self.selected_issue_key):
            self.issue_tree.selection_set(self.selected_issue_key)
            self.issue_tree.focus(self.selected_issue_key)
        self.on_issue_selected()
        if self.current_page == "Jira":
            self.issue_filter_count.set(
                f"Showing {len(self.issue_tree.get_children())} of {len(self.issues)}"
            )

    def sort_issues(self, column: str) -> None:
        current = self.issue_sorts[self.current_page]
        if current is None or current[0] != column:
            self.issue_sorts[self.current_page] = (column, False)
        elif not current[1]:
            self.issue_sorts[self.current_page] = (column, True)
        else:
            self.issue_sorts[self.current_page] = None
        self.apply_issue_sort()

    def apply_issue_sort(self) -> None:
        sort = self.issue_sorts[self.current_page]
        keys = [key for key in self.issues if self.issue_tree.exists(key)]
        if sort is not None:
            column, descending = sort
            keys.sort(
                key=lambda key: str(self.issue_tree.set(key, column)).casefold(),
                reverse=descending,
            )
        for index, key in enumerate(keys):
            self.issue_tree.move(key, "", index)
        for heading, column, title in ISSUE_HEADINGS:
            marker = ""
            if sort is not None and sort[0] == column:
                marker = " v" if sort[1] else " ^"
            self.issue_tree.heading(heading, text=title + marker)

    def on_issue_selected(self, _event: object = None) -> None:
        del _event
        selection = self.issue_tree.selection()
        if selection:
            self.selected_issue_key = selection[0]
        issue = self.issues.get(selection[0]) if selection else None
        enabled = "normal" if issue else "disabled"
        for button in (self.comment_button, self.transition_button):
            button.configure(state=enabled)
        if self.current_page == "Home":
            self.update_timer_issue()
        if not issue:
            self.issue_details.configure(text="Select an issue to see its details.")
            return
        self.issue_details.configure(text=self.format_issue_details(issue))

    @staticmethod
    def format_issue_details(issue: dict[str, Any]) -> str:
        fields = issue.get("fields", {})
        project = fields.get("project") or {}
        issue_type = fields.get("issuetype") or {}
        status = fields.get("status") or {}
        priority = fields.get("priority") or {}
        return (
            f"{issue['key']} · {fields.get('summary', '')}\n"
            f"Project: {project.get('name', '')}    "
            f"Type: {issue_type.get('name', '')}    "
            f"Status: {status.get('name', '')}    "
            f"Priority: {priority.get('name', '')}"
        )

    def selected_issue(self) -> dict[str, Any] | None:
        if self.current_page in ("Home", "Jira") and hasattr(self, "issue_tree"):
            selection = self.issue_tree.selection()
            if selection:
                self.selected_issue_key = selection[0]
        if self.selected_issue_key:
            return self.issues.get(self.selected_issue_key)
        return None

    def update_timer_issue(self) -> None:
        issue = self.issues.get(self.selected_issue_key or "")
        if issue:
            summary = issue.get("fields", {}).get("summary", "")
            self.timer_issue_var.set(f"Selected issue: {issue['key']} · {summary}")
        else:
            self.timer_issue_var.set("Select an issue to log time.")

    def center_dialog(self, dialog: Toplevel) -> None:
        self.main.update_idletasks()
        dialog.update_idletasks()
        x = (
            self.main.winfo_rootx()
            + (self.main.winfo_width() - dialog.winfo_width()) // 2
            - (dialog.winfo_rootx() - dialog.winfo_x())
        )
        y = (
            self.main.winfo_rooty()
            + (self.main.winfo_height() - dialog.winfo_height()) // 2
            - (dialog.winfo_rooty() - dialog.winfo_y())
        )
        def offset(value: int, screen_size: int, window_size: int) -> str:
            if value >= 0:
                return f"+{value}"
            return f"-{screen_size - window_size - value}"

        dialog.geometry(
            offset(x, dialog.winfo_screenwidth(), dialog.winfo_width())
            + offset(y, dialog.winfo_screenheight(), dialog.winfo_height())
        )

    def request_available_for_dialog(self, dialog: Tk | Toplevel) -> bool:
        if self.busy:
            messagebox.showinfo(
                "Request in progress", "Wait for the current Jira request to finish.",
                parent=dialog,
            )
            return False
        return True

    def confirm_action(self, title: str, message: str, parent: Toplevel) -> bool:
        dialog = Toplevel(parent, background=self.palette.background)
        dialog.title(title)
        dialog.transient(parent)
        result = False

        def finish(confirmed: bool) -> None:
            nonlocal result
            result = confirmed
            dialog.destroy()

        ttk.Label(dialog, text=message, wraplength=500).pack(padx=18, pady=(18, 12))
        buttons = ttk.Frame(dialog)
        buttons.pack(padx=18, pady=(0, 18))
        ttk.Button(buttons, text="Yes", command=lambda: finish(True)).pack(side=LEFT, padx=4)
        no_button = ttk.Button(buttons, text="No", command=lambda: finish(False))
        no_button.pack(side=LEFT, padx=4)
        dialog.protocol("WM_DELETE_WINDOW", lambda: finish(False))
        dialog.bind("<Escape>", lambda _: finish(False))
        previous_grab = dialog.grab_current()
        self.center_dialog(dialog)
        dialog.grab_set()
        no_button.focus_set()
        try:
            self.main.wait_window(dialog)
        finally:
            if previous_grab is not None and previous_grab.winfo_exists():
                previous_grab.grab_set()
        return result

    def open_comment(self) -> None:
        issue = self.selected_issue()
        if not issue:
            return
        issue_key = issue["key"]
        dialog = Toplevel(self.main, background=self.palette.background)
        dialog.title(f"Comment on {issue_key}")
        dialog.transient(self.main)
        dialog.grab_set()
        ttk.Label(dialog, text=f"Add a comment to {issue_key}").pack(anchor="w", padx=12, pady=(12, 4))
        text = ScrolledText(dialog, width=60, height=8, wrap="word")
        text.pack(fill=BOTH, expand=True, padx=12, pady=4)

        def submit() -> None:
            comment = text.get("1.0", "end").strip()
            if not comment:
                messagebox.showwarning("Comment required", "Enter a comment before posting.", parent=dialog)
                return
            if not self.request_available_for_dialog(dialog):
                return
            if not self.confirm_action(
                "Confirm comment",
                f"Post this comment to {issue_key}?",
                parent=dialog,
            ):
                return
            dialog.destroy()
            self.issue_status.set(f"Posting comment to {issue_key}…")
            self.run_async(
                lambda: self._jira_client().add_comment(issue_key, comment),
                lambda result: self.on_comment_added(issue_key, result),
            )

        ttk.Button(dialog, text="Post comment", command=submit).pack(anchor="e", padx=12, pady=12)
        self.center_dialog(dialog)

    def load_transitions(self) -> None:
        issue = self.selected_issue()
        if not issue:
            return
        issue_key = issue["key"]
        self.issue_status.set(f"Loading available states for {issue_key}…")
        self.run_async(
            lambda: self._jira_client().get_transitions(issue_key),
            lambda transitions: self.open_transition_dialog(issue_key, transitions),
        )

    def open_transition_dialog(
        self, issue_key: str, transitions: list[dict[str, Any]]
    ) -> None:
        if not transitions:
            messagebox.showinfo(
                "No available state changes",
                f"Jira reports no available transitions for {issue_key}.",
                parent=self.main,
            )
            return
        dialog = Toplevel(self.main, background=self.palette.background)
        dialog.title(f"Move {issue_key}")
        dialog.transient(self.main)
        dialog.grab_set()
        ttk.Label(dialog, text=f"Choose an available state for {issue_key}").pack(
            anchor="w", padx=12, pady=(12, 4)
        )
        labels = []
        by_label: dict[str, dict[str, Any]] = {}
        for transition in transitions:
            target = transition.get("to") or {}
            target_name = target.get("name", transition.get("name", "Unknown state"))
            transition_name = transition.get("name", target_name)
            label = (
                target_name
                if target_name == transition_name
                else f"{target_name} ({transition_name})"
            )
            if label in by_label:
                label = f"{label} [{transition.get('id', '')}]"
            by_label[label] = transition
            labels.append(label)
        selected_transition = StringVar()
        picker = ttk.Combobox(dialog, textvariable=selected_transition, values=labels, state="readonly", width=55)
        picker.pack(fill=X, padx=12, pady=6)
        fields_frame = ttk.Frame(dialog)
        fields_frame.pack(fill=X, padx=12, pady=6)
        field_entries: dict[str, tuple[ttk.Entry | ttk.Combobox, dict[str, Any], dict[str, str]]] = {}

        def render_required_fields(_event: object = None) -> None:
            del _event
            for child in fields_frame.winfo_children():
                child.destroy()
            field_entries.clear()
            transition = by_label.get(selected_transition.get())
            if not transition:
                return
            for field_id, spec in (transition.get("fields") or {}).items():
                if not spec.get("required"):
                    continue
                label = spec.get("name", field_id)
                ttk.Label(fields_frame, text=label).pack(anchor="w", pady=(4, 0))
                allowed_values = spec.get("allowedValues") or []
                if allowed_values:
                    options: dict[str, str] = {}
                    for option in allowed_values:
                        if isinstance(option, dict):
                            option_label = str(
                                option.get("value", option.get("name", option.get("id", option)))
                            )
                            option_value = str(option.get("id", option_label))
                        else:
                            option_label = str(option)
                            option_value = option_label
                        options[option_label] = option_value
                    entry: ttk.Entry | ttk.Combobox = ttk.Combobox(
                        fields_frame,
                        values=list(options),
                        state="readonly",
                    )
                    field_entries[field_id] = (entry, spec, options)
                else:
                    entry = ttk.Entry(fields_frame)
                    field_entries[field_id] = (entry, spec, {})
                entry.pack(fill=X, pady=2)

        picker.bind("<<ComboboxSelected>>", render_required_fields)

        def submit() -> None:
            transition = by_label.get(selected_transition.get())
            if not transition:
                messagebox.showwarning("State required", "Choose a destination state.", parent=dialog)
                return
            if not self.request_available_for_dialog(dialog):
                return
            payload: dict[str, Any] = {}
            for field_id, (entry, spec, options) in field_entries.items():
                value = entry.get().strip()
                if not value:
                    messagebox.showwarning(
                        "Required field",
                        f"Enter a value for {spec.get('name', field_id)}.",
                        parent=dialog,
                    )
                    return
                if options:
                    payload[field_id] = {"id": options[value]}
                elif spec.get("schema", {}).get("type") in {"number", "integer"}:
                    try:
                        payload[field_id] = (
                            int(value)
                            if spec["schema"]["type"] == "integer"
                            else float(value)
                        )
                    except ValueError:
                        messagebox.showwarning(
                            "Invalid number",
                            f"Enter a number for {spec.get('name', field_id)}.",
                            parent=dialog,
                        )
                        return
                else:
                    payload[field_id] = value
            target = (transition.get("to") or {}).get("name", transition.get("name", "the selected state"))
            if not self.confirm_action(
                "Confirm state change",
                f"Move {issue_key} to {target}?",
                parent=dialog,
            ):
                return
            dialog.destroy()
            self.issue_status.set(f"Moving {issue_key} to {target}…")
            self.run_async(
                lambda: self._jira_client().transition_issue(
                    issue_key, str(transition["id"]), payload
                ),
                lambda result: self.on_transition_success(
                    issue_key, target, result
                ),
            )

        ttk.Button(dialog, text="Move issue", command=submit).pack(anchor="e", padx=12, pady=12)
        dialog.minsize(420, 160)
        self.center_dialog(dialog)

    def open_worklog(self) -> None:
        if self.busy or self.worklog_pending:
            messagebox.showinfo(
                "Request in progress",
                "Wait for the current Jira request to finish before logging time.",
                parent=self.main,
            )
            return
        if self.worklog_completed:
            messagebox.showinfo(
                "Time already logged",
                "Clear the stopwatch before recording another worklog.",
                parent=self.main,
            )
            return
        issue = self.selected_issue()
        if not issue:
            messagebox.showinfo("Select an issue", "Select a Jira issue before logging time.", parent=self.main)
            return
        seconds = self.stopwatch.elapsed_seconds
        started = self.stopwatch.work_started_at
        if seconds < 60 or started is None:
            messagebox.showinfo(
                "Not enough time recorded",
                "Record at least one minute before logging time to Jira.",
                parent=self.main,
            )
            return

        self.stopwatch.pause()
        self.update_timer_display()
        seconds = self.stopwatch.elapsed_seconds
        issue_key = issue["key"]
        duration = format_work_duration(seconds)
        dialog = Toplevel(self.main, background=self.palette.background)
        dialog.title(f"Log time to {issue_key}")
        dialog.transient(self.main)
        dialog.grab_set()
        ttk.Label(dialog, text=f"Log {duration} to {issue_key}?").pack(
            anchor="w", padx=12, pady=(12, 4)
        )
        ttk.Label(dialog, text="Work description (optional)").pack(anchor="w", padx=12, pady=(6, 2))
        comment = ScrolledText(dialog, width=55, height=5, wrap="word")
        comment.pack(fill=BOTH, expand=True, padx=12, pady=4)
        comment.insert("1.0", self.default_worklog_message)

        def cancel() -> None:
            dialog.destroy()
            if hasattr(self, "issue_status"):
                self.issue_status.set("Worklog canceled. The paused time can be resumed or cleared.")

        def submit() -> None:
            note = comment.get("1.0", "end").strip()
            if not self.request_available_for_dialog(dialog):
                return
            if not self.confirm_action(
                "Confirm worklog",
                f"Log {duration} to {issue_key}?",
                parent=dialog,
            ):
                cancel()
                return
            dialog.destroy()
            self.worklog_pending = True
            self.issue_status.set(f"Logging {duration} to {issue_key}…")
            started_value = started.strftime("%Y-%m-%dT%H:%M:%S.000%z")
            self.run_async(
                lambda: self._jira_client().log_work(
                    issue_key, seconds, started_value, note
                ),
                lambda result: self.on_worklog_success(issue_key, result),
                self.on_worklog_error,
            )

        buttons = ttk.Frame(dialog)
        buttons.pack(fill=X, padx=12, pady=12)
        ttk.Button(buttons, text="Cancel", command=cancel).pack(side=RIGHT, padx=(6, 0))
        ttk.Button(buttons, text="Log time", command=submit).pack(side=RIGHT)
        dialog.protocol("WM_DELETE_WINDOW", cancel)
        self.center_dialog(dialog)

    def open_manual_worklog(self, issue_key: str) -> None:
        if self.busy:
            messagebox.showinfo(
                "Request in progress", "Wait for the current Jira request to finish.", parent=self.main
            )
            return
        dialog = Toplevel(self.main, background=self.palette.background)
        dialog.title(f"Log work to {issue_key}")
        dialog.transient(self.main)
        dialog.grab_set()
        ttk.Label(dialog, text="Time spent (e.g. 1w 2d 3h 30m)").pack(anchor="w", padx=12, pady=(12, 2))
        duration = ttk.Entry(dialog, width=55)
        duration.pack(fill=X, padx=12, pady=4)
        ttk.Label(dialog, text="Started, local time (YYYY-MM-DD HH:MM)").pack(anchor="w", padx=12, pady=(6, 2))
        started = ttk.Entry(dialog, width=55)
        started.insert(0, datetime.now().strftime("%Y-%m-%d %H:%M"))
        started.pack(fill=X, padx=12, pady=4)
        ttk.Label(dialog, text="Work description (optional)").pack(anchor="w", padx=12, pady=(6, 2))
        comment = ScrolledText(dialog, width=55, height=5, wrap="word")
        comment.pack(fill=BOTH, expand=True, padx=12, pady=4)
        pending = False

        def cancel() -> None:
            if pending:
                messagebox.showinfo("Request in progress", "Wait for the worklog request to finish.", parent=dialog)
                return
            dialog.destroy()

        def submit() -> None:
            nonlocal pending
            if not self.request_available_for_dialog(dialog):
                return
            time_spent = duration.get().strip()
            if not time_spent:
                messagebox.showwarning("Time required", "Enter a Jira duration, such as 1h 30m.", parent=dialog)
                return
            try:
                start_time = datetime.strptime(started.get().strip(), "%Y-%m-%d %H:%M").astimezone()
            except (ValueError, OverflowError, OSError):
                messagebox.showwarning(
                    "Invalid start time", "Enter a valid local date and time as YYYY-MM-DD HH:MM.", parent=dialog
                )
                return
            if not self.confirm_action(
                "Confirm worklog", f"Log {time_spent} to {issue_key} starting {started.get().strip()}?",
                parent=dialog,
            ):
                return
            if not self.request_available_for_dialog(dialog):
                return
            note = comment.get("1.0", "end").strip()
            started_value = start_time.strftime("%Y-%m-%dT%H:%M:%S.000%z")
            pending = True
            self.issue_status.set(f"Logging {time_spent} to {issue_key}…")

            def succeeded(_result: Any) -> None:
                dialog.destroy()
                self.notify_worklog_success()
                messagebox.showinfo("Time logged", f"Time logged to {issue_key}.", parent=self.main)
                self._after_issue_action(f"Time logged to {issue_key}.")

            def failed(error: Exception) -> None:
                nonlocal pending
                pending = False
                self.issue_status.set("Worklog failed. Your draft has been preserved.")
                messagebox.showerror("Worklog failed", str(error), parent=dialog)

            self.run_async(
                lambda: self._jira_client().log_work(issue_key, time_spent, started_value, note),
                succeeded, failed,
            )

        buttons = ttk.Frame(dialog)
        buttons.pack(fill=X, padx=12, pady=12)
        ttk.Button(buttons, text="Cancel", command=cancel).pack(side=RIGHT, padx=(6, 0))
        ttk.Button(buttons, text="Log work", command=submit).pack(side=RIGHT)
        dialog.protocol("WM_DELETE_WINDOW", cancel)
        self.center_dialog(dialog)
        duration.focus_set()

    def on_comment_added(self, issue_key: str, _result: Any) -> None:
        del _result
        self.issue_status.set(f"Comment added to {issue_key}.")

    def on_transition_success(
        self, issue_key: str, target: str, _result: Any
    ) -> None:
        del _result
        self._after_issue_action(f"{issue_key} moved to {target}.")

    def on_worklog_success(self, issue_key: str, _result: Any) -> None:
        del _result
        self.worklog_pending = False
        self.worklog_completed = True
        self.notify_worklog_success()
        messagebox.showinfo(
            "Time logged",
            f"Time logged to {issue_key}. Clear the stopwatch before starting again.",
            parent=self.main,
        )
        self._after_issue_action(f"Time logged to {issue_key}.")

    def notify_worklog_success(self) -> None:
        if self.worklog_sound == "System":
            try:
                self.main.bell()
            except TclError as error:
                self.notification_errors.put(str(error))
        mode, path = self.worklog_sound, self.worklog_sound_file
        desktop = self.worklog_desktop_notification
        errors = self.notification_errors
        if mode != "Custom" and not desktop:
            return

        def notify() -> None:
            for enabled, action in (
                (mode == "Custom", lambda: notifications.play_custom_sound(path)),
                (desktop, notifications.show_desktop_notification),
            ):
                if enabled:
                    try:
                        action()
                    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
                        errors.put(str(error))

        threading.Thread(target=notify, daemon=True).start()

    def update_notification_errors(self) -> None:
        while True:
            try:
                error = self.notification_errors.get_nowait()
            except Empty:
                return
            logging.warning("Worklog notification failed: %s", error)
            messagebox.showwarning("Worklog notification failed", error, parent=self.main)

    def on_worklog_error(self, error: Exception) -> None:
        self.worklog_pending = False
        if hasattr(self, "issue_status"):
            self.issue_status.set(
                "Worklog failed. The paused time can be resumed or cleared."
            )
        messagebox.showerror("Worklog failed", str(error), parent=self.main)

    def _after_issue_action(self, message: str) -> None:
        if hasattr(self, "issue_status"):
            self.issue_status.set(message)
        if self.current_page in ("Home", "Jira"):
            self.refresh_issues("action")

    def start_timer(self) -> None:
        if self.worklog_pending:
            messagebox.showinfo(
                "Worklog in progress",
                "Wait for the Jira worklog request to finish before starting the timer.",
                parent=self.main,
            )
            return
        if self.worklog_completed:
            messagebox.showinfo(
                "Time already logged",
                "Clear the stopwatch before starting again.",
                parent=self.main,
            )
            return
        self.cleared_timer_snapshot = None
        self.timer_clear_undone = False
        self.stopwatch.start()
        self.update_timer_display()

    def toggle_timer(self) -> None:
        if self.stopwatch.running:
            self.pause_timer()
        else:
            self.start_timer()

    def pause_timer(self) -> None:
        self.stopwatch.pause()
        self.update_timer_display()

    def clear_timer(self) -> None:
        if self.worklog_pending:
            messagebox.showinfo(
                "Worklog in progress",
                "Wait for the Jira worklog request to finish before clearing the timer.",
                parent=self.main,
            )
            return
        snapshot = self.stopwatch.snapshot()
        if snapshot[1] is not None or self.worklog_completed:
            self.cleared_timer_snapshot = snapshot, self.worklog_completed
            self.timer_clear_undone = False
        self.stopwatch.reset()
        self.worklog_completed = False
        self.update_timer_display()

    def undo_timer_clear(self) -> None:
        if self.worklog_pending or self.cleared_timer_snapshot is None or self.timer_clear_undone:
            return
        snapshot, completed = self.cleared_timer_snapshot
        self.stopwatch.restore(snapshot)
        self.worklog_completed = completed
        self.timer_clear_undone = True
        self.update_timer_display()

    def redo_timer_clear(self) -> None:
        if self.worklog_pending or self.cleared_timer_snapshot is None or not self.timer_clear_undone:
            return
        self.stopwatch.reset()
        self.worklog_completed = False
        self.timer_clear_undone = False
        self.update_timer_display()

    def update_timer_display(self) -> None:
        if self.current_page != "Home" or not hasattr(self, "timer_var"):
            return
        seconds = self.stopwatch.elapsed_seconds
        self.timer_var.set(format_duration(seconds))
        state = "Running" if self.stopwatch.running else (
            "Paused" if self.stopwatch.work_started_at is not None else "Ready"
        )
        self.timer_state_var.set(state)
        self.log_time_button.configure(state="normal" if seconds >= 60 else "disabled")
        running = self.stopwatch.running
        self.timer_toggle_button.configure(
            text="Stop" if running else "Start",
            state="disabled" if not running and (self.worklog_completed or self.worklog_pending) else "normal",
        )
        if hasattr(self, "undo_clear_button"):
            can_undo = self.cleared_timer_snapshot is not None and not self.timer_clear_undone
            can_redo = self.cleared_timer_snapshot is not None and self.timer_clear_undone
            self.undo_clear_button.configure(state="normal" if can_undo and not self.worklog_pending else "disabled")
            self.redo_clear_button.configure(state="normal" if can_redo and not self.worklog_pending else "disabled")

    def update_clocks(self) -> None:
        now = datetime.now().astimezone()
        for label, clock, zone in self.clock_displays:
            local_time = now.astimezone(zone)
            card = self.clock_card_by_label.get(label)
            if card is not None:
                self.update_clock_card(card, local_time, now)
                clock.set_time(local_time)
                continue
            separator = "\n" if self.time_format == "12" else "  "
            label.configure(text=local_time.strftime("%a %d %b") + separator + self.format_clock_time(local_time))
            clock.set_time(local_time)

    def tick(self) -> None:
        try:
            self.process_async_results()
            self.check_system_theme()
            self.update_user_avatar()
            self.update_notification_errors()
            self.update_clocks()
            self.update_timer_display()
            self.apply_focus_opacity()
        finally:
            if not self.closed:
                self.main.after(250, self.tick)

    def _jira_client(self) -> Jira:
        if self.credential_error or self.credential_store is None:
            raise JiraError(
                self.credential_error or "The operating-system credential store is unavailable."
            )
        self.credential_store.check_available()
        return Jira(self.config["Jira"], self.save_config, self.config_lock)

    def run_async(
        self,
        operation: Callable[[], Any],
        on_success: Callable[[Any], None],
        on_error: Callable[[Exception], None] | None = None,
    ) -> None:
        if self.busy:
            if hasattr(self, "issue_status"):
                self.issue_status.set("Wait for the current Jira request to finish.")
            else:
                messagebox.showinfo(
                    "Request in progress",
                    "Wait for the current Jira request to finish.",
                    parent=self.main,
                )
            return
        self.busy = True

        def worker() -> None:
            try:
                result = operation()
            except Exception as error:
                self.async_results.put((None, error, on_success, on_error))
            else:
                self.async_results.put((result, None, on_success, on_error))

        threading.Thread(target=worker, daemon=True).start()

    def process_async_results(self) -> None:
        while True:
            try:
                result, error, on_success, on_error = self.async_results.get_nowait()
            except Empty:
                return
            if error is not None:
                self.finish_async_error(error, on_error)
            else:
                self.finish_async_success(result, on_success)

    def finish_async_success(
        self, result: Any, on_success: Callable[[Any], None]
    ) -> None:
        self.busy = False
        on_success(result)

    def finish_async_error(
        self,
        error: Exception,
        on_error: Callable[[Exception], None] | None,
    ) -> None:
        self.busy = False
        logging.warning("Jira background request failed: %s", type(error).__name__)
        if on_error:
            on_error(error)
        else:
            messagebox.showerror("Jira request failed", str(error), parent=self.main)

    def close(self) -> None:
        if self.busy:
            messagebox.showwarning(
                "Request in progress",
                "Wait for the current Jira request to finish before closing.",
                parent=self.main,
            )
            return
        if self.stopwatch.running and not messagebox.askyesno(
            "Stopwatch running",
            "The stopwatch is still running. Close PyJira?",
            parent=self.main,
        ):
            return
        match = re.fullmatch(r"\d+x\d+([+-]\d+[+-]\d+)", self.main.geometry())
        if match:
            with self.config_lock:
                updated_config = deepcopy(self.config)
                updated_config.set("General", "windowposition", match.group(1))
                try:
                    self.save_config(updated_config)
                except OSError as error:
                    logging.error("Could not save window position: %s", error)
                    if not messagebox.askyesno(
                        "Could not save window position",
                        f"{error}\n\nClose without saving the window position?",
                        parent=self.main,
                    ):
                        return
        self.closed = True
        self.main.destroy()


if __name__ == "__main__":
    PyJira()
