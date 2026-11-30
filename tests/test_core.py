import unittest
import tempfile
import threading
import logging
import wave
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, call, patch

from PIL import Image

import avatars
import credentials
import issue_detail_fields
import main
import notifications
from jira import Jira, JiraAuthorizationCancelled, JiraError
from stopwatch import Stopwatch, format_duration, format_work_duration


class StopwatchTests(unittest.TestCase):
    def test_accumulates_elapsed_time_across_pause_and_resume(self):
        clock = [10.0]
        start_time = datetime(2026, 1, 1, tzinfo=timezone.utc)
        watch = Stopwatch(monotonic=lambda: clock[0], now=lambda: start_time)

        watch.start()
        clock[0] = 15.9
        watch.pause()
        self.assertEqual(watch.elapsed_seconds, 5)
        self.assertEqual(watch.work_started_at, start_time)

        clock[0] = 30.0
        watch.start()
        clock[0] = 32.2
        self.assertEqual(watch.elapsed_seconds, 8)

        watch.reset()
        self.assertEqual(watch.elapsed_seconds, 0)
        self.assertIsNone(watch.work_started_at)

    def test_duration_formatting(self):
        self.assertEqual(format_duration(3661), "01:01:01")
        self.assertEqual(format_work_duration(3661), "1 hour 1 minute 1 second")
        self.assertEqual(format_work_duration(0), "0 seconds")


class ImprovementTests(unittest.TestCase):
    def test_sound_validation_accepts_wav_and_rejects_empty_or_invalid_files(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sound.wav"
            with wave.open(str(path), "wb") as sound:
                sound.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
                sound.writeframes(b"\x00\x00")
            notifications.validate_sound_file(str(path))
            with self.assertRaises(ValueError):
                notifications.validate_sound_file(str(Path(directory) / "missing.wav"))
            with self.assertRaises(ValueError):
                notifications.validate_sound_file(str(path.with_suffix(".mp3")))

    def test_file_logging_omits_variable_details_and_rotates(self):
        root = logging.getLogger()
        original_level = root.level
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "pyjira.log"
            try:
                main.configure_logging(path, True)
                handler = next(item for item in root.handlers if item.get_name() == "pyjira-file")
                handler.maxBytes = 200
                logging.warning("Failed to save: %s", "sensitive-value")
                handler.flush()
                self.assertIn("[details omitted]", path.read_text(encoding="utf-8"))
                self.assertNotIn("sensitive-value", path.read_text(encoding="utf-8"))
                for _ in range(10):
                    logging.debug("Routine diagnostic event")
                handler.flush()
                content = "".join(file.read_text(encoding="utf-8") for file in Path(directory).glob("pyjira.log*"))
                self.assertNotIn("sensitive-value", content)
                self.assertTrue(path.with_name("pyjira.log.1").exists())
            finally:
                root.removeHandler(handler)
                handler.close()
                root.setLevel(original_level)


class CredentialStoreTests(unittest.TestCase):
    def test_manifest_rejects_duplicate_fields(self):
        with patch.object(credentials, "select_backend", return_value=Mock()):
            store = credentials.CredentialStore(Path("test-config.ini"))
        raw = '{"clientsecret":1,"clientsecret":0,"accesstoken":0,"refreshtoken":0,"apitoken":0}'
        with patch.object(store, "_get", return_value=raw), self.assertRaises(
            credentials.CredentialStoreError
        ):
            store.load("a" * 32)

    def test_long_credentials_round_trip_and_are_deleted(self):
        stored = {}
        backend = Mock()
        backend.get_password.side_effect = lambda service, user: stored.get((service, user))
        backend.set_password.side_effect = lambda service, user, value: stored.__setitem__((service, user), value)
        backend.delete_password.side_effect = lambda service, user: stored.pop((service, user))
        with patch.object(credentials, "select_backend", return_value=backend):
            store = credentials.CredentialStore(Path("test-config.ini"))
        values = {field: "" for field in credentials.SECRET_FIELDS}
        values["accesstoken"] = "x" * 2501
        values["apitoken"] = "test-token"
        reference = "a" * 32
        store.save(reference, values)
        self.assertEqual(store.load(reference), values)
        store.delete(reference)
        self.assertEqual(stored, {})

    def test_partial_credential_write_is_removed_on_failure(self):
        stored = {}
        backend = Mock()
        backend.get_password.side_effect = lambda service, user: stored.get((service, user))
        backend.delete_password.side_effect = lambda service, user: stored.pop((service, user), None)

        def set_value(service, user, value):
            if stored:
                stored[(service, user)] = value
                raise credentials.KeyringError("store unavailable")
            stored[(service, user)] = value

        backend.set_password.side_effect = set_value
        with patch.object(credentials, "select_backend", return_value=backend):
            store = credentials.CredentialStore(Path("test-config.ini"))
        values = {field: "" for field in credentials.SECRET_FIELDS}
        values["accesstoken"] = "x" * 501
        with self.assertRaises(credentials.CredentialStoreError):
            store.save("b" * 32, values)
        self.assertEqual(stored, {})


class JiraTests(unittest.TestCase):
    @staticmethod
    def callback_server(path="/"):
        server = Mock()
        server.__enter__ = Mock(return_value=server)
        server.__exit__ = Mock(return_value=False)

        def create_server(address, handler_type):
            del address

            def receive_callback():
                handler = object.__new__(handler_type)
                handler.path = path + "?state=test-state&code=test-code"
                handler.send_response = Mock()
                handler.send_header = Mock()
                handler.end_headers = Mock()
                handler.wfile = BytesIO()
                handler.do_GET()

            server.handle_request.side_effect = receive_callback
            return server

        return create_server

    def test_oauth_rejects_ambiguous_callback_urls_before_opening_browser(self):
        urls = (
            "http://name:password@localhost:3000/callback",
            "http://localhost:3000/callback?test=1",
            "http://localhost:3000/callback#fragment",
            "http://localhost:0/callback",
            "http://localhost:invalid/callback",
        )
        for url in urls:
            with self.subTest(url=url), patch(
                "jira.HTTPServer", side_effect=AssertionError("Unexpected callback server")
            ) as server, patch(
                "jira.webbrowser.open"
            ) as browser:
                jira = Jira({"clientid": "test-client", "clientsecret": "test-secret", "redirecturi": url})
                with self.assertRaises(JiraError):
                    jira.authorize()
                server.assert_not_called()
                browser.assert_not_called()

    def test_oauth_allows_a_loopback_callback_path(self):
        url = "http://127.0.0.1:3000/callback"
        jira = Jira({"clientid": "test-client", "clientsecret": "test-secret", "redirecturi": url})
        with patch("jira.HTTPServer", side_effect=self.callback_server("/callback")), patch(
            "jira.token_urlsafe", return_value="test-state"
        ), patch("jira.webbrowser.open"), patch.object(
            jira, "_post_json", return_value={"access_token": "access"}
        ) as exchange, patch.object(jira, "_save_tokens"), patch.object(
            jira, "get_accessible_resources", return_value=[]
        ):
            self.assertEqual(jira.authorize(), [])
        self.assertEqual(exchange.call_args.args[1]["redirect_uri"], url)

    def test_oauth_rejects_wrong_callback_path_or_state(self):
        for callback in ("/other?state=test-state&code=test-code", "/?state=wrong&code=test-code"):
            cancelled = threading.Event()
            server = Mock()
            server.__enter__ = Mock(return_value=server)
            server.__exit__ = Mock(return_value=False)
            errors = Mock()

            def create_server(address, handler_type):
                del address

                def receive_callback():
                    handler = object.__new__(handler_type)
                    handler.path = callback
                    handler.send_error = errors
                    handler.do_GET()
                    cancelled.set()

                server.handle_request.side_effect = receive_callback
                return server

            jira = Jira({"clientid": "test-client", "clientsecret": "test-secret"})
            with self.subTest(callback=callback), patch(
                "jira.HTTPServer", side_effect=create_server
            ), patch("jira.token_urlsafe", return_value="test-state"), patch(
                "jira.webbrowser.open"
            ), patch.object(jira, "_post_json") as exchange:
                with self.assertRaises(JiraAuthorizationCancelled):
                    jira.authorize(cancelled)
            errors.assert_called_once_with(400, "Invalid authorization callback.")
            exchange.assert_not_called()

    def test_oauth_authorization_can_be_cancelled_while_waiting_for_callback(self):
        jira = Jira({"clientid": "test-client", "clientsecret": "test-secret"})
        cancelled = threading.Event()
        server = Mock()
        server.__enter__ = Mock(return_value=server)
        server.__exit__ = Mock(return_value=False)
        server.handle_request.side_effect = cancelled.set
        with patch("jira.HTTPServer", return_value=server), patch(
            "jira.webbrowser.open"
        ), patch.object(jira, "_post_json") as post:
            with self.assertRaises(JiraAuthorizationCancelled):
                jira.authorize(cancelled)
        server.handle_request.assert_called_once()
        post.assert_not_called()

    def test_oauth_invalid_secret_reports_error_after_callback(self):
        jira = Jira({"clientid": "test-client", "clientsecret": "invalid"})
        response = Mock(status_code=401, ok=False, reason="Unauthorized")
        response.json.return_value = {"error": "invalid_client"}
        jira.session.request = Mock(return_value=response)
        with patch("jira.HTTPServer", side_effect=self.callback_server()), patch(
            "jira.token_urlsafe", return_value="test-state"
        ), patch("jira.webbrowser.open"):
            with self.assertRaisesRegex(JiraError, "HTTP 401"):
                jira.authorize()

    def test_cancellation_during_token_exchange_saves_received_tokens(self):
        jira = Jira({"clientid": "test-client", "clientsecret": "test-secret"})
        cancelled = threading.Event()
        tokens = {"access_token": "access", "refresh_token": "refresh"}

        def exchange(*args):
            cancelled.set()
            return tokens

        with patch("jira.HTTPServer", side_effect=self.callback_server()), patch(
            "jira.token_urlsafe", return_value="test-state"
        ), patch("jira.webbrowser.open"), patch.object(
            jira, "_post_json", side_effect=exchange
        ), patch.object(jira, "_save_tokens") as save, patch.object(
            jira, "get_accessible_resources"
        ) as resources:
            with self.assertRaises(JiraAuthorizationCancelled):
                jira.authorize(cancelled)
        save.assert_called_once_with(tokens)
        resources.assert_not_called()

    def test_user_avatar_download_is_anonymous_and_does_not_follow_redirects(self):
        image = BytesIO()
        Image.new("RGB", (96, 96), "red").save(image, format="PNG")
        response = Mock(status_code=200, headers={})
        response.iter_content.return_value = [image.getvalue()]
        session = Mock()
        session.__enter__ = Mock(return_value=session)
        session.__exit__ = Mock(return_value=False)
        session.get.return_value.__enter__ = Mock(return_value=response)
        session.get.return_value.__exit__ = Mock(return_value=False)
        url = "https://avatar-management--avatars.us-west-2.prod.public.atl-paas.net/initials/AB.png"
        with patch("jira.requests.Session", return_value=session):
            result = Jira({}).get_user_avatar({"avatarUrls": {"48x48": url}})
        self.assertIsNotNone(result)
        with Image.open(BytesIO(result)) as decoded:
            self.assertEqual(decoded.size, (48, 48))
        self.assertFalse(session.trust_env)
        session.get.assert_called_once_with(url, timeout=5, allow_redirects=False, stream=True)
        response.status_code = 302
        with patch("jira.requests.Session", return_value=session):
            with self.assertRaisesRegex(JiraError, "HTTP 302"):
                Jira({}).get_user_avatar({"avatarUrls": {"48x48": url}})

    def test_user_avatar_rejects_untrusted_urls_and_oversized_content(self):
        jira = Jira({})
        for url in (
            "https://evil.example/avatar.png",
            "https://avatar-management--avatars.us-west-2.prod.public.atl-paas.net.evil.example/a",
            "https://avatar-management--avatars.us-west-2.prod.public.atl-paas.net:bad/a",
            "https://secure.gravatar.com.evil.example/avatar/" + "a" * 32,
            "https://secure.gravatar.com/other/" + "a" * 32,
            "https://secure.gravatar.com/avatar/not-a-hash",
        ):
            with self.subTest(url=url), self.assertRaises(JiraError):
                jira.get_user_avatar({"avatarUrls": {"48x48": url}})
        with self.assertRaisesRegex(ValueError, "too large"):
            avatars.prepare_avatar(b"x" * (avatars.MAX_AVATAR_BYTES + 1))

    def test_jira_user_avatar_accepts_gravatar_hash_urls_anonymously(self):
        image = BytesIO()
        Image.new("RGB", (48, 48), "red").save(image, format="PNG")
        response = Mock(status_code=200)
        response.iter_content.return_value = [image.getvalue()]
        session = Mock()
        session.__enter__ = Mock(return_value=session)
        session.__exit__ = Mock(return_value=False)
        session.get.return_value.__enter__ = Mock(return_value=response)
        session.get.return_value.__exit__ = Mock(return_value=False)
        for length in (32, 64):
            url = "https://secure.gravatar.com/avatar/" + "a" * length + "?s=48"
            with self.subTest(length=length), patch("jira.requests.Session", return_value=session):
                result = Jira({}).get_user_avatar({"avatarUrls": {"48x48": url}})
                self.assertIsNotNone(result)
                session.get.assert_called_with(url, timeout=5, allow_redirects=False, stream=True)
                self.assertFalse(session.trust_env)

    def test_rejected_avatar_diagnostic_omits_credentials_and_query(self):
        url = "https://name:password@other.example/avatar/image?token=secret#fragment"
        with self.assertRaises(JiraError) as error:
            Jira({}).get_user_avatar({"avatarUrls": {"48x48": url}})
        message = str(error.exception)
        self.assertIn("host='other.example'", message)
        self.assertIn("path='/avatar/image'", message)
        for secret in ("name", "password", "token=secret", "#fragment"):
            self.assertNotIn(secret, message)

    def test_avatar_redirect_diagnostic_omits_credentials_and_query(self):
        response = Mock(
            status_code=302,
            headers={"Location": "https://name:password@other.example/avatar?token=secret#fragment"},
        )
        session = Mock()
        session.__enter__ = Mock(return_value=session)
        session.__exit__ = Mock(return_value=False)
        session.get.return_value.__enter__ = Mock(return_value=response)
        session.get.return_value.__exit__ = Mock(return_value=False)
        url = "https://secure.gravatar.com/avatar/" + "a" * 32
        with patch("jira.requests.Session", return_value=session), self.assertRaises(JiraError) as error:
            Jira({}).get_user_avatar({"avatarUrls": {"48x48": url}})
        message = str(error.exception)
        self.assertIn("host='other.example'", message)
        self.assertIn("path='/avatar'", message)
        for secret in ("name", "password", "token=secret", "#fragment"):
            self.assertNotIn(secret, message)

    def test_gravatar_redirect_to_atlassian_image_proxy(self):
        image = BytesIO()
        Image.new("RGB", (48, 48), "red").save(image, format="PNG")
        proxy_url = (
            "https://i0.wp.com/avatar-management--avatars.us-west-2.prod.public.atl-paas.net"
            "/initials/AA-0.png?ssl=1"
        )
        redirect = Mock(status_code=302, headers={"Location": proxy_url})
        success = Mock(status_code=200, headers={})
        success.iter_content.return_value = [image.getvalue()]
        responses = []
        for response in (redirect, success):
            context = Mock()
            context.__enter__ = Mock(return_value=response)
            context.__exit__ = Mock(return_value=False)
            responses.append(context)
        session = Mock()
        session.__enter__ = Mock(return_value=session)
        session.__exit__ = Mock(return_value=False)
        session.get.side_effect = responses
        url = "https://secure.gravatar.com/avatar/" + "a" * 32
        with patch("jira.requests.Session", return_value=session):
            result = Jira({}).get_user_avatar({"avatarUrls": {"48x48": url}})
        self.assertIsNotNone(result)
        self.assertEqual(
            session.get.call_args_list,
            [call(url, timeout=5, allow_redirects=False, stream=True),
             call(proxy_url, timeout=5, allow_redirects=False, stream=True)],
        )
        self.assertFalse(session.trust_env)

    def test_gravatar_redirect_rejects_untrusted_proxy_targets(self):
        source = "https://secure.gravatar.com/avatar/" + "a" * 32
        targets = (
            "https://evil.example/avatar.png",
            "https://i0.wp.com/evil.example/image.png?ssl=1",
            "https://i0.wp.com/avatar-management--avatars.us-west-2.prod.public.atl-paas.net.evil.example/a?ssl=1",
            "https://i0.wp.com/avatar-management--avatars.us-west-2.prod.public.atl-paas.net/%2e%2e/evil.example/a?ssl=1",
            "https://i0.wp.com/avatar-management--avatars.us-west-2.prod.public.atl-paas.net/a?url=https://evil.example",
            "http://i0.wp.com/avatar-management--avatars.us-west-2.prod.public.atl-paas.net/a?ssl=1",
        )
        for target in targets:
            response = Mock(status_code=302, headers={"Location": target})
            session = Mock()
            session.__enter__ = Mock(return_value=session)
            session.__exit__ = Mock(return_value=False)
            session.get.return_value.__enter__ = Mock(return_value=response)
            session.get.return_value.__exit__ = Mock(return_value=False)
            with self.subTest(target=target), patch("jira.requests.Session", return_value=session):
                with self.assertRaises(JiraError):
                    Jira({}).get_user_avatar({"avatarUrls": {"48x48": source}})
                self.assertEqual(session.get.call_count, 1)

    def test_gravatar_proxy_does_not_follow_a_second_redirect(self):
        proxy = (
            "https://i0.wp.com/avatar-management--avatars.us-west-2.prod.public.atl-paas.net"
            "/initials/AA-0.png?ssl=1"
        )
        contexts = []
        for location in (proxy, proxy):
            context = Mock()
            context.__enter__ = Mock(return_value=Mock(status_code=302, headers={"Location": location}))
            context.__exit__ = Mock(return_value=False)
            contexts.append(context)
        session = Mock()
        session.__enter__ = Mock(return_value=session)
        session.__exit__ = Mock(return_value=False)
        session.get.side_effect = contexts
        url = "https://secure.gravatar.com/avatar/" + "a" * 32
        with patch("jira.requests.Session", return_value=session), self.assertRaises(JiraError):
            Jira({}).get_user_avatar({"avatarUrls": {"48x48": url}})
        self.assertEqual(session.get.call_count, 2)

    def test_macos_account_picture_prefers_embedded_photo(self):
        image = BytesIO()
        Image.new("RGB", (20, 20), "blue").save(image, format="PNG")
        result = Mock(returncode=0, stdout="JPEGPhoto:\n " + image.getvalue().hex())
        with patch("avatars.getpass.getuser", return_value="user"), patch(
            "avatars.subprocess.run", return_value=result
        ):
            content = avatars.system_avatar("darwin")
        self.assertIsNotNone(content)
        with Image.open(BytesIO(content)) as decoded:
            self.assertEqual(decoded.getpixel((0, 0)), (0, 0, 255, 255))

    def test_linux_account_picture_uses_face_when_no_accounts_service_icon(self):
        with tempfile.TemporaryDirectory() as directory:
            Image.new("RGB", (20, 20), "green").save(Path(directory) / ".face", format="PNG")
            with patch("avatars.Path.home", return_value=Path(directory)), patch(
                "avatars.configparser.ConfigParser.read"
            ), patch("avatars.getpass.getuser", return_value="user"):
                content = avatars.system_avatar("linux")
        self.assertIsNotNone(content)
        with Image.open(BytesIO(content)) as decoded:
            self.assertEqual(decoded.getpixel((0, 0)), (0, 128, 0, 255))

    def test_issue_details_and_custom_field_requests_validate_responses(self):
        jira = Jira({})
        response = Mock()
        response.json.return_value = {"key": "TEST-1", "fields": {"customfield_10": "value"}}
        with patch.object(jira, "_jira_request", return_value=response) as request:
            self.assertEqual(jira.get_issue_details("TEST-1", ["summary", "customfield_10"]), response.json())
        request.assert_called_once_with("GET", "/issue/TEST-1", params={"fields": "summary,customfield_10"})
        response.json.return_value = {"key": "OTHER", "fields": {}}
        with patch.object(jira, "_jira_request", return_value=response), self.assertRaises(JiraError):
            jira.get_issue_details("TEST-1", ["summary"])
        response.json.return_value = [
            {"id": "summary", "name": "Summary", "custom": False},
            {"id": "customfield_10", "name": "Team", "custom": True},
        ]
        with patch.object(jira, "_jira_request", return_value=response):
            self.assertEqual(jira.get_custom_fields(), [{"id": "customfield_10", "name": "Team"}])
        response.json.return_value = [{"id": "customfield_10", "custom": True}]
        with patch.object(jira, "_jira_request", return_value=response), self.assertRaises(JiraError):
            jira.get_custom_fields()

    def test_issue_field_formatting_and_config_validation(self):
        self.assertEqual(issue_detail_fields.format_field_value({"value": "A", "child": {"value": "B"}}), "A / B")
        self.assertEqual(issue_detail_fields.format_field_value(["A", "B"]), "A, B")
        self.assertEqual(issue_detail_fields.format_field_value(None), "Not set")
        self.assertEqual(issue_detail_fields.format_field_value({"unexpected": "value"}), '{\n  "unexpected": "value"\n}')
        self.assertEqual(issue_detail_fields.format_field_value({
            "type": "doc", "content": [
                {"type": "paragraph", "content": [{"type": "text", "text": "First"}]},
                {"type": "paragraph", "content": [{"type": "mention", "attrs": {"text": "@User"}}]},
            ]
        }), "First\n@User")
        duplicate = {"version": 1, "custom_fields": [
            {"id": "customfield_1", "name": "A"}, {"id": "customfield_1", "name": "B"}
        ]}
        with self.assertRaises(ValueError):
            issue_detail_fields.parse_field_config(duplicate)

    def test_issue_type_fields_validate_and_default(self):
        types = {"version": 2, "issue_types": [
            {"id": "1", "name": "Task", "standard_fields": ["summary", "key"],
             "custom_fields": [{"id": "customfield_10", "name": "Team"}]},
            {"id": "2", "name": "Bug", "standard_fields": [], "custom_fields": []},
        ]}
        parsed = issue_detail_fields.parse_type_config(types)
        self.assertEqual(issue_detail_fields.type_config(parsed), types)
        standard, custom = issue_detail_fields.fields_for_type(parsed, "1")
        self.assertEqual(standard, {"summary", "key"})
        self.assertEqual(custom[0]["id"], "customfield_10")
        self.assertEqual(issue_detail_fields.fields_for_type(parsed, "2"), (set(), []))
        default, extra = issue_detail_fields.fields_for_type(parsed, "unknown")
        self.assertEqual(default, {field_id for field_id, _ in issue_detail_fields.DETAIL_FIELDS})
        self.assertEqual(extra, [])
        for invalid in (
            {"version": 1, "custom_fields": []},
            {"version": 2, "issue_types": [types["issue_types"][0], types["issue_types"][0]]},
            {"version": 2, "issue_types": [{"id": "1", "name": "Task", "standard_fields": ["bad"],
                                           "custom_fields": []}]},
            {"version": 2, "issue_types": [{"id": "1", "name": "Task", "standard_fields": ["summary", "summary"],
                                           "custom_fields": []}]},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                issue_detail_fields.parse_type_config(invalid)

    def test_issue_type_discovery_validates_results(self):
        jira = Jira({})
        response = Mock()
        response.json.return_value = [{"id": "1", "name": "Task"}, {"id": "2", "name": "Bug"}]
        with patch.object(jira, "_jira_request", return_value=response) as request:
            self.assertEqual(jira.get_issue_types(), response.json())
        request.assert_called_once_with("GET", "/issuetype")
        response.json.return_value = [{"id": "1", "name": "Task"}, {"id": "1", "name": "Bug"}]
        with patch.object(jira, "_jira_request", return_value=response), self.assertRaises(JiraError):
            jira.get_issue_types()

    def test_assigned_search_includes_all_statuses_and_types_across_pages(self):
        jira = Jira({})
        first = Mock()
        first.json.return_value = {
            "issues": [{"key": "TEST-1"}],
            "nextPageToken": "next",
        }
        second = Mock()
        second.json.return_value = {
            "issues": [{"key": "TEST-2"}],
            "isLast": True,
        }

        with unittest.mock.patch.object(
            jira, "_jira_request", side_effect=[first, second]
        ) as request:
            issues = jira.get_assigned_issues()

        self.assertEqual([issue["key"] for issue in issues], ["TEST-1", "TEST-2"])
        self.assertEqual(
            request.call_args_list,
            [
                call(
                    "GET",
                    "/search/jql",
                    params={
                        "jql": Jira.ASSIGNED_JQL,
                        "maxResults": 100,
                        "fields": Jira.ISSUE_FIELDS,
                    },
                ),
                call(
                    "GET",
                    "/search/jql",
                    params={
                        "jql": Jira.ASSIGNED_JQL,
                        "maxResults": 100,
                        "fields": Jira.ISSUE_FIELDS,
                        "nextPageToken": "next",
                    },
                ),
            ],
        )

    def test_assigned_search_reports_malformed_responses(self):
        jira = Jira({})
        for data in (
            [],
            {"issues": "not a list"},
            {"issues": [None]},
            {"issues": [{"key": "TEST-1", "fields": None}]},
            {"issues": [], "nextPageToken": 123},
        ):
            response = Mock()
            response.json.return_value = data
            with self.subTest(data=data), patch.object(jira, "_jira_request", return_value=response):
                with self.assertRaisesRegex(JiraError, "invalid"):
                    jira.get_assigned_issues()

    def test_invalid_oauth_token_response_does_not_change_config(self):
        config = {"accesstoken": "old-token", "refreshtoken": "old-refresh"}
        jira = Jira(config)
        with self.assertRaisesRegex(JiraError, "token"):
            jira._save_tokens({"access_token": "new-token", "expires_in": "invalid"})
        self.assertEqual(config, {"accesstoken": "old-token", "refreshtoken": "old-refresh"})

    def test_oauth_token_save_failure_reports_recovery(self):
        config = {}
        jira = Jira(config, save_config=Mock(side_effect=OSError("disk full")))
        with self.assertRaisesRegex(JiraError, "Save settings to retry"):
            jira._save_tokens({"access_token": "new-token", "refresh_token": "new-refresh"})
        self.assertEqual(config["refreshtoken"], "new-refresh")

    def test_worklog_rejects_less_than_one_minute(self):
        jira = Jira({})
        with unittest.mock.patch.object(jira, "_jira_request") as request:
            for seconds in (0, 1, 59):
                with self.subTest(seconds=seconds), self.assertRaisesRegex(ValueError, "one minute"):
                    jira.log_work("TEST-1", seconds, "2026-01-01T00:00:00+00:00")
        request.assert_not_called()

    def test_manual_worklog_uses_jira_duration_without_assuming_site_settings(self):
        jira = Jira({})
        with patch.object(jira, "_jira_request") as request:
            jira.log_work("TEST-1", " 1w 2d 3h 30m ", "2026-01-01T10:00:00.000+0000", "note")
            payload = request.call_args.kwargs["json"]
            self.assertEqual(payload["timeSpent"], "1w 2d 3h 30m")
            self.assertNotIn("timeSpentSeconds", payload)
            self.assertEqual(payload["started"], "2026-01-01T10:00:00.000+0000")
            self.assertEqual(payload["comment"]["content"][0]["content"][0]["text"], "note")
            request.reset_mock()
            with self.assertRaises(ValueError):
                jira.log_work("TEST-1", "  ", "2026-01-01T10:00:00.000+0000")
            request.assert_not_called()

    def test_api_token_auth_uses_configured_site_and_basic_auth(self):
        jira = Jira(
            {
                "authstyle": Jira.API_TOKEN,
                "siteurl": "https://example.atlassian.net/",
                "email": "user@example.test",
                "apitoken": "test-token",
            }
        )
        response = Mock(ok=True, status_code=200)
        response.json.return_value = {"displayName": "User"}
        jira.session.request = Mock(return_value=response)

        jira.get_current_user()

        args, kwargs = jira.session.request.call_args
        self.assertEqual(args, ("GET", "https://example.atlassian.net/rest/api/3/myself"))
        self.assertEqual(kwargs["auth"], ("user@example.test", "test-token"))

    def test_jira_requests_reject_redirects_without_forwarding_credentials(self):
        jira = Jira({
            "authstyle": Jira.API_TOKEN,
            "siteurl": "https://example.atlassian.net",
            "email": "user@example.test",
            "apitoken": "test-token",
        })
        jira.session.request = Mock(return_value=Mock(status_code=307, ok=True))
        with self.assertRaisesRegex(JiraError, "HTTP 307"):
            jira.get_current_user()
        self.assertFalse(jira.session.request.call_args.kwargs["allow_redirects"])

    def test_api_token_rejects_site_urls_with_extra_components(self):
        for site in (
            "https://example.atlassian.net:444",
            "https://example.atlassian.net/path",
            "https://example.atlassian.net?target=evil",
            "https://example.atlassian.net#fragment",
        ):
            jira = Jira({
                "authstyle": Jira.API_TOKEN, "siteurl": site,
                "email": "user@example.test", "apitoken": "test-token",
            })
            with self.subTest(site=site), patch.object(jira, "_request") as request:
                with self.assertRaises(JiraError):
                    jira.get_current_user()
                request.assert_not_called()

    def test_oauth_auth_uses_selected_cloud_site(self):
        jira = Jira(
            {
                "authstyle": Jira.OAUTH,
                "cloudid": "test-cloud",
                "accesstoken": "test-access-token",
                "tokenexpiresat": "9999999999",
            }
        )
        response = Mock(ok=True, status_code=200)
        response.json.return_value = {"displayName": "User"}
        jira.session.request = Mock(return_value=response)

        jira.get_current_user()

        args, kwargs = jira.session.request.call_args
        self.assertEqual(
            args,
            (
                "GET",
                "https://api.atlassian.com/ex/jira/test-cloud/rest/api/3/myself",
            ),
        )
        self.assertEqual(
            kwargs["headers"]["Authorization"], "Bearer test-access-token"
        )

    def test_comment_and_worklog_use_jira_document_format(self):
        jira = Jira({})
        with unittest.mock.patch.object(jira, "_jira_request") as request:
            jira.add_comment("TEST-1", "A note")
            jira.log_work(
                "TEST-1",
                60,
                "2026-01-01T00:00:00+00:00",
                "A work description",
            )

        comment_payload = request.call_args_list[0].kwargs["json"]
        self.assertEqual(
            comment_payload["body"]["content"][0]["content"][0]["text"], "A note"
        )
        worklog_payload = request.call_args_list[1].kwargs["json"]
        self.assertEqual(worklog_payload["timeSpentSeconds"], 60)
        self.assertEqual(
            worklog_payload["comment"]["content"][0]["content"][0]["text"],
            "A work description",
        )

    def test_issue_type_icons_fetch_metadata_and_render_svg(self):
        jira = Jira({
            "authstyle": Jira.API_TOKEN,
            "siteurl": "https://example.atlassian.net",
        })
        types = Mock()
        types.json.return_value = [{
            "id": "123", "name": "Story",
            "iconUrl": "https://example.atlassian.net/images/icons/issuetypes/story.svg",
        }]
        svg = Mock(status_code=200, headers={"Content-Type": "image/svg+xml"})
        svg.content = b'<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32"><rect width="32" height="32" fill="red"/></svg>'
        svg.iter_content.return_value = [svg.content]
        with unittest.mock.patch.object(jira, "_jira_request", return_value=types) as metadata, \
             unittest.mock.patch.object(jira, "_request", return_value=svg) as request:
            icons, errors = jira.get_issue_type_icons({"123"})
        metadata.assert_called_once_with("GET", "/issuetype")
        self.assertEqual(errors, [])
        self.assertEqual(request.call_args.kwargs["allow_redirects"], False)
        self.assertNotIn("auth", request.call_args.kwargs)
        with Image.open(BytesIO(icons["123"])) as image:
            self.assertEqual(image.size, (16, 16))
            self.assertEqual(image.convert("RGB").getpixel((8, 8)), (255, 0, 0))

    def test_oauth_avatar_is_retrieved_using_authenticated_jira_api(self):
        jira = Jira({
            "authstyle": Jira.OAUTH,
            "cloudid": "cloud",
            "cloudresources": '[{"id": "cloud", "name": "Site", "url": "https://example.atlassian.net"}]',
        })
        data = BytesIO()
        Image.new("RGB", (32, 32), "blue").save(data, format="PNG")
        response = Mock(status_code=200, headers={"Content-Type": "image/png"}, content=data.getvalue())
        response.iter_content.return_value = [data.getvalue()]
        with unittest.mock.patch.object(jira, "_jira_request", return_value=response) as request:
            jira.get_issue_type_icon(
                "https://example.atlassian.net/secure/viewavatar?avatarId=42&avatarType=issuetype"
            )
        self.assertEqual(request.call_args.args, (
            "GET", "/universal_avatar/view/type/issuetype/avatar/42"
        ))
        self.assertFalse(request.call_args.kwargs["allow_redirects"])

    def test_issue_type_icon_download_is_limited_while_streaming(self):
        jira = Jira({"authstyle": Jira.API_TOKEN, "siteurl": "https://example.atlassian.net"})
        response = Mock(status_code=200, headers={"Content-Type": "image/png"})
        response.iter_content.return_value = [b"a" * 1_000_001, b"b" * 1_000_000]
        with patch.object(jira, "_request", return_value=response) as request:
            with self.assertRaisesRegex(JiraError, "too large"):
                jira.get_issue_type_icon("https://example.atlassian.net/images/icons/issuetypes/story.png")
        self.assertTrue(request.call_args.kwargs["stream"])
        response.close.assert_called_once()

    def test_icon_url_from_another_site_is_rejected(self):
        jira = Jira({"authstyle": Jira.API_TOKEN, "siteurl": "https://example.atlassian.net"})
        with unittest.mock.patch.object(jira, "_request") as request:
            with self.assertRaises(JiraError):
                jira.get_issue_type_icon("https://other.example/images/icons/issuetypes/story.svg")
        request.assert_not_called()

    def test_icon_redirect_is_reported_instead_of_followed(self):
        jira = Jira({"authstyle": Jira.API_TOKEN, "siteurl": "https://example.atlassian.net"})
        response = Mock(status_code=302)
        with unittest.mock.patch.object(jira, "_request", return_value=response) as request:
            with self.assertRaisesRegex(JiraError, "HTTP 302"):
                jira.get_issue_type_icon(
                    "https://example.atlassian.net/images/icons/issuetypes/story.svg"
                )
        self.assertFalse(request.call_args.kwargs["allow_redirects"])


if __name__ == "__main__":
    unittest.main()
