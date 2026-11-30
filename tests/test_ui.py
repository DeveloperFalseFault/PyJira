import gc
import json
import math
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from tkinter import font
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from PIL import Image, ImageChops, ImageTk

import main
import themes
from jira import Jira
from stopwatch import Stopwatch


class MemoryCredentialBackend:
    def __init__(self):
        self.values = {}

    def get_password(self, service, username):
        return self.values.get((service, username))

    def set_password(self, service, username, value):
        self.values[(service, username)] = value

    def delete_password(self, service, username):
        del self.values[(service, username)]


class AppTests(unittest.TestCase):
    def setUp(self):
        gc.collect()
        self.backend = MemoryCredentialBackend()
        backend_patch = patch.object(main.credentials, "select_backend", return_value=self.backend)
        backend_patch.start()
        self.addCleanup(backend_patch.stop)
        logging_patch = patch.object(main, "configure_logging")
        logging_patch.start()
        self.addCleanup(logging_patch.stop)
        notification_patch = patch.object(main.notifications, "show_desktop_notification")
        notification_patch.start()
        self.addCleanup(notification_patch.stop)
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        config_path = Path(self.directory.name) / "config.ini"
        with patch.object(main, "CONFIG_PATH", config_path), patch.object(
            main.Tk, "mainloop"
        ):
            self.app = main.PyJira()
        self.app.main.withdraw()
        self.addCleanup(self.close_app)

    def test_background_result_is_dispatched_on_the_ui_thread(self):
        class ImmediateThread:
            def __init__(self, target, daemon):
                del daemon
                self.target = target

            def start(self):
                self.target()

        calls = []
        with patch.object(main.threading, "Thread", ImmediateThread), patch.object(
            self.app.main, "after"
        ) as after:
            self.app.run_async(lambda: "result", calls.append)
            after.assert_not_called()
            self.assertEqual(calls, [])
            self.assertTrue(self.app.busy)
            self.app.process_async_results()
        self.assertEqual(calls, ["result"])
        self.assertFalse(self.app.busy)

    def test_background_error_is_dispatched_and_clears_busy(self):
        class ImmediateThread:
            def __init__(self, target, daemon):
                del daemon
                self.target = target

            def start(self):
                self.target()

        errors = []

        def fail():
            raise ValueError("failed")

        with patch.object(main.threading, "Thread", ImmediateThread), patch.object(
            self.app.main, "after"
        ) as after:
            self.app.run_async(fail, lambda _: self.fail("unexpected success"), errors.append)
            after.assert_not_called()
            self.app.process_async_results()
        self.assertEqual(str(errors[0]), "failed")
        self.assertFalse(self.app.busy)

    def test_background_result_runs_callback_on_tk_thread(self):
        threads = []
        main_thread = threading.get_ident()

        def operation():
            return threading.get_ident()

        self.app.run_async(operation, lambda worker_thread: threads.append(
            (worker_thread, threading.get_ident())
        ))
        deadline = time.monotonic() + 5
        while self.app.busy and time.monotonic() < deadline:
            self.app.main.update()
            time.sleep(0.01)
        self.assertFalse(self.app.busy)
        self.assertEqual(len(threads), 1)
        self.assertNotEqual(threads[0][0], main_thread)
        self.assertEqual(threads[0][1], main_thread)

    def test_tick_is_rescheduled_after_an_error(self):
        with patch.object(self.app, "check_system_theme", side_effect=RuntimeError("UI failure")), patch.object(
            self.app.main, "after"
        ) as after:
            with self.assertRaisesRegex(RuntimeError, "UI failure"):
                self.app.tick()
        after.assert_called_once_with(250, self.app.tick)

    def test_failed_connection_allows_correcting_and_saving_secret(self):
        config_path = Path(self.directory.name) / "config.ini"
        self.app.show_page("Settings")
        self.app.setting_vars["clientid"].set("client")
        self.app.setting_vars["clientsecret"].set("incorrect")
        client = unittest.mock.Mock()
        client.authorize.side_effect = main.JiraError("invalid client secret")
        with patch.object(main, "CONFIG_PATH", config_path), patch.object(
            self.app, "_jira_client", return_value=client
        ):
            self.app.connect_jira()
            deadline = time.monotonic() + 5
            while self.app.busy and time.monotonic() < deadline:
                self.app.main.update()
                time.sleep(0.01)
            self.assertFalse(self.app.busy)
            self.assertIn("invalid client secret", self.app.connection_status.get())
            self.app.setting_vars["clientsecret"].set("correct")
            self.assertTrue(self.app.save_settings(refresh_avatar=False))
            self.assertEqual(self.app.config["Jira"]["clientsecret"], "correct")

    def test_cancel_connection_requests_cancellation_and_preserves_busy_until_worker_finishes(self):
        self.app.show_page("Settings")
        self.app.busy = True
        self.app.connection_cancel_event = threading.Event()
        self.app.cancel_jira_connection()
        self.assertTrue(self.app.connection_cancel_event.is_set())
        self.assertTrue(self.app.busy)
        self.assertIn("Cancelling", self.app.connection_status.get())
        self.app.busy = False

    def test_cancelled_connection_keeps_settings_locked_until_worker_exits(self):
        config_path = Path(self.directory.name) / "config.ini"
        self.app.show_page("Settings")
        started = threading.Event()
        release = threading.Event()
        client = unittest.mock.Mock()

        def authorize(cancel_event):
            started.set()
            cancel_event.wait(5)
            release.wait(5)
            raise main.JiraAuthorizationCancelled("cancelled")

        client.authorize.side_effect = authorize
        try:
            with patch.object(main, "CONFIG_PATH", config_path), patch.object(
                self.app, "_jira_client", return_value=client
            ), patch.object(main.messagebox, "showinfo"):
                self.app.connect_jira()
                self.assertTrue(started.wait(5))
                self.app.show_page("Clock")
                self.app.show_page("Settings")
                self.assertEqual(str(self.app.cancel_connection_button["state"]), "normal")
                self.app.cancel_jira_connection()
                self.app.setting_vars["clientsecret"].set("corrected")
                self.assertFalse(self.app.save_settings(refresh_avatar=False))
                self.assertTrue(self.app.busy)
                release.set()
                deadline = time.monotonic() + 5
                while self.app.busy and time.monotonic() < deadline:
                    self.app.main.update()
                    time.sleep(0.01)
                self.assertFalse(self.app.busy)
                self.assertIn("cancelled", self.app.connection_status.get())
                self.assertIsNone(self.app.connection_cancel_event)
                self.assertTrue(self.app.save_settings(refresh_avatar=False))
                self.assertEqual(self.app.config["Jira"]["clientsecret"], "corrected")
        finally:
            release.set()

    def test_failed_config_replacement_preserves_existing_file(self):
        config_path = Path(self.directory.name) / "config.ini"
        before = config_path.read_bytes()
        with patch.object(main, "CONFIG_PATH", config_path), patch.object(
            main.os, "replace", side_effect=OSError("disk full")
        ), self.assertRaises(OSError):
            self.app.save_config()
        self.assertEqual(config_path.read_bytes(), before)
        self.assertEqual(list(config_path.parent.glob("config.ini.*.tmp")), [])

    def test_failed_settings_write_removes_new_credential_store_entries(self):
        config_path = Path(self.directory.name) / "config.ini"
        before = config_path.read_bytes()
        self.app.show_page("Settings")
        self.app.setting_vars["apitoken"].set("new-secret")
        with patch.object(main, "CONFIG_PATH", config_path), patch.object(
            main.os, "replace", side_effect=OSError("disk full")
        ), patch.object(main.messagebox, "showerror"), self.assertLogs(level="ERROR"):
            self.assertFalse(self.app.save_settings())
        self.assertEqual(config_path.read_bytes(), before)
        self.assertEqual(self.backend.values, {})
        self.assertEqual(self.app.config["Jira"]["apitoken"], "")

    def test_settings_save_failure_preserves_connection_and_does_not_connect(self):
        self.app.show_page("Settings")
        self.app.auth_style_var.set(Jira.API_TOKEN)
        self.app.setting_vars["siteurl"].set("https://example.atlassian.net")
        self.app.setting_vars["email"].set("user@example.test")
        self.app.setting_vars["apitoken"].set("token")
        with patch.object(self.app, "save_config", side_effect=OSError("disk full")), patch.object(
            main.messagebox, "showerror"
        ) as error, patch.object(self.app, "run_async") as run, self.assertLogs(level="ERROR"):
            self.app.connect_jira()
        error.assert_called_once()
        run.assert_not_called()
        self.assertEqual(self.app.config["Jira"]["authstyle"], Jira.OAUTH)

    def test_settings_save_accepts_literal_percent_in_credentials(self):
        self.app.show_page("Settings")
        self.app.setting_vars["apitoken"].set("token%value")
        config_path = Path(self.directory.name) / "config.ini"
        with patch.object(main, "CONFIG_PATH", config_path):
            self.app.save_settings()
            saved = main.configparser.ConfigParser()
            saved.read(config_path, encoding="utf-8")
        self.assertEqual(saved["Jira"]["apitoken"], "")
        self.assertEqual(self.app.config["Jira"]["apitoken"], "token%value")
        self.assertIn("token%value", self.backend.values.values())

    def test_config_disables_references_and_preserves_escaped_percent_signs(self):
        config_path = Path(self.directory.name) / "literal-config.ini"
        config_path.write_text(
            "[Jira]\nclientid = literal%%value\nemail = %(clientsecret)s\n",
            encoding="utf-8",
        )
        with patch.object(main, "CONFIG_PATH", config_path), patch.object(
            main.Tk, "mainloop"
        ):
            reopened = main.PyJira()
        try:
            reopened.config["Jira"]["clientsecret"] = "synthetic-secret"
            self.assertEqual(reopened.config["Jira"]["clientid"], "literal%value")
            self.assertEqual(reopened.config["Jira"]["email"], "%(clientsecret)s")
        finally:
            for job in reopened.main.tk.call("after", "info"):
                reopened.main.after_cancel(job)
            reopened.main.destroy()
    def test_existing_plaintext_credentials_are_migrated(self):
        config_path = Path(self.directory.name) / "legacy.ini"
        config_path.write_text(
            "[Jira]\nauthstyle = API Token\nsiteurl = https://example.atlassian.net\n"
            "email = user@example.test\napitoken = legacy-secret\n",
            encoding="utf-8",
        )
        with patch.object(main, "CONFIG_PATH", config_path), patch.object(
            main.Tk, "mainloop"
        ), patch.object(main.PyJira, "refresh_issues"):
            reopened = main.PyJira()
        try:
            self.assertNotIn("legacy-secret", config_path.read_text(encoding="utf-8"))
            self.assertEqual(reopened.config["Jira"]["apitoken"], "legacy-secret")
            self.assertIn("legacy-secret", self.backend.values.values())
        finally:
            for job in reopened.main.tk.call("after", "info"):
                reopened.main.after_cancel(job)
            reopened.main.destroy()
        with patch.object(main, "CONFIG_PATH", config_path), patch.object(
            main.Tk, "mainloop"
        ), patch.object(main.PyJira, "refresh_issues"):
            reopened = main.PyJira()
        try:
            self.assertEqual(reopened.config["Jira"]["apitoken"], "legacy-secret")
        finally:
            for job in reopened.main.tk.call("after", "info"):
                reopened.main.after_cancel(job)
            reopened.main.destroy()

    def test_literal_percent_values_survive_secure_save_and_reload(self):
        config_path = Path(self.directory.name) / "config.ini"
        self.app.show_page("Settings")
        self.app.setting_vars["clientid"].set("literal%%value")
        self.app.setting_vars["clientsecret"].set("secret%%%(name)s")
        self.app.setting_vars["email"].set("%(clientsecret)s")
        with patch.object(main, "CONFIG_PATH", config_path):
            self.assertTrue(self.app.save_settings(refresh_avatar=False))
            with patch.object(main.Tk, "mainloop"):
                reopened = main.PyJira()
        try:
            self.assertEqual(reopened.config["Jira"]["clientid"], "literal%%value")
            self.assertEqual(reopened.config["Jira"]["clientsecret"], "secret%%%(name)s")
            self.assertEqual(reopened.config["Jira"]["email"], "%(clientsecret)s")
        finally:
            for job in reopened.main.tk.call("after", "info"):
                reopened.main.after_cancel(job)
            reopened.main.destroy()

    def test_unavailable_store_preserves_legacy_config_and_blocks_connection(self):
        config_path = Path(self.directory.name) / "unavailable.ini"
        config_path.write_text("[Jira]\napitoken = legacy-secret\n", encoding="utf-8")
        before = config_path.read_bytes()
        with patch.object(main, "CONFIG_PATH", config_path), patch.object(
            main.credentials, "select_backend",
            side_effect=main.credentials.CredentialStoreError("unavailable"),
        ), patch.object(main.Tk, "mainloop"), patch.object(
            main.messagebox, "showerror"
        ) as error, self.assertLogs(level="ERROR"):
            reopened = main.PyJira()
        try:
            error.assert_called_once()
            self.assertFalse(reopened.has_jira_connection())
            with self.assertRaises(main.credentials.CredentialStoreError):
                reopened.save_config()
            self.assertEqual(config_path.read_bytes(), before)
        finally:
            for job in reopened.main.tk.call("after", "info"):
                reopened.main.after_cancel(job)
            reopened.main.destroy()

    def test_failed_migration_preserves_plaintext_until_store_works(self):
        config_path = Path(self.directory.name) / "legacy-failure.ini"
        config_path.write_text("[Jira]\napitoken = legacy-secret\n", encoding="utf-8")
        before = config_path.read_bytes()
        with patch.object(main, "CONFIG_PATH", config_path), patch.object(
            self.backend, "set_password", side_effect=main.credentials.KeyringError("unavailable")
        ), patch.object(main.Tk, "mainloop"), patch.object(
            main.messagebox, "showerror"
        ) as error, self.assertLogs(level="ERROR"):
            reopened = main.PyJira()
        try:
            error.assert_called_once()
            self.assertFalse(reopened.has_jira_connection())
            self.assertEqual(config_path.read_bytes(), before)
            self.assertEqual(self.backend.values, {})
        finally:
            for job in reopened.main.tk.call("after", "info"):
                reopened.main.after_cancel(job)
            reopened.main.destroy()

    def test_unavailable_store_blocks_jira_client_after_startup(self):
        with patch.object(
            self.app.credential_store, "check_available",
            side_effect=main.credentials.CredentialStoreError("unavailable"),
        ):
            with self.assertRaises(main.credentials.CredentialStoreError):
                self.app._jira_client()

    def test_settings_cannot_change_while_jira_request_is_running(self):
        self.app.show_page("Settings")
        self.app.auth_style_var.set(Jira.API_TOKEN)
        self.app.busy = True
        try:
            with patch.object(main.messagebox, "showinfo") as info, patch.object(
                self.app, "save_config"
            ) as save:
                self.assertFalse(self.app.save_settings())
            info.assert_called_once()
            save.assert_not_called()
            self.assertEqual(self.app.config["Jira"]["authstyle"], Jira.OAUTH)
        finally:
            self.app.busy = False

    def test_failed_connection_save_keeps_existing_site(self):
        self.app.show_page("Settings")
        with patch.object(self.app, "save_config", side_effect=OSError("disk full")), patch.object(
            main.messagebox, "showerror"
        ) as error, self.assertLogs(level="ERROR"):
            self.app.on_jira_connected([{"id": "site", "name": "Site", "url": "https://example.atlassian.net"}])
        error.assert_called_once()
        self.assertEqual(self.app.config["Jira"]["cloudid"], "")
        self.assertEqual(self.app.resources, [])

    def test_comment_draft_survives_busy_request(self):
        self.app.on_issues_loaded(("User", [{
            "key": "TEST-1",
            "fields": {"status": {"statusCategory": {"key": "indeterminate"}}},
        }]))
        self.app.issue_tree.selection_set("TEST-1")
        self.app.on_issue_selected()
        self.app.open_comment()
        dialog = next(
            child for child in self.app.main.winfo_children() if isinstance(child, main.Toplevel)
        )
        text = next(
            child for frame in dialog.winfo_children() for child in frame.winfo_children()
            if isinstance(child, main.ScrolledText)
        )
        text.insert("1.0", "Draft comment")
        button = next(child for child in dialog.winfo_children() if isinstance(child, main.ttk.Button))
        self.app.busy = True
        try:
            with patch.object(main.messagebox, "showinfo") as info, patch.object(
                self.app, "confirm_action", return_value=True
            ), patch.object(self.app, "run_async") as run:
                button.invoke()
            info.assert_called_once()
            run.assert_not_called()
            self.assertTrue(dialog.winfo_exists())
            self.assertEqual(text.get("1.0", "end").strip(), "Draft comment")
        finally:
            self.app.busy = False
            dialog.destroy()

    def test_worklog_draft_survives_busy_request(self):
        self.app.on_issues_loaded(("User", [{
            "key": "TEST-1",
            "fields": {"status": {"statusCategory": {"key": "indeterminate"}}},
        }]))
        self.app.issue_tree.selection_set("TEST-1")
        self.app.on_issue_selected()
        clock = [0.0]
        self.app.stopwatch = Stopwatch(monotonic=lambda: clock[0])
        self.app.stopwatch.start()
        clock[0] = 60.0
        self.app.open_worklog()
        dialog = next(
            child for child in self.app.main.winfo_children() if isinstance(child, main.Toplevel)
        )
        buttons = next(child for child in dialog.winfo_children() if isinstance(child, main.ttk.Frame))
        button = next(child for child in buttons.winfo_children() if child.cget("text") == "Log time")
        self.app.busy = True
        try:
            with patch.object(main.messagebox, "showinfo") as info, patch.object(
                self.app, "confirm_action", return_value=True
            ), patch.object(self.app, "run_async") as run:
                button.invoke()
            info.assert_called_once()
            run.assert_not_called()
            self.assertTrue(dialog.winfo_exists())
            self.assertFalse(self.app.worklog_pending)
        finally:
            self.app.busy = False
            dialog.destroy()

    def test_context_menu_commands_remain_available_after_popup(self):
        self.app.show_page("Jira")
        self.app.on_issues_loaded(("User", [{"key": "TEST-1", "fields": {}}]))
        event = unittest.mock.Mock(y=1, x_root=10, y_root=10)
        with patch.object(self.app.issue_tree, "identify_row", return_value="TEST-1"), patch.object(
            self.app.issue_context_menu, "tk_popup"
        ), patch.object(self.app, "on_issue_selected", wraps=self.app.on_issue_selected) as details, patch.object(
            self.app, "load_transitions"
        ) as transition, patch.object(self.app, "open_comment") as comment, patch.object(
            self.app, "open_manual_worklog"
        ) as worklog, patch.object(self.app, "copy_issue_key") as copy, patch.object(
            self.app, "open_issue_in_browser"
        ) as browser, patch.object(self.app, "show_issue_details") as show_details:
            self.app.show_issue_context_menu(event)
            menu = self.app.issue_context_menu
            self.assertTrue(menu.winfo_exists())
            for label in ("View Details", "Change Status", "Add Comment", "Log Work",
                          "Copy Key to Clipboard", "Open in Browser"):
                menu.invoke(menu.index(label))
        self.assertEqual(details.call_count, 1)
        show_details.assert_called_once_with("TEST-1")
        transition.assert_called_once_with()
        comment.assert_called_once_with()
        worklog.assert_called_once_with("TEST-1")
        copy.assert_called_once_with("TEST-1")
        browser.assert_called_once_with("TEST-1")
        self.assertEqual(self.app.issue_tree.selection(), ("TEST-1",))

    def test_view_details_opens_for_right_clicked_issue_on_both_pages(self):
        issues = [
            {"key": "TEST-1", "fields": {
                "summary": "First issue", "status": {"name": "In Progress",
                                                     "statusCategory": {"key": "indeterminate"}},
            }},
            {"key": "TEST-2", "fields": {
                "summary": "Second issue", "project": {"name": "Project"},
                "issuetype": {"name": "Task"},
                "status": {"name": "In Progress", "statusCategory": {"key": "indeterminate"}},
                "priority": {"name": "High"}, "assignee": {"displayName": "User"},
            }},
        ]
        self.app.on_issues_loaded(("User", issues))
        for page in ("Home", "Jira"):
            with self.subTest(page=page):
                self.app.show_page(page)
                self.app.issue_tree.selection_set("TEST-1")
                event = unittest.mock.Mock(y=1, x_root=10, y_root=10)
                with patch.object(self.app.issue_tree, "identify_row", return_value="TEST-2"), patch.object(
                    self.app.issue_context_menu, "tk_popup"
                ), patch.object(self.app, "show_issue_details", wraps=self.app.show_issue_details):
                    self.app.show_issue_context_menu(event)
                    self.app.issue_tree.selection_set("TEST-1")
                    self.app.issue_context_menu.invoke(self.app.issue_context_menu.index("View Details"))
                dialog = next(child for child in self.app.main.winfo_children() if isinstance(child, main.Toplevel))
                body = self.app.issue_detail_canvases[-1].winfo_children()[0]
                labels = [
                    widget.cget("text") for child in body.winfo_children()
                    for widget in ([child] if isinstance(child, main.ttk.Label) else child.winfo_children())
                    if isinstance(widget, main.ttk.Label)
                ]
                self.assertEqual(dialog.title(), "Issue details: TEST-2")
                for content in ("Key:", "TEST-2", "Second issue", "Project:", "Project",
                                "Type:", "Task", "Status: In Progress", "Priority:", "High"):
                    self.assertIn(content, labels)
                self.assertNotIn("Assignee:", labels)
                self.assertNotIn("Reporter:", labels)
                dialog.destroy()

    def test_view_details_reports_issue_removed_after_menu_opened(self):
        with patch.object(main.messagebox, "showwarning") as warning:
            self.app.show_issue_details("TEST-1")
        warning.assert_called_once_with("Issue unavailable", "TEST-1 is no longer available.", parent=self.app.main)

    def test_view_details_loads_extended_and_custom_fields(self):
        self.app.issues = {"TEST-1": {"key": "TEST-1", "fields": {
            "summary": "Example", "issuetype": {"id": "1", "name": "Task"}
        }}}
        self.app.issue_type_fields = {"1": {
            "id": "1", "name": "Task", "standard_fields": ["summary", "description", "labels", "updated"],
            "custom_fields": [{"id": "customfield_123", "name": "Team"}],
        }}
        client = unittest.mock.Mock()
        client.get_issue_details.return_value = {"key": "TEST-1", "fields": {
            "summary": "Example", "reporter": {"displayName": "Reporter"}, "labels": ["alpha", "beta"],
            "issuetype": {"id": "1", "name": "Task"},
            "description": {"type": "doc", "content": [
                {"type": "paragraph", "content": [{"type": "text", "text": "Description text"}]}
            ]}, "customfield_123": {"value": "Blue"},
        }}
        client.get_issue_type_icons.return_value = ({}, [])
        with patch.object(self.app, "has_jira_connection", return_value=True), patch.object(
            self.app, "_jira_client", return_value=client
        ), patch.object(self.app, "run_async", side_effect=lambda operation, success, error: success(operation())):
            self.app.show_issue_details("TEST-1")
        dialog = next(child for child in self.app.main.winfo_children() if isinstance(child, main.Toplevel))
        body = self.app.issue_detail_canvases[-1].winfo_children()[0]
        labels = [widget.cget("text") for child in body.winfo_children()
                  for widget in ([child] if isinstance(child, main.ttk.Label) else child.winfo_children())
                  if isinstance(widget, main.ttk.Label)]
        for content in ("Description:", "Description text", "Labels:", "alpha, beta", "Team:", "Blue",
                        "Last Updated:", "Unavailable"):
            self.assertIn(content, labels)
        self.assertNotIn("Reporter:", labels)
        self.assertNotIn("Project:", labels)
        self.assertNotIn("Key:", labels)
        self.assertEqual(tuple(dialog.minsize()), (500, 400))
        self.assertIn("customfield_123", client.get_issue_details.call_args.args[1])
        self.assertNotIn("reporter", client.get_issue_details.call_args.args[1])
        self.assertNotIn("assignee", client.get_issue_details.call_args.args[1])
        dialog.destroy()

    def test_issue_field_picker_saves_selection_and_preserves_unavailable_fields(self):
        self.app.issue_custom_fields = [{"id": "customfield_1", "name": "Old field"}]
        parent = main.Toplevel(self.app.main)
        changed = unittest.mock.Mock()
        self.app.open_issue_field_picker(parent, [{"id": "customfield_2", "name": "Team"}], changed)
        dialog = next(child for child in parent.winfo_children() if isinstance(child, main.Toplevel))
        area = next(child for child in dialog.winfo_children() if isinstance(child, main.ttk.Frame))
        canvas = next(child for child in area.winfo_children() if isinstance(child, main.Canvas))
        inner = canvas.winfo_children()[0]
        team = next(child for child in inner.winfo_children() if "customfield_2" in child.cget("text"))
        team.invoke()
        with patch.object(main, "CONFIG_PATH", Path(self.directory.name) / "config.ini"):
            next(child for child in dialog.winfo_children() if isinstance(child, main.ttk.Button)).invoke()
        self.assertEqual(self.app.issue_custom_fields, [
            {"id": "customfield_1", "name": "Old field"},
            {"id": "customfield_2", "name": "Team"},
        ])
        self.assertEqual(self.app.load_issue_custom_fields(), self.app.issue_custom_fields)
        changed.assert_called_once()
        parent.destroy()

    def test_issue_field_picker_loads_fields_from_jira(self):
        parent = main.Toplevel(self.app.main)
        client = unittest.mock.Mock()
        client.get_custom_fields.return_value = [{"id": "customfield_2", "name": "Team"}]
        with patch.object(self.app, "has_jira_connection", return_value=True), patch.object(
            self.app, "_jira_client", return_value=client
        ), patch.object(self.app, "run_async", side_effect=lambda operation, success, error: success(operation())):
            self.app.choose_issue_fields(parent, unittest.mock.Mock())
        client.get_custom_fields.assert_called_once_with()
        dialog = next(child for child in parent.winfo_children() if isinstance(child, main.Toplevel))
        area = next(child for child in dialog.winfo_children() if isinstance(child, main.ttk.Frame))
        canvas = next(child for child in area.winfo_children() if isinstance(child, main.Canvas))
        self.assertIn("Team (customfield_2)", canvas.winfo_children()[0].winfo_children()[0].cget("text"))
        parent.destroy()

    def test_issue_fields_settings_page_removes_selected_fields(self):
        self.app.issue_type_fields = {"1": {
            "id": "1", "name": "Task", "standard_fields": ["summary", "project"],
            "custom_fields": [{"id": "customfield_1", "name": "Team"}, {"id": "customfield_2", "name": "Cost"}],
        }}
        self.app.show_page("Settings")
        self.app.settings_notebook.select(1)
        notebook = self.app.jira_settings_notebook
        tab = next(tab for tab in notebook.tabs() if notebook.tab(tab, "text") == "Issue fields")
        notebook.select(tab)
        tree = self.app.issue_field_settings_tree
        self.assertEqual(tree.get_children(), ("summary", "project", "customfield_1", "customfield_2"))
        tree.selection_set(("project", "customfield_1"))
        with patch.object(main, "CONFIG_PATH", Path(self.directory.name) / "config.ini"):
            self.app.remove_issue_fields()
            self.assertEqual(tree.get_children(), ("summary", "customfield_2"))
            self.assertEqual(self.app.issue_type_fields["1"]["standard_fields"], ["summary", "project"])
            self.app.save_all_settings()
            self.assertEqual(self.app.load_issue_type_fields()["1"]["standard_fields"], ["summary"])
            self.assertEqual(self.app.load_issue_type_fields()["1"]["custom_fields"], [
                {"id": "customfield_2", "name": "Cost"}
            ])

    def test_issue_type_fields_discovery_picker_and_staging(self):
        self.app.show_page("Settings")
        client = unittest.mock.Mock()
        client.get_issue_types.return_value = [{"id": "1", "name": "Task"}, {"id": "2", "name": "Bug"}]
        client.get_custom_fields.return_value = [{"id": "customfield_1", "name": "Team"}]
        with patch.object(self.app, "has_jira_connection", return_value=True), patch.object(
            self.app, "_jira_client", return_value=client
        ), patch.object(self.app, "run_async", side_effect=lambda operation, success, error: success(operation())):
            self.app.load_issue_field_types()
            self.assertEqual(set(self.app.issue_field_type_options), {"Task (1)", "Bug (2)"})
            self.app.issue_type_field_var.set("Task (1)")
            self.app.refresh_issue_field_settings()
            self.app.choose_type_fields()
        dialog = next(child for child in self.app.main.winfo_children() if isinstance(child, main.Toplevel))
        area = next(child for child in dialog.winfo_children() if isinstance(child, main.ttk.Frame))
        canvas = next(child for child in area.winfo_children() if isinstance(child, main.Canvas))
        checkboxes = [child for child in canvas.winfo_children()[0].winfo_children()
                      if isinstance(child, main.ttk.Checkbutton)]
        next(widget for widget in checkboxes if widget.cget("text") == "Priority").invoke()
        next(widget for widget in checkboxes if "customfield_1" in widget.cget("text")).invoke()
        next(child for child in dialog.winfo_children() if isinstance(child, main.ttk.Button)).invoke()
        self.assertNotIn("priority", self.app.issue_type_fields_draft["1"]["standard_fields"])
        self.assertEqual(self.app.issue_type_fields_draft["1"]["custom_fields"][0]["id"], "customfield_1")
        self.assertEqual(self.app.issue_type_fields, {})
        self.app.issue_type_field_var.set("Bug (2)")
        self.app.refresh_issue_field_settings()
        self.assertIn("priority", self.app.issue_field_settings_tree.get_children())
        self.assertNotIn("customfield_1", self.app.issue_field_settings_tree.get_children())
        self.app.show_page("Home")
        self.app.show_page("Settings")
        self.assertEqual(self.app.issue_type_fields_draft, {})

    def test_issue_types_load_automatically_when_tab_opens(self):
        self.app.show_page("Settings")
        client = unittest.mock.Mock()
        client.get_issue_types.return_value = [{"id": "1", "name": "Task"}]
        with patch.object(self.app, "has_jira_connection", return_value=True), patch.object(
            self.app, "_jira_client", return_value=client
        ), patch.object(self.app, "run_async", side_effect=lambda operation, success, error: success(operation())):
            self.app.settings_notebook.select(1)
            self.app.main.update()
            client.get_issue_types.assert_not_called()
            self.app.jira_settings_notebook.select(2)
            self.app.main.update()
            self.assertIn("Task (1)", self.app.issue_field_type_options)
            self.assertEqual(client.get_issue_types.call_count, 1)
            self.app.settings_notebook.select(0)
            self.app.main.update()
            self.app.settings_notebook.select(1)
            self.app.main.update()
            self.assertEqual(client.get_issue_types.call_count, 2)

    def test_issue_type_auto_load_waits_until_jira_is_available(self):
        self.app.show_page("Settings")
        client = unittest.mock.Mock()
        client.get_issue_types.return_value = [{"id": "1", "name": "Task"}]
        with patch.object(self.app, "has_jira_connection", return_value=True), patch.object(
            self.app, "_jira_client", return_value=client
        ), patch.object(self.app, "run_async", side_effect=lambda operation, success, error: success(operation())), patch.object(
            main.messagebox, "showinfo"
        ) as info:
            self.app.busy = True
            self.app.settings_notebook.select(1)
            self.app.jira_settings_notebook.select(2)
            self.app.main.update()
            client.get_issue_types.assert_not_called()
            self.assertIn("Waiting", self.app.issue_field_type_status.get())
            self.app.busy = False
            time.sleep(0.3)
            self.app.main.update()
            client.get_issue_types.assert_called_once_with()
            info.assert_not_called()

    def test_issue_type_auto_load_offline_shows_status_without_warning(self):
        self.app.show_page("Settings")
        with patch.object(self.app, "has_jira_connection", return_value=False), patch.object(
            main.messagebox, "showwarning"
        ) as warning:
            self.app.settings_notebook.select(1)
            self.app.jira_settings_notebook.select(2)
            self.app.main.update()
            self.assertIn("Connect to Jira", self.app.issue_field_type_status.get())
            warning.assert_not_called()

    def test_issue_type_auto_load_cancels_wait_when_tab_closes(self):
        self.app.show_page("Settings")
        with patch.object(self.app, "has_jira_connection", return_value=True), patch.object(
            self.app, "load_issue_field_types"
        ) as load:
            self.app.busy = True
            self.app.settings_notebook.select(1)
            self.app.jira_settings_notebook.select(2)
            self.app.main.update()
            self.app.jira_settings_notebook.select(0)
            self.app.main.update()
            self.app.busy = False
            time.sleep(0.3)
            self.app.main.update()
            load.assert_not_called()

    def test_issue_type_fields_import_export_and_merge(self):
        self.app.show_page("Settings")
        self.app.issue_type_fields_draft = {"1": {
            "id": "1", "name": "Task", "standard_fields": ["key"], "custom_fields": []
        }}
        path = Path(self.directory.name) / "fields.json"
        with patch.object(main.filedialog, "asksaveasfilename", return_value=str(path)):
            self.app.export_type_fields()
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["version"], 2)
        imported = {"version": 2, "issue_types": [
            {"id": "1", "name": "Task", "standard_fields": [], "custom_fields": []},
            {"id": "2", "name": "Bug", "standard_fields": ["summary"], "custom_fields": []},
        ]}
        path.write_text(json.dumps(imported), encoding="utf-8")
        with patch.object(main.filedialog, "askopenfilename", return_value=str(path)):
            self.app.import_type_fields()
        dialog = next(child for child in self.app.main.winfo_children() if isinstance(child, main.Toplevel))
        controls = next(child for child in dialog.winfo_children() if isinstance(child, main.ttk.Frame))
        next(button for button in controls.winfo_children() if button.cget("text") == "Merge").invoke()
        self.assertEqual(self.app.issue_type_fields_draft["1"]["standard_fields"], [])
        self.assertIn("2", self.app.issue_type_fields_draft)
        self.assertEqual(self.app.issue_type_fields, {})

    def test_issue_type_import_replace_and_reject_legacy_without_changing_draft(self):
        self.app.show_page("Settings")
        self.app.issue_type_fields_draft = {"1": {
            "id": "1", "name": "Task", "standard_fields": ["key"], "custom_fields": []
        }}
        path = Path(self.directory.name) / "fields.json"
        path.write_text(json.dumps({"version": 1, "custom_fields": []}), encoding="utf-8")
        with patch.object(main.filedialog, "askopenfilename", return_value=str(path)), patch.object(
            main.messagebox, "showerror"
        ) as error:
            self.app.import_type_fields()
        error.assert_called_once()
        self.assertIn("1", self.app.issue_type_fields_draft)
        path.write_text(json.dumps({"version": 2, "issue_types": [
            {"id": "2", "name": "Bug", "standard_fields": [], "custom_fields": []}
        ]}), encoding="utf-8")
        with patch.object(main.filedialog, "askopenfilename", return_value=str(path)):
            self.app.import_type_fields()
        dialog = next(child for child in self.app.main.winfo_children() if isinstance(child, main.Toplevel))
        controls = next(child for child in dialog.winfo_children() if isinstance(child, main.ttk.Frame))
        next(button for button in controls.winfo_children() if button.cget("text") == "Replace").invoke()
        self.assertEqual(set(self.app.issue_type_fields_draft), {"2"})

    def test_issue_type_discovery_ignores_stale_results(self):
        self.app.show_page("Settings")
        callbacks = []
        with patch.object(self.app, "has_jira_connection", return_value=True), patch.object(
            self.app, "run_async", side_effect=lambda operation, success, error: callbacks.append(success)
        ):
            self.app.load_issue_field_types()
        self.app.show_page("Home")
        self.app.show_page("Settings")
        callbacks[0]([{"id": "1", "name": "Task"}])
        self.assertEqual(self.app.issue_field_type_options, {})

    def test_details_use_updated_issue_type_and_ignore_legacy_selection(self):
        self.app.issues = {"TEST-1": {"key": "TEST-1", "fields": {
            "summary": "Example", "issuetype": {"id": "1", "name": "Task"}
        }}}
        self.app.issue_custom_fields = [{"id": "customfield_9", "name": "Legacy"}]
        self.app.issue_type_fields = {
            "1": {"id": "1", "name": "Task", "standard_fields": ["summary"],
                  "custom_fields": [{"id": "customfield_1", "name": "Task field"}]},
            "2": {"id": "2", "name": "Bug", "standard_fields": ["key"],
                  "custom_fields": [{"id": "customfield_2", "name": "Bug field"}]},
        }
        client = unittest.mock.Mock()
        client.get_issue_details.return_value = {"key": "TEST-1", "fields": {
            "issuetype": {"id": "2", "name": "Bug"}, "customfield_2": "Bug value"
        }}
        client.get_issue_type_icons.return_value = ({}, [])
        with patch.object(self.app, "has_jira_connection", return_value=True), patch.object(
            self.app, "_jira_client", return_value=client
        ), patch.object(self.app, "run_async", side_effect=lambda operation, success, error: success(operation())):
            self.app.show_issue_details("TEST-1")
        body = self.app.issue_detail_canvases[-1].winfo_children()[0]
        labels = [widget.cget("text") for child in body.winfo_children()
                  for widget in ([child] if isinstance(child, main.ttk.Label) else child.winfo_children())
                  if isinstance(widget, main.ttk.Label)]
        self.assertIn("Bug field:", labels)
        self.assertIn("Bug value", labels)
        self.assertNotIn("Task field:", labels)
        self.assertNotIn("Legacy:", labels)
        requested = client.get_issue_details.call_args.args[1]
        self.assertIn("customfield_2", requested)
        self.assertNotIn("customfield_9", requested)

    def test_settings_save_commits_changes_across_tabs_in_one_write(self):
        root_logger = main.logging.getLogger()
        self.addCleanup(root_logger.setLevel, root_logger.level)
        config_path = Path(self.directory.name) / "config.ini"
        self.app.show_page("Settings")
        self.app.time_format_var.set("12-hour")
        self.app.window_width_var.set("900")
        self.app.settings_always_on_top_var.set(True)
        self.app.home_category_vars["done"].set(True)
        self.app.default_worklog_text.insert("1.0", "Work 100%")
        self.app.set_issue_field_selection([{"id": "customfield_1", "name": "Team"}], staged=True)
        self.app.issue_type_fields_draft = {"42": {
            "id": "42", "name": "Task", "standard_fields": ["key"],
            "custom_fields": [{"id": "customfield_2", "name": "Cost"}],
        }}
        self.app.theme_mode_var.set("Light")
        self.app.theme_var.set("Mango")
        self.app.theme_interval_var.set("40")
        self.app.worklog_sound_var.set("Off")
        self.app.debug_logging_var.set(True)
        self.app.callback_url_var.set("http://localhost:3001")
        self.app.setting_vars["clientid"].set("draft-client")
        with patch.object(main, "CONFIG_PATH", config_path), patch.object(
            self.app, "save_config", wraps=self.app.save_config
        ) as save, patch.object(self.app, "refresh_user_avatar"):
            self.app.settings_save_button.invoke()
            self.assertEqual(save.call_count, 1)
            self.assertEqual(self.app.settings_status.get(), "Settings saved.")
            with patch.object(main.Tk, "mainloop"):
                reopened = main.PyJira()
        try:
            self.assertEqual(reopened.time_format, "12")
            self.assertEqual(reopened.initial_window_size[0], 900)
            self.assertTrue(reopened.always_on_top)
            self.assertIn("done", reopened.home_filters["category"])
            self.assertEqual(reopened.default_worklog_message, "Work 100%")
            self.assertEqual(reopened.issue_custom_fields, [{"id": "customfield_1", "name": "Team"}])
            self.assertEqual(reopened.issue_type_fields, self.app.issue_type_fields_draft)
            self.assertEqual(reopened.saved_theme, ("Light", "Mango"))
            self.assertEqual(reopened.system_theme_interval, 40)
            self.assertEqual(reopened.worklog_sound, "Off")
            self.assertTrue(reopened.debug_logging)
            self.assertEqual(reopened.config["Jira"]["redirecturi"], "http://localhost:3001")
            self.assertEqual(reopened.config["Jira"]["clientid"], "draft-client")
        finally:
            reopened.main.destroy()

    def test_settings_save_rejects_invalid_draft_and_write_failure_atomically(self):
        self.app.show_page("Settings")
        self.app.time_format_var.set("12-hour")
        self.app.settings_always_on_top_var.set(True)
        self.app.set_issue_field_selection([{"id": "customfield_1", "name": "Team"}], staged=True)
        self.app.issue_type_fields_draft = {"42": {
            "id": "42", "name": "Task", "standard_fields": [], "custom_fields": [],
        }}
        original_config = dict(self.app.config["General"])
        self.app.theme_interval_var.set("86401")
        with patch.object(main.messagebox, "showwarning") as warning, patch.object(self.app, "save_config") as save:
            self.app.save_all_settings()
        warning.assert_called_once()
        save.assert_not_called()
        self.assertEqual(dict(self.app.config["General"]), original_config)
        self.assertFalse(self.app.always_on_top)
        self.assertEqual(self.app.issue_custom_fields, [])
        self.assertEqual(self.app.issue_type_fields, {})
        self.app.theme_interval_var.set("5")
        with patch.object(main.messagebox, "showerror") as error, patch.object(
            self.app, "save_config", side_effect=OSError("disk full")
        ), self.assertLogs(level="ERROR"):
            self.app.save_all_settings()
        error.assert_called_once()
        self.assertEqual(dict(self.app.config["General"]), original_config)
        self.assertFalse(self.app.always_on_top)
        self.assertEqual(self.app.issue_custom_fields, [])
        self.assertEqual(self.app.issue_type_fields, {})

    def test_settings_staged_fields_and_topmost_are_discarded_on_navigation(self):
        self.app.show_page("Settings")
        self.app.settings_always_on_top_var.set(True)
        self.app.set_issue_field_selection([{"id": "customfield_1", "name": "Team"}], staged=True)
        self.assertFalse(self.app.always_on_top)
        self.assertEqual(self.app.issue_custom_fields, [])
        self.app.show_page("Home")
        self.app.show_page("Settings")
        self.assertFalse(self.app.settings_always_on_top_var.get())
        self.assertEqual(self.app.issue_fields_draft, [])

    def test_settings_field_import_and_export_use_draft(self):
        self.app.issue_custom_fields = [{"id": "customfield_1", "name": "Team"}]
        self.app.show_page("Settings")
        path = Path(self.directory.name) / "fields.json"
        path.write_text(json.dumps({"version": 1, "custom_fields": [
            {"id": "customfield_2", "name": "Cost"}
        ]}), encoding="utf-8")
        with patch.object(main.filedialog, "askopenfilename", return_value=str(path)), patch.object(
            self.app, "save_config"
        ) as save:
            self.app.import_issue_fields(self.app.main, self.app.refresh_issue_field_settings, staged=True)
            dialog = next(child for child in self.app.main.winfo_children() if isinstance(child, main.Toplevel))
            controls = next(child for child in dialog.winfo_children() if isinstance(child, main.ttk.Frame))
            next(button for button in controls.winfo_children() if button.cget("text") == "Merge").invoke()
        save.assert_not_called()
        self.assertEqual([field["id"] for field in self.app.issue_fields_draft], ["customfield_1", "customfield_2"])
        self.assertEqual([field["id"] for field in self.app.issue_custom_fields], ["customfield_1"])
        with patch.object(main.filedialog, "asksaveasfilename", return_value=str(path)):
            self.app.export_issue_fields(self.app.main, staged=True)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["custom_fields"], self.app.issue_fields_draft)

    def test_jira_site_selection_is_staged_until_shared_save(self):
        self.app.resources = [{"id": "site-1", "name": "Site", "url": "https://example.atlassian.net"}]
        self.app.show_page("Settings")
        self.app.site_var.set(next(iter(self.app.resource_labels)))
        with patch.object(self.app, "save_config") as save:
            self.app.site_combo.event_generate("<<ComboboxSelected>>")
        save.assert_not_called()
        self.assertEqual(self.app.config["Jira"]["cloudid"], "")
        with patch.object(main, "CONFIG_PATH", Path(self.directory.name) / "config.ini"), patch.object(
            self.app, "refresh_user_avatar"
        ):
            self.app.save_all_settings()
        self.assertEqual(self.app.config["Jira"]["cloudid"], "site-1")

    def test_settings_save_footer_remains_visible_on_all_tabs(self):
        self.app.main.deiconify()
        self.app.main.geometry("800x560")
        self.app.show_page("Settings")
        for tab in self.app.settings_notebook.tabs():
            self.app.settings_notebook.select(tab)
            self.app.main.update()
            button = self.app.settings_save_button
            self.assertTrue(button.winfo_ismapped())
            self.assertLessEqual(
                button.winfo_rooty() + button.winfo_height(),
                self.app.main.winfo_rooty() + self.app.main.winfo_height(),
            )

    def test_issue_details_titlebar_uses_loaded_issue_type_icon(self):
        icon = BytesIO()
        Image.new("RGBA", (16, 16), "red").save(icon, format="PNG")
        self.app.issue_type_icons["7"] = icon.getvalue()
        self.app.on_issues_loaded(("User", [{
            "key": "TEST-1", "fields": {"summary": "Example", "issuetype": {"id": "7", "name": "Task"}}
        }]))
        self.app.show_issue_details("TEST-1")
        dialog = next(child for child in self.app.main.winfo_children() if isinstance(child, main.Toplevel))
        self.assertIn(dialog, self.app.issue_detail_window_icons)
        self.assertIn(str(self.app.issue_detail_window_icons[dialog]), self.app.main.tk.call("image", "names"))
        dialog.destroy()
        self.assertNotIn(dialog, self.app.issue_detail_window_icons)

    def test_issue_details_titlebar_updates_when_icon_arrives(self):
        icon = BytesIO()
        Image.new("RGBA", (16, 16), "blue").save(icon, format="PNG")
        self.app.issues = {"TEST-1": {
            "key": "TEST-1", "fields": {"summary": "Example", "issuetype": {"id": "7", "name": "Task"}}
        }}
        with patch.object(main.Toplevel, "iconphoto") as iconphoto:
            self.app.show_issue_details("TEST-1")
            iconphoto.assert_not_called()
            self.app.on_issue_type_icons_loaded(self.app.issue_context, ({"7": icon.getvalue()}, []))
            iconphoto.assert_called_once()
        dialog = next(child for child in self.app.main.winfo_children() if isinstance(child, main.Toplevel))
        dialog.destroy()

    def test_issue_details_layout_scrolls_and_follows_theme(self):
        self.app.issues = {"TEST-1": {
            "key": "TEST-1", "fields": {"summary": "Example", "description": "Long text " * 400}
        }}
        self.app.show_issue_details("TEST-1")
        dialog = next(child for child in self.app.main.winfo_children() if isinstance(child, main.Toplevel))
        canvas = self.app.issue_detail_canvases[-1]
        dialog.geometry("500x400")
        self.app.main.update()
        body = canvas.winfo_children()[0]
        sections = {
            child.winfo_children()[0].cget("text"): child
            for child in body.winfo_children() if isinstance(child, main.ttk.Frame)
        }
        self.assertEqual(sections["Key:"].grid_info()["row"], sections["Project:"].grid_info()["row"])
        self.assertEqual(sections["Type:"].grid_info()["row"], sections["Priority:"].grid_info()["row"])
        self.assertLess(sections["Labels:"].grid_info()["row"], sections["Description:"].grid_info()["row"])
        self.assertLess(sections["Description:"].grid_info()["row"], sections["Last Updated:"].grid_info()["row"])
        self.assertLess(canvas.yview()[1], 1.0)
        self.app.set_palette("Mango", "Light")
        self.assertEqual(canvas.cget("background"), themes.PALETTES["Mango"]["Light"].background)
        dialog.destroy()

    def test_issue_refresh_timestamp_survives_navigation_and_failures(self):
        instant = datetime(2026, 11, 30, 12, 34, 56, tzinfo=timezone.utc)
        with patch.object(main, "datetime", wraps=datetime) as clock:
            clock.now.return_value = instant
            self.app.on_issues_loaded(("User", []))
        expected = self.app.format_refresh_time(instant.astimezone())
        self.assertEqual(self.app.issue_last_updated_var.get(), expected)
        self.app.show_page("Jira")
        self.assertEqual(self.app.issue_last_updated_var.get(), expected)
        with patch.object(main.messagebox, "showerror"):
            self.app.on_refresh_error(RuntimeError("failed"))
        self.assertEqual(self.app.issue_last_updated_var.get(), expected)
        self.app.clear_issue_type_icons()
        self.assertEqual(self.app.issue_last_updated_var.get(), "Last updated: Never")

    def test_issue_footer_fits_on_one_row_at_minimum_size(self):
        self.app.main.deiconify()
        self.app.main.geometry("800x560")
        self.app.on_issues_loaded(("User", []))
        for page in ("Home", "Jira"):
            with self.subTest(page=page):
                self.app.show_page(page)
                self.app.main.update()
                actions = self.app.comment_button.master
                timestamp = next(child for child in actions.winfo_children() if isinstance(child, main.ttk.Label))
                button = self.app.transition_button
                self.assertTrue(timestamp.winfo_ismapped())
                self.assertGreaterEqual(timestamp.winfo_width(), timestamp.winfo_reqwidth())
                self.assertLessEqual(
                    button.winfo_rootx() + button.winfo_width(), timestamp.winfo_rootx()
                )
                self.assertLessEqual(
                    abs((button.winfo_rooty() + button.winfo_height() / 2)
                        - (timestamp.winfo_rooty() + timestamp.winfo_height() / 2)), 1
                )
                bottom_gap = (
                    self.app.main.winfo_rooty() + self.app.main.winfo_height()
                    - (actions.winfo_rooty() + actions.winfo_height())
                )
                self.assertLessEqual(bottom_gap, math.ceil(8 * float(self.app.main.tk.call("tk", "scaling"))) + 4)

    def test_detail_refresh_timestamp_only_changes_after_success(self):
        self.app.issues = {"TEST-1": {"key": "TEST-1", "fields": {}}}
        with patch.object(self.app, "has_jira_connection", return_value=True), patch.object(
            self.app, "run_async"
        ) as run:
            self.app.show_issue_details("TEST-1")
        dialog = next(child for child in self.app.main.winfo_children() if isinstance(child, main.Toplevel))
        footer = dialog.winfo_children()[-1]
        updated = footer.winfo_children()[-1]
        self.assertEqual(updated.cget("text"), "Last updated: Never")
        run.call_args.args[2](RuntimeError("failed"))
        self.assertEqual(updated.cget("text"), "Last updated: Never")
        with patch.object(main, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 11, 30, 12, 34, 56, tzinfo=timezone.utc)
            run.call_args.args[1]({"key": "TEST-1", "fields": {}})
        self.assertNotEqual(updated.cget("text"), "Last updated: Never")
        dialog.destroy()

    def test_issue_field_export_and_import_replace_or_merge(self):
        parent = main.Toplevel(self.app.main)
        path = Path(self.directory.name) / "fields.json"
        self.app.issue_custom_fields = [{"id": "customfield_1", "name": "Team"}]
        with patch.object(main.filedialog, "asksaveasfilename", return_value=str(path)):
            self.app.export_issue_fields(parent)
        exported = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(exported, {
            "version": 1, "custom_fields": [{"id": "customfield_1", "name": "Team"}]
        })
        changed = unittest.mock.Mock()
        for choice, expected in (
            ("Merge", ["customfield_2", "customfield_1"]),
            ("Replace", ["customfield_1"]),
        ):
            self.app.issue_custom_fields = [{"id": "customfield_2", "name": "Other"}]
            with patch.object(main.filedialog, "askopenfilename", return_value=str(path)), patch.object(
                main, "CONFIG_PATH", Path(self.directory.name) / "config.ini"
            ):
                self.app.import_issue_fields(parent, changed)
                dialog = next(child for child in parent.winfo_children() if isinstance(child, main.Toplevel))
                controls = next(child for child in dialog.winfo_children() if isinstance(child, main.ttk.Frame))
                next(button for button in controls.winfo_children() if button.cget("text") == choice).invoke()
            self.assertEqual([field["id"] for field in self.app.issue_custom_fields], expected)
        self.assertEqual(changed.call_count, 2)
        parent.destroy()

    def test_invalid_issue_field_import_does_not_change_preferences(self):
        parent = main.Toplevel(self.app.main)
        path = Path(self.directory.name) / "fields.json"
        path.write_text('{"version": 1, "custom_fields": [{"id": "summary", "name": "Bad"}]}', encoding="utf-8")
        original = self.app.issue_custom_fields.copy()
        with patch.object(main.filedialog, "askopenfilename", return_value=str(path)), patch.object(
            main.messagebox, "showerror"
        ) as error, patch.object(self.app, "save_config") as save:
            self.app.import_issue_fields(parent, unittest.mock.Mock())
        error.assert_called_once()
        save.assert_not_called()
        self.assertEqual(self.app.issue_custom_fields, original)
        parent.destroy()

    def test_issue_field_save_failure_preserves_current_preferences(self):
        original = self.app.issue_custom_fields.copy()
        with patch.object(self.app, "save_config", side_effect=OSError("disk full")), patch.object(
            main.messagebox, "showerror"
        ) as error, self.assertLogs(level="ERROR"):
            saved = self.app.save_issue_custom_fields([{"id": "customfield_10", "name": "Team"}])
        self.assertFalse(saved)
        error.assert_called_once()
        self.assertEqual(self.app.issue_custom_fields, original)

    def test_issue_detail_request_error_is_visible_and_closed_dialog_is_safe(self):
        self.app.on_issues_loaded(("User", [{"key": "TEST-1", "fields": {"summary": "Example"}}]))
        with patch.object(self.app, "has_jira_connection", return_value=True), patch.object(
            self.app, "run_async"
        ) as run:
            self.app.show_issue_details("TEST-1")
        dialog = next(child for child in self.app.main.winfo_children() if isinstance(child, main.Toplevel))
        failure = run.call_args.args[2]
        failure(RuntimeError("Permission denied"))
        status = next(child for frame in dialog.winfo_children() for child in frame.winfo_children()
                      if isinstance(child, main.ttk.Label))
        self.assertIn("Permission denied", status.cget("text"))
        dialog.destroy()
        failure(RuntimeError("Request failed"))

    def test_jira_context_menu_opens_manual_worklog_without_stopwatch_time(self):
        self.app.show_page("Jira")
        self.app.on_issues_loaded(("User", [{"key": "TEST-1", "fields": {}}]))
        event = unittest.mock.Mock(y=1, x_root=10, y_root=10)
        with patch.object(self.app.issue_tree, "identify_row", return_value="TEST-1"), patch.object(
            self.app.issue_context_menu, "tk_popup"
        ):
            self.app.show_issue_context_menu(event)
            self.app.issue_context_menu.invoke(self.app.issue_context_menu.index("Log Work"))
        dialog = next(child for child in self.app.main.winfo_children() if isinstance(child, main.Toplevel))
        self.assertIn("TEST-1", dialog.title())
        self.assertEqual(self.app.stopwatch.elapsed_seconds, 0)
        dialog.destroy()

    def test_manual_worklog_preserves_draft_on_failure_and_leaves_stopwatch_running(self):
        self.app.show_page("Jira")
        self.app.on_issues_loaded(("User", [{"key": "TEST-1", "fields": {}}]))
        clock = [0.0]
        self.app.stopwatch = Stopwatch(monotonic=lambda: clock[0])
        self.app.stopwatch.start()
        clock[0] = 45.0
        self.app.open_manual_worklog("TEST-1")
        dialog = next(child for child in self.app.main.winfo_children() if isinstance(child, main.Toplevel))
        duration, started = [child for child in dialog.winfo_children() if isinstance(child, main.ttk.Entry)]
        text = next(
            child for frame in dialog.winfo_children() for child in frame.winfo_children()
            if isinstance(child, main.ScrolledText)
        )
        buttons = next(
            child for child in dialog.winfo_children()
            if isinstance(child, main.ttk.Frame)
            and any(isinstance(button, main.ttk.Button) for button in child.winfo_children())
        )
        submit = next(child for child in buttons.winfo_children() if child.cget("text") == "Log work")
        with patch.object(main.messagebox, "showwarning") as warning, patch.object(self.app, "run_async") as run:
            submit.invoke()
            warning.assert_called_once()
            run.assert_not_called()
        duration.insert(0, "1w 2d 3h 30m")
        started.delete(0, "end")
        started.insert(0, "invalid")
        with patch.object(main.messagebox, "showwarning") as warning, patch.object(self.app, "run_async") as run:
            submit.invoke()
            warning.assert_called_once()
            run.assert_not_called()
        started.delete(0, "end")
        started.insert(0, "2026-01-01 10:30")
        text.insert("1.0", "Manual note")
        client = unittest.mock.Mock()
        with patch.object(self.app, "confirm_action", return_value=True), patch.object(
            self.app, "run_async"
        ) as run, patch.object(self.app, "_jira_client", return_value=client):
            submit.invoke()
            operation, success, failure = run.call_args.args
            operation()
            expected_start = datetime(2026, 1, 1, 10, 30).astimezone().strftime("%Y-%m-%dT%H:%M:%S.000%z")
            client.log_work.assert_called_once_with("TEST-1", "1w 2d 3h 30m", expected_start, "Manual note")
            with patch.object(main.messagebox, "showerror"):
                failure(RuntimeError("Jira rejected duration"))
            self.assertTrue(dialog.winfo_exists())
            self.assertEqual(duration.get(), "1w 2d 3h 30m")
            self.assertEqual(text.get("1.0", "end").strip(), "Manual note")
            submit.invoke()
            _, success, _ = run.call_args.args
            with patch.object(self.app, "notify_worklog_success"), patch.object(
                self.app, "_after_issue_action"
            ), patch.object(main.messagebox, "showinfo"):
                success(None)
        self.assertFalse(dialog.winfo_exists())
        self.assertTrue(self.app.stopwatch.running)
        self.assertEqual(self.app.stopwatch.elapsed_seconds, 45)
        self.assertFalse(self.app.worklog_completed)
        self.assertFalse(self.app.worklog_pending)

    def test_manual_worklog_rechecks_busy_after_confirmation(self):
        self.app.show_page("Jira")
        self.app.worklog_completed = True
        self.app.open_manual_worklog("TEST-1")
        dialog = next(child for child in self.app.main.winfo_children() if isinstance(child, main.Toplevel))
        duration = next(child for child in dialog.winfo_children() if isinstance(child, main.ttk.Entry))
        duration.insert(0, "1h")
        buttons = next(
            child for child in dialog.winfo_children()
            if isinstance(child, main.ttk.Frame)
            and any(isinstance(button, main.ttk.Button) for button in child.winfo_children())
        )
        submit = next(child for child in buttons.winfo_children() if child.cget("text") == "Log work")

        def confirm(*_args, **_kwargs):
            self.app.busy = True
            return True

        try:
            with patch.object(self.app, "confirm_action", side_effect=confirm), patch.object(
                self.app, "run_async"
            ) as run, patch.object(main.messagebox, "showinfo"):
                submit.invoke()
            run.assert_not_called()
            self.assertTrue(dialog.winfo_exists())
            self.assertEqual(duration.get(), "1h")
            self.assertTrue(self.app.worklog_completed)
        finally:
            self.app.busy = False
            dialog.destroy()

    def test_transition_choice_survives_busy_request(self):
        self.app.open_transition_dialog("TEST-1", [{"id": "1", "name": "Done"}])
        dialog = next(
            child for child in self.app.main.winfo_children() if isinstance(child, main.Toplevel)
        )
        picker = next(child for child in dialog.winfo_children() if isinstance(child, main.ttk.Combobox))
        picker.set("Done")
        button = next(child for child in dialog.winfo_children() if isinstance(child, main.ttk.Button))
        self.app.busy = True
        try:
            with patch.object(main.messagebox, "showinfo") as info, patch.object(
                self.app, "confirm_action", return_value=True
            ), patch.object(self.app, "run_async") as run:
                button.invoke()
            info.assert_called_once()
            run.assert_not_called()
            self.assertTrue(dialog.winfo_exists())
            self.assertEqual(picker.get(), "Done")
        finally:
            self.app.busy = False
            dialog.destroy()

    def test_worklog_uses_elapsed_time_after_pausing(self):
        self.app.on_issues_loaded(("User", [{
            "key": "TEST-1",
            "fields": {"status": {"statusCategory": {"key": "indeterminate"}}},
        }]))
        self.app.issue_tree.selection_set("TEST-1")
        self.app.on_issue_selected()
        clock = iter((0.0, 60.99, 61.01))
        self.app.stopwatch = Stopwatch(monotonic=lambda: next(clock))
        self.app.stopwatch.start()
        self.app.open_worklog()
        dialog = next(
            child for child in self.app.main.winfo_children() if isinstance(child, main.Toplevel)
        )
        try:
            label = next(child for child in dialog.winfo_children() if isinstance(child, main.ttk.Label))
            self.assertIn("1 minute 1 second", label.cget("text"))
        finally:
            dialog.destroy()

    def test_stopwatch_shows_running_immediately_and_enables_log_at_one_minute(self):
        clock = [0.0]
        self.app.stopwatch = Stopwatch(monotonic=lambda: clock[0])
        self.app.update_timer_display()
        self.assertEqual(self.app.timer_state_var.get(), "Ready")
        self.assertEqual(str(self.app.log_time_button["state"]), "disabled")
        self.app.start_timer()
        self.assertEqual(self.app.timer_state_var.get(), "Running")
        self.assertEqual(self.app.timer_var.get(), "00:00:00")
        clock[0] = 59.99
        self.app.update_timer_display()
        self.assertEqual(str(self.app.log_time_button["state"]), "disabled")
        clock[0] = 60.0
        self.app.update_timer_display()
        self.assertEqual(str(self.app.log_time_button["state"]), "normal")
        self.app.pause_timer()
        self.assertEqual(self.app.timer_state_var.get(), "Paused")
        self.assertEqual(self.app.timer_toggle_button["text"], "Start")
        self.app.toggle_timer()
        self.assertEqual(self.app.timer_toggle_button["text"], "Stop")
        self.app.toggle_timer()
        self.app.worklog_completed = True
        self.app.update_timer_display()
        self.assertEqual(str(self.app.timer_toggle_button["state"]), "disabled")
        self.app.worklog_completed = False
        self.app.clear_timer()
        self.assertEqual(self.app.timer_state_var.get(), "Ready")
        self.assertEqual(str(self.app.log_time_button["state"]), "disabled")

    def test_short_worklog_is_rejected_without_stopping_timer(self):
        self.app.on_issues_loaded(("User", [{
            "key": "TEST-1",
            "fields": {"status": {"statusCategory": {"key": "indeterminate"}}},
        }]))
        self.app.issue_tree.selection_set("TEST-1")
        self.app.on_issue_selected()
        clock = [0.0]
        self.app.stopwatch = Stopwatch(monotonic=lambda: clock[0])
        self.app.stopwatch.start()
        clock[0] = 59.0
        with patch.object(main.messagebox, "showinfo") as info:
            self.app.open_worklog()
        info.assert_called_once()
        self.assertTrue(self.app.stopwatch.running)

    def test_confirmed_worklog_submits_exact_elapsed_seconds(self):
        self.app.on_issues_loaded(("User", [{
            "key": "TEST-1",
            "fields": {"status": {"statusCategory": {"key": "indeterminate"}}},
        }]))
        self.app.issue_tree.selection_set("TEST-1")
        self.app.on_issue_selected()
        clock = [0.0]
        self.app.stopwatch = Stopwatch(
            monotonic=lambda: clock[0],
            now=lambda: datetime(2026, 1, 1, tzinfo=timezone.utc),
        )
        self.app.start_timer()
        clock[0] = 61.0
        self.app.open_worklog()
        dialog = next(child for child in self.app.main.winfo_children() if isinstance(child, main.Toplevel))
        buttons = next(child for child in dialog.winfo_children() if isinstance(child, main.ttk.Frame))
        log_button = next(child for child in buttons.winfo_children() if child.cget("text") == "Log time")
        client = unittest.mock.Mock()
        with patch.object(self.app, "confirm_action", return_value=True) as confirm, patch.object(
            self.app, "run_async"
        ) as run, patch.object(self.app, "_jira_client", return_value=client):
            log_button.invoke()
            confirm.assert_called_once()
            run.call_args.args[0]()
        client.log_work.assert_called_once_with("TEST-1", 61, "2026-01-01T00:00:00.000+0000", "")

    def test_sidebar_avatar_fallback_priority_and_stale_account(self):
        self.app.avatar_results = main.SimpleQueue()
        self.app.system_avatar = None

        def image(color):
            output = BytesIO()
            Image.new("RGBA", (48, 48), color).save(output, format="PNG")
            return output.getvalue()

        self.app.avatar_results.put((None, image("blue")))
        self.app.update_user_avatar()
        self.assertEqual(self.app.user_avatar_source, "system")
        self.assertEqual(self.app.user_avatar_label.pack_info()["side"], "bottom")
        self.assertEqual(self.app.user_avatar_label.pack_info()["anchor"], "center")
        self.app.main.deiconify()
        self.app.main.update()
        self.assertAlmostEqual(
            self.app.user_avatar_label.winfo_x() + self.app.user_avatar_label.winfo_width() / 2,
            self.app.navbar.winfo_width() / 2,
            delta=1,
        )
        self.assertGreater(
            self.app.user_avatar_label.winfo_y(),
            self.app.navbar.winfo_height() - self.app.user_avatar_label.winfo_height() - 20,
        )
        self.app.avatar_results.put((self.app.issue_context, image("red")))
        self.app.update_user_avatar()
        self.assertEqual(self.app.user_avatar_source, "jira")
        self.app.avatar_results.put((None, image("green")))
        self.app.update_user_avatar()
        self.assertEqual(self.app.user_avatar_source, "jira")

        old_context = self.app.issue_context
        self.app.clear_issue_type_icons()
        self.app.reset_user_avatar()
        self.app.avatar_results.put((old_context, image("red")))
        self.app.update_user_avatar()
        self.assertEqual(self.app.user_avatar_source, "system")
        self.app.avatar_results.put((self.app.issue_context, None))
        self.app.update_user_avatar()
        self.assertEqual(self.app.user_avatar_source, "system")
        self.app.system_avatar = None
        self.app.reset_user_avatar()
        self.assertFalse(self.app.user_avatar_label.winfo_manager())

    def test_issue_refresh_fetches_jira_user_avatar(self):
        icon = BytesIO()
        Image.new("RGBA", (48, 48), "red").save(icon, format="PNG")
        client = unittest.mock.Mock()
        user = {"displayName": "User", "avatarUrls": {"48x48": "avatar"}}
        client.get_current_user.return_value = user
        client.get_user_avatar.return_value = icon.getvalue()
        client.get_assigned_issues.return_value = []
        with patch.object(self.app, "_jira_client", return_value=client), patch.object(
            self.app, "run_async", side_effect=lambda operation, success, error: success(operation())
        ):
            self.app.refresh_issues("manual")
        self.app.update_user_avatar()
        client.get_user_avatar.assert_called_once_with(user)
        self.assertEqual(self.app.user_avatar_source, "jira")

    def close_app(self):
        for job in self.app.main.tk.call("after", "info"):
            self.app.main.tk.call("after", "cancel", job)
        self.app.main.destroy()
        del self.app
        gc.collect()

    def open_clock_dialog(self):
        def find_add_button(widget):
            if isinstance(widget, main.ttk.Button) and widget.cget("text") == "Add clock":
                return widget
            for child in widget.winfo_children():
                found = find_add_button(child)
                if found is not None:
                    return found
            return None

        find_add_button(self.app.content).invoke()
        return next(
            child for child in self.app.main.winfo_children()
            if isinstance(child, main.Toplevel)
        )

    def fill_clock_dialog(self, dialog, zone, nickname=""):
        zone_selector = next(child for child in dialog.winfo_children() if isinstance(child, main.ttk.Combobox))
        zone_selector.set(zone)
        entry = next(
            child for child in dialog.winfo_children()
            if isinstance(child, main.ttk.Entry) and not isinstance(child, main.ttk.Combobox)
        )
        entry.delete(0, "end")
        entry.insert(0, nickname)

    def click_clock_dialog_button(self, dialog, text):
        controls = next(child for child in dialog.winfo_children() if isinstance(child, main.ttk.Frame))
        next(button for button in controls.winfo_children() if button.cget("text") == text).invoke()

    def test_initial_window_opens_at_its_minimum_size(self):
        self.app.main.deiconify()
        self.app.main.update()
        self.assertEqual(
            (self.app.main.winfo_width(), self.app.main.winfo_height()),
            tuple(self.app.main.minsize()),
        )

    def test_headers_cycle_sort_and_restore_jira_order(self):
        issues = [
            {"key": "TEST-3", "fields": {
                "summary": "zebra", "issuetype": {"name": "Story"},
                "status": {"name": "Doing", "statusCategory": {"key": "indeterminate"}},
            }},
            {"key": "TEST-1", "fields": {
                "summary": "Apple", "issuetype": {"name": "Bug"},
                "status": {"name": "Doing", "statusCategory": {"key": "indeterminate"}},
            }},
            {"key": "TEST-2", "fields": {
                "summary": "banana", "issuetype": {"name": "Task"},
                "status": {"name": "Doing", "statusCategory": {"key": "indeterminate"}},
            }},
        ]
        self.app.on_issues_loaded(("User", issues))
        tree = self.app.issue_tree
        tree.selection_set("TEST-2")
        self.app.on_issue_selected()

        def click(column):
            tree.tk.call(tree.heading(column, "command"))

        click("summary")
        self.assertEqual(tree.get_children(), ("TEST-1", "TEST-2", "TEST-3"))
        self.assertEqual(tree.selection(), ("TEST-2",))
        click("summary")
        self.assertEqual(tree.get_children(), ("TEST-3", "TEST-2", "TEST-1"))
        click("summary")
        self.assertEqual(tree.get_children(), ("TEST-3", "TEST-1", "TEST-2"))
        click("#0")
        self.assertEqual(tree.get_children(), ("TEST-1", "TEST-3", "TEST-2"))
        click("key")
        self.assertEqual(tree.get_children(), ("TEST-1", "TEST-2", "TEST-3"))

    def test_jira_multiselect_filters_combine_and_preserve_sort_and_home(self):
        issues = [
            {"key": "TEST-3", "fields": {
                "issuetype": {"name": "Bug"},
                "status": {"name": "Done", "statusCategory": {"key": "indeterminate"}},
            }},
            {"key": "TEST-1", "fields": {
                "issuetype": {"name": "Story"},
                "status": {"name": "Doing", "statusCategory": {"key": "indeterminate"}},
            }},
            {"key": "TEST-2", "fields": {
                "issuetype": {"name": "Bug"},
                "status": {"name": "Doing", "statusCategory": {"key": "indeterminate"}},
            }},
            {"key": "TEST-4", "fields": {
                "issuetype": {"name": "Task"},
                "status": {"name": "Doing", "statusCategory": {"key": "indeterminate"}},
            }},
        ]
        self.app.on_issues_loaded(("User", issues))
        self.app.show_page("Jira")
        tree = self.app.issue_tree
        tree.selection_set("TEST-4")
        self.app.on_issue_selected()
        tree.tk.call(tree.heading("key", "command"))

        def select(field, label):
            menu = self.app.issue_filter_menus[field]
            index = next(
                index for index in range(menu.index("end") + 1)
                if menu.type(index) == "checkbutton" and menu.entrycget(index, "label") == label
            )
            menu.invoke(index)

        select("issuetype", "Bug")
        select("issuetype", "Story")
        select("status", "Doing")
        self.assertEqual(tree.get_children(), ("TEST-1", "TEST-2"))
        self.assertEqual(self.app.issue_filter_count.get(), "Showing 2 of 4")
        self.assertEqual(str(self.app.comment_button["state"]), "disabled")
        self.app.on_issue_type_icons_loaded(self.app.issue_context, ({}, []))
        self.assertEqual(tree.get_children(), ("TEST-1", "TEST-2"))
        self.app.show_page("Home")
        self.assertEqual(self.app.issue_tree.get_children(), ("TEST-3", "TEST-1", "TEST-2", "TEST-4"))
        self.app.show_page("Jira")
        self.assertEqual(self.app.issue_tree.get_children(), ("TEST-1", "TEST-2"))
        self.app.issue_filter_menus["status"].invoke(0)
        self.assertEqual(self.app.issue_tree.get_children(), ("TEST-1", "TEST-2", "TEST-3"))
        self.app.issue_filter_menus["issuetype"].invoke(0)
        self.assertEqual(self.app.issue_tree.get_children(), ("TEST-1", "TEST-2", "TEST-3", "TEST-4"))
        select("issuetype", "Story")
        select("status", "Done")
        self.assertEqual(self.app.issue_tree.get_children(), ())
        self.assertEqual(self.app.issue_filter_count.get(), "Showing 0 of 4")

    def test_jira_filter_options_follow_refreshed_issues_and_handle_missing_values(self):
        issues = [
            {"key": "TEST-1", "fields": {"issuetype": {"name": "Bug"}, "status": {"name": "Doing"}}},
            {"key": "TEST-2", "fields": {"issuetype": {"name": "Task"}, "status": {"name": "Done"}}},
            {"key": "TEST-3", "fields": {"issuetype": None, "status": None}},
        ]
        self.app.show_page("Jira")
        self.app.on_issues_loaded(("User", issues))
        self.assertEqual(set(self.app.issue_filter_vars["issuetype"]), {"Bug", "Task", ""})
        menu = self.app.issue_filter_menus["issuetype"]
        missing_index = next(
            index for index in range(menu.index("end") + 1)
            if menu.type(index) == "checkbutton" and menu.entrycget(index, "label") == "(Not set)"
        )
        menu.invoke(missing_index)
        self.assertEqual(self.app.issue_tree.get_children(), ("TEST-3",))
        self.app.on_issues_loaded(("User", [issues[0], issues[2]]))
        self.assertEqual(self.app.issue_filters["issuetype"], {""})
        self.assertEqual(set(self.app.issue_filter_vars["issuetype"]), {"Bug", ""})
        self.assertEqual(self.app.issue_tree.get_children(), ("TEST-3",))
        self.app.on_issues_loaded(("User", [issues[0]]))
        self.assertEqual(self.app.issue_filters["issuetype"], set())
        self.assertEqual(self.app.issue_tree.get_children(), ("TEST-1",))
        self.app.on_issues_loaded(("User", []))
        self.assertEqual(self.app.issue_filter_count.get(), "Showing 0 of 0")

    def test_jira_key_filter_matches_prefixes_and_combines_with_status(self):
        issues = [
            {"key": "ABC-12", "fields": {"status": {"name": "Doing"}}},
            {"key": "ABC-123", "fields": {"status": {"name": "Done"}}},
            {"key": "ABCD-12", "fields": {"status": {"name": "Doing"}}},
            {"key": "XYZ-12", "fields": {"status": {"name": "Doing"}}},
        ]
        self.app.show_page("Jira")
        self.app.on_issues_loaded(("User", issues))
        menu = self.app.issue_filter_menus["key"]
        self.assertEqual(set(self.app.issue_filter_vars["key"]), {"ABC", "ABCD", "XYZ"})

        def select(menu, label):
            index = next(
                index for index in range(menu.index("end") + 1)
                if menu.type(index) == "checkbutton" and menu.entrycget(index, "label") == label
            )
            menu.invoke(index)

        select(menu, "ABC")
        self.assertEqual(self.app.issue_tree.get_children(), ("ABC-12", "ABC-123"))
        select(menu, "XYZ")
        select(self.app.issue_filter_menus["status"], "Doing")
        self.assertEqual(self.app.issue_tree.get_children(), ("ABC-12", "XYZ-12"))
        menu.invoke(0)
        self.assertEqual(self.app.issue_tree.get_children(), ("ABC-12", "ABCD-12", "XYZ-12"))

    def test_sort_survives_icon_load_refresh_and_page_changes(self):
        issues = [
            {"key": "TEST-2", "fields": {
                "summary": "B", "issuetype": {"id": "1", "name": "Story"},
                "status": {"name": "Ready", "statusCategory": {"key": "indeterminate"}},
                "priority": {"name": "High"},
            }},
            {"key": "TEST-1", "fields": {
                "summary": "A", "issuetype": {"id": "2", "name": "Bug"},
                "status": {"name": "Doing", "statusCategory": {"key": "indeterminate"}},
                "priority": {"name": "Low"},
            }},
        ]
        icon = BytesIO()
        Image.new("RGBA", (16, 16), "red").save(icon, format="PNG")

        with patch.object(self.app, "run_async"):
            self.app.on_issues_loaded(("User", issues))
            tree = self.app.issue_tree
            tree.selection_set("TEST-2")
            self.app.on_issue_selected()
            tree.tk.call(tree.heading("#0", "command"))
            self.app.on_issue_type_icons_loaded(
                0, ({"1": icon.getvalue(), "2": icon.getvalue()}, [])
            )
            self.assertEqual(tree.get_children(), ("TEST-1", "TEST-2"))
            self.assertEqual(tree.selection(), ("TEST-2",))
            self.assertTrue(tree.item("TEST-1")["image"])
            tree.tk.call(tree.heading("#0", "command"))
            self.assertEqual(tree.get_children(), ("TEST-2", "TEST-1"))
            self.app.on_issues_loaded(("User", list(reversed(issues))))
            self.assertEqual(tree.get_children(), ("TEST-2", "TEST-1"))
            self.assertEqual(tree.selection(), ("TEST-2",))

            self.app.show_page("Jira")
            tree = self.app.issue_tree
            self.assertEqual(tree.get_children(), ("TEST-1", "TEST-2"))
            tree.tk.call(tree.heading("status", "command"))
            self.assertEqual(tree.get_children(), ("TEST-1", "TEST-2"))
            tree.tk.call(tree.heading("priority", "command"))
            self.assertEqual(tree.get_children(), ("TEST-2", "TEST-1"))
            self.app.show_page("Home")
            tree = self.app.issue_tree
            self.assertEqual(tree.get_children(), ("TEST-2", "TEST-1"))
            self.assertEqual(tree.selection(), ("TEST-2",))
            tree.tk.call(tree.heading("#0", "command"))
            self.assertEqual(tree.get_children(), ("TEST-1", "TEST-2"))

    def test_clicking_a_visible_header_sorts_the_table(self):
        issues = [
            {"key": "TEST-2", "fields": {
                "status": {"statusCategory": {"key": "indeterminate"}},
            }},
            {"key": "TEST-1", "fields": {
                "status": {"statusCategory": {"key": "indeterminate"}},
            }},
        ]
        self.app.on_issues_loaded(("User", issues))
        self.app.main.deiconify()
        self.app.main.update()
        tree = self.app.issue_tree
        x = tree.column("#0", "width") + 20
        self.assertEqual(tree.identify_region(x, 10), "heading")
        self.assertEqual(tree.identify_column(x), "#1")
        for expected in (
            ("TEST-1", "TEST-2"),
            ("TEST-2", "TEST-1"),
            ("TEST-2", "TEST-1"),
        ):
            tree.event_generate("<ButtonPress-1>", x=x, y=10)
            tree.event_generate("<ButtonRelease-1>", x=x, y=10)
            self.app.main.update()
            self.assertEqual(tree.get_children(), expected)

    def test_home_and_jira_show_correct_issue_categories_and_types(self):
        issues = [
            {
                "key": "TEST-1",
                "fields": {
                    "summary": "Active project",
                    "issuetype": {"name": "Project"},
                    "status": {"name": "Doing", "statusCategory": {"key": "indeterminate"}},
                },
            },
            {
                "key": "TEST-2",
                "fields": {
                    "summary": "Story",
                    "issuetype": {"name": "Story"},
                    "status": {"name": "To do", "statusCategory": {"key": "new"}},
                },
            },
        ]
        self.app.on_issues_loaded(("User", issues))
        self.assertEqual(self.app.current_page, "Home")
        self.assertEqual(self.app.issue_tree.get_children(), ("TEST-1",))
        self.app.show_page("Jira")
        self.assertEqual(self.app.issue_tree.get_children(), ("TEST-1", "TEST-2"))
        self.assertEqual(self.app.issue_tree.item("TEST-2")["values"][2], "Story")
        self.app.issue_tree.selection_set("TEST-2")
        self.app.on_issue_selected()
        self.app.show_page("Home")
        self.assertEqual(self.app.selected_issue()["key"], "TEST-2")
        self.assertIn("TEST-2", self.app.timer_issue_var.get())

    def test_settings_switch_fields_without_losing_unsaved_values(self):
        self.app.show_page("Settings")
        self.assertTrue(self.app.setting_rows["clientid"][0].winfo_manager())
        self.assertFalse(self.app.setting_rows["email"][0].winfo_manager())
        self.assertNotIn("redirecturi", self.app.setting_vars)
        self.app.setting_vars["clientid"].set("unsaved")
        self.app.auth_style_var.set(Jira.API_TOKEN)
        self.app.update_auth_fields()
        self.assertFalse(self.app.setting_rows["clientid"][0].winfo_manager())
        self.assertTrue(self.app.setting_rows["email"][0].winfo_manager())
        self.assertFalse(self.app.site_combo.winfo_manager())
        self.app.auth_style_var.set(Jira.OAUTH)
        self.app.update_auth_fields()
        self.assertEqual(self.app.setting_vars["clientid"].get(), "unsaved")
        self.assertTrue(self.app.site_combo.winfo_manager())

    def test_jira_connection_scrolls_when_content_exceeds_minimum_window(self):
        self.app.main.deiconify()
        self.app.main.geometry("800x560")
        self.app.show_page("Settings")
        self.app.settings_notebook.select(4)
        self.app.connection_status.set("Connection detail\n" * 12)
        self.app.main.update()
        canvas = self.app.connection_canvas
        self.assertLess(canvas.yview()[1], 1.0)
        canvas.yview_moveto(1)
        self.app.main.update()
        self.assertAlmostEqual(canvas.yview()[1], 1.0)
        position = canvas.yview()[0]
        self.app.connection_indicator.event_generate("<MouseWheel>", delta=120)
        self.app.main.update()
        self.assertLess(canvas.yview()[0], position)
        self.app.set_palette("Mango", "Light")
        self.assertEqual(canvas.cget("background"), themes.PALETTES["Mango"]["Light"].background)

    def test_navigation_and_settings_tabs_preserve_jira_form(self):
        buttons = [
            child.cget("text") for child in self.app.navbar.winfo_children()
            if isinstance(child, main.ttk.Button)
        ]
        self.assertEqual(buttons, ["Home", "Clock", "Jira", "Settings"])
        self.app.show_page("Settings")
        notebook = self.app.settings_notebook
        self.assertEqual(
            [notebook.tab(tab, "text") for tab in notebook.tabs()],
            ["General", "Jira", "Theme", "Notifications", "Advanced"],
        )
        self.assertEqual(
            [self.app.jira_settings_notebook.tab(tab, "text") for tab in self.app.jira_settings_notebook.tabs()],
            ["Home filters", "Stopwatch worklog", "Issue fields"],
        )
        self.assertEqual(notebook.select(), notebook.tabs()[0])
        self.app.setting_vars["clientid"].set("unsaved")
        notebook.select(self.app.theme_settings_frame)
        self.app.main.update()
        notebook.select(0)
        self.app.main.update()
        self.assertEqual(self.app.setting_vars["clientid"].get(), "unsaved")

    def test_home_preferences_filter_loaded_issues_and_persist(self):
        issues = [
            {"key": "ABC-1", "fields": {"issuetype": {"name": "Bug"},
             "status": {"name": "Doing", "statusCategory": {"key": "indeterminate"}}}},
            {"key": "ABC-2", "fields": {"issuetype": {"name": "Bug"},
             "status": {"name": "Done", "statusCategory": {"key": "done"}}}},
            {"key": "XYZ-3", "fields": {"issuetype": {"name": "Story"},
             "status": {"name": "Doing", "statusCategory": {"key": "indeterminate"}}}},
        ]
        self.app.on_issues_loaded(("User", issues))
        self.assertEqual(self.app.issue_tree.get_children(), ("ABC-1", "XYZ-3"))
        self.app.show_page("Settings")
        self.app.home_category_vars["indeterminate"].set(False)
        self.app.home_category_vars["done"].set(True)
        self.app.home_filter_vars["key"]["ABC"].set(True)
        self.app.home_filter_vars["issuetype"]["Bug"].set(True)
        self.app.home_filter_vars["status"]["Done"].set(True)
        message = "Development 100%\nSecond line"
        self.app.default_worklog_text.insert("1.0", message)
        config_path = Path(self.directory.name) / "config.ini"
        with patch.object(main, "CONFIG_PATH", config_path):
            self.app.save_home_jira_settings()
            with patch.object(main.Tk, "mainloop"):
                reopened = main.PyJira()
        try:
            self.assertEqual(reopened.home_filters, self.app.home_filters)
            self.assertEqual(reopened.default_worklog_message, message)
        finally:
            reopened.main.destroy()
        self.app.show_page("Home")
        self.assertEqual(self.app.issue_tree.get_children(), ("ABC-2",))
        self.app.show_page("Jira")
        self.assertEqual(set(self.app.issue_tree.get_children()), {"ABC-1", "ABC-2", "XYZ-3"})
        self.app.on_issues_loaded(("User", [issues[0]]))
        self.app.show_page("Settings")
        self.assertTrue(self.app.home_filter_vars["status"]["Done"].get())
        self.assertTrue(self.app.home_filter_vars["issuetype"]["Bug"].get())
        self.app.show_page("Home")
        self.assertEqual(self.app.issue_tree.get_children(), ())

    def test_home_category_filter_can_include_all_or_none(self):
        issues = [
            {"key": f"TEST-{index}", "fields": {"status": {"statusCategory": {"key": category}}}}
            for index, category in enumerate(("new", "indeterminate", "done"), 1)
        ]
        self.app.on_issues_loaded(("User", issues))
        self.app.show_page("Settings")
        for variable in self.app.home_category_vars.values():
            variable.set(True)
        with patch.object(main, "CONFIG_PATH", Path(self.directory.name) / "config.ini"):
            self.app.save_home_jira_settings()
            self.app.show_page("Home")
            self.assertEqual(self.app.issue_tree.get_children(), ("TEST-1", "TEST-2", "TEST-3"))
            self.app.show_page("Settings")
            for variable in self.app.home_category_vars.values():
                variable.set(False)
            self.app.save_home_jira_settings()
        self.app.show_page("Home")
        self.assertEqual(self.app.issue_tree.get_children(), ())

    def test_home_preferences_save_failure_does_not_change_active_values(self):
        self.app.show_page("Settings")
        self.app.home_category_vars["done"].set(True)
        self.app.default_worklog_text.insert("1.0", "new message")
        with patch.object(self.app, "save_config", side_effect=OSError("disk full")), patch.object(
            main.messagebox, "showerror"
        ) as error:
            self.app.save_home_jira_settings()
        error.assert_called_once()
        self.assertEqual(self.app.home_filters["category"], {"indeterminate"})
        self.assertEqual(self.app.default_worklog_message, "")

    def test_default_message_prefills_only_stopwatch_worklogs(self):
        self.app.default_worklog_message = "Default description"
        self.app.on_issues_loaded(("User", [{
            "key": "TEST-1",
            "fields": {"status": {"statusCategory": {"key": "indeterminate"}}},
        }]))
        self.app.issue_tree.selection_set("TEST-1")
        self.app.on_issue_selected()
        clock = [0.0]
        self.app.stopwatch = Stopwatch(monotonic=lambda: clock[0])
        self.app.stopwatch.start()
        clock[0] = 60.0
        self.app.open_worklog()
        dialog = next(child for child in self.app.main.winfo_children() if isinstance(child, main.Toplevel))
        text = next(child for frame in dialog.winfo_children() for child in frame.winfo_children()
                    if isinstance(child, main.ScrolledText))
        self.assertEqual(text.get("1.0", "end-1c"), "Default description")
        dialog.destroy()
        self.app.open_manual_worklog("TEST-1")
        dialog = next(child for child in self.app.main.winfo_children() if isinstance(child, main.Toplevel))
        text = next(child for frame in dialog.winfo_children() for child in frame.winfo_children()
                    if isinstance(child, main.ScrolledText))
        self.assertEqual(text.get("1.0", "end-1c"), "")
        dialog.destroy()

    def test_callback_url_validation_and_save_failure_preserve_previous_value(self):
        self.app.show_page("Settings")
        original = self.app.config["Jira"]["redirecturi"]
        self.app.callback_url_var.set("https://example.com:3000")
        with patch.object(main.messagebox, "showwarning") as warning:
            self.app.save_callback_url()
        warning.assert_called_once()
        self.assertEqual(self.app.config["Jira"]["redirecturi"], original)
        self.app.callback_url_var.set("http://localhost:4321/callback")
        with patch.object(self.app, "save_config", side_effect=OSError("disk full")), patch.object(
            main.messagebox, "showerror"
        ) as error:
            self.app.save_callback_url()
        error.assert_called_once()
        self.assertEqual(self.app.config["Jira"]["redirecturi"], original)
        with patch.object(main, "CONFIG_PATH", Path(self.directory.name) / "config.ini"):
            self.app.save_callback_url()
        self.assertEqual(self.app.config["Jira"]["redirecturi"], "http://localhost:4321/callback")
        self.app.busy = True
        self.app.callback_url_var.set("http://localhost:9876")
        with patch.object(main.messagebox, "showinfo"):
            self.app.save_callback_url()
        self.assertEqual(self.app.config["Jira"]["redirecturi"], "http://localhost:4321/callback")
        self.app.busy = False

    def test_window_position_is_saved_without_replacing_initial_size(self):
        config_path = Path(self.directory.name) / "config.ini"
        self.app.config["General"]["windowwidth"] = "900"
        self.app.config["General"]["windowheight"] = "650"
        with patch.object(main, "CONFIG_PATH", config_path), patch.object(
            self.app.main, "geometry", return_value="1200x800+123+234"
        ), patch.object(self.app.main, "destroy"):
            self.app.close()
        self.assertTrue(self.app.closed)
        with patch.object(main, "CONFIG_PATH", config_path), patch.object(main.Tk, "mainloop"):
            reopened = main.PyJira()
        try:
            self.assertEqual(reopened.initial_window_size, (900, 650))
            self.assertEqual(reopened.config["General"]["windowposition"], "+123+234")
            self.assertIn("+123+234", reopened.main.geometry())
        finally:
            reopened.main.destroy()

    def test_timezone_search_and_recent_selection_are_persisted(self):
        self.app.show_page("Clock")
        dialog = self.open_clock_dialog()
        selector = next(child for child in dialog.winfo_children() if isinstance(child, main.ttk.Combobox))
        selector.set("New Zealand")
        self.assertIn("Pacific/Auckland", selector.cget("values"))
        selector.set("America/New_York")
        with patch.object(main, "CONFIG_PATH", Path(self.directory.name) / "config.ini"):
            self.click_clock_dialog_button(dialog, "Add clock")
        self.assertEqual(self.app.recent_timezones[0], "America/New_York")
        self.assertEqual(self.app.load_recent_timezones()[0], "America/New_York")
        dialog = self.open_clock_dialog()
        selector = next(child for child in dialog.winfo_children() if isinstance(child, main.ttk.Combobox))
        self.assertEqual(selector.cget("values")[0], "America/New_York")
        dialog.destroy()

    def test_undo_clear_restores_paused_time_and_logged_state(self):
        clock = [0.0]
        self.app.stopwatch = Stopwatch(monotonic=lambda: clock[0])
        self.app.start_timer()
        clock[0] = 65.5
        self.app.clear_timer()
        clock[0] = 100.0
        self.app.undo_timer_clear()
        self.assertEqual(self.app.stopwatch.elapsed_seconds, 65)
        self.assertFalse(self.app.stopwatch.running)
        self.app.redo_timer_clear()
        self.assertEqual(self.app.stopwatch.elapsed_seconds, 0)
        self.app.undo_timer_clear()
        self.app.worklog_completed = True
        self.app.clear_timer()
        self.app.undo_timer_clear()
        self.assertTrue(self.app.worklog_completed)
        with patch.object(main.messagebox, "showinfo"):
            self.app.start_timer()
        self.assertFalse(self.app.stopwatch.running)

    def test_connection_and_avatar_loading_feedback_survives_navigation(self):
        self.app.show_page("Settings")
        self.app.set_connection_state("Connecting")
        self.assertTrue(self.app.connection_progress.winfo_manager())
        self.app.show_page("Clock")
        self.app.show_page("Settings")
        self.assertEqual(self.app.connection_state_var.get(), "Connecting")
        self.app.set_connection_state("Connection failed")
        self.assertFalse(self.app.connection_progress.winfo_manager())
        self.app.set_avatar_loading(True)
        self.assertTrue(self.app.avatar_loading_label.winfo_manager())
        self.app.avatar_results.put((self.app.issue_context, None))
        self.app.update_user_avatar()
        self.assertFalse(self.app.avatar_loading_label.winfo_manager())

    def test_notification_failures_do_not_prevent_other_alerts(self):
        class ImmediateThread:
            def __init__(self, target, daemon):
                self.target = target

            def start(self):
                self.target()

        self.app.worklog_sound = "Custom"
        self.app.worklog_sound_file = "sound.wav"
        self.app.worklog_desktop_notification = True
        with patch.object(main.threading, "Thread", ImmediateThread), patch.object(
            main.notifications, "play_custom_sound", side_effect=RuntimeError("sound failed")
        ), patch.object(main.notifications, "show_desktop_notification") as desktop:
            self.app.notify_worklog_success()
        desktop.assert_called_once()
        with patch.object(main.messagebox, "showwarning") as warning:
            self.app.update_notification_errors()
        self.assertIn("sound failed", warning.call_args.args[1])

    def test_notification_settings_validate_custom_sound_before_saving(self):
        self.app.show_page("Settings")
        self.app.worklog_sound_var.set("Custom")
        self.app.worklog_sound_file_var.set("missing.wav")
        with patch.object(main.messagebox, "showwarning") as warning, patch.object(
            self.app, "save_config"
        ) as save:
            self.app.save_notification_settings()
        warning.assert_called_once()
        save.assert_not_called()
        self.assertEqual(self.app.worklog_sound, "System")

    def test_clear_cache_resets_loaded_data_and_respects_auto_refresh(self):
        self.app.issues["KEY-1"] = {"key": "KEY-1", "fields": {}}
        self.app.issue_type_icons["1"] = b"icon"
        self.app.selected_issue_key = "KEY-1"
        old_context = self.app.issue_context
        with patch.object(main.messagebox, "askyesno", return_value=True), patch.object(
            self.app, "has_jira_connection", return_value=True
        ), patch.object(self.app, "refresh_issues") as refresh:
            self.app.clear_cache()
        self.assertEqual(self.app.issues, {})
        self.assertEqual(self.app.issue_type_icons, {})
        self.assertIsNone(self.app.selected_issue_key)
        self.assertGreater(self.app.issue_context, old_context)
        refresh.assert_called_once_with("auto")

    def test_shortcuts_do_not_navigate_with_modal_open(self):
        dialog = main.Toplevel(self.app.main)
        dialog.grab_set()
        try:
            self.app.shortcut_page(None, "Settings")
            self.assertEqual(self.app.current_page, "Home")
        finally:
            dialog.destroy()
        self.app.shortcut_page(None, "Settings")
        self.assertEqual(self.app.current_page, "Settings")

    def test_tooltip_accepts_negative_monitor_coordinates(self):
        tooltip = main.ToolTip(self.app.log_time_button, lambda: "Help")
        with patch.object(self.app.log_time_button, "winfo_rootx", return_value=-100), patch.object(
            self.app.log_time_button, "winfo_rooty", return_value=-100
        ):
            tooltip.show()
        self.assertIsNotNone(tooltip.window)
        tooltip.hide()

    def test_general_settings_save_and_apply_window_size_independently(self):
        config_path = Path(self.directory.name) / "config.ini"
        self.app.main.deiconify()
        self.app.main.geometry("800x560")
        self.app.main.update()
        with patch.object(main, "CONFIG_PATH", config_path):
            self.app.show_page("Settings")
            self.app.time_format_var.set("12-hour")
            self.app.window_width_var.set("1000")
            self.app.window_height_var.set("700")
            self.app.save_general_settings()
            self.app.main.update()
            self.assertEqual((self.app.main.winfo_width(), self.app.main.winfo_height()), (800, 560))
            self.assertEqual(self.app.time_format, "12")
            self.app.window_width_var.set("1100")
            self.app.window_height_var.set("720")
            self.app.apply_window_size()
            self.app.main.update()
            self.assertEqual((self.app.main.winfo_width(), self.app.main.winfo_height()), (1100, 720))
            self.assertEqual(self.app.initial_window_size, (1000, 700))
            with patch.object(main.Tk, "mainloop"):
                reopened = main.PyJira()
            try:
                reopened.main.update()
                self.assertEqual(reopened.time_format, "12")
                self.assertEqual(reopened.initial_window_size, (1000, 700))
                self.assertEqual((reopened.main.winfo_width(), reopened.main.winfo_height()), (1000, 700))
            finally:
                for job in reopened.main.tk.call("after", "info"):
                    reopened.main.after_cancel(job)
                reopened.main.destroy()

    def test_general_settings_reject_invalid_size_and_preserve_values_on_save_failure(self):
        self.app.show_page("Settings")
        self.app.time_format_var.set("12-hour")
        with patch.object(main.messagebox, "showwarning") as warning, patch.object(
            self.app, "save_config"
        ) as save, patch.object(self.app.main, "geometry") as geometry:
            for width, height in (("799", "560"), ("800", "559"), ("x", "600"), ("32768", "560")):
                self.app.window_width_var.set(width)
                self.app.window_height_var.set(height)
                self.app.save_general_settings()
                self.app.apply_window_size()
            self.assertEqual(warning.call_count, 8)
            save.assert_not_called()
            geometry.assert_not_called()
        self.app.window_width_var.set("900")
        self.app.window_height_var.set("600")
        with patch.object(self.app, "save_config", side_effect=OSError("disk full")), patch.object(
            main.messagebox, "showerror"
        ) as error, self.assertLogs(level="ERROR"):
            self.app.save_general_settings()
        error.assert_called_once()
        self.assertEqual(self.app.time_format, "24")
        self.assertEqual(self.app.initial_window_size, (800, 560))

    def test_parse_shortcut_accepts_valid_and_rejects_invalid(self):
        display, sequences = main.parse_shortcut("ctrl+shift+t")
        self.assertEqual(display, "Ctrl+Shift+T")
        self.assertEqual(len(sequences), 2)
        for text in ("", "T", "Shift+T", "Ctrl+1", "Ctrl+C", "Ctrl+Shift+!", "Ctrl+Ctrl"):
            with self.assertRaises(ValueError, msg=text):
                main.parse_shortcut(text)

    def test_always_on_top_toggle_persists_applies_and_reverts_on_failure(self):
        with patch.object(self.app, "save_config") as save, patch.object(
            self.app.main, "attributes"
        ) as attributes:
            self.app.always_on_top_var.set(True)
            self.app.toggle_always_on_top()
            save.assert_called_once()
            attributes.assert_called_with("-topmost", True)
        self.assertTrue(self.app.always_on_top)
        self.assertEqual(self.app.config["General"]["alwaysontop"], "true")
        with patch.object(self.app, "save_config", side_effect=OSError("disk full")), patch.object(
            main.messagebox, "showerror"
        ), self.assertLogs(level="ERROR"):
            self.app.always_on_top_var.set(False)
            self.app.toggle_always_on_top()
        self.assertTrue(self.app.always_on_top)
        self.assertTrue(self.app.always_on_top_var.get())

    def test_always_on_top_shortcut_toggles_and_can_be_rebound(self):
        with patch.object(self.app, "save_config"), patch.object(self.app.main, "attributes"):
            self.app.shortcut_always_on_top(SimpleNamespace())
            self.assertTrue(self.app.always_on_top)
            self.app.show_page("Settings")
            self.app.always_on_top_shortcut_var.set("Alt+P")
            self.app.save_general_settings()
        self.assertEqual(self.app.always_on_top_shortcut, "Alt+P")
        self.assertEqual(self.app.config["General"]["alwaysontopshortcut"], "Alt+P")
        self.assertIn("<Alt-Key-p>", self.app.always_on_top_sequences)

    def test_fade_when_unfocused_sets_alpha_and_validates_opacity(self):
        self.app.fade_unfocused = True
        self.app.unfocused_opacity = 60
        with patch.object(self.app.main, "focus_displayof", return_value=None), patch.object(
            self.app.main, "attributes"
        ) as attributes:
            self.app.apply_focus_opacity()
            attributes.assert_called_with("-alpha", 0.6)
        with patch.object(self.app.main, "focus_displayof", return_value=self.app.main), patch.object(
            self.app.main, "attributes"
        ) as attributes:
            self.app.apply_focus_opacity()
            attributes.assert_called_with("-alpha", 1.0)
        self.app.show_page("Settings")
        self.app.unfocused_opacity_var.set("10")
        with patch.object(main.messagebox, "showwarning") as warning, patch.object(
            self.app, "save_config"
        ) as save:
            self.app.save_general_settings()
        warning.assert_called_once()
        save.assert_not_called()

    def test_invalid_saved_window_behaviour_falls_back_to_defaults(self):
        general = self.app.config["General"]
        general["alwaysontop"] = "maybe"
        general["unfocusedopacity"] = "5"
        general["alwaysontopshortcut"] = "Ctrl+1"
        with self.assertLogs(level="WARNING"):
            self.app.load_window_behaviour()
        self.assertFalse(self.app.always_on_top)
        self.assertEqual(self.app.unfocused_opacity, 70)
        self.assertEqual(self.app.always_on_top_shortcut, main.DEFAULT_ALWAYS_ON_TOP_SHORTCUT)

    def test_invalid_saved_general_settings_warn_and_do_not_overwrite_file(self):
        config_path = Path(self.directory.name) / "invalid-general.ini"
        contents = "[General]\ntimeformat = invalid\nwindowwidth = 1\nwindowheight = 560\n"
        config_path.write_text(contents, encoding="utf-8")
        with patch.object(main, "CONFIG_PATH", config_path), patch.object(
            main.Tk, "mainloop"
        ), patch.object(main.messagebox, "showwarning") as warning, self.assertLogs(level="WARNING"):
            reopened = main.PyJira()
        try:
            self.assertEqual(warning.call_count, 2)
            self.assertEqual(reopened.time_format, "24")
            self.assertEqual(reopened.initial_window_size, (800, 560))
            self.assertEqual(config_path.read_text(encoding="utf-8"), contents)
        finally:
            for job in reopened.main.tk.call("after", "info"):
                reopened.main.after_cancel(job)
            reopened.main.destroy()

    def test_theme_preview_cancel_and_navigation_restore_saved_theme(self):
        self.app.show_page("Settings")
        self.app.settings_notebook.select(self.app.theme_settings_frame)
        self.app.main.update()
        self.app.theme_mode_var.set("Light")
        self.app.preview_theme()
        self.assertEqual((self.app.palette_mode, self.app.palette_name), ("Light", "Default"))
        self.assertEqual(main.ttk.Style(self.app.main).lookup("TFrame", "background"), themes.PALETTES["Default"]["Light"].background)
        self.app.reset_theme_preview()
        self.assertEqual((self.app.palette_mode, self.app.palette_name), ("Dark", "Default"))
        self.assertEqual((self.app.theme_mode_var.get(), self.app.theme_var.get()), ("Dark", "Default"))

        self.app.theme_var.set("Omolon")
        self.app.preview_theme()
        self.app.settings_notebook.select(0)
        self.app.main.update()
        self.assertEqual((self.app.palette_mode, self.app.palette_name), ("Dark", "Omolon"))
        self.assertEqual((self.app.theme_mode_var.get(), self.app.theme_var.get()), ("Dark", "Omolon"))
        self.app.settings_notebook.select(self.app.theme_settings_frame)
        self.app.main.update()
        self.app.theme_mode_var.set("Light")
        self.app.theme_var.set("Windy")
        self.app.preview_theme()
        self.app.show_page("Settings")
        self.assertEqual((self.app.palette_mode, self.app.palette_name), ("Dark", "Default"))
        self.app.settings_notebook.select(self.app.theme_settings_frame)
        self.app.main.update()
        self.app.theme_var.set("Windy")
        self.app.preview_theme()
        self.app.show_page("Home")
        self.assertEqual((self.app.palette_mode, self.app.palette_name), ("Dark", "Default"))
        self.assertEqual(self.app.clock_displays[0][1].cget("background"), themes.PALETTES["Default"]["Dark"].background)

    def test_theme_dropdowns_select_mode_and_all_palette_options(self):
        self.app.show_page("Settings")
        self.app.settings_notebook.select(self.app.theme_settings_frame)
        self.app.main.update()
        self.assertEqual(self.app.theme_mode_selector.cget("values"), ("Light", "Dark", "System"))
        options = self.app.theme_selector.cget("values")
        self.assertEqual(len(options), 100)
        self.assertEqual(options[0], "Default")
        self.app.theme_mode_selector.current(0)
        self.app.theme_selector.current(99)
        self.app.preview_theme()
        self.assertEqual((self.app.palette_mode, self.app.palette_name), ("Light", options[-1]))
        self.app.reset_theme_preview()
        self.assertEqual((self.app.theme_mode_var.get(), self.app.theme_var.get()), ("Dark", "Default"))

    def test_legacy_themes_keep_their_original_mode_and_appearance(self):
        cases = (
            ("Dark", "Dark", "Default", "#303030"),
            ("Light", "Light", "Default", "#f3f5f7"),
            ("System", "Light", "Default", "#f3f5f7"),
            ("Omolon", "Dark", "Omolon", "#172d47"),
            ("Purple Love", "Dark", "Purple Love", "#362039"),
            ("Windy", "Light", "Windy", "#edf9f7"),
            ("Mango", "Light", "Mango", "#fff5dc"),
        )
        for original, effective_mode, family, background in cases:
            with self.subTest(original=original):
                path = Path(self.directory.name) / f"legacy-{original.replace(' ', '-')}.ini"
                path.write_text(f"[General]\ntheme = {original}\n", encoding="utf-8")
                with patch.object(main, "CONFIG_PATH", path), patch.object(
                    main.Tk, "mainloop"
                ), patch.object(themes, "system_theme", return_value="Light"):
                    reopened = main.PyJira()
                try:
                    saved_mode = "System" if original == "System" else effective_mode
                    self.assertEqual(reopened.saved_theme, (saved_mode, family))
                    self.assertEqual((reopened.palette_mode, reopened.palette_name), (effective_mode, family))
                    self.assertEqual(reopened.palette.background, background)
                    self.assertFalse(reopened.config.has_option("General", "thememode"))
                finally:
                    for job in reopened.main.tk.call("after", "info"):
                        reopened.main.after_cancel(job)
                    reopened.main.destroy()

    def test_saving_theme_applies_and_persists_without_losing_jira_edits(self):
        config_path = Path(self.directory.name) / "config.ini"
        with patch.object(main, "CONFIG_PATH", config_path):
            self.app.show_page("Settings")
            self.app.setting_vars["clientid"].set("unsaved")
            self.app.settings_notebook.select(self.app.theme_settings_frame)
            self.app.main.update()
            self.app.theme_mode_var.set("Light")
            self.app.theme_var.set("Mango")
            self.app.save_theme()
            self.assertEqual(self.app.applied_theme, ("Light", "Mango"))
            self.assertEqual(self.app.saved_theme, ("Light", "Mango"))
            self.assertEqual(self.app.setting_vars["clientid"].get(), "unsaved")
            self.app.theme_mode_var.set("Dark")
            self.app.theme_var.set("Omolon")
            self.app.preview_theme()
            self.app.reset_theme_preview()
            self.assertEqual((self.app.theme_mode_var.get(), self.app.theme_var.get()), ("Light", "Mango"))
            self.assertEqual((self.app.palette_mode, self.app.palette_name), ("Light", "Mango"))
            self.app.show_page("Clock")
            self.assertEqual(self.app.clock_canvas.cget("background"), themes.PALETTES["Mango"]["Light"].background)
            card = self.app.clock_cards[0]
            self.assertEqual(card["face"].cget("background"), card["frame"].cget("background"))
            self.assertEqual(card["name"].cget("foreground"), themes.PALETTES["Mango"]["Light"].foreground)
            with patch.object(main.Tk, "mainloop"):
                reopened = main.PyJira()
            try:
                self.assertEqual(reopened.saved_theme, ("Light", "Mango"))
                self.assertEqual(reopened.palette_name, "Mango")
                self.assertEqual(reopened.palette_mode, "Light")
            finally:
                for job in reopened.main.tk.call("after", "info"):
                    reopened.main.after_cancel(job)
                reopened.main.destroy()

    def test_failed_theme_save_leaves_preview_unsaved_and_revertible(self):
        self.app.show_page("Settings")
        self.app.settings_notebook.select(self.app.theme_settings_frame)
        self.app.main.update()
        self.app.theme_mode_var.set("Light")
        with patch.object(self.app, "save_config", side_effect=OSError("disk full")), patch.object(
            main.messagebox, "showerror"
        ) as error, self.assertLogs(level="ERROR"):
            self.app.save_theme()
            error.assert_called_once()
        self.assertEqual((self.app.palette_mode, self.app.palette_name), ("Light", "Default"))
        self.assertEqual(self.app.saved_theme, ("Dark", "Default"))
        self.app.show_page("Home")
        self.assertEqual((self.app.palette_mode, self.app.palette_name), ("Dark", "Default"))

    def test_system_theme_interval_saves_and_zero_disables_polling(self):
        config_path = Path(self.directory.name) / "config.ini"
        self.app.show_page("Settings")
        self.app.settings_notebook.select(self.app.theme_settings_frame)
        self.app.main.update()
        self.assertEqual(self.app.system_theme_interval, 5)
        self.app.theme_interval_var.set("0")
        with patch.object(main, "CONFIG_PATH", config_path), patch.object(themes, "system_theme", return_value="Light"):
            self.app.theme_mode_var.set("System")
            self.app.save_theme()
            self.assertEqual(self.app.system_theme_interval, 0)
            self.app.last_system_theme_check -= 100000
            with patch.object(main.threading, "Thread") as thread:
                self.app.check_system_theme()
            thread.assert_not_called()
            with patch.object(main.Tk, "mainloop"):
                reopened = main.PyJira()
            try:
                self.assertEqual(reopened.system_theme_interval, 0)
            finally:
                reopened.main.destroy()
            self.app.theme_interval_var.set("86400")
            self.app.save_theme()
            self.assertEqual(self.app.system_theme_interval, 86400)
        self.app.theme_interval_var.set("86401")
        with patch.object(main.messagebox, "showwarning") as warning, patch.object(self.app, "save_config") as save:
            self.app.save_theme()
        warning.assert_called_once()
        save.assert_not_called()
        self.assertEqual(self.app.system_theme_interval, 86400)

    def test_system_theme_slider_sets_interval(self):
        self.app.show_page("Settings")
        self.app.settings_notebook.select(self.app.theme_settings_frame)
        self.app.main.update()
        slider = next(
            child for frame in self.app.theme_settings_frame.winfo_children()
            for child in frame.winfo_children() if isinstance(child, main.ttk.Scale)
        )
        slider.set(3600)
        self.app.main.update()
        self.assertEqual(self.app.theme_interval_var.get(), "3600")

    def test_system_theme_polling_uses_configured_interval(self):
        self.app.applied_theme = ("System", "Default")
        self.app.system_theme_interval = 5
        self.app.last_system_theme_check = 100
        with patch.object(main.time, "monotonic", return_value=104.9), patch.object(main.threading, "Thread") as thread:
            self.app.check_system_theme()
            thread.assert_not_called()
        with patch.object(main.time, "monotonic", return_value=105), patch.object(main.threading, "Thread") as thread:
            self.app.check_system_theme()
            thread.assert_called_once()

    def test_system_theme_tracks_changes_and_ignores_stale_results(self):
        self.app.show_page("Settings")
        self.app.settings_notebook.select(self.app.theme_settings_frame)
        self.app.main.update()
        self.app.theme_mode_var.set("System")
        self.app.theme_var.set("Omolon")
        with patch.object(themes, "system_theme", return_value="Light"):
            self.app.preview_theme()
        self.assertEqual((self.app.palette_mode, self.app.palette_name), ("Light", "Omolon"))
        generation = self.app.theme_generation
        self.app.system_theme_results.put((generation, "Dark"))
        self.app.system_theme_check_running = True
        self.app.check_system_theme()
        self.assertEqual((self.app.palette_mode, self.app.palette_name), ("Dark", "Omolon"))
        self.app.system_theme_results.put((generation - 1, "Light"))
        self.app.system_theme_check_running = True
        self.app.check_system_theme()
        self.assertEqual((self.app.palette_mode, self.app.palette_name), ("Dark", "Omolon"))
        with patch.object(themes, "system_theme", side_effect=themes.SystemThemeError("unavailable")), patch.object(
            main.messagebox, "showwarning"
        ) as warning, self.assertLogs(level="WARNING"):
            self.app.preview_theme()
            warning.assert_called_once()
        self.assertEqual((self.app.palette_mode, self.app.palette_name), ("Dark", "Omolon"))

    def test_saved_system_theme_updates_visible_clock_when_os_changes(self):
        config_path = Path(self.directory.name) / "config.ini"

        class ImmediateThread:
            def __init__(self, target, daemon):
                del daemon
                self.target = target

            def start(self):
                self.target()

        with patch.object(main, "CONFIG_PATH", config_path), patch.object(
            themes, "system_theme", return_value="Light"
        ) as system:
            self.app.show_page("Settings")
            self.app.settings_notebook.select(self.app.theme_settings_frame)
            self.app.main.update()
            self.app.theme_mode_var.set("System")
            self.app.theme_var.set("Purple Love")
            self.app.save_theme()
            self.app.show_page("Home")
            self.assertEqual(self.app.saved_theme, ("System", "Purple Love"))
            self.assertEqual(self.app.clock_displays[0][1].cget("background"), themes.PALETTES["Purple Love"]["Light"].background)
            system.return_value = "Dark"
            self.app.last_system_theme_check -= 6
            with patch.object(main.threading, "Thread", ImmediateThread):
                self.app.check_system_theme()
                self.app.check_system_theme()
            self.assertEqual((self.app.palette_mode, self.app.palette_name), ("Dark", "Purple Love"))
            self.assertEqual(self.app.clock_displays[0][1].cget("background"), themes.PALETTES["Purple Love"]["Dark"].background)
            with patch.object(main.Tk, "mainloop"):
                reopened = main.PyJira()
            try:
                self.assertEqual(reopened.saved_theme, ("System", "Purple Love"))
                self.assertEqual((reopened.palette_mode, reopened.palette_name), ("Dark", "Purple Love"))
            finally:
                for job in reopened.main.tk.call("after", "info"):
                    reopened.main.after_cancel(job)
                reopened.main.destroy()

    def test_unavailable_saved_system_mode_uses_selected_dark_variant(self):
        config_path = Path(self.directory.name) / "system-theme.ini"
        config_path.write_text("[General]\ntheme = Windy\nthememode = System\n", encoding="utf-8")
        with patch.object(main, "CONFIG_PATH", config_path), patch.object(
            main.Tk, "mainloop"
        ), patch.object(
            themes, "system_theme", side_effect=themes.SystemThemeError("unavailable")
        ), patch.object(main.messagebox, "showwarning") as warning, self.assertLogs(level="WARNING"):
            reopened = main.PyJira()
        try:
            warning.assert_called_once()
            self.assertEqual(reopened.saved_theme, ("System", "Windy"))
            self.assertEqual((reopened.palette_mode, reopened.palette_name), ("Dark", "Windy"))
            self.assertEqual(reopened.palette, themes.PALETTES["Windy"]["Dark"])
        finally:
            for job in reopened.main.tk.call("after", "info"):
                reopened.main.after_cancel(job)
            reopened.main.destroy()

    def test_theme_change_redraws_issue_type_text_and_keeps_selection(self):
        issue = {
            "key": "TEST-1",
            "fields": {
                "issuetype": {"id": "123", "name": "Story"},
                "status": {"statusCategory": {"key": "indeterminate"}},
            },
        }
        icon = BytesIO()
        Image.new("RGBA", (16, 16), "red").save(icon, format="PNG")
        with patch.object(self.app, "run_async"):
            self.app.on_issues_loaded(("User", [issue]))
            self.app.on_issue_type_icons_loaded(0, ({"123": icon.getvalue()}, []))
            self.app.issue_tree.selection_set("TEST-1")
            self.app.on_issue_selected()
            before = ImageTk.getimage(self.app.issue_type_images[("123", "Story")]).convert("RGB")
            self.app.apply_theme("Light", "Default")
            after = ImageTk.getimage(self.app.issue_type_images[("123", "Story")]).convert("RGB")
            self.assertIsNotNone(ImageChops.difference(before, after).getbbox())
            self.assertEqual(self.app.issue_tree.selection(), ("TEST-1",))
            self.assertEqual(
                self.app.issue_tree.item("TEST-1")["image"],
                [str(self.app.issue_type_images[("123", "Story")])],
            )

    def test_issue_type_icon_is_displayed_on_home_and_jira(self):
        issues = [{
            "key": "TEST-1",
            "fields": {
                "issuetype": {"id": "123", "name": "Story"},
                "status": {"statusCategory": {"key": "indeterminate"}},
            },
        }]
        image_bytes = BytesIO()
        Image.new("RGBA", (16, 16), "red").save(image_bytes, format="PNG")
        with patch.object(self.app, "run_async"):
            self.app.on_issues_loaded(("User", issues))
            self.app.on_issue_type_icons_loaded(0, ({"123": image_bytes.getvalue()}, []))
            photo = self.app.issue_type_images[("123", "Story")]
            self.assertEqual(self.app.issue_tree.item("TEST-1")["image"], [str(photo)])
            self.assertEqual(
                self.app.main.tk.call(str(photo), "get", photo.width() - 8, 8),
                (255, 0, 0),
            )
            self.app.show_page("Jira")
            self.assertEqual(self.app.issue_tree.item("TEST-1")["image"], [str(photo)])

    def test_long_issue_type_keeps_space_for_icon(self):
        name = "A longer custom issue type name"
        issue = {
            "key": "TEST-1",
            "fields": {
                "issuetype": {"id": "123", "name": name},
                "status": {"statusCategory": {"key": "indeterminate"}},
            },
        }
        icon = BytesIO()
        Image.new("RGBA", (16, 16), "red").save(icon, format="PNG")
        with patch.object(self.app, "run_async"):
            self.app.on_issues_loaded(("User", [issue]))
            self.app.on_issue_type_icons_loaded(0, ({"123": icon.getvalue()}, []))
        photo = self.app.issue_type_images[("123", name)]
        self.assertGreaterEqual(
            self.app.issue_tree.column("#0", "minwidth"), photo.width()
        )

    def test_comment_and_transition_dialogs_are_centered_on_main_window(self):
        self.app.main.deiconify()
        self.app.main.geometry("900x650+150+100")
        self.app.main.update()
        self.app.on_issues_loaded(("User", [{
            "key": "TEST-1",
            "fields": {"status": {"statusCategory": {"key": "indeterminate"}}},
        }]))
        self.app.issue_tree.selection_set("TEST-1")
        self.app.on_issue_selected()

        def check_center():
            dialog = next(
                child for child in self.app.main.winfo_children()
                if isinstance(child, main.Toplevel)
            )
            self.app.main.update_idletasks()
            main_x = self.app.main.winfo_rootx() + self.app.main.winfo_width() / 2
            main_y = self.app.main.winfo_rooty() + self.app.main.winfo_height() / 2
            dialog_x = dialog.winfo_rootx() + dialog.winfo_width() / 2
            dialog_y = dialog.winfo_rooty() + dialog.winfo_height() / 2
            self.assertLess(abs(main_x - dialog_x), 30)
            self.assertLess(abs(main_y - dialog_y), 30)
            dialog.destroy()

        self.app.open_comment()
        check_center()
        self.app.open_transition_dialog("TEST-1", [{"id": "1", "name": "Done"}])
        check_center()

    def test_confirmation_is_centered_on_main_and_restores_parent_grab(self):
        self.app.main.deiconify()
        self.app.main.geometry("900x650+150+100")
        self.app.main.update()
        parent = main.Toplevel(self.app.main)
        parent.transient(self.app.main)
        parent.update()
        parent.grab_set()
        positions = []

        def answer():
            dialog = next(child for child in parent.winfo_children() if isinstance(child, main.Toplevel))
            self.app.main.update_idletasks()
            positions.append((
                self.app.main.winfo_rootx() + self.app.main.winfo_width() / 2,
                self.app.main.winfo_rooty() + self.app.main.winfo_height() / 2,
                dialog.winfo_rootx() + dialog.winfo_width() / 2,
                dialog.winfo_rooty() + dialog.winfo_height() / 2,
            ))
            buttons = next(child for child in dialog.winfo_children() if isinstance(child, main.ttk.Frame))
            next(button for button in buttons.winfo_children() if button.cget("text") == "Yes").invoke()

        try:
            self.app.main.after(50, answer)
            self.assertTrue(self.app.confirm_action("Confirm", "Continue?", parent))
            self.assertEqual(len(positions), 1)
            main_x, main_y, dialog_x, dialog_y = positions[0]
            self.assertLess(abs(main_x - dialog_x), 30)
            self.assertLess(abs(main_y - dialog_y), 30)
            self.assertEqual(parent.grab_current(), parent)
        finally:
            parent.destroy()

    def test_refresh_limits_are_independent_and_auto_retry_is_silent(self):
        self.app.config["Jira"].update(
            {"authstyle": Jira.API_TOKEN, "siteurl": "https://example.atlassian.net",
             "email": "user@example.test", "apitoken": "token"}
        )
        with patch.object(main.time, "monotonic", return_value=100), patch.object(
            self.app, "run_async"
        ) as run, patch.object(main.messagebox, "showinfo") as info:
            self.app.refresh_issues("auto")
            self.app.refresh_issues("manual")
            self.app.refresh_issues("manual")
            self.app.refresh_issues("auto")
            self.assertEqual(run.call_count, 2)
            info.assert_called_once()
            self.assertIsNotNone(self.app.auto_refresh_job)
            self.app.show_page("Settings")
            self.assertIsNone(self.app.auto_refresh_job)

    def test_auto_refresh_on_open_requires_configuration_and_respects_cooldown(self):
        with patch.object(main.time, "monotonic") as clock, patch.object(
            self.app, "run_async"
        ) as run:
            clock.return_value = 100
            self.app.show_page("Jira")
            run.assert_not_called()
            self.app.config["Jira"].update(
                {"authstyle": Jira.API_TOKEN, "siteurl": "https://example.atlassian.net",
                 "email": "user@example.test", "apitoken": "token"}
            )
            self.app.show_page("Home")
            self.assertEqual(run.call_count, 1)
            clock.return_value = 109.9
            self.app.show_page("Jira")
            self.assertEqual(run.call_count, 1)
            self.assertIsNotNone(self.app.auto_refresh_job)
            self.app.main.after_cancel(self.app.auto_refresh_job)
            self.app.auto_refresh_job = None
            clock.return_value = 110
            self.app.retry_auto_refresh()
            self.assertEqual(run.call_count, 2)

    def test_home_sections_fit_at_minimum_window_size(self):
        self.app.time_format = "12"
        self.app.show_page("Home")
        self.app.main.deiconify()
        self.app.main.geometry("800x560")
        self.app.main.update()
        content = self.app.content.winfo_children()[0]
        clocks, timer, issues = content.winfo_children()
        clock_label = self.app.clock_displays[0][0]
        timer_details = timer.winfo_children()[-1]
        self.assertLessEqual(
            timer.winfo_rooty() - (clock_label.winfo_rooty() + clock_label.winfo_height()), 1
        )
        self.assertLessEqual(
            issues.winfo_rooty() - (timer_details.winfo_rooty() + timer_details.winfo_height()), 1
        )
        section_font = font.Font(root=self.app.main, font=main.ttk.Style().lookup("Section.TLabel", "font"))
        issue_heading = issues.winfo_children()[0].winfo_children()[0]
        max_heading_padding = 2 * math.ceil(4 * float(self.app.main.tk.call("tk", "scaling"))) + 2
        for heading in (timer.winfo_children()[0], issue_heading):
            self.assertLessEqual(heading.winfo_height() - section_font.metrics("linespace"), max_heading_padding)
        self.assertLess(clocks.winfo_rooty(), timer.winfo_rooty())
        self.assertLess(timer.winfo_rooty(), issues.winfo_rooty())
        self.assertGreater(self.app.issue_tree.winfo_height(), 50)
        self.assertLessEqual(
            issues.winfo_rooty() + issues.winfo_height(),
            self.app.main.winfo_rooty() + self.app.main.winfo_height(),
        )

    def test_analog_clocks_show_local_time_on_both_pages(self):
        instant = datetime(2026, 12, 31, 17, 15, 30, tzinfo=timezone.utc)
        self.app.main.deiconify()
        with patch.object(main, "datetime", wraps=datetime) as clock:
            clock.now.return_value = instant
            for page in ("Home", "Clock"):
                with self.subTest(page=page):
                    self.app.show_page(page)
                    self.app.tick()
                    self.app.main.update()
                    self.assertEqual(len(self.app.clock_displays), len(main.WORLD_CLOCKS))
                    for label, face, zone in self.app.clock_displays:
                        self.assertTrue(face.winfo_ismapped())
                        location = face.master.winfo_children()[0]
                        centers = [
                            widget.winfo_rootx() + widget.winfo_width() / 2
                            for widget in (location, face, label)
                        ]
                        self.assertLessEqual(max(centers) - min(centers), 1)
                        expected_time = instant.astimezone(zone).strftime("%H:%M:%S")
                        self.assertEqual(
                            label.cget("text"),
                            expected_time if page == "Clock" else
                            instant.astimezone(zone).strftime("%a %d %b  %H:%M:%S"),
                        )
                        if page == "Home":
                            self.assertLessEqual(
                                face.winfo_rooty() + face.winfo_height(),
                                self.app.main.winfo_rooty() + self.app.main.winfo_height(),
                            )
                    _, face, _ = self.app.clock_displays[0]
                    for index, expected_hour in ((0, 3), (3, 11), (4, 6)):
                        _, face, zone = self.app.clock_displays[index]
                        hour, minute, second = face.hand_angles(instant.astimezone(zone))
                        self.assertAlmostEqual(hour / math.tau * 12, expected_hour + 15.5 / 60)
                        self.assertAlmostEqual(minute / math.tau * 60, 15.5)
                        self.assertAlmostEqual(second / math.tau * 60, 30)
                        self.assertEqual(face.itemcget(face.image_item, "image"), str(face.photo))
                    brisbane = ImageTk.getimage(self.app.clock_displays[0][1].photo).convert("RGB")
                    memphis = ImageTk.getimage(self.app.clock_displays[3][1].photo).convert("RGB")
                    self.assertIsNotNone(ImageChops.difference(brisbane, memphis).getbbox())
                    if page == "Clock":
                        self.app.clock_canvas.yview_moveto(1)
                        self.app.main.update()
                        last_label, last_face, _ = self.app.clock_displays[-1]
                        self.assertGreaterEqual(
                            last_face.winfo_rooty(), self.app.clock_canvas.winfo_rooty()
                        )
                        self.assertLessEqual(
                            last_label.winfo_rooty() + last_label.winfo_height(),
                            self.app.clock_canvas.winfo_rooty() + self.app.clock_canvas.winfo_height(),
                        )
                        position = self.app.clock_canvas.yview()[0]
                        last_face.event_generate("<MouseWheel>", delta=120)
                        self.app.main.update()
                        self.assertLess(self.app.clock_canvas.yview()[0], position)

            face = self.app.clock_displays[0][1]
            before = ImageTk.getimage(face.photo).convert("RGB")
            clock.now.return_value = datetime(2026, 12, 31, 17, 16, tzinfo=timezone.utc)
            self.app.tick()
            after = ImageTk.getimage(face.photo).convert("RGB")
            self.assertIsNotNone(ImageChops.difference(before, after).getbbox())

    def test_twelve_hour_clock_format_fits_on_home_and_clock_pages(self):
        self.app.time_format = "12"
        self.app.main.deiconify()
        self.app.main.geometry("800x560")
        with patch.object(main, "datetime", wraps=datetime) as clock:
            for page in ("Home", "Clock"):
                for instant in (
                    datetime(2026, 12, 31, 17, 15, 30, tzinfo=timezone.utc),
                    datetime(2024, 5, 29, 2, 59, 59, tzinfo=timezone.utc),
                    datetime(2024, 5, 29, 14, 59, 59, tzinfo=timezone.utc),
                ):
                    clock.now.return_value = instant
                    self.app.show_page(page)
                    self.app.main.update()
                    for label, _, zone in self.app.clock_displays:
                        local = instant.astimezone(zone)
                        time_text = local.strftime("%I:%M:%S %p").lstrip("0")
                        expected = time_text if page == "Clock" else local.strftime("%a %d %b\n") + time_text
                        self.assertEqual(label.cget("text"), expected)
                        text_font = font.Font(root=self.app.main, font=label.cget("font"))
                        if page == "Home":
                            self.assertEqual(text_font.actual("size"), 10)
                            self.assertLessEqual(
                                label.winfo_rootx() + label.winfo_width(),
                                label.master.winfo_rootx() + label.master.winfo_width(),
                            )
                            self.assertGreater(self.app.issue_tree.winfo_height(), 50)
                        for line in expected.splitlines():
                            self.assertLessEqual(text_font.measure(line), label.winfo_width() - 2)

    def test_clock_cards_wrap_to_the_window_width_and_fill_it(self):
        self.app.main.deiconify()
        self.app.show_page("Clock")
        for width in (800, 1200):
            with self.subTest(width=width):
                self.app.main.geometry(f"{width}x560")
                self.app.main.update()
                columns = max(1, self.app.clock_canvas.winfo_width() // main.CLOCK_CARD_WIDTH)
                self.assertGreater(columns, 1)
                frames = [card["frame"] for card in self.app.clock_cards]
                self.assertEqual(len({frame.winfo_rootx() for frame in frames}), min(columns, len(frames)))
                right = max(frame.winfo_rootx() + frame.winfo_width() for frame in frames[:columns])
                canvas_right = self.app.clock_canvas.winfo_rootx() + self.app.clock_canvas.winfo_width()
                self.assertLessEqual(canvas_right - right, 14)

    def test_clock_offset_descriptions_and_card_highlight(self):
        brisbane = datetime(2026, 12, 31, 22, 0, tzinfo=ZoneInfo("Australia/Brisbane"))
        cases = (
            ("Australia/Brisbane", "Your time zone"),
            ("Australia/Perth", "Today · -2h"),
            ("Asia/Kolkata", "Today · -4h 30m"),
            ("Pacific/Auckland", "Tomorrow · +3h"),
            ("America/Chicago", "Today · -16h"),
        )
        for zone, expected in cases:
            with self.subTest(zone=zone):
                self.assertEqual(
                    main.describe_clock_offset(brisbane.astimezone(ZoneInfo(zone)), brisbane), expected
                )
        self.app.clocks = [("Brisbane", "Australia/Brisbane"), ("Kolkata", "Asia/Kolkata")]
        self.app.main.deiconify()
        with patch.object(main, "datetime", wraps=datetime) as clock:
            clock.now.return_value = brisbane
            self.app.show_page("Clock")
            self.app.main.update()
        local, other = self.app.clock_cards
        self.assertEqual(
            local["frame"].cget("highlightbackground"), self.app.palette.foreground
        )
        self.assertNotEqual(other["frame"].cget("highlightbackground"), self.app.palette.foreground)
        self.assertEqual(local["day"], False)
        self.assertEqual(other["day"], True)
        self.assertEqual(local["face"].cget("background"), local["frame"].cget("background"))
        self.assertNotEqual(local["frame"].cget("background"), other["frame"].cget("background"))
        self.assertGreater(
            font.Font(root=self.app.main, font=local["name"].cget("font")).actual("size"),
            font.Font(root=self.app.main, font=local["time"].cget("font")).actual("size"),
        )

    def test_dragging_a_clock_card_reorders_clocks(self):
        self.app.main.deiconify()
        self.app.main.geometry("1100x560")
        self.app.show_page("Clock")
        self.app.main.update()
        original = self.app.clocks.copy()
        source = self.app.clock_cards[0]["frame"]
        target = self.app.clock_cards[2]["frame"]
        with patch.object(self.app, "save_clocks", return_value=True) as save:
            press = SimpleNamespace(x_root=source.winfo_rootx() + 5, y_root=source.winfo_rooty() + 5)
            drop = SimpleNamespace(x_root=target.winfo_rootx() + 5, y_root=target.winfo_rooty() + 5)
            self.app.start_clock_drag(0, press)
            self.app.drag_clock(drop)
            self.app.drop_clock(drop)
        expected = original.copy()
        expected.insert(2, expected.pop(0))
        self.assertEqual(save.call_args.args[0], expected)
        with patch.object(self.app, "save_clocks", return_value=True) as save:
            self.app.start_clock_drag(0, press)
            self.app.drag_clock(SimpleNamespace(x_root=press.x_root + 1, y_root=press.y_root))
            self.app.drop_clock(press)
        save.assert_not_called()

    def test_scrollbar_states_follow_the_selected_palette(self):
        self.app.main.deiconify()
        self.app.main.geometry("1100x560")
        self.app.show_page("Jira")
        self.app.main.update()
        scrollbars = [
            widget for widget in self.app.issue_tree.master.winfo_children()
            if isinstance(widget, main.ttk.Scrollbar)
        ]
        horizontal = next(bar for bar in scrollbars if str(bar.cget("orient")) == "horizontal")
        self.assertEqual(horizontal.get(), (0.0, 1.0))
        for mode, name in (("Dark", "Default"), ("Light", "Mango")):
            with self.subTest(mode=mode, palette=name):
                self.app.set_palette(name, mode)
                style = main.ttk.Style(self.app.main)
                palette = themes.PALETTES[name][mode]
                for orientation in ("Horizontal", "Vertical"):
                    style_name = f"{orientation}.TScrollbar"
                    self.assertEqual(style.lookup(style_name, "background", ("disabled",)), palette.button)
                    self.assertEqual(style.lookup(style_name, "background", ("active",)), palette.active)
                    self.assertEqual(style.lookup(style_name, "troughcolor"), palette.background)
                    self.assertEqual(style.lookup(style_name, "arrowcolor"), palette.foreground)
        self.app.issue_tree.column("summary", width=1400, stretch=False)
        self.app.main.update()
        self.assertLess(horizontal.get()[1], 1.0)

    def test_clock_management_persists_and_home_adapts(self):
        config_path = Path(self.directory.name) / "config.ini"
        self.app.main.deiconify()
        with patch.object(main, "CONFIG_PATH", config_path):
            self.app.show_page("Clock")
            for zone, nickname in (("Europe/London", ""), ("Asia/Tokyo", "My Tokyo 100%")):
                dialog = self.open_clock_dialog()
                self.fill_clock_dialog(dialog, zone, nickname)
                self.click_clock_dialog_button(dialog, "Add clock")
                self.assertFalse(dialog.winfo_exists())
            self.assertEqual(self.app.clocks[-2:], [
                ("London", "Europe/London"), ("My Tokyo 100%", "Asia/Tokyo"),
            ])

            def invoke_action(index, text):
                if text == "Rename":
                    self.app.rename_clock(index)
                elif text == "Remove":
                    self.app.remove_clock(index)
                else:
                    self.app.move_clock(index, -1 if text == "Up" else 1)

            with patch.object(main.simpledialog, "askstring", return_value="  Tokyo 100%  "):
                invoke_action(6, "Rename")
            invoke_action(6, "Up")
            invoke_action(5, "Up")
            invoke_action(0, "Remove")
            expected = self.app.clocks.copy()
            self.assertEqual(expected[3], ("Tokyo 100%", "Asia/Tokyo"))

            self.app.show_page("Home")
            self.app.main.geometry("800x560")
            self.app.main.update()
            self.assertEqual(len(self.app.clock_displays), 5)
            for label, face, _ in self.app.clock_displays:
                location = face.master.winfo_children()[0]
                centers = [
                    widget.winfo_rootx() + widget.winfo_width() / 2
                    for widget in (location, face, label)
                ]
                self.assertLessEqual(max(centers) - min(centers), 1)
                self.assertLessEqual(
                    label.winfo_rootx() + label.winfo_width(),
                    self.app.main.winfo_rootx() + self.app.main.winfo_width(),
                )
                text_font = font.Font(root=self.app.main, font=label.cget("font"))
                self.assertLessEqual(text_font.measure(label.cget("text")), label.winfo_width() - 2)
            self.app.main.geometry("1200x560")
            self.app.main.update()
            self.assertEqual(len(self.app.clock_displays), len(expected))
            self.app.main.geometry("800x560")
            self.app.main.update()
            self.assertEqual(
                [zone.key for _, _, zone in self.app.clock_displays],
                [zone for _, zone in expected[:5]],
            )

            with patch.object(main.Tk, "mainloop"):
                reopened = main.PyJira()
            try:
                self.assertEqual(reopened.clocks, expected)
            finally:
                for job in reopened.main.tk.call("after", "info"):
                    reopened.main.after_cancel(job)
                reopened.main.destroy()

    def test_duplicate_clock_is_rejected_even_with_different_nickname(self):
        self.app.show_page("Clock")
        original = self.app.clocks.copy()
        recent = self.app.recent_timezones.copy()
        dialog = self.open_clock_dialog()
        self.fill_clock_dialog(dialog, "Australia/Perth", "Another Perth")
        with patch.object(main.messagebox, "showwarning") as warning, patch.object(
            self.app, "save_config"
        ) as save:
            self.click_clock_dialog_button(dialog, "Add clock")
        warning.assert_called_once_with(
            "Clock already exists", "A clock for Australia/Perth has already been added.", parent=dialog
        )
        save.assert_not_called()
        self.assertTrue(dialog.winfo_exists())
        self.assertEqual(self.app.clocks, original)
        self.assertEqual(self.app.recent_timezones, recent)
        dialog.destroy()

        with patch.object(main, "CONFIG_PATH", Path(self.directory.name) / "config.ini"):
            self.app.remove_clock(2)
            dialog = self.open_clock_dialog()
            self.fill_clock_dialog(dialog, "Australia/Perth", "Another Perth")
            self.click_clock_dialog_button(dialog, "Add clock")
        self.assertFalse(dialog.winfo_exists())
        self.assertEqual(self.app.clocks[-1], ("Another Perth", "Australia/Perth"))

    def test_invalid_clock_input_and_save_failure_do_not_change_clocks(self):
        self.app.show_page("Clock")
        original = self.app.clocks.copy()
        dialog = self.open_clock_dialog()
        self.fill_clock_dialog(dialog, "Not/A_Timezone", "A nickname")
        with patch.object(main.messagebox, "showwarning") as warning:
            self.click_clock_dialog_button(dialog, "Add clock")
            warning.assert_called_once_with(
                "Invalid time zone", "Select a valid IANA time zone.", parent=dialog
            )
        self.assertTrue(dialog.winfo_exists())
        self.fill_clock_dialog(dialog, "Europe/London", "A nickname")
        with patch.object(self.app, "save_config", side_effect=OSError("disk full")), patch.object(
            main.messagebox, "showerror"
        ) as error, self.assertLogs(level="ERROR"):
            self.click_clock_dialog_button(dialog, "Add clock")
            error.assert_called_once_with("Could not save clocks", "disk full", parent=dialog)
        self.assertTrue(dialog.winfo_exists())
        self.click_clock_dialog_button(dialog, "Cancel")
        with patch.object(main.simpledialog, "askstring", return_value="  "), patch.object(
            main.messagebox, "showwarning"
        ) as warning:
            self.app.rename_clock(0)
            warning.assert_called_once()
        self.assertEqual(self.app.clocks, original)
        self.assertFalse(self.app.config.has_option("General", "worldclocks"))

    def test_add_clock_button_is_in_the_header_and_dialog_can_be_cancelled(self):
        self.app.main.deiconify()
        self.app.show_page("Clock")
        self.app.main.update()
        rows = self.app.clock_canvas.winfo_children()[0]
        self.assertEqual(len(rows.winfo_children()), len(self.app.clocks))
        self.app.clock_canvas.yview_moveto(1)
        self.app.main.update()
        self.assertLessEqual(
            self.app.clock_cards[-1]["frame"].winfo_rooty() + self.app.clock_cards[-1]["frame"].winfo_height(),
            self.app.clock_canvas.winfo_rooty() + self.app.clock_canvas.winfo_height(),
        )
        original = self.app.clocks.copy()
        dialog = self.open_clock_dialog()
        self.app.main.update()
        main_center = (
            self.app.main.winfo_rootx() + self.app.main.winfo_width() / 2,
            self.app.main.winfo_rooty() + self.app.main.winfo_height() / 2,
        )
        dialog_center = (
            dialog.winfo_rootx() + dialog.winfo_width() / 2,
            dialog.winfo_rooty() + dialog.winfo_height() / 2,
        )
        self.assertLess(abs(main_center[0] - dialog_center[0]), 30)
        self.assertLess(abs(main_center[1] - dialog_center[1]), 30)
        self.fill_clock_dialog(dialog, "Europe/London", "London office")
        self.click_clock_dialog_button(dialog, "Cancel")
        self.assertFalse(dialog.winfo_exists())
        self.assertEqual(self.app.clocks, original)

    def test_removing_all_clocks_persists_an_empty_list(self):
        config_path = Path(self.directory.name) / "config.ini"
        with patch.object(main, "CONFIG_PATH", config_path):
            self.app.show_page("Clock")
            while self.app.clocks:
                self.app.remove_clock(0)
            dialog = self.open_clock_dialog()
            self.click_clock_dialog_button(dialog, "Cancel")
            self.app.show_page("Home")
            self.app.main.update()
            self.assertEqual(self.app.clock_displays, [])
            with patch.object(main.Tk, "mainloop"):
                reopened = main.PyJira()
            try:
                self.assertEqual(reopened.clocks, [])
            finally:
                for job in reopened.main.tk.call("after", "info"):
                    reopened.main.after_cancel(job)
                reopened.main.destroy()

    def test_long_clock_names_are_shortened_only_on_home(self):
        name = "Wide WWWW custom location for Tokyo"
        self.app.clocks = [(name, "Asia/Tokyo")]
        self.app.show_page("Home")
        self.app.main.deiconify()
        self.app.main.update()
        _, face, _ = self.app.clock_displays[0]
        location = face.master.winfo_children()[0]
        self.assertTrue(location.cget("text").endswith("…"))
        text_font = font.Font(root=self.app.main, font=location.cget("font"))
        self.assertLessEqual(
            text_font.measure(location.cget("text")), location.winfo_width() - 2
        )
        self.app.show_page("Clock")
        self.assertEqual(self.app.clock_displays[0][1].master.winfo_children()[0].cget("text"), name)

    def test_invalid_saved_clocks_warn_without_overwriting_settings(self):
        config_path = Path(self.directory.name) / "invalid.ini"
        invalid_config = "[General]\nworldclocks = invalid\n"
        config_path.write_text(invalid_config, encoding="utf-8")
        with patch.object(main, "CONFIG_PATH", config_path), patch.object(
            main.Tk, "mainloop"
        ), patch.object(main.messagebox, "showwarning") as warning, self.assertLogs(level="WARNING"):
            reopened = main.PyJira()
        try:
            warning.assert_called_once()
            self.assertEqual(reopened.clocks, list(main.WORLD_CLOCKS))
            self.assertEqual(config_path.read_text(encoding="utf-8"), invalid_config)
        finally:
            for job in reopened.main.tk.call("after", "info"):
                reopened.main.after_cancel(job)
            reopened.main.destroy()

    def test_successful_worklog_requires_clear_before_restart(self):
        clock = [0.0]
        self.app.stopwatch = Stopwatch(monotonic=lambda: clock[0])
        self.app.stopwatch.start()
        clock[0] = 12.0
        self.app.stopwatch.pause()
        with patch.object(main.messagebox, "showinfo"), patch.object(
            self.app, "_after_issue_action"
        ):
            self.app.on_worklog_success("TEST-1", None)
            self.assertEqual(self.app.stopwatch.elapsed_seconds, 12)
            self.app.start_timer()
            self.assertFalse(self.app.stopwatch.running)
            self.app.clear_timer()
            self.app.start_timer()
            self.assertTrue(self.app.stopwatch.running)

    def test_failed_worklog_preserves_time_and_allows_resume(self):
        clock = [0.0]
        self.app.stopwatch = Stopwatch(monotonic=lambda: clock[0])
        self.app.stopwatch.start()
        clock[0] = 12.0
        self.app.stopwatch.pause()
        self.app.worklog_pending = True
        with patch.object(main.messagebox, "showerror"):
            self.app.on_worklog_error(RuntimeError("request failed"))
        self.assertEqual(self.app.stopwatch.elapsed_seconds, 12)
        self.app.start_timer()
        self.assertTrue(self.app.stopwatch.running)

    def test_canceling_worklog_pauses_and_allows_resume(self):
        self.app.on_issues_loaded(("User", [{
            "key": "TEST-1",
            "fields": {"status": {"statusCategory": {"key": "indeterminate"}}},
        }]))
        self.app.issue_tree.selection_set("TEST-1")
        self.app.on_issue_selected()
        clock = [0.0]
        self.app.stopwatch = Stopwatch(
            monotonic=lambda: clock[0],
            now=lambda: datetime(2026, 1, 1, tzinfo=timezone.utc),
        )
        self.app.stopwatch.start()
        clock[0] = 60.0
        with patch.object(self.app, "confirm_action", return_value=False), patch.object(
            self.app, "run_async"
        ) as run:
            self.app.open_worklog()
            dialog = next(
                child for child in self.app.main.winfo_children()
                if isinstance(child, main.Toplevel)
            )
            button_frame = next(
                child for child in dialog.winfo_children()
                if any(
                    child_widget.winfo_class() == "TButton"
                    and child_widget.cget("text") == "Log time"
                    for child_widget in child.winfo_children()
                )
            )
            next(
                child for child in button_frame.winfo_children()
                if child.cget("text") == "Log time"
            ).invoke()
            run.assert_not_called()
        self.assertFalse(self.app.stopwatch.running)
        self.assertEqual(self.app.stopwatch.elapsed_seconds, 60)
        self.app.start_timer()
        self.assertTrue(self.app.stopwatch.running)


if __name__ == "__main__":
    unittest.main()
