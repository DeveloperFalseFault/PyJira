from __future__ import annotations

import json
import re
import threading
import time
import webbrowser
from collections.abc import Callable, MutableMapping
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO
from secrets import compare_digest, token_urlsafe
from typing import Any, ContextManager
from urllib.parse import SplitResult, parse_qs, quote, urlencode, urlsplit

import requests
import resvg_py
from PIL import Image, UnidentifiedImageError

from avatars import MAX_AVATAR_BYTES, prepare_avatar


AVATAR_CDN_HOST = r"avatar-management--avatars\.[a-z0-9-]+\.prod\.public\.atl-paas\.net"


def is_atlassian_avatar_proxy(url: str) -> bool:
    try:
        target = urlsplit(url)
        port = target.port
    except ValueError:
        return False
    parts = target.path.split("/")
    return bool(
        target.scheme == "https"
        and target.username is None and target.password is None
        and port in (None, 443)
        and target.hostname in ("i0.wp.com", "i1.wp.com", "i2.wp.com")
        and not target.fragment
        and target.query in ("", "ssl=1")
        and len(parts) >= 3
        and re.fullmatch(AVATAR_CDN_HOST, parts[1])
        and all(re.fullmatch(r"[a-zA-Z0-9._~-]+", part) and part not in (".", "..") for part in parts[2:])
    )


class JiraError(RuntimeError):
    pass


class JiraAuthorizationCancelled(JiraError):
    pass


def validate_oauth_callback(url: str) -> tuple[SplitResult, int]:
    """Validate a local HTTP callback and return its parsed address and explicit port."""
    try:
        redirect = urlsplit(url)
        port = redirect.port
    except ValueError as error:
        raise JiraError("The OAuth callback URL is invalid.") from error
    if (
        redirect.scheme != "http"
        or redirect.hostname not in {"localhost", "127.0.0.1"}
        or port is None or port == 0
        or redirect.username is not None or redirect.password is not None
        or "?" in url or "#" in url
    ):
        raise JiraError(
            "The OAuth callback must be a localhost URL with an explicit port "
            "and no credentials, query, or fragment."
        )
    return redirect, port


def text_document(text: str) -> dict[str, Any]:
    return {
        "type": "doc",
        "version": 1,
        "content": [{"type": "paragraph", "content": [{"type": "text", "text": text}]}],
    }


class Jira:
    API_TOKEN = "API Token"
    OAUTH = "OL3"
    OAUTH_TOKEN_URL = "https://auth.atlassian.com/oauth/token"
    OAUTH_RESOURCES_URL = "https://api.atlassian.com/oauth/token/accessible-resources"
    ISSUE_FIELDS = "summary,status,assignee,issuetype,priority,project,updated"
    ASSIGNED_JQL = "assignee = currentUser() ORDER BY updated DESC"

    def __init__(
        self,
        config: MutableMapping[str, str],
        save_config: Callable[[], None] | None = None,
        config_lock: ContextManager[Any] | None = None,
    ) -> None:
        self.config = config
        self.save_config = save_config or (lambda: None)
        self.config_lock = config_lock if config_lock is not None else nullcontext()
        self.session = requests.Session()

    def authorize(self, cancel_event: threading.Event | None = None) -> list[dict[str, str]]:
        """Verify API-token credentials or complete a cancellable OAuth browser flow."""
        def check_cancelled() -> None:
            if cancel_event is not None and cancel_event.is_set():
                raise JiraAuthorizationCancelled("Jira connection cancelled.")

        check_cancelled()
        if self.config.get("authstyle", self.OAUTH) == self.API_TOKEN:
            self.get_current_user()
            return []

        client_id = self.config.get("clientid", "").strip()
        client_secret = self.config.get("clientsecret", "").strip()
        if not client_id or not client_secret:
            raise JiraError("Enter the OAuth client ID and client secret in Settings.")

        redirect_uri = self.config.get(
            "redirecturi", "http://localhost:3000"
        ).strip()
        redirect, port = validate_oauth_callback(redirect_uri)

        state = token_urlsafe(32)
        result: dict[str, str] = {}

        class CallbackHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                del format, args

            def do_GET(self) -> None:
                callback = urlsplit(self.path)
                params = parse_qs(callback.query)
                returned_state = params.get("state", [""])[0]
                if callback.path != (redirect.path or "/") or not compare_digest(
                    returned_state, state
                ):
                    self.send_error(400, "Invalid authorization callback.")
                    return

                if params.get("error"):
                    result["error"] = params["error"][0]
                    message = b"Authorization failed."
                elif params.get("code"):
                    result["code"] = params["code"][0]
                    message = b"Authorization received."
                else:
                    self.send_error(400, "Missing authorization code.")
                    return

                message += b" You can close this tab."
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(message)))
                self.end_headers()
                self.wfile.write(message)

        scopes = self.config.get(
            "scopes",
            "read:jira-work read:jira-user write:jira-work offline_access",
        ).split()
        if "offline_access" not in scopes:
            scopes.append("offline_access")
        query = urlencode(
            {
                "audience": "api.atlassian.com",
                "client_id": client_id,
                "scope": " ".join(scopes),
                "redirect_uri": redirect_uri,
                "state": state,
                "response_type": "code",
                "prompt": "consent",
            }
        )
        auth_url = f"https://auth.atlassian.com/authorize?{query}"

        try:
            with HTTPServer(("127.0.0.1", port), CallbackHandler) as server:
                server.timeout = 0.5
                check_cancelled()
                webbrowser.open(auth_url)
                deadline = time.monotonic() + 180
                while not result and time.monotonic() < deadline:
                    check_cancelled()
                    server.handle_request()
        except OSError as error:
            raise JiraError(
                f"Could not start the OAuth callback server: {error}"
            ) from error

        check_cancelled()
        if not result:
            raise JiraError("OAuth authorization timed out.")
        if "error" in result:
            raise JiraError(f"OAuth authorization failed: {result['error']}")

        token_data = self._post_json(
            self.OAUTH_TOKEN_URL,
            {
                "grant_type": "authorization_code",
                "client_id": client_id,
                "client_secret": client_secret,
                "code": result["code"],
                "redirect_uri": redirect_uri,
            },
        )
        self._save_tokens(token_data)
        check_cancelled()
        return self.get_accessible_resources()

    def get_accessible_resources(self) -> list[dict[str, str]]:
        token = self._get_access_token()
        response = self._request(
            "GET",
            self.OAUTH_RESOURCES_URL,
            headers={"Authorization": f"Bearer {token}"},
        )
        resources = response.json()
        if not isinstance(resources, list) or not resources:
            raise JiraError("No Jira sites are available to this Atlassian account.")
        return [
            {
                "id": item["id"],
                "name": item["name"],
                "url": item.get("url", ""),
            }
            for item in resources
            if isinstance(item, dict) and item.get("id") and item.get("name")
        ]

    def get_current_user(self) -> dict[str, Any]:
        response = self._jira_request("GET", "/myself")
        user = response.json()
        if not isinstance(user, dict):
            raise JiraError("Jira returned invalid current-user details.")
        return user

    def get_user_avatar(self, user: dict[str, Any]) -> bytes | None:
        """Fetch an allowed avatar anonymously, limiting redirects, time and image size."""
        urls = user.get("avatarUrls")
        if not isinstance(urls, dict) or not urls.get("48x48"):
            return None
        url = urls["48x48"]
        if not isinstance(url, str):
            raise JiraError("Invalid Jira user avatar URL.")
        try:
            parsed = urlsplit(url)
            port = parsed.port
        except ValueError as error:
            raise JiraError("Invalid Jira user avatar URL.") from error
        if (
            parsed.scheme != "https" or parsed.username or parsed.password
            or port not in (None, 443)
            or not parsed.hostname
            or not (
                re.fullmatch(
                    AVATAR_CDN_HOST, parsed.hostname,
                )
                or (
                    parsed.hostname == "secure.gravatar.com"
                    and re.fullmatch(r"/avatar/(?:[a-fA-F0-9]{32}|[a-fA-F0-9]{64})", parsed.path)
                )
            )
        ):
            raise JiraError(
                "Unsupported Jira user avatar URL "
                f"(scheme={parsed.scheme!r}, host={parsed.hostname!r}, "
                f"port={port!r}, path={parsed.path!r}; query and fragment omitted)."
            )
        try:
            with requests.Session() as session:
                session.trust_env = False
                request_url = url
                for attempt in range(2):
                    with session.get(request_url, timeout=5, allow_redirects=False, stream=True) as response:
                        if response.status_code == 200:
                            content = bytearray()
                            for chunk in response.iter_content(chunk_size=65536):
                                content.extend(chunk)
                                if len(content) > MAX_AVATAR_BYTES:
                                    raise JiraError("Jira user avatar is too large.")
                            break
                        detail = ""
                        if response.status_code in (301, 302, 303, 307, 308):
                            location = response.headers.get("Location")
                            if location:
                                if (
                                    attempt == 0 and parsed.hostname == "secure.gravatar.com"
                                    and is_atlassian_avatar_proxy(location)
                                ):
                                    request_url = location
                                    continue
                                try:
                                    target = urlsplit(location)
                                    detail = (
                                        f" (redirect scheme={target.scheme!r}, "
                                        f"host={target.hostname!r}, path={target.path!r}; "
                                        "query and fragment omitted)"
                                    )
                                except ValueError:
                                    detail = " (invalid redirect location)"
                        raise JiraError(f"Avatar request returned HTTP {response.status_code}{detail}.")
            return prepare_avatar(bytes(content))
        except requests.RequestException as error:
            raise JiraError(f"Jira user avatar request failed: {error}") from error
        except ValueError as error:
            raise JiraError(f"Invalid Jira user avatar: {error}") from error

    def get_assigned_issues(self) -> list[dict[str, Any]]:
        """Fetch every page of assigned issues and reject malformed pagination."""
        issues: list[dict[str, Any]] = []
        next_page_token: str | None = None
        seen_tokens: set[str] = set()

        while True:
            params: dict[str, Any] = {
                "jql": self.ASSIGNED_JQL,
                "maxResults": 100,
                "fields": self.ISSUE_FIELDS,
            }
            if next_page_token:
                if next_page_token in seen_tokens:
                    raise JiraError("Jira returned a repeated issue-page token.")
                seen_tokens.add(next_page_token)
                params["nextPageToken"] = next_page_token

            response = self._jira_request("GET", "/search/jql", params=params)
            data = response.json()
            if not isinstance(data, dict) or not isinstance(data.get("issues"), list):
                raise JiraError("Jira returned an invalid issue page.")
            page = data["issues"]
            if any(
                not isinstance(issue, dict)
                or not isinstance(issue.get("key"), str)
                or not issue["key"]
                or not isinstance(issue.get("fields", {}), dict)
                for issue in page
            ):
                raise JiraError("Jira returned invalid issue details.")
            token = data.get("nextPageToken")
            if token is not None and not isinstance(token, str):
                raise JiraError("Jira returned an invalid issue-page token.")
            issues.extend(page)
            next_page_token = token
            if not next_page_token:
                return issues

    def get_issue_types(self) -> list[dict[str, str]]:
        data = self._jira_request("GET", "/issuetype").json()
        if not isinstance(data, list):
            raise JiraError("Jira returned an invalid issue type list.")
        result: list[dict[str, str]] = []
        seen: set[str] = set()
        for item in data:
            if (
                not isinstance(item, dict) or not isinstance(item.get("id"), str)
                or not item["id"].strip() or not isinstance(item.get("name"), str)
                or not item["name"].strip() or item["id"] in seen
            ):
                raise JiraError("Jira returned an invalid issue type.")
            seen.add(item["id"])
            result.append({"id": item["id"], "name": item["name"].strip()})
        return result

    def get_issue_type_icons(
        self, type_ids: set[str]
    ) -> tuple[dict[str, bytes], list[str]]:
        response = self._jira_request("GET", "/issuetype")
        issue_types = response.json()
        if not isinstance(issue_types, list):
            raise JiraError("Jira returned an invalid issue type list.")
        icons: dict[str, bytes] = {}
        errors: list[str] = []
        for issue_type in issue_types:
            type_id = str(issue_type.get("id", ""))
            if type_id not in type_ids:
                continue
            icon_url = issue_type.get("iconUrl")
            if not icon_url:
                errors.append(f"{issue_type.get('name', type_id)}: no icon URL")
                continue
            try:
                icons[type_id] = self.get_issue_type_icon(icon_url)
            except (JiraError, ValueError, OSError) as error:
                errors.append(f"{issue_type.get('name', type_id)}: {error}")
        missing = type_ids - {str(item.get("id", "")) for item in issue_types}
        if missing:
            errors.append(f"Jira did not return issue types: {', '.join(sorted(missing))}")
        return icons, errors

    def get_issue_type_icon(self, icon_url: str) -> bytes:
        parsed = urlsplit(icon_url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise JiraError("Invalid issue type icon URL.")
        site_url = self.config.get("siteurl", "")
        if self.config.get("authstyle", self.OAUTH) != self.API_TOKEN:
            cloud_id = self.config.get("cloudid", "")
            site_url = next(
                (resource["url"] for resource in decode_resources(
                    self.config.get("cloudresources", "[]")
                ) if resource["id"] == cloud_id),
                "",
            )
        site = urlsplit(site_url)
        cloud_id = self.config.get("cloudid", "")
        api_prefix = f"/ex/jira/{cloud_id}"
        is_site = (
            site.scheme == "https"
            and bool(site.hostname)
            and parsed.netloc.lower() == site.netloc.lower()
        )
        is_api = (
            self.config.get("authstyle", self.OAUTH) == self.OAUTH
            and bool(cloud_id)
            and parsed.netloc.lower() == "api.atlassian.com"
            and parsed.path.startswith(api_prefix + "/")
        )
        if not is_site and not is_api:
            raise JiraError("Issue type icon URL does not belong to the selected Jira site.")
        path = parsed.path[len(api_prefix):] if is_api else parsed.path
        avatar_match = re.fullmatch(
            r"/rest/api/[23]/universal_avatar/view/type/issuetype/avatar/(\d+)",
            path,
        )
        avatar_id = avatar_match.group(1) if avatar_match else None
        if path == "/secure/viewavatar":
            params = parse_qs(parsed.query)
            if params.get("avatarType") == ["issuetype"]:
                candidate = params.get("avatarId", [""])[0]
                if candidate.isdigit():
                    avatar_id = candidate
        if avatar_id:
            response = self._jira_request(
                "GET",
                f"/universal_avatar/view/type/issuetype/avatar/{avatar_id}",
                params={"size": "xsmall"},
                headers={"Accept": "image/*"},
                allow_redirects=False,
                timeout=5, stream=True,
            )
        elif path.startswith("/images/icons/issuetypes/") and (is_site or is_api):
            headers = {"Accept": "image/*"}
            if is_api:
                headers["Authorization"] = f"Bearer {self._get_access_token()}"
            response = self._request(
                "GET", icon_url, headers=headers,
                allow_redirects=False, timeout=5, stream=True,
            )
        else:
            raise JiraError("Unsupported Jira issue type icon URL.")
        try:
            if response.status_code != 200:
                raise JiraError(f"Icon request returned HTTP {response.status_code}.")
            content = bytearray()
            for chunk in response.iter_content(chunk_size=65536):
                content.extend(chunk)
                if len(content) > MAX_AVATAR_BYTES:
                    raise JiraError("Issue type icon is too large.")
        except requests.RequestException as error:
            raise JiraError(f"Issue type icon request failed: {error}") from error
        finally:
            response.close()
        try:
            image_content = bytes(content)
            if "svg" in response.headers.get("Content-Type", "").lower() or image_content.lstrip().startswith(
                (b"<svg", b"<?xml")
            ):
                image_content = resvg_py.svg_to_bytes(
                    svg_string=image_content.decode("utf-8"), width=16, height=16
                )
            with Image.open(BytesIO(image_content)) as image:
                if image.width > 4096 or image.height > 4096:
                    raise JiraError("Issue type icon dimensions are too large.")
                image.thumbnail((16, 16))
                output = BytesIO()
                image.convert("RGBA").save(output, format="PNG")
                return output.getvalue()
        except (UnidentifiedImageError, Image.DecompressionBombError, UnicodeDecodeError, ValueError, OSError) as error:
            raise JiraError(f"Could not decode issue type icon: {error}") from error

    def get_issue_details(self, issue_key: str, fields: list[str]) -> dict[str, Any]:
        response = self._jira_request(
            "GET", f"/issue/{quote(issue_key, safe='')}", params={"fields": ",".join(fields)}
        )
        data = response.json()
        if not isinstance(data, dict) or data.get("key") != issue_key or not isinstance(data.get("fields"), dict):
            raise JiraError("Jira returned invalid issue details.")
        return data

    def get_custom_fields(self) -> list[dict[str, str]]:
        data = self._jira_request("GET", "/field").json()
        if not isinstance(data, list):
            raise JiraError("Jira returned an invalid field list.")
        fields = []
        for field in data:
            if not isinstance(field, dict):
                raise JiraError("Jira returned an invalid field list.")
            if not field.get("custom"):
                continue
            field_id, name = field.get("id"), field.get("name")
            if not isinstance(field_id, str) or not re.fullmatch(r"customfield_\d+", field_id) or not isinstance(name, str) or not name.strip():
                raise JiraError("Jira returned an invalid custom field.")
            fields.append({"id": field_id, "name": name.strip()})
        return fields

    def get_transitions(self, issue_key: str) -> list[dict[str, Any]]:
        response = self._jira_request(
            "GET",
            f"/issue/{issue_key}/transitions",
            params={"expand": "transitions.fields"},
        )
        return response.json().get("transitions", [])

    def transition_issue(
        self,
        issue_key: str,
        transition_id: str,
        fields: dict[str, Any] | None = None,
    ) -> None:
        payload: dict[str, Any] = {"transition": {"id": transition_id}}
        if fields:
            payload["fields"] = fields
        self._jira_request("POST", f"/issue/{issue_key}/transitions", json=payload)

    def add_comment(self, issue_key: str, comment: str) -> None:
        payload = {"body": text_document(comment)}
        self._jira_request("POST", f"/issue/{issue_key}/comment", json=payload)

    def log_work(
        self,
        issue_key: str,
        seconds: int | str,
        started: str,
        comment: str = "",
    ) -> None:
        if isinstance(seconds, str):
            duration = seconds.strip()
            if not duration:
                raise ValueError("Enter a Jira worklog duration.")
            payload: dict[str, Any] = {"timeSpent": duration, "started": started}
        else:
            if seconds < 60:
                raise ValueError("Worklog duration must be at least one minute.")
            payload = {"timeSpentSeconds": seconds, "started": started}
        if comment.strip():
            payload["comment"] = text_document(comment.strip())
        self._jira_request("POST", f"/issue/{issue_key}/worklog", json=payload)

    def _jira_request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        if self.config.get("authstyle", self.OAUTH) == self.API_TOKEN:
            base_url = self.config.get("siteurl", "").strip().rstrip("/")
            email = self.config.get("email", "").strip()
            api_token = self.config.get("apitoken", "").strip()
            try:
                parsed = urlsplit(base_url)
                port = parsed.port
            except ValueError as error:
                raise JiraError("Enter a valid HTTPS Jira Cloud site URL in Settings.") from error
            if (
                parsed.scheme != "https"
                or not parsed.hostname
                or not (
                    parsed.hostname == "atlassian.net"
                    or parsed.hostname.endswith(".atlassian.net")
                )
                or parsed.username is not None
                or parsed.password is not None
                or port not in (None, 443)
                or parsed.path not in ("", "/")
                or parsed.query
                or parsed.fragment
                or not email
                or not api_token
            ):
                raise JiraError(
                    "Enter a valid HTTPS Jira Cloud site URL, Atlassian email, "
                    "and API token in Settings."
                )
            url = f"{base_url}/rest/api/3{path}"
            kwargs["auth"] = (email, api_token)
            return self._request(method, url, **kwargs)

        cloud_id = self.config.get("cloudid", "").strip()
        if not cloud_id:
            raise JiraError("Connect to Jira and select a site in Settings.")
        if not re.fullmatch(r"[a-zA-Z0-9-]+", cloud_id):
            raise JiraError("The selected Jira site ID is invalid. Select a site in Settings.")
        url = f"https://api.atlassian.com/ex/jira/{cloud_id}/rest/api/3{path}"
        token = self._get_access_token()
        headers = dict(kwargs.pop("headers", {}))
        headers["Authorization"] = f"Bearer {token}"
        return self._request(method, url, headers=headers, **kwargs)

    def _get_access_token(self) -> str:
        access_token = self.config.get("accesstoken", "").strip()
        try:
            expires_at = float(self.config.get("tokenexpiresat", "0"))
        except ValueError:
            expires_at = 0
        if access_token and expires_at > time.time() + 60:
            return access_token

        refresh_token = self.config.get("refreshtoken", "").strip()
        if not refresh_token:
            raise JiraError("Connect to Jira using OAuth in Settings.")
        token_data = self._post_json(
            self.OAUTH_TOKEN_URL,
            {
                "grant_type": "refresh_token",
                "client_id": self.config.get("clientid", ""),
                "client_secret": self.config.get("clientsecret", ""),
                "refresh_token": refresh_token,
            },
        )
        self._save_tokens(token_data)
        return self.config["accesstoken"]

    def _save_tokens(self, token_data: dict[str, Any]) -> None:
        access_token = token_data.get("access_token")
        refresh_token = token_data.get("refresh_token")
        try:
            expires_in = int(token_data.get("expires_in", 3600))
        except (TypeError, ValueError, OverflowError) as error:
            raise JiraError("Atlassian returned an invalid token expiry.") from error
        if (
            not isinstance(access_token, str) or not access_token
            or (refresh_token is not None and not isinstance(refresh_token, str))
            or expires_in <= 0
        ):
            raise JiraError("Atlassian returned an invalid token response.")
        with self.config_lock:
            self.config["accesstoken"] = access_token
            if refresh_token:
                self.config["refreshtoken"] = refresh_token
            self.config["tokenexpiresat"] = str(time.time() + expires_in)
            try:
                self.save_config()
            except OSError as error:
                raise JiraError(
                    "Could not save Jira credentials. Save settings to retry before closing "
                    "PyJira, or reconnect to Jira after restarting."
                ) from error

    def _post_json(self, url: str, payload: dict[str, Any]) -> dict[str, Any]:
        response = self._request("POST", url, json=payload)
        return response.json()

    def _request(
        self,
        method: str,
        url: str,
        **kwargs: Any,
    ) -> requests.Response:
        headers = {"Accept": "application/json"}
        headers.update(kwargs.pop("headers", {}))
        timeout = kwargs.pop("timeout", 20)
        kwargs["allow_redirects"] = False
        try:
            response = self.session.request(
                method, url, timeout=timeout, headers=headers, **kwargs
            )
        except requests.RequestException as error:
            raise JiraError(f"Jira request failed: {error}") from error
        if 300 <= response.status_code < 400:
            raise JiraError(f"Jira returned HTTP {response.status_code}: redirect not followed.")
        if not response.ok:
            detail = ""
            try:
                body = response.json()
                if isinstance(body, dict):
                    messages = body.get("errorMessages", [])
                    errors = body.get("errors", {})
                    if isinstance(messages, list):
                        detail = "; ".join(str(message) for message in messages)
                    if errors:
                        detail = f"{detail}; {errors}" if detail else str(errors)
            except ValueError:
                detail = response.text[:500]
            description = detail or response.reason
            raise JiraError(f"Jira returned HTTP {response.status_code}: {description}")
        return response


def decode_resources(value: str) -> list[dict[str, str]]:
    try:
        resources = json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return []
    if not isinstance(resources, list):
        return []
    return [
        {
            "id": str(item["id"]),
            "name": str(item["name"]),
            "url": str(item.get("url", "")),
        }
        for item in resources
        if isinstance(item, dict) and item.get("id") and item.get("name")
    ]
