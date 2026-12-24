import copy
import logging
import traceback
from datetime import datetime, timezone
from secrets import token_hex
from typing import Any, Callable, Protocol, TypeVar

import requests
from requests import Response

from TwitchChannelPointsMiner.classes import HttpSession
from TwitchChannelPointsMiner.classes.ClientSession import ClientSession
from TwitchChannelPointsMiner.classes.entities.ChannelBanStatus import ChannelBanStatus
from TwitchChannelPointsMiner.classes.gql.data.Parser import Parser
from TwitchChannelPointsMiner.classes.gql.data.response.ChannelPointsContext import (
    ChannelPointsContextResponse,
    ContributeToCommunityGoalResponse,
    UserPointsContributionResponse,
)
from TwitchChannelPointsMiner.classes.gql.data.response.Drops import (
    DropCampaignDetailsResponse,
    DropCurrentSessionResponse,
    DropsHighlightServiceAvailableDropsResponse,
    DropsPageClaimDropsResponse,
    InventoryResponse,
    ViewerDropsDashboardResponse,
)
from TwitchChannelPointsMiner.classes.gql.data.response.GetIdFromLogin import (
    GetIdFromLoginResponse,
)
from TwitchChannelPointsMiner.classes.gql.data.response.ModView import (
    ModViewChannelResponse,
)
from TwitchChannelPointsMiner.classes.gql.data.response.PlaybackAccessToken import (
    PlaybackAccessTokenResponse,
)
from TwitchChannelPointsMiner.classes.gql.data.response.Predictions import (
    MakePredictionResponse,
)
from TwitchChannelPointsMiner.classes.gql.data.response.RewardList import (
    RewardListResponse,
)
from TwitchChannelPointsMiner.classes.gql.data.response.StreamLiveStatus import (
    StreamLiveStatusResponse,
)
from TwitchChannelPointsMiner.classes.gql.data.response.VideoPlayerStreamInfoOverlayChannel import (
    VideoPlayerStreamInfoOverlayChannelResponse,
)
from TwitchChannelPointsMiner.classes.gql.Errors import (
    GQLError,
    InvalidJsonShapeException,
    RetryError,
    is_persisted_query_not_found_message,
)
from TwitchChannelPointsMiner.classes.Settings import FollowersOrder
from TwitchChannelPointsMiner.constants import CLIENT_ID, GQLOperations
from TwitchChannelPointsMiner.utils import create_chunks
from TwitchChannelPointsMiner.utils.AttemptStrategy import (
    AttemptStrategy,
    ErrorResult,
    SuccessResult,
)

T = TypeVar("T")

logger = logging.getLogger(__name__)

# Operations whose response bodies carry signed credentials and must never
# reach the debug log.
REDACTED_RESPONSE_OPERATIONS = frozenset(
    {GQLOperations.PlaybackAccessToken["operationName"]}
)


def validate_response(value: Any):
    """
    Validates a parsed response from the GQL API.
    :param value: The response.
    """
    return


def is_recoverable_error(e: Exception) -> bool:
    """
    Returns whether the given exception is recoverable.
    :param e: The exception to check.
    :return: True if the exception is recoverable, False otherwise.
    """
    if isinstance(e, requests.exceptions.RequestException):
        response = getattr(e, "response", None)
        if response is None:
            return isinstance(
                e,
                (
                    requests.exceptions.ConnectionError,
                    requests.exceptions.Timeout,
                    requests.exceptions.ChunkedEncodingError,
                ),
            )
        return (
            response.status_code in (408, 425, 429) or 500 <= response.status_code < 600
        )
    if isinstance(e, GQLError):
        return e.recoverable()
    return False


def error_context(e: Exception) -> str | None:
    """
    Returns a context string (or None) for the given Error. GQLErrors and
    retryable request or transport errors are well understood and don't need
    context; anything else is likely a bug and does need context.
    :param e: The Exception to check.
    :return: The context string, or None if no context is needed.
    """
    if isinstance(e, GQLError) or is_recoverable_error(e):
        return None
    else:
        return traceback.format_exc()


def _ban_expiry_timestamp(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        expires_at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return expires_at.timestamp()


def parse_channel_ban_status(value: Any, channel_id: str) -> ChannelBanStatus | None:
    """
    Reads one ChannelBanStatus response.
    :return: The status, or None when the answer is unknown: errors, a missing
        or malformed field, or a different or missing user. Unknown never means
        banned, so a failed check can't empty the watch list.
    """
    if not isinstance(value, dict) or value.get("errors"):
        return None
    data = value.get("data")
    user = data.get("user") if isinstance(data, dict) else None
    if not isinstance(user, dict) or str(user.get("id") or "") != str(channel_id):
        return None
    viewer = user.get("self")
    if not isinstance(viewer, dict) or "banStatus" not in viewer:
        return None
    ban = viewer["banStatus"]
    if ban is None:
        return ChannelBanStatus(False)
    if not isinstance(ban, dict):
        return None
    return ChannelBanStatus(
        True,
        permanent=ban.get("isPermanent") is True,
        expires_at=_ban_expiry_timestamp(ban.get("expiresAt")),
    )


def parse_raw_response(value: Any) -> dict:
    if isinstance(value, dict):
        return value
    raise InvalidJsonShapeException([], "dict expected")


class PostRequest(Protocol):
    """For creating Type Hints for a function that posts GQL requests."""

    def __call__(
        self, url: str, json: dict | list, headers: dict[str, str]
    ) -> Response: ...


# The light drops-progress check sends one request per watched channel and
# falls back to a full Inventory read when it fails, so it never retries.
DROP_SESSION_ATTEMPT_STRATEGY = AttemptStrategy(attempts=1)

# A failed ban check leaves the channel's state unknown and is retried a few
# minutes later, so it doesn't hold up the minute watcher with retries.
CHANNEL_BAN_ATTEMPT_STRATEGY = AttemptStrategy(attempts=1)

# The watch-streak milestone check runs on the minute watcher and is optional:
# a failed check leaves the streak pending and is retried a few minutes later,
# so it doesn't hold up minute-watched events with retries.
WATCH_STREAK_ATTEMPT_STRATEGY = AttemptStrategy(attempts=1)

# A minute-watched event (watch_event_transport="gql") is sent once: a failed
# one is a failed watch slot, and the next cycle sends a new one about 20 s
# later. Retrying here would hold up the minute watcher (and a stop) for up to
# three request timeouts, and History would count the failed attempts' time as
# watched when a retry got through.
MINUTE_WATCHED_ATTEMPT_STRATEGY = AttemptStrategy(attempts=1)

# The bonus check that stands in for PubSub (Twitch's bonus-claim fallback)
# runs on the minute watcher and is read again about a minute later: one
# attempt, so a slow GQL neither holds up the watch events nor a shutdown.
# The claim it sends for a bonus found there uses it too: a bonus that isn't
# claimed is still offered on the next read.
BONUS_POLL_ATTEMPT_STRATEGY = AttemptStrategy(attempts=1)
# Twitch rejects a whole batch of more than 35 operations
# (BATCH_LIMIT_EXCEEDED); stay below that.
CHANNEL_BAN_BATCH_SIZE = 30


class GQL:
    """
    Integration with Twitch's Graph Query Language (GQL) API.
    """

    def __init__(
        self,
        client_session: ClientSession,
        attempt_strategy: AttemptStrategy | None = None,
        parser: Parser | None = None,
        post_request: PostRequest | None = None,
        on_unauthorized: Callable[[], None] | None = None,
    ):
        self.client_session = client_session
        """The client session for making requests."""
        self.attempt_strategy = (
            attempt_strategy
            if attempt_strategy is not None
            else AttemptStrategy(
                attempts=3,
                attempt_interval_seconds=1,
                backoff_multiplier=2,
                max_interval_seconds=10,
                jitter_ratio=0.25,
            )
        )
        """Strategy for handling failed requests."""
        self.parser = Parser() if parser is None else parser
        """The parser for parsing GQL responses."""
        self.post_request = (
            self.__default_post_request if post_request is None else post_request
        )
        """Function for posting GQL requests."""
        self.on_unauthorized = on_unauthorized
        """Callback invoked when Twitch rejects the current authorization token."""
        self.raw_query_operations: set[str] = set()
        """Operations whose persisted query hash Twitch rejected; later requests send their raw query text."""
        self.claims_cancelled: Callable[[], bool] | None = None
        """Returns True once drop claims must stop (the miner is stopping): a failed claim is then not retried."""
        self.claims_wait: Callable[[float], object] | None = None
        """Waits between attempts of a drop claim, returning early once claims must stop."""

    @staticmethod
    def __default_post_request(url: str, json: dict | list, headers: dict[str, str]):
        """Post over this thread's pooled session, with the timeout used by the legacy GQL client."""
        return HttpSession.post(url, json=json, headers=headers, timeout=(5, 30))

    @staticmethod
    def __loggable_content(request_json: dict | list, content: str) -> str:
        """Redact response bodies that carry credentials, e.g. playback tokens."""
        requests_json = (
            request_json if isinstance(request_json, list) else [request_json]
        )
        if any(
            isinstance(item, dict)
            and item.get("operationName") in REDACTED_RESPONSE_OPERATIONS
            for item in requests_json
        ):
            return f"<redacted {len(content or '')} characters>"
        return content

    def __post_gql_request(
        self,
        request_json: dict | list,
        parse: Callable[[Any], T],
        before_send: Callable[[], object] | None = None,
    ) -> T | list[T]:
        operation_names = self.__operation_names(request_json)
        raw_request = None
        if operation_names and all(
            name in self.raw_query_operations for name in operation_names
        ):
            # Twitch already rejected these persisted hashes: send the raw query first
            raw_request = self.__to_raw_request(request_json)
        if before_send is not None:
            before_send()
        response_json = self.__post_json(
            request_json if raw_request is None else raw_request
        )
        if raw_request is None and self.__is_persisted_query_not_found(response_json):
            # PersistedQueryNotFound means Twitch rejected the request before running
            # the operation, so resending it as raw text cannot repeat a mutation
            # (e.g. claiming a drop or spending points twice).
            raw_request = self.__to_raw_request(request_json)
            names = ", ".join(operation_names) or "unknown"
            if raw_request is None:
                logger.warning(
                    f"Persisted query hash for {names} was rejected and no raw query is available",
                    extra={"emoji": ":warning:"},
                )
            else:
                logger.warning(
                    f"Persisted query hash for {names} was rejected, using the raw query",
                    extra={"emoji": ":warning:"},
                )
                self.raw_query_operations.update(operation_names)
                if before_send is not None:
                    # The rejected request never ran: the answer comes from
                    # this resend.
                    before_send()
                response_json = self.__post_json(raw_request)
        return self.__parse_response(request_json, response_json, parse)

    def __post_json(self, request_json: dict | list) -> Any:
        response = self.post_request(
            GQLOperations.url,
            json=request_json,
            headers={
                "Authorization": f"OAuth {self.client_session.login.get_auth_token()}",
                # The client that issued the token: TV, or Android when
                # android_login is on.
                "Client-Id": getattr(self.client_session.login, "client_id", CLIENT_ID),
                "Client-Session-Id": self.client_session.session_id,
                "Client-Version": self.client_session.version,
                "User-Agent": self.client_session.user_agent,
                "X-Device-Id": self.client_session.device_id,
            },
        )
        logger.debug(
            f"Data: {request_json}, Status code: {response.status_code}, "
            f"Content: {self.__loggable_content(request_json, response.text)}"
        )
        if response.status_code == 401 and self.on_unauthorized is not None:
            self.on_unauthorized()
        response.raise_for_status()
        response_json = response.json()
        if (
            isinstance(response_json, dict)
            and response_json.get("status") == 401
            and self.on_unauthorized is not None
        ):
            self.on_unauthorized()
        return response_json

    @staticmethod
    def __parse_response(
        request_json: dict | list, response_json: Any, parse: Callable[[Any], T]
    ) -> T | list[T]:
        if isinstance(request_json, list):
            # A batched request should result in a batched response
            if isinstance(response_json, list):
                if len(response_json) != len(request_json):
                    raise InvalidJsonShapeException(
                        [],
                        "Expected "
                        f"{len(request_json)} batched responses, got "
                        f"{len(response_json)}",
                    )
                return list(map(parse, response_json))
            else:
                raise InvalidJsonShapeException(
                    [], f"Expected batched response, got {type(response_json).__name__}"
                )
        else:
            return parse(response_json)

    @staticmethod
    def __operation_names(request_json: dict | list) -> list[str]:
        items = request_json if isinstance(request_json, list) else [request_json]
        return [
            item["operationName"]
            for item in items
            if isinstance(item, dict) and item.get("operationName")
        ]

    @staticmethod
    def __to_raw_request(request_json: dict | list) -> dict | list | None:
        """
        Converts a persisted request to a raw query request, dropping `extensions`.
        :return: The raw request, or None if any operation has no raw query.
        """

        def convert(operation: Any) -> dict | None:
            query = (
                # A missing or non-string name just finds no raw query.
                GQLOperations.raw_queries.get(
                    operation.get("operationName")  # type: ignore[arg-type]
                )
                if isinstance(operation, dict)
                else None
            )
            if query is None:
                return None
            raw = {
                key: value for key, value in operation.items() if key != "extensions"
            }
            raw["query"] = query
            return raw

        if isinstance(request_json, list):
            converted = [convert(operation) for operation in request_json]
            if not converted or any(item is None for item in converted):
                return None
            return converted
        return convert(request_json)

    @staticmethod
    def __is_persisted_query_not_found(response_json: Any) -> bool:
        items = response_json if isinstance(response_json, list) else [response_json]
        return any(
            isinstance(item, dict)
            and any(
                isinstance(error, dict)
                and is_persisted_query_not_found_message(error.get("message"))
                for error in (item.get("errors") or [])
            )
            for item in items
        )

    @staticmethod
    def __handle_result(
        result: SuccessResult[T] | ErrorResult, operation_name: str
    ) -> T:
        if isinstance(result, ErrorResult):
            logger.debug(
                f"Unable to make {operation_name} request after {result.attempts} attempts."
            )
            raise RetryError(operation_name, result.errors)
        else:
            if result.attempts > 1:
                logger.debug(
                    f"{operation_name} succeeded after {result.attempts} attempts. Errors: {result.errors}"
                )
            return result.result

    def post_gql_request_single(
        self,
        operation_name: str,
        request_json: dict,
        parse: Callable[[Any], T],
        attempt_strategy: AttemptStrategy | None = None,
        should_stop: Callable[[], bool] | None = None,
        wait: Callable[[float], object] | None = None,
        before_send: Callable[[], object] | None = None,
    ) -> T:
        """
        Posts the given GQL request. Handles automatic retries according to the `retry_strategy`.
        :param operation_name: The name of the GQL operation.
        :param request_json: The data to send.
        :param parse: The function to use to parse the data.
        :param attempt_strategy: Overrides the shared strategy for this call only.
        :param should_stop: Checked before each retry; True makes no further attempt.
        :param wait: Waits between attempts in place of `time.sleep` (one a stop interrupts).
        :param before_send: Called right before each request is sent, retries and the
            raw-query resend included, so a caller can note when the answer it gets was
            asked for.
        :return: The parsed response, either a single object or a list if the request was a list.
        :raises RetryError: If one or more errors occurred while attempting the request.
        """
        stop: dict[str, Any] = (
            {} if should_stop is None else {"should_stop": should_stop}
        )
        if wait is not None:
            stop["wait"] = wait
        result = (attempt_strategy or self.attempt_strategy).make_attempts(
            lambda: self.__post_gql_request(request_json, parse, before_send),
            validate_response,
            is_recoverable_error,
            error_context,
            **stop,
        )
        return self.__handle_result(result, operation_name)

    def post_gql_request_batch(
        self,
        operation_name: str,
        request_json: list[dict],
        parse: Callable[[Any], T],
        attempt_strategy: AttemptStrategy | None = None,
    ) -> list[T]:
        """
        Posts the given GQL request batch. Handles automatic retries according to the `retry_strategy`.
        :param operation_name: The name of the GQL operation.
        :param request_json: The data to send as a list of the batched items.
        :param parse: The function to use to parse the data.
        :param attempt_strategy: Overrides the shared strategy for this call only.
        :return: The parsed response, either a single object or a list if the request was a list.
        :raises RetryError: If one or more errors occurred while attempting the request.
        """
        if not request_json:
            return []
        result = (attempt_strategy or self.attempt_strategy).make_attempts(
            lambda: self.__post_gql_request(request_json, parse),
            validate_response,
            is_recoverable_error,
            error_context,
        )
        return self.__handle_result(result, operation_name)

    def post_gql_request_raw(
        self,
        operation_name: str,
        request_json: dict,
        before_send: Callable[[], object] | None = None,
    ) -> dict:
        """Post a variable-schema operation while retaining its raw response.
        :param before_send: Called right before each send (see post_gql_request_single).
        """
        return self.post_gql_request_single(
            operation_name, request_json, parse_raw_response, before_send=before_send
        )

    def post_gql_request_batch_raw(
        self,
        operation_name: str,
        request_json: list[dict],
        attempt_strategy: AttemptStrategy | None = None,
    ) -> list[dict]:
        """Post variable-schema operations as a batch and retain raw responses."""
        return self.post_gql_request_batch(
            operation_name, request_json, parse_raw_response, attempt_strategy
        )

    def channel_ban_statuses(
        self, channel_ids: list[str]
    ) -> dict[str, ChannelBanStatus]:
        """
        Checks whether the account is banned or timed out in each channel.
        :param channel_ids: The channel (user) ids to check.
        :return: The status of every channel Twitch answered clearly. A channel
            whose answer was missing, malformed or carried errors is left out,
            and so is every channel after the first failed request, so the
            caller can treat it as unknown and keep its last known state.
        """
        statuses: dict[str, ChannelBanStatus] = {}
        for chunk in create_chunks(list(channel_ids), CHANNEL_BAN_BATCH_SIZE):
            request_json = []
            for channel_id in chunk:
                request_json.append(copy.deepcopy(GQLOperations.ChannelBanStatus))
                request_json[-1]["variables"] = {"channelID": channel_id}
            try:
                responses = self.post_gql_request_batch_raw(
                    GQLOperations.ChannelBanStatus["operationName"],
                    request_json,
                    CHANNEL_BAN_ATTEMPT_STRATEGY,
                )
            except Exception as e:
                # The remaining chunks would most likely fail the same way;
                # their channels stay unknown until the next check.
                logger.debug(f"ChannelBanStatus check failed: {e}")
                break
            for channel_id, response in zip(chunk, responses):
                status = parse_channel_ban_status(response, channel_id)
                if status is not None:
                    statuses[channel_id] = status
        return statuses

    def video_player_stream_info_overlay_channel(
        self, streamer_username: str
    ) -> VideoPlayerStreamInfoOverlayChannelResponse:
        """
        Gets information about the streamer with the given username.
        :param streamer_username: The username of the streamer.
        :return: The information.
        :raises RetryError: If one or more errors occurred while attempting the request.
        """
        json_data = copy.deepcopy(GQLOperations.VideoPlayerStreamInfoOverlayChannel)
        json_data["variables"] = {"channel": streamer_username}
        return self.post_gql_request_single(
            GQLOperations.VideoPlayerStreamInfoOverlayChannel["operationName"],
            json_data,
            self.parser.parse_video_player_stream_info_overlay_channel_data,
        )

    def get_stream_live_status(self, channel_id: str) -> StreamLiveStatusResponse:
        """
        Gets the live status and broadcast creation time for the given channel.
        :param channel_id: The numeric channel id.
        :return: The live stream status.
        :raises RetryError: If one or more errors occurred while attempting the request.
        """
        json_data = copy.deepcopy(GQLOperations.WithIsStreamLiveQuery)
        json_data["variables"] = {"id": channel_id}
        return self.post_gql_request_single(
            GQLOperations.WithIsStreamLiveQuery["operationName"],
            json_data,
            self.parser.parse_stream_live_status_response,
            attempt_strategy=WATCH_STREAK_ATTEMPT_STRATEGY,
        )

    def send_spade_events(self, request_json: dict) -> dict:
        """
        Sends a SendEvents (sendSpadeEvents) request once, without retries.
        :param request_json: The request, with its variables.
        :return: The raw response.
        :raises RetryError: If the request failed.
        """
        return self.post_gql_request_single(
            GQLOperations.SendSpadeEvents["operationName"],
            request_json,
            parse_raw_response,
            attempt_strategy=MINUTE_WATCHED_ATTEMPT_STRATEGY,
        )

    def get_reward_list(self, channel_id: str) -> RewardListResponse:
        """
        Gets the viewer's rewards for the given channel, including watch streaks.
        :param channel_id: The numeric channel id.
        :return: The reward list response.
        :raises RetryError: If one or more errors occurred while attempting the request.
        """
        json_data = copy.deepcopy(GQLOperations.RewardList)
        json_data["variables"] = {
            "channelID": channel_id,
            "shouldIncludeAllSuspendedStreaks": False,
        }
        return self.post_gql_request_single(
            GQLOperations.RewardList["operationName"],
            json_data,
            self.parser.parse_reward_list_response,
            attempt_strategy=WATCH_STREAK_ATTEMPT_STRATEGY,
        )

    def get_id_from_login(self, streamer_username: str) -> GetIdFromLoginResponse:
        """
        Gets the user id from a Twitch user's login username.
        :param streamer_username: The username of the user.
        :return: The id or an empty string if the user doesn't exist.
        :raises RetryError: If one or more errors occurred while attempting the request.
        """
        json_data = copy.deepcopy(GQLOperations.GetIDFromLogin)
        json_data["variables"]["login"] = streamer_username
        return self.post_gql_request_single(
            GQLOperations.GetIDFromLogin["operationName"],
            json_data,
            self.parser.parse_get_id_from_login_response,
        )

    def mod_view_channel(self, streamer_username: str) -> ModViewChannelResponse:
        json_data = copy.deepcopy(GQLOperations.ModViewChannelQuery)
        json_data["variables"] = {"channelLogin": streamer_username}
        return self.post_gql_request_single(
            GQLOperations.ModViewChannelQuery["operationName"],
            json_data,
            self.parser.parse_mod_view_channel_response,
        )

    def channel_follows(
        self, limit: int = 100, order: FollowersOrder = FollowersOrder.ASC
    ) -> list[str]:
        """
        Gets a list of logins for channels the user follows.
        :param limit: The maximum amount of followers to find per request.
        :param order: The order in which followers should be requested.
        :return: The list of followers, returns none if there was an error.
        :raises RetryError: If one or more errors occurred while attempting the request(s).
        """
        json_data = copy.deepcopy(GQLOperations.ChannelFollows)
        json_data["variables"] = {"limit": limit, "order": str(order)}
        has_next = True
        last_cursor = ""
        follows: list[str] = []
        while has_next is True:
            json_data["variables"]["cursor"] = last_cursor
            parsed_response = self.post_gql_request_single(
                GQLOperations.ChannelFollows["operationName"],
                json_data,
                self.parser.parse_channel_follows_response,
            )
            if parsed_response is not None:
                for edge in parsed_response.follows.edges:
                    follow = edge.node
                    follows.append(follow.login)
                has_next = parsed_response.follows.page_info.has_next_page
                if has_next:
                    next_cursor = parsed_response.follows.page_info.end_cursor
                    if next_cursor in (None, "", last_cursor):
                        logger.warning(
                            "ChannelFollows indicated another page without a new "
                            "end cursor; returning the followers loaded so far."
                        )
                        break
                    last_cursor = next_cursor
            else:
                logger.warning("Unable to get follower list.")
                return []
        return follows

    def join_raid(self, raid_id: str):
        """
        Joins the raid with the given id.
        :param raid_id: The id of the raid to join.
        :raises RetryError: If one or more errors occurred while attempting the request.
        """
        json_data = copy.deepcopy(GQLOperations.JoinRaid)
        json_data["variables"] = {"input": {"raidID": raid_id}}
        self.post_gql_request_single(
            GQLOperations.JoinRaid["operationName"],
            json_data,
            self.parser.parse_join_raid_response,
        )

    def get_playback_access_token(self, username: str) -> PlaybackAccessTokenResponse:
        """
        Gets a playback access token for the streamer with the given username.
        :param username: The username of the streamer.
        :return: The playback access token.
        :raises RetryError: If one or more errors occurred while attempting the request.
        """
        json_data = copy.deepcopy(GQLOperations.PlaybackAccessToken)
        json_data["variables"] = {
            "login": username,
            "isLive": True,
            "isVod": False,
            "vodID": "",
            "platform": "web",
            "playerType": "site",
        }
        return self.post_gql_request_single(
            GQLOperations.PlaybackAccessToken["operationName"],
            json_data,
            self.parser.parse_playback_access_token_response,
        )

    def get_channel_points_context(
        self,
        username: str,
        attempt_strategy: AttemptStrategy | None = None,
        should_stop: Callable[[], bool] | None = None,
        before_send: Callable[[], object] | None = None,
    ) -> ChannelPointsContextResponse:
        """
        Gets the channel points context for the streamer with the given username.
        :param username: The username of the streamer.
        :param attempt_strategy: Overrides the shared strategy for this call only.
        :param should_stop: Checked before each retry; True makes no further attempt.
        :param before_send: Called right before each send (see post_gql_request_single).
        :return: The channel points context.
        :raises RetryError: If one or more errors occurred while attempting the request.
        """
        json_data = copy.deepcopy(GQLOperations.ChannelPointsContext)
        json_data["variables"] = {"channelLogin": username}
        return self.post_gql_request_single(
            GQLOperations.ChannelPointsContext["operationName"],
            json_data,
            self.parser.parse_channel_points_context_response,
            attempt_strategy=attempt_strategy,
            should_stop=should_stop,
            before_send=before_send,
        )

    def make_prediction(
        self, event_id: str, outcome_id: str, points: int
    ) -> MakePredictionResponse:
        """
        Makes a prediction.
        :param event_id: The id of the prediction event.
        :param outcome_id: The id of the outcome on which to predict.
        :param points: The number of points to wager.
        :return: The response.
        :raises RetryError: If one or more errors occurred while attempting the request.
        """
        json_data = copy.deepcopy(GQLOperations.MakePrediction)
        json_data["variables"] = {
            "input": {
                "eventID": event_id,
                "outcomeID": outcome_id,
                "points": points,
                "transactionID": token_hex(16),
            }
        }
        return self.post_gql_request_single(
            GQLOperations.MakePrediction["operationName"],
            json_data,
            self.parser.parse_make_prediction_response,
        )

    def claim_community_points(
        self,
        channel_id: str,
        claim_id: str,
        attempt_strategy: AttemptStrategy | None = None,
        should_stop: Callable[[], bool] | None = None,
    ):
        """
        Claims the community points claim with the given id for the given channel.
        :param channel_id: The id of the channel of the claim.
        :param claim_id: The id of the claim.
        :param attempt_strategy: Overrides the shared strategy for this call only.
        :param should_stop: Checked before each retry; True makes no further attempt.
        :raises RetryError: If one or more errors occurred while attempting the request.
        """
        json_data = copy.deepcopy(GQLOperations.ClaimCommunityPoints)
        json_data["variables"] = {
            "input": {"channelID": channel_id, "claimID": claim_id}
        }
        self.post_gql_request_single(
            GQLOperations.ClaimCommunityPoints["operationName"],
            json_data,
            self.parser.parse_claim_community_points_response,
            attempt_strategy=attempt_strategy,
            should_stop=should_stop,
        )

    def claim_moment(self, moment_id: str):
        """
        Claims the moment of the given id.
        :param moment_id: The id of the moment to claim.
        :raises RetryError: If one or more errors occurred while attempting the request.
        """
        json_data = copy.deepcopy(GQLOperations.CommunityMomentCallout_Claim)
        json_data["variables"] = {"input": {"momentID": moment_id}}
        self.post_gql_request_single(
            GQLOperations.CommunityMomentCallout_Claim["operationName"],
            json_data,
            self.parser.parse_community_moment_callout_claim_response,
        )

    def get_available_drops(
        self, channel_id: str
    ) -> DropsHighlightServiceAvailableDropsResponse:
        """
        Gets the ids of all drops that are available.
        :param channel_id: The id of the channel to check.
        :return: The response.
        :raises RetryError: If one or more errors occurred while attempting the request.
        """
        json_data = copy.deepcopy(GQLOperations.DropsHighlightService_AvailableDrops)
        json_data["variables"] = {"channelID": channel_id}
        return self.post_gql_request_single(
            GQLOperations.DropsHighlightService_AvailableDrops["operationName"],
            json_data,
            self.parser.parse_drops_highlight_service_available_drops,
        )

    def get_channel_drop_campaigns_progress(
        self, channel_id: str, before_send: Callable[[], object] | None = None
    ) -> DropsHighlightServiceAvailableDropsResponse:
        """
        Gets the drop campaigns of a channel from DropChannelCampaignsProgress,
        the first source of a channel's campaigns; get_available_drops is the fallback.
        :param channel_id: The id of the channel to check.
        :param before_send: Called right before each send (see post_gql_request_single).
        :return: The response.
        :raises RetryError: If one or more errors occurred while attempting the request.
        """
        json_data = copy.deepcopy(GQLOperations.DropChannelCampaignsProgress)
        json_data["variables"] = {"channelID": channel_id}
        return self.post_gql_request_single(
            GQLOperations.DropChannelCampaignsProgress["operationName"],
            json_data,
            self.parser.parse_drop_channel_campaigns_progress,
            before_send=before_send,
        )

    def get_reward_track_selections(self, tracks: list[str]) -> dict[str, str]:
        """
        Reads which lane the account selected on each quest track, with the
        hand-written RewardTrackSelections query. Only reads: the miner never
        changes the account's selection.
        :param tracks: The track IDs, as reward groups name them.
        :return: {track: lane} for the tracks asked for that Twitch listed.
            A track asked for that a good answer leaves out has no lane
            selected. Entries for tracks not asked for are ignored.
        :raises RetryError: If the request failed.
        :raises InvalidJsonShapeException: If the answer carries errors, has
            no trackSelections list, or an entry isn't an object with a
            non-empty track and lane, or names a track twice with two lanes.
            Any of these makes the whole answer unknown, not "no lane".
        """
        json_data = copy.deepcopy(GQLOperations.RewardTrackSelections)
        json_data["variables"] = {"tracks": list(tracks)}
        response = self.post_gql_request_raw(
            GQLOperations.RewardTrackSelections["operationName"], json_data
        )
        if response.get("errors"):
            # Partial data can leave out a track that has a selection.
            raise InvalidJsonShapeException(
                ["errors"], f"the answer carries errors: {response['errors']}"
            )
        data = response.get("data")
        entries = data.get("trackSelections") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            raise InvalidJsonShapeException(
                ["trackSelections", "data"], "list expected"
            )
        asked = set(tracks)
        lanes: dict[str, str] = {}
        for index, entry in enumerate(entries):
            track = entry.get("track") if isinstance(entry, dict) else None
            lane = entry.get("lane") if isinstance(entry, dict) else None
            if not isinstance(track, str) or not track:
                raise InvalidJsonShapeException(
                    [index, "trackSelections", "data"], "entry without a track"
                )
            if not isinstance(lane, str) or not lane:
                raise InvalidJsonShapeException(
                    [index, "trackSelections", "data"], "entry without a lane"
                )
            if track not in asked:
                continue
            if lanes.setdefault(track, lane) != lane:
                raise InvalidJsonShapeException(
                    [index, "trackSelections", "data"],
                    f"track {track} is named with two lanes",
                )
        return lanes

    def get_drop_current_session(self, channel_id: str) -> DropCurrentSessionResponse:
        """Get the account's current drop progress for a watched channel.

        One attempt only: the drops sync falls back to a full Inventory read
        on the same pass when this fails, so retrying here would only send
        more failing requests and delay that fallback.
        """
        json_data = copy.deepcopy(GQLOperations.DropCurrentSessionContext)
        json_data["variables"] = {"channelID": channel_id, "channelLogin": ""}
        return self.post_gql_request_single(
            GQLOperations.DropCurrentSessionContext["operationName"],
            json_data,
            self.parser.parse_drop_current_session_response,
            attempt_strategy=DROP_SESSION_ATTEMPT_STRATEGY,
        )

    def get_inventory(self) -> InventoryResponse:
        """
        Gets the user's Inventory.
        :return: The response.
        :raises RetryError: If one or more errors occurred while attempting the request.
        """
        return self.post_gql_request_single(
            GQLOperations.Inventory["operationName"],
            GQLOperations.Inventory,
            self.parser.parse_inventory_response,
        )

    def get_viewer_drops_dashboard(
        self, before_send: Callable[[], object] | None = None
    ) -> ViewerDropsDashboardResponse:
        """
        Gets the viewer drops dashboard.
        :param before_send: Called right before each send (see post_gql_request_single).
        :return: The response.
        :raises RetryError: If one or more errors occurred while attempting the request.
        """
        return self.post_gql_request_single(
            GQLOperations.ViewerDropsDashboard["operationName"],
            GQLOperations.ViewerDropsDashboard,
            self.parser.parse_viewer_drops_dashboard_response,
            before_send=before_send,
        )

    def get_drop_campaign_details(
        self, campaign_ids: list[str]
    ) -> list[DropCampaignDetailsResponse]:
        """
        Gets the drop campaign details for the campaigns with the given ids.
        :param campaign_ids: The ids of the campaigns.
        :return: The response.
        :raises RetryError: If one or more errors occurred while attempting the request(s).
        """
        result = []
        # Batch the requests into chunks of 20
        chunks = create_chunks(campaign_ids, 20)
        for chunk in chunks:
            json_data = []
            for campaign in chunk:
                json_data.append(copy.deepcopy(GQLOperations.DropCampaignDetails))
                json_data[-1]["variables"] = {
                    "dropID": campaign,
                    "channelLogin": f"{self.client_session.login.get_user_id()}",
                }

            response = self.post_gql_request_batch(
                GQLOperations.DropCampaignDetails["operationName"],
                json_data,
                self.parser.parse_drop_campaign_details_response,
            )

            if not isinstance(response, list):
                logger.debug("Unexpected campaigns response format, skipping chunk")
                continue
            for item in response:
                if item is not None:
                    result.append(item)
        return result

    def get_drop_campaign_data(self, campaign_ids: list[str]) -> list[dict]:
        """Return complete campaign data from Twitch's campaign-details query.

        Unlike the typed campaign response, this preserves every field Twitch
        returned. In particular, badge rewards can be identified with
        ``benefitEdges[].benefit.distributionType == "BADGE"``.
        """
        return [
            response.raw_campaign
            for response in self.get_drop_campaign_details(campaign_ids)
            if response.raw_campaign
        ]

    def claim_drop_rewards(self, drop_instance_id: str) -> DropsPageClaimDropsResponse:
        """
        Claims the rewards for the drop with the given id.
        :param drop_instance_id: The id of the drop.
        :return: The response.
        :raises RetryError: If one or more errors occurred while attempting the request.
        """
        return self.__claim_drop_rewards(
            drop_instance_id, self.parser.parse_drop_page_claim_drop_rewards
        )

    def claim_reward_group_rewards(
        self, drop_instance_id: str
    ) -> DropsPageClaimDropsResponse:
        """
        Claims the rewards of a reward group (quest) with the given claim id.
        The same request as claim_drop_rewards, but an answer whose
        claimDropRewards payload has no status is returned (status None,
        claim_present True) instead of failing as malformed.
        :param drop_instance_id: The claim id of the reward group.
        :return: The response.
        :raises RetryError: If one or more errors occurred while attempting the request.
        """
        return self.__claim_drop_rewards(
            drop_instance_id, self.parser.parse_reward_group_claim_drop_rewards
        )

    def __claim_drop_rewards(self, drop_instance_id: str, parse):
        json_data = copy.deepcopy(GQLOperations.DropsPage_ClaimDropRewards)
        json_data["variables"] = {"input": {"dropInstanceID": drop_instance_id}}
        return self.post_gql_request_single(
            GQLOperations.DropsPage_ClaimDropRewards["operationName"],
            json_data,
            parse,
            # A claim that failed is not sent again once the miner stops.
            should_stop=getattr(self, "claims_cancelled", None),
            # A stop also ends the wait before a retry.
            wait=getattr(self, "claims_wait", None),
        )

    def get_user_points_contribution(
        self, username: str
    ) -> UserPointsContributionResponse:
        """
        Gets the user points contribution for streamer with the given username.
        :param username: The username of the streamer.
        :return: The response.
        :raises RetryError: If one or more errors occurred while attempting the request.
        """
        json_data = copy.deepcopy(GQLOperations.UserPointsContribution)
        json_data["variables"] = {"channelLogin": username}
        return self.post_gql_request_single(
            GQLOperations.UserPointsContribution["operationName"],
            json_data,
            self.parser.parse_user_points_contribution,
        )

    def contribute_to_community_goal(
        self, channel_id, goal_id, amount
    ) -> ContributeToCommunityGoalResponse:
        """
        Contributes the given amount of channel points to the given community goal.
        :param channel_id: The id of the channel running the goal.
        :param goal_id: The id of the goal.
        :param amount: The amount to contribute.
        :raises RetryError: If one or more errors occurred while attempting the request.
        """
        json_data = copy.deepcopy(GQLOperations.ContributeCommunityPointsCommunityGoal)
        json_data["variables"] = {
            "input": {
                "amount": amount,
                "channelID": channel_id,
                "goalID": goal_id,
                "transactionID": token_hex(16),
            }
        }
        return self.post_gql_request_single(
            GQLOperations.ContributeCommunityPointsCommunityGoal["operationName"],
            json_data,
            self.parser.parse_contribute_community_points_community_goal,
        )


class GQLFactory:
    """Factory class for creating GQL objects."""

    def __init__(
        self,
        attempt_strategy: AttemptStrategy | None = None,
        parser: Parser | None = None,
        post_request: PostRequest | None = None,
    ):
        self.attempt_strategy = attempt_strategy
        self.parser = parser
        self.post_request = post_request

    def create(self, client_session: ClientSession) -> GQL:
        """
        Creates a new GQL instance.
        :param client_session: The ClientSession for the instance.
        :return: The instance.
        """
        return GQL(
            client_session, self.attempt_strategy, self.parser, self.post_request
        )
