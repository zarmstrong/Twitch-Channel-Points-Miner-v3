# Based on https://github.com/derrod/twl.py
# Original Copyright (c) 2020 Rodney
# The MIT License (MIT)

import copy

# import getpass
import io
import json
import logging
import os
import pickle
import re
import sys
from datetime import datetime, timedelta, timezone
from logging.handlers import QueueHandler
from time import monotonic, sleep
from typing import Any
from urllib.parse import parse_qs, urlparse

import requests
from colorama import Fore

from TwitchChannelPointsMiner.classes.Exceptions import WrongCookiesException
from TwitchChannelPointsMiner.constants import (
    ANDROID_CLIENT_ID,
    ANDROID_LOGIN_ENV_VAR,
    ANDROID_LOGIN_URL,
    USER_AGENTS,
    GQLOperations,
)
from TwitchChannelPointsMiner.logger import (
    ANDROID_LOGIN_COLOR,
    ANDROID_LOGIN_ERROR_COLOR,
)

logger = logging.getLogger(__name__)

OAUTH_VALIDATE_URL = "https://id.twitch.tv/oauth2/validate"
ANDROID_LOGIN_ATTEMPTS = 3
# The account lookup at login is tried this many times when Twitch can't be
# reached, waiting this many seconds before each retry.
USER_LOOKUP_ATTEMPTS = 3
USER_LOOKUP_RETRY_DELAYS = (5, 15)
# Twitch access tokens are short runs of letters and digits.
BARE_TOKEN_RE = re.compile(r"[A-Za-z0-9]{20,64}")


def _running_in_container():
    """Docker and Podman; there, nobody sees a prompt unless they attach."""
    return os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv")


class _LookupUnavailable(Exception):
    """Twitch answered the account lookup with a server error: HTTP 5xx, or
    GraphQL errors and no user."""


def _describe_unavailable(error):
    """Say why the lookup got no usable answer, without the URL."""
    if isinstance(error, _LookupUnavailable):
        return str(error)
    if isinstance(error, requests.Timeout):
        return "the request to Twitch timed out"
    if isinstance(error, requests.ConnectionError):
        return "couldn't connect to Twitch"
    return f"the request to Twitch failed ({type(error).__name__})"


def _wait_for_queued_logs(timeout=2.0):
    """Wait until the root logger's queued records have been written, so a
    prompt printed next comes after them. Gives up after `timeout` seconds."""
    queues = [
        handler.queue
        for handler in logging.getLogger().handlers
        if isinstance(handler, QueueHandler)
        and hasattr(handler.queue, "unfinished_tasks")
    ]
    deadline = monotonic() + timeout
    while any(q.unfinished_tasks for q in queues) and monotonic() < deadline:
        sleep(0.01)


def _android_prompt():
    """The paste prompt, cyan on a terminal that understands it. input()
    writes the prompt itself, past colorama's stdout wrapper, so a Windows
    console or a non-terminal would show the raw escape codes."""
    text = "Redirect URL or access token: "
    stdout = sys.stdout
    if os.name != "nt" and stdout is not None and stdout.isatty():
        return f"{ANDROID_LOGIN_COLOR}{text}{Fore.RESET}"
    return text


# The sign-in steps must reach the console even when console_level hides
# INFO, or the miner waits at a prompt with no instructions; category_log
# lets a record past the console's level filter.
def _android_info(message):
    logger.info(
        message,
        extra={"default_color": ANDROID_LOGIN_COLOR, "category_log": True},
    )


def _android_error(message):
    logger.error(
        message,
        extra={"default_color": ANDROID_LOGIN_ERROR_COLOR, "category_log": True},
    )


def parse_android_login(pasted):
    """The access token in a pasted redirect URL
    (https://www.twitch.tv/#access_token=...&...), or a pasted bare token.
    None when there is none."""
    text = str(pasted or "").strip()
    if not text:
        return None
    if BARE_TOKEN_RE.fullmatch(text):
        return text
    try:
        parsed = urlparse(text)
    except ValueError:
        return None
    for part in (parsed.fragment, parsed.query):
        token = (parse_qs(part).get("access_token") or [""])[0]
        if BARE_TOKEN_RE.fullmatch(token):
            return token
    return None


class _LegacyCookieUnpickler(pickle.Unpickler):
    """Read old data-only cookie pickles without allowing global imports."""

    def find_class(self, module, name):
        raise pickle.UnpicklingError("global objects are not allowed in cookie files")


def _persistent_user_id(value: str | None) -> int | None:
    """A saved account id, either on its own or before an encoded suffix."""
    if value is None:
        return None
    try:
        user_id = int(value.partition("%")[0])
    except ValueError:
        return None
    return user_id if user_id > 0 else None


def _validate_cookies(cookies):
    if not isinstance(cookies, list):
        raise ValueError("cookie data must be a list")
    for cookie in cookies:
        if not isinstance(cookie, dict):
            raise ValueError("each cookie must be an object")
        if not isinstance(cookie.get("name"), str):
            raise ValueError("each cookie must have a string name")
        if cookie.get("value") is not None and not isinstance(cookie["value"], str):
            raise ValueError("cookie values must be strings or null")
    return cookies


class TwitchLogin(object):
    __slots__ = [
        "client_id",
        "device_id",
        "token",
        "login_check_result",
        "session",
        "session",
        "username",
        "user_id",
        "email",
        "cookies",
        "stop_event",
        "user_lookup_unauthorized",
        "user_lookup_unavailable",
    ]

    def __init__(self, client_id, device_id, username, user_agent):
        self.client_id = client_id
        self.device_id = device_id
        self.token = None
        self.login_check_result = False
        self.session = requests.session()
        self.session.headers.update(
            {
                "Client-ID": self.client_id,
                "X-Device-Id": self.device_id,
                "User-Agent": user_agent,
            }
        )
        self.username = username
        self.user_id = None
        self.email = None

        self.cookies = []
        # Set by Twitch to its restart_requested Event: a restart requested
        # while the TV flow waits for the user ends the flow.
        self.stop_event = None
        # Whether Twitch rejected the token on the last account lookup.
        self.user_lookup_unauthorized = False
        # Whether the last account lookup failed because Twitch couldn't be
        # reached or had a server error, so the token may still be good.
        self.user_lookup_unavailable = False

    def __stop_requested(self, timeout=0):
        """Wait up to timeout seconds; True as soon as a restart is requested."""
        stop_event = getattr(self, "stop_event", None)
        if stop_event is None:
            if timeout:
                sleep(timeout)
            return False
        return stop_event.wait(timeout)

    def login_flow(self):
        if self.client_id == ANDROID_CLIENT_ID:
            return self.android_login_flow()
        try:
            return self.__tv_login_flow()
        except Exception:
            # A restart requested while a request was in flight must not be
            # lost to that request failing: the runner restarts the miner,
            # while the exception would end it instead.
            if self.__stop_requested():
                logger.info("Stopping the TV login: the miner is restarting")
                return False
            raise

    def __tv_login_flow(self):
        logger.info("You'll have to login to Twitch!")

        post_data = {
            "client_id": self.client_id,
            "scopes": (
                "channel_read chat:read user_blocks_edit "
                "user_blocks_read user_follows_edit user_read"
            ),
        }
        while True:
            if self.__stop_requested():
                logger.info("Stopping the TV login: the miner is restarting")
                return False
            logger.info("Trying the TV login method..")

            login_response = self.send_oauth_request(
                "https://id.twitch.tv/oauth2/device", post_data
            )

            # {
            #     "device_code": "40 chars [A-Za-z0-9]",
            #     "expires_in": 1800,
            #     "interval": 5,
            #     "user_code": "8 chars [A-Z]",
            #     "verification_uri": "https://www.twitch.tv/activate"
            # }

            if login_response.status_code != 200:
                logger.error("TV login response is not 200. Try again")
                break

            login_response_json = login_response.json()

            if "user_code" in login_response_json:
                user_code: str = login_response_json["user_code"]
                now = datetime.now(timezone.utc)
                device_code: str = login_response_json["device_code"]
                interval: int = login_response_json["interval"]
                expires_at = now + timedelta(seconds=login_response_json["expires_in"])
                logger.info("Open https://www.twitch.tv/activate")
                logger.info(f"and enter this code: {user_code}")
                logger.info(
                    f"Hurry up! It will expire in {int(login_response_json['expires_in'] / 60)} minutes!"
                )
                # twofa = input("2FA token: ")
                # webbrowser.open_new_tab("https://www.twitch.tv/activate")

                post_data = {
                    "client_id": self.client_id,
                    "device_code": device_code,
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                }

                while True:
                    # sleep first, not like the user is gonna enter the code *that* fast
                    if self.__stop_requested(interval):
                        logger.info("Stopping the TV login: the miner is restarting")
                        return False
                    login_response = self.send_oauth_request(
                        "https://id.twitch.tv/oauth2/token", post_data
                    )
                    if datetime.now(timezone.utc) >= expires_at:
                        logger.error("Code expired. Try again")
                        break
                    # 200 means success, 400 means the user haven't entered the code yet
                    if login_response.status_code != 200:
                        continue
                    # {
                    #     "access_token": "40 chars [A-Za-z0-9]",
                    #     "refresh_token": "40 chars [A-Za-z0-9]",
                    #     "scope": [...],
                    #     "token_type": "bearer"
                    # }
                    login_response_json = login_response.json()
                    if "access_token" in login_response_json:
                        self.set_token(login_response_json["access_token"])
                        return self.check_login()
                    # except RequestInvalid:
                    # the device_code has expired, request a new code
                    # continue
                    # invalidate_after is not None
                    # account for the expiration landing during the request
                    # and datetime.now(timezone.utc) >= (invalidate_after - session_timeout)
                    # ):
                    # raise RequestInvalid()
                    else:
                        err_code = login_response_json.get("error_code")

                        logger.error(f"Unknown error: {login_response_json}")
                        raise NotImplementedError(
                            f"Unknown TwitchAPI error code: {err_code}"
                        )

        return False

    def android_login_flow(self, read_input=None):
        """Log in with a token issued to Twitch's Android app client.

        Twitch gives that client no device codes, so the user signs in in a
        browser and pastes the redirect URL (or the token) here, or supplies
        it in the TWITCH_ANDROID_LOGIN environment variable. The token is
        never logged."""
        read_input = read_input or input
        _android_info("You'll have to log in to Twitch with the Android app login!")
        supplied = os.environ.get(ANDROID_LOGIN_ENV_VAR)
        if supplied is not None and not supplied.strip():
            _android_error(
                f"{ANDROID_LOGIN_ENV_VAR} is set but empty. Set it to the "
                "redirect URL from step 2 below."
            )
        if supplied and supplied.strip():
            if self.__accept_android_token(parse_android_login(supplied)):
                return True
            if self.__android_login_stopped():
                return False
            if self.user_lookup_unavailable:
                # The token may be fine; asking for another one won't help.
                _android_error(
                    f"Couldn't check the {ANDROID_LOGIN_ENV_VAR} login: Twitch "
                    "was unavailable to look up the account. Start the miner "
                    "again later."
                )
                return False
            _android_error(
                f"{ANDROID_LOGIN_ENV_VAR} does not hold a valid Android login "
                "for this account"
            )

        _android_info(f"1. While signed in to Twitch as {self.username}, open:")
        _android_info(f"   {ANDROID_LOGIN_URL}")
        _android_info(
            "2. Twitch approves its own app without asking and redirects to "
            "https://www.twitch.tv/#access_token=... - the page then hides that "
            "address. Copy it from your browser history, or from the Location "
            "header of the 'authorize' request in the developer tools' Network "
            "tab (enable 'Preserve log' first)."
        )
        in_container = _running_in_container()
        if in_container:
            _android_info(
                f"3. In Docker, set the {ANDROID_LOGIN_ENV_VAR} environment "
                "variable to that URL and recreate the container (for example "
                "docker compose up -d), or attach to this container's console "
                "(docker attach <container>) and paste it there. It is a "
                "full-access login for your account: don't share it."
            )
        else:
            _android_info(
                "3. Paste it below. It is a full-access login for your account: "
                "don't share it."
            )
        for _ in range(ANDROID_LOGIN_ATTEMPTS):
            # A restart requested during the last token's account lookup
            # must not wait on a prompt nobody may answer.
            if self.__android_login_stopped():
                return False
            # Log lines go through a background queue, but input() writes its
            # prompt straight away; let the steps above print first.
            _wait_for_queued_logs()
            try:
                pasted = read_input(_android_prompt())
            # EOFError: stdin closed; RuntimeError: no stdin at all (the
            # windowed Windows app); OSError: a detached console.
            except (EOFError, OSError, RuntimeError):
                restart = (
                    "recreate the container"
                    if in_container
                    else "start the miner again"
                )
                _android_error(
                    "No console to paste into. Set the "
                    f"{ANDROID_LOGIN_ENV_VAR} environment variable to the "
                    f"redirect URL and {restart}."
                )
                return False
            token = parse_android_login(pasted)
            if token is None:
                _android_error("No access token found in what was pasted")
                continue
            if self.__accept_android_token(token):
                return True
        return False

    def __android_login_stopped(self):
        if not self.__stop_requested():
            return False
        _android_info("Stopping the Android login: the miner is restarting")
        return True

    def __accept_android_token(self, token):
        """Use the token only if Twitch confirms it belongs to the Android
        client and to this account."""
        self.user_lookup_unavailable = False
        if not token:
            return False
        try:
            response = requests.get(
                OAUTH_VALIDATE_URL,
                headers={"Authorization": f"OAuth {token}"},
                timeout=(5, 30),
            )
        except requests.RequestException as error:
            _android_error(f"Could not validate the Android login: {error}")
            return False
        if response.status_code != 200:
            _android_error(
                f"Twitch rejected the Android login (HTTP {response.status_code})"
            )
            return False
        try:
            data = response.json() if response.content else {}
        except ValueError:
            _android_error(
                "Twitch returned invalid JSON while validating the Android login"
            )
            return False
        if not isinstance(data, dict):
            _android_error(
                "Twitch returned an unexpected response while validating the Android login"
            )
            return False
        if data.get("client_id") != ANDROID_CLIENT_ID:
            _android_error("That login was not issued to the Twitch Android app")
            return False
        login = str(data.get("login") or "")
        if login.lower() != str(self.username).lower():
            _android_error(f"That login belongs to '{login}', not '{self.username}'")
            return False
        self.set_token(token)
        if data.get("user_id"):
            self.user_id = str(data["user_id"])
            self.login_check_result = True
        return self.check_login()

    def set_token(self, new_token):
        self.token = new_token
        self.session.headers.update({"Authorization": f"Bearer {self.token}"})

    # def send_login_request(self, json_data):
    def send_oauth_request(self, url, json_data):
        # response = self.session.post("https://passport.twitch.tv/protected_login", json=json_data)
        """response = self.session.post("https://passport.twitch.tv/login", json=json_data, headers={
            'Accept': 'application/vnd.twitchtv.v3+json',
            'Accept-Encoding': 'gzip',
            'Accept-Language': 'en-US',
            'Content-Type': 'application/json; charset=UTF-8',
            'Host': 'passport.twitch.tv'
        },)"""
        response = self.session.post(
            url,
            data=json_data,
            headers={
                "Accept": "application/json",
                "Accept-Encoding": "gzip",
                "Accept-Language": "en-US",
                "Cache-Control": "no-cache",
                "Client-Id": self.client_id,
                "Host": "id.twitch.tv",
                "Origin": "https://android.tv.twitch.tv",
                "Pragma": "no-cache",
                "Referer": "https://android.tv.twitch.tv/",
                "User-Agent": USER_AGENTS["Android"]["TV"],
                "X-Device-Id": self.device_id,
            },
            timeout=(5, 30),
        )
        return response

    def check_login(self):
        if self.login_check_result:
            return self.login_check_result
        if self.token is None:
            return False

        self.login_check_result = self.__look_up_user_id()
        return self.login_check_result

    def __look_up_user_id(self):
        """Run the account lookup, retrying when Twitch can't be reached or
        answers with a server error.

        Such a failure that outlasts the retries fails the lookup like any
        other failed lookup, and sets user_lookup_unavailable. A restart
        requested while waiting to retry ends the wait and fails the lookup,
        so the caller can restart."""
        self.user_lookup_unavailable = False
        for attempt in range(USER_LOOKUP_ATTEMPTS):
            try:
                return self.__set_user_id(raise_unavailable=True)
            except (requests.RequestException, _LookupUnavailable) as error:
                # No answer, or a server error, says nothing about the token.
                self.user_lookup_unauthorized = False
                reason = _describe_unavailable(error)
                if attempt + 1 >= USER_LOOKUP_ATTEMPTS:
                    self.user_lookup_unavailable = True
                    advice = (
                        "Check your connection and try again later."
                        if isinstance(error, requests.RequestException)
                        else "Try again later."
                    )
                    logger.error(
                        f"Couldn't look up the Twitch account {self.username!r}: "
                        f"{reason}. {advice}"
                    )
                    return False
                delay = USER_LOOKUP_RETRY_DELAYS[
                    min(attempt, len(USER_LOOKUP_RETRY_DELAYS) - 1)
                ]
                logger.warning(
                    f"Couldn't look up the Twitch account {self.username!r}: "
                    f"{reason}. Retrying in {delay} seconds "
                    f"(attempt {attempt + 2} of {USER_LOOKUP_ATTEMPTS})"
                )
                if self.__stop_requested(delay):
                    logger.info("Stopping the account lookup: the miner is restarting")
                    return False
        return False

    def save_cookies(self, cookies_file):
        logger.info("Saving cookies to your computer..")
        # The token and user id can still be None here; they are saved as null.
        cookies_dict: dict[str, str | None] = dict(self.session.cookies.get_dict())
        # print(f"cookies_dict2pickle: {cookies_dict}")
        cookies_dict["auth-token"] = self.token
        if _persistent_user_id(cookies_dict.get("persistent")) is None:
            cookies_dict["persistent"] = self.user_id

        # old way saves only 'auth-token' and 'persistent'
        self.cookies = []
        # print(f"cookies_dict2pickle: {cookies_dict}")
        for cookie_name, value in cookies_dict.items():
            self.cookies.append({"name": cookie_name, "value": value})
        # print(f"cookies2pickle: {self.cookies}")
        self._write_cookies(cookies_file)

    def save_user_id(self, cookies_file):
        """Record the looked-up account id as the saved login's "persistent"
        cookie, so later starts don't need the lookup."""
        if self.user_id is None:
            return
        for cookie in self.cookies:
            if cookie["name"] == "persistent":
                cookie["value"] = str(self.user_id)
                break
        else:
            self.cookies.append({"name": "persistent", "value": str(self.user_id)})
        self._write_cookies(cookies_file)

    def _write_cookies(self, cookies_file):
        temporary = f"{cookies_file}.tmp"
        try:
            descriptor = os.open(
                temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600
            )
            with os.fdopen(descriptor, "w", encoding="utf-8") as cookie_handle:
                json.dump(self.cookies, cookie_handle)
            os.chmod(temporary, 0o600)
            os.replace(temporary, cookies_file)
            os.chmod(cookies_file, 0o600)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def get_cookie_value(self, key):
        for cookie in self.cookies:
            if cookie["name"] == key:
                if cookie["value"] is not None:
                    return cookie["value"]
        return None

    def load_cookies(self, cookies_file):
        if not os.path.isfile(cookies_file):
            raise WrongCookiesException("There must be a cookies file!")

        with open(cookies_file, "rb") as cookie_handle:
            serialized = cookie_handle.read()

        try:
            cookies = json.loads(serialized.decode("utf-8"))
            legacy_format = False
        except (UnicodeDecodeError, json.JSONDecodeError):
            try:
                cookies = _LegacyCookieUnpickler(io.BytesIO(serialized)).load()
                legacy_format = True
            except (pickle.UnpicklingError, EOFError, ValueError, TypeError) as error:
                raise WrongCookiesException(
                    "The cookies file is invalid or unsafe"
                ) from error

        try:
            self.cookies = _validate_cookies(cookies)
        except ValueError as error:
            raise WrongCookiesException(
                "The cookies file has an invalid structure"
            ) from error

        os.chmod(cookies_file, 0o600)
        if legacy_format:
            logger.info("Migrating the legacy cookie file to JSON...")
            self._write_cookies(cookies_file)

    def saved_user_id(self) -> int | None:
        return _persistent_user_id(self.get_cookie_value("persistent"))

    def get_user_id(self):
        user_id = self.saved_user_id() or self.user_id
        if user_id is None:
            if self.__set_user_id() is True:
                return self.user_id
        return user_id

    def __set_user_id(self, raise_unavailable=False):
        """Look the account up. With raise_unavailable, a server error
        (HTTP 5xx, or GraphQL errors and no user) raises _LookupUnavailable
        so the caller can retry."""
        json_data: dict[str, Any] = copy.deepcopy(GQLOperations.GetIDFromLogin)
        json_data["variables"]["login"] = self.username
        response = self.session.post(GQLOperations.url, json=json_data, timeout=(5, 30))

        self.user_lookup_unauthorized = response.status_code == 401
        if raise_unavailable and response.status_code >= 500:
            raise _LookupUnavailable(
                f"Twitch answered with HTTP {response.status_code}"
            )
        if response.status_code != 200:
            logger.error(
                f"Couldn't look up the Twitch account {self.username!r}: "
                f"Twitch answered with HTTP {response.status_code}"
            )
            return False
        try:
            json_response = response.json()
        except ValueError:
            json_response = None
        if isinstance(json_response, dict) and json_response.get("status") == 401:
            # Twitch also rejects a token with a 200 that carries the status.
            self.user_lookup_unauthorized = True
            logger.error(
                f"Couldn't look up the Twitch account {self.username!r}: "
                "Twitch rejected the login token"
            )
            return False
        if not isinstance(json_response, dict):
            logger.error(
                f"Couldn't look up the Twitch account {self.username!r}: "
                "Twitch sent an unexpected response"
            )
            return False
        # Twitch answers {"data": {"user": null}} when no account has this
        # login name, so every level may be missing or null.
        data = json_response.get("data")
        user = data.get("user") if isinstance(data, dict) else None
        user_id = user.get("id") if isinstance(user, dict) else None
        if user_id is not None:
            self.user_id = user_id
            return True
        if json_response.get("errors"):
            # A failed lookup also leaves the user null; that says nothing
            # about whether the account exists.
            if raise_unavailable:
                raise _LookupUnavailable("Twitch returned an error")
            logger.error(
                f"Couldn't look up the Twitch account {self.username!r}: "
                "Twitch returned an error. Try again later."
            )
        elif isinstance(data, dict) and "user" in data and user is None:
            logger.error(
                f"Twitch has no account with the username {self.username!r}. "
                "Set username to your Twitch login name (the one in your "
                "channel's URL, not your display name) and try again."
            )
        else:
            logger.error(
                f"Couldn't look up the Twitch account {self.username!r}: "
                "Twitch sent an unexpected response"
            )
        return False

    def get_auth_token(self):
        return self.get_cookie_value("auth-token")
