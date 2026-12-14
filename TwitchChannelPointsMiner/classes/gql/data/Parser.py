import copy
import datetime
from typing import Any, Callable, ContextManager, TypeVar, cast

from TwitchChannelPointsMiner.classes.entities.Campaign import (
    campaign_from_channel_progress,
)
from TwitchChannelPointsMiner.classes.gql.data.response import (
    ChannelPointsContext,
    Drops,
    PlaybackAccessToken,
    Predictions,
    RewardList,
    StreamLiveStatus,
)
from TwitchChannelPointsMiner.classes.gql.data.response.BroadcastSettings import (
    BroadcastSettings,
    GameBroadcastSettings,
)
from TwitchChannelPointsMiner.classes.gql.data.response.ChannelFollows import (
    ChannelFollowsResponse,
    Follow,
)
from TwitchChannelPointsMiner.classes.gql.data.response.ChannelPointsContext import (
    ChannelPointsContextResponse,
    ContributeToCommunityGoalResponse,
)
from TwitchChannelPointsMiner.classes.gql.data.response.Drops import (
    DropsHighlightServiceAvailableDropsResponse,
    InventoryResponse,
)
from TwitchChannelPointsMiner.classes.gql.data.response.Error import Error
from TwitchChannelPointsMiner.classes.gql.data.response.GetIdFromLogin import (
    GetIdFromLoginResponse,
)
from TwitchChannelPointsMiner.classes.gql.data.response.ModView import (
    ModViewChannelResponse,
)
from TwitchChannelPointsMiner.classes.gql.data.response.Pagination import (
    Edge,
    PageInfo,
    Paginated,
)
from TwitchChannelPointsMiner.classes.gql.data.response.PlaybackAccessToken import (
    PlaybackAccessTokenResponse,
)
from TwitchChannelPointsMiner.classes.gql.data.response.Stream import Stream, Tag
from TwitchChannelPointsMiner.classes.gql.data.response.VideoPlayerStreamInfoOverlayChannel import (
    User,
    VideoPlayerStreamInfoOverlayChannelResponse,
)
from TwitchChannelPointsMiner.classes.gql.Errors import (
    GQLResponseErrors,
    InvalidJsonShapeException,
)

T = TypeVar("T")


class JsonParentContext(ContextManager):
    """Context Manager that appends the parent name to InvalidJsonShapeExceptions"""

    def __init__(self, name: str | int):
        self.name = name

    def __exit__(self, exc_type, exc_val, exc_tb):
        if isinstance(exc_val, InvalidJsonShapeException):
            exc_val.path.append(self.name)


def describe_value(value: Any) -> str:
    # Omit the types for None, dict, and list as the latter would be too much to print
    if value is None:
        return "None"

    if isinstance(value, dict):
        return "dict"

    if isinstance(value, list):
        return "list"

    return f"type: '{type(value).__name__}', value: '{repr(value)}'"


def expect_is_type(value: Any, _type: type[T]) -> T:
    """
    Parser that checks that the value is a given type then returns it as that type.
    :param value: The value to check.
    :param _type: The expected type of the value.
    :return: The value as the given type.
    """
    if not isinstance(value, _type):
        raise InvalidJsonShapeException(
            [], f"{_type.__name__} expected, got {describe_value(value)}"
        )
    return value


def expect_dict(value: Any) -> dict:
    """
    Parser that checks that the value is a dict then returns it.
    :raises InvalidJsonShapeException: if the value is not a dict
    """
    return expect_is_type(value, dict)


def expect_list(value: Any) -> list:
    """
    Parser that checks that the value is a list then returns it.
    :raises InvalidJsonShapeException: if the value is not a list.
    """
    return expect_is_type(value, list)


def expect_str(value: Any) -> str:
    """
    Parser that checks that the value is a string then returns it.
    :raises InvalidJsonShapeException: if the value is not a string.
    """
    return expect_is_type(value, str)


def expect_int(value: Any) -> int:
    """
    Parser that checks that the value is an int then returns it.
    :raises InvalidJsonShapeException: if the value is not an int.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidJsonShapeException(
            [], f"int expected, got {describe_value(value)}"
        )
    return value


def expect_number(value: Any) -> float:
    """Parse a JSON number while rejecting booleans and numeric strings."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidJsonShapeException(
            [], f"number expected, got {describe_value(value)}"
        )
    return float(value)


def expect_bool(value: Any) -> bool:
    """
    Parser that checks that the value is a bool then returns it.
    :raises InvalidJsonShapeException: if the value is not a bool.
    """
    return expect_is_type(value, bool)


def expect_iso_8601(value: Any) -> datetime.datetime:
    """
    Parser that checks that the value is a valid ISO8601 string and returns it as a datetime.
    :raises InvalidJsonShapeException: if the value is not a valid ISO8601 string.
    """
    value = expect_str(value)

    for fmt in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            return datetime.datetime.strptime(value, fmt)
        except ValueError:
            continue
    raise InvalidJsonShapeException([], f"time data '{value}' does not match format")


def parse_expected_value(
    source: dict, property_name: str, type_parser: Callable[[Any], T]
) -> T:
    """
    Parses a value, with the given property name, in the given dict, and parses it using the given parser.
    :param source: The parent object, containing the value to parse.
    :param property_name: The property name of the value to parse.
    :param type_parser: A parser for the type of the value.
    :return: The parsed value.
    :raises InvalidJsonShapeException: if the property is not in the dict or the value cannot be parsed.
    """
    if property_name not in source:
        raise InvalidJsonShapeException([property_name], "value is not present")
    with JsonParentContext(property_name):
        return type_parser(source[property_name])


def parse_value(
    source: dict,
    property_name: str,
    type_parser: Callable[[Any], T],
    default: T | None = None,
) -> T | None:
    """
    Parses a value, with the given property name, in the given dict, and parses it using the given parser. The property
    may not exist in the source, in which case we return the default value.
    :param source: The parent object, containing the value to parse.
    :param property_name: The property name of the value to parse.
    :param type_parser: A parser for the type of the value.
    :param default: The default value to return if the value cannot be found (defaults to None).
    :return: The parsed value or the default if the property cannot be found.
    """
    if property_name not in source:
        return default
    with JsonParentContext(property_name):
        return type_parser(source[property_name])


def list_parser(value_type_parser: Callable[[Any], T]) -> Callable[[Any], list[T]]:
    """
    Returns a parser function that parses a value as a list and each item in the list using the given parser.
    :param value_type_parser: The parser for each value in the list.
    :return: The list parser function.
    """

    def inner_parser(source: Any) -> list[T]:
        expect_list(source)
        parsed = []
        for index, item in enumerate(source):
            with JsonParentContext(index):
                parsed.append(value_type_parser(item))
        return parsed

    return inner_parser


def optional_parser(
    value_type_parser: Callable[[Any], T],
) -> Callable[[Any], T | None]:
    """
    Returns a parser function that parses a value as either None or using the given parser.
    :param value_type_parser: The parser for the type of the value.
    :return: The parser function.
    """

    def inner_parser(value: Any) -> T | None:
        if value is None:
            return None
        else:
            return value_type_parser(value)

    return inner_parser


def dig(value: Any, path: list[str], and_then: Callable[[Any], T]) -> T:
    """
    Utility to "dig" down into a JSON structure using a list of property names.
    :param value: The root value.
    :param path: The path to find.
    :param and_then: What to do with the value once found.
    :return: The value at the end of the path.
    """
    if len(path) == 0:
        return and_then(value)
    expect_dict(value)
    next_value = parse_expected_value(value, path[0], expect_dict)
    with JsonParentContext(path[0]):
        return dig(next_value, path[1:], and_then)


# Parsers for GQL response types


def error_parser(value: Any) -> Error:
    expect_dict(value)
    message = parse_expected_value(value, "message", expect_str)
    recoverable = message in [
        "service timeout",
        "service unavailable",
        "service error",
        "context deadline exceeded",
    ]

    def parse_path_item(item):
        if isinstance(item, (str, int)):
            return item
        raise InvalidJsonShapeException([], "path item must be a string or integer")

    return Error(
        recoverable, message, parse_value(value, "path", list_parser(parse_path_item))
    )


def page_info_parser(value: Any) -> PageInfo:
    return PageInfo(
        has_next_page=parse_expected_value(value, "hasNextPage", expect_bool),
        start_cursor=parse_value(value, "startCursor", expect_str),
        end_cursor=parse_value(value, "endCursor", expect_str),
    )


def paginated_parser(
    value_parser: Callable[[Any], T],
) -> Callable[[Any], Paginated[T]]:
    """
    Gets a parser for Paginated values.
    :param value_parser: The parser for the `node` of the paginated data.
    :return: The Paginated data.
    """

    def edge_parser(edge: Any) -> Edge[T]:
        cursor = parse_expected_value(edge, "cursor", expect_str)
        node = parse_expected_value(edge, "node", value_parser)
        return Edge(cursor, node)

    def inner_parser(container: Any) -> Paginated[T]:
        edges = parse_expected_value(container, "edges", list_parser(edge_parser))
        page_info = parse_expected_value(container, "pageInfo", page_info_parser)
        return Paginated(edges, page_info)

    return inner_parser


def tag_parser(value: Any) -> Tag:
    expect_dict(value)
    return Tag(
        _id=parse_expected_value(value, "id", expect_str),
        localized_name=parse_expected_value(value, "localizedName", expect_str),
    )


def game_parser(value: Any) -> GameBroadcastSettings:
    expect_dict(value)
    return GameBroadcastSettings(
        _id=parse_expected_value(value, "id", expect_str),
        display_name=parse_expected_value(value, "displayName", expect_str),
        name=parse_expected_value(value, "name", expect_str),
    )


def broadcast_settings_parser(value: Any) -> BroadcastSettings:
    expect_dict(value)
    return BroadcastSettings(
        _id=parse_expected_value(value, "id", expect_str),
        title=parse_expected_value(value, "title", expect_str),
        game=parse_expected_value(value, "game", optional_parser(game_parser)),
    )


def stream_parser(value: Any) -> Stream:
    expect_dict(value)
    return Stream(
        _id=parse_expected_value(value, "id", expect_str),
        viewers_count=parse_expected_value(value, "viewersCount", expect_int),
        tags=parse_expected_value(value, "tags", list_parser(tag_parser)),
    )


def live_stream_parser(value: Any) -> StreamLiveStatus.LiveStream:
    expect_dict(value)
    return StreamLiveStatus.LiveStream(
        _id=parse_expected_value(value, "id", expect_str),
        created_at=parse_expected_value(
            value, "createdAt", optional_parser(expect_iso_8601)
        ),
    )


def watch_streak_milestone_parser(
    value: Any,
) -> RewardList.WatchStreakMilestone | None:
    expect_dict(value)
    milestone = parse_value(value, "watchStreakMilestone", optional_parser(expect_dict))
    if milestone is None:
        return None

    with JsonParentContext("watchStreakMilestone"):
        achievement_timestamp = parse_value(
            milestone, "achievementTimestamp", optional_parser(expect_iso_8601)
        )
    if achievement_timestamp is None:
        return None

    return RewardList.WatchStreakMilestone(
        value=parse_value(milestone, "value", optional_parser(expect_str)),
        achievement_timestamp=achievement_timestamp,
        expires_at=parse_value(value, "expiresAt", optional_parser(expect_iso_8601)),
    )


def user_parser(value: Any) -> User:
    expect_dict(value)
    _id = parse_expected_value(value, "id", expect_str)
    profile_url = parse_expected_value(value, "profileURL", expect_str)
    display_name = parse_expected_value(value, "displayName", expect_str)
    login = parse_expected_value(value, "login", expect_str)
    profile_image_url = parse_expected_value(value, "profileImageURL", expect_str)
    broadcast_settings = parse_expected_value(
        value, "broadcastSettings", broadcast_settings_parser
    )
    stream = parse_value(value, "stream", optional_parser(stream_parser))
    return User(
        _id=_id,
        profile_url=profile_url,
        display_name=display_name,
        login=login,
        profile_image_url=profile_image_url,
        broadcast_settings=broadcast_settings,
        stream=stream,
    )


def follow_self_follower_parser(value: Any) -> Follow.SelfEdge.Follower:
    expect_dict(value)
    return Follow.SelfEdge.Follower(
        disable_notifications=parse_expected_value(
            value, "disableNotifications", expect_bool
        ),
        followed_at=parse_expected_value(value, "followedAt", expect_iso_8601),
    )


def follow_self_edge_parser(value: Any) -> Follow.SelfEdge:
    expect_dict(value)
    return Follow.SelfEdge(
        can_follow=parse_expected_value(value, "canFollow", expect_bool),
        follower=parse_expected_value(value, "follower", follow_self_follower_parser),
    )


def follow_parser(value: Any) -> Follow:
    expect_dict(value)
    return Follow(
        _id=parse_expected_value(value, "id", expect_str),
        banner_image_url=parse_expected_value(
            value, "bannerImageURL", optional_parser(expect_str)
        ),
        display_name=parse_expected_value(value, "displayName", expect_str),
        login=parse_expected_value(value, "login", expect_str),
        profile_image_url=parse_expected_value(value, "profileImageURL", expect_str),
        _self=parse_expected_value(value, "self", follow_self_edge_parser),
    )


def authorization_parser(value: Any) -> PlaybackAccessToken.Authorization:
    expect_dict(value)
    return PlaybackAccessToken.Authorization(
        is_forbidden=parse_expected_value(value, "isForbidden", expect_bool),
        forbidden_reason_code=parse_expected_value(
            value, "forbiddenReasonCode", optional_parser(expect_str)
        ),
    )


def claim_parser(value: Any) -> ChannelPointsContext.Properties.Claim:
    expect_dict(value)
    return ChannelPointsContext.Properties.Claim(
        _id=parse_expected_value(value, "id", expect_str),
    )


def multiplier_parser(value: Any) -> ChannelPointsContext.Properties.Multiplier:
    expect_dict(value)
    return ChannelPointsContext.Properties.Multiplier(
        factor=parse_expected_value(value, "factor", expect_number),
    )


def community_points_parser(value: Any) -> ChannelPointsContext.Properties:
    expect_dict(value)
    return ChannelPointsContext.Properties(
        available_claim=parse_value(
            value, "availableClaim", optional_parser(claim_parser)
        ),
        balance=parse_value(value, "balance", expect_int),
        active_multipliers=parse_value(
            value, "activeMultipliers", list_parser(multiplier_parser), []
        )
        or [],
    )


def channel_self_edge_parser(
    value: Any,
) -> ChannelPointsContext.Channel.ChannelSelfEdge:
    expect_dict(value)
    return ChannelPointsContext.Channel.ChannelSelfEdge(
        community_points=parse_expected_value(
            value, "communityPoints", optional_parser(community_points_parser)
        ),
    )


def community_goal_parser(value: Any) -> ChannelPointsContext.CommunityGoal:
    expect_dict(value)
    return ChannelPointsContext.CommunityGoal(
        amount_needed=parse_expected_value(value, "amountNeeded", expect_int),
        _id=parse_expected_value(value, "id", expect_str),
        is_in_stock=parse_expected_value(value, "isInStock", expect_bool),
        per_stream_user_maximum_contribution=parse_expected_value(
            value, "perStreamUserMaximumContribution", expect_int
        ),
        points_contributed=parse_expected_value(value, "pointsContributed", expect_int),
        status=parse_expected_value(value, "status", expect_str),
        title=parse_expected_value(value, "title", expect_str),
    )


def community_points_settings_parser(
    value: Any,
) -> ChannelPointsContext.CommunityPointsSettings:
    expect_dict(value)
    return ChannelPointsContext.CommunityPointsSettings(
        goals=parse_expected_value(value, "goals", list_parser(community_goal_parser))
    )


def channel_parser(value: Any) -> ChannelPointsContext.Channel:
    expect_dict(value)
    return ChannelPointsContext.Channel(
        _id=parse_value(value, "id", expect_str),
        edge=parse_value(value, "self", optional_parser(channel_self_edge_parser)),
        community_points_settings=parse_value(
            value,
            "communityPointsSettings",
            optional_parser(community_points_settings_parser),
        ),
    )


def community_parser(value: Any) -> ChannelPointsContext.CommunityUser:
    expect_dict(value)
    return ChannelPointsContext.CommunityUser(
        _id=parse_value(value, "id", expect_str),
        display_name=parse_value(value, "displayName", expect_str),
        channel=parse_expected_value(value, "channel", optional_parser(channel_parser)),
    )


def prediction_error_parser(value: Any) -> Predictions.Error:
    expect_dict(value)
    return Predictions.Error(
        code=parse_expected_value(value, "code", expect_str),
    )


def time_based_drop_self_edge_parser(
    value: Any,
) -> Drops.TimeBasedDropInProgress.SelfEdge:
    expect_dict(value)
    return Drops.TimeBasedDropInProgress.SelfEdge(
        has_preconditions_met=parse_expected_value(
            value, "hasPreconditionsMet", expect_bool
        ),
        current_minutes_watched=parse_expected_value(
            value, "currentMinutesWatched", expect_int
        ),
        current_subs=parse_expected_value(value, "currentSubs", expect_int),
        drop_instance_id=parse_expected_value(
            value, "dropInstanceID", optional_parser(expect_str)
        ),
        is_claimed=parse_expected_value(value, "isClaimed", expect_bool),
    )


def drop_benefits_parser(value: Any) -> list[str]:
    expect_list(value)
    benefits = []
    for index, edge in enumerate(value):
        with JsonParentContext(index):
            benefit = parse_expected_value(edge, "benefit", expect_dict)
            with JsonParentContext("benefit"):
                benefits.append(parse_expected_value(benefit, "name", expect_str))
    return benefits


def time_based_drop_details_parser(value: Any) -> Drops.TimeBasedDropDetails:
    expect_dict(value)
    return Drops.TimeBasedDropDetails(
        _id=parse_expected_value(value, "id", expect_str),
        name=parse_expected_value(value, "name", expect_str),
        end_at=parse_expected_value(value, "endAt", expect_iso_8601),
        start_at=parse_expected_value(value, "startAt", expect_iso_8601),
        benefits=parse_expected_value(value, "benefitEdges", drop_benefits_parser),
        required_minutes_watched=parse_expected_value(
            value, "requiredMinutesWatched", expect_int
        ),
        required_subs=parse_expected_value(value, "requiredSubs", expect_int),
    )


def drop_campaign_dashboard_parser(value: Any) -> Drops.DropCampaignDashboard:
    expect_dict(value)
    return Drops.DropCampaignDashboard(
        _id=parse_expected_value(value, "id", expect_str),
        status=parse_expected_value(value, "status", expect_str),
    )


def drops_game_details_parser(value: Any) -> Drops.GameDetails:
    expect_dict(value)
    return Drops.GameDetails(
        _id=parse_expected_value(value, "id", expect_str),
        slug=parse_expected_value(value, "slug", expect_str),
        display_name=parse_expected_value(value, "displayName", expect_str),
    )


def time_based_drop_in_progress_parser(value: Any) -> Drops.TimeBasedDropInProgress:
    expect_dict(value)
    return Drops.TimeBasedDropInProgress(
        _id=parse_expected_value(value, "id", expect_str),
        name=parse_expected_value(value, "name", expect_str),
        end_at=parse_expected_value(value, "endAt", expect_iso_8601),
        start_at=parse_expected_value(value, "startAt", expect_iso_8601),
        benefits=parse_expected_value(value, "benefitEdges", drop_benefits_parser),
        required_minutes_watched=parse_expected_value(
            value, "requiredMinutesWatched", expect_int
        ),
        required_subs=parse_expected_value(value, "requiredSubs", expect_int),
        self_edge=parse_expected_value(value, "self", time_based_drop_self_edge_parser),
    )


def drop_campaign_in_progress_parser(value: Any) -> Drops.DropCampaignInProgress:
    expect_dict(value)
    return Drops.DropCampaignInProgress(
        _id=parse_expected_value(value, "id", expect_str),
        time_based_drops=parse_expected_value(
            value, "timeBasedDrops", list_parser(time_based_drop_in_progress_parser)
        ),
    )


def drop_campaign_details_parser(value: Any) -> Drops.DropCampaignDetails:
    expect_dict(value)
    allow = parse_expected_value(value, "allow", expect_dict)
    # We only want the ids of allow channels, if they exist
    allow_channel_ids: list[str] | None = None
    with JsonParentContext("allow"):
        channels = parse_expected_value(allow, "channels", optional_parser(expect_list))
        if channels is not None:
            allow_channel_ids = []
            with JsonParentContext("channels"):
                for index, channel in enumerate(channels):
                    with JsonParentContext(index):
                        allow_channel_ids.append(
                            parse_expected_value(channel, "id", expect_str)
                        )
    return Drops.DropCampaignDetails(
        _id=parse_expected_value(value, "id", expect_str),
        name=parse_expected_value(value, "name", expect_str),
        status=parse_expected_value(value, "status", expect_str),
        game=parse_expected_value(value, "game", drops_game_details_parser),
        allow_channel_ids=allow_channel_ids,
        start_at=parse_expected_value(value, "startAt", expect_iso_8601),
        end_at=parse_expected_value(value, "endAt", expect_iso_8601),
        time_based_drops=parse_expected_value(
            value, "timeBasedDrops", list_parser(time_based_drop_details_parser)
        ),
    )


def goal_contribution_parser(value: Any) -> ChannelPointsContext.GoalContribution:
    expect_dict(value)
    goal = parse_expected_value(value, "goal", expect_dict)
    with JsonParentContext("goal"):
        goal_id = parse_expected_value(goal, "id", expect_str)

    return ChannelPointsContext.GoalContribution(
        _id=goal_id,
        user_points_contributed_this_stream=parse_expected_value(
            value, "userPointsContributedThisStream", expect_int
        ),
    )


class Parser:
    """Class that can parse responses from the Twitch GQL API."""

    # The lanes selected on the account (a RewardCampaign.TrackSelections)
    # that quests in channel listings are converted with. Twitch sets it on
    # its own GQL's parser; None decides lanes as if no selection were known.
    track_selections = None
    # The quests tied to one game (a RewardCampaign.QuestParticipation),
    # which channel listings convert as quests, not as Drop campaigns of
    # their game. Twitch sets it like track_selections; None knows none.
    game_tied_quests = None

    def parse_base_response(
        self, response: Any, expect_no_errors: bool
    ) -> tuple[list[Error], str, dict]:
        """
        Minimal parser for a base GQL response. Gets the `errors` and `data` fields and the `operationName` in
        `extensions`.
        :param response: The response to parse.
        :param expect_no_errors: Whether to expect errors.
        :return: A tuple of a list of any errors, the operation name, and the data dict.
        :raises GQLResponseErrors: If `expect_no_errors` is True and errors were found.
        """
        response_dict = expect_dict(response)
        if response_dict == {}:
            raise InvalidJsonShapeException([], "response was empty")
        # The cast only types the empty default for mypy, which can't infer it.
        errors = parse_value(
            response_dict, "errors", list_parser(error_parser), cast("list[Error]", [])
        )
        extensions: dict = (
            parse_value(response_dict, "extensions", expect_dict, {}) or {}
        )
        with JsonParentContext("extensions"):
            # Never None: a missing name gives the default, any other
            # non-string raises.
            operation_name = cast(
                str, parse_value(extensions, "operationName", expect_str, "unknown")
            )
        if expect_no_errors and errors is not None and len(errors) > 0:
            raise GQLResponseErrors(operation_name, errors)
        data = parse_value(response_dict, "data", expect_dict)
        return errors or [], operation_name, data or {}

    def parse_stream_live_status_response(self, response: Any):
        """
        Parses responses to WithIsStreamLiveQuery requests.
        :param response: The response to parse.
        :return: The live stream status, including the broadcast creation time.
        :raises: GQLError: If the response contains errors or there is an issue parsing the response.
        """
        _, _, data = self.parse_base_response(response, True)
        with JsonParentContext("data"):
            user = parse_expected_value(data, "user", optional_parser(expect_dict))
            if user is None:
                return StreamLiveStatus.StreamLiveStatusResponse(None, None)
            with JsonParentContext("user"):
                return StreamLiveStatus.StreamLiveStatusResponse(
                    channel_id=parse_value(user, "id", expect_str),
                    stream=parse_value(
                        user, "stream", optional_parser(live_stream_parser)
                    ),
                )

    def parse_reward_list_response(self, response: Any):
        """
        Parses responses to RewardList requests.
        :param response: The response to parse.
        :return: The viewer's watch-streak milestone for the requested channel.
        :raises: GQLError: If the response contains errors or there is an issue parsing the response.
        """
        _, _, data = self.parse_base_response(response, True)
        with JsonParentContext("data"):
            channel = parse_expected_value(
                data, "channel", optional_parser(expect_dict)
            )
            if channel is None:
                return RewardList.RewardListResponse(None)
            with JsonParentContext("channel"):
                channel_self = parse_value(
                    channel, "self", optional_parser(expect_dict)
                )
                if channel_self is None:
                    return RewardList.RewardListResponse(None)
                with JsonParentContext("self"):
                    return RewardList.RewardListResponse(
                        watch_streak_milestone=parse_value(
                            channel_self,
                            "watchStreakMilestone",
                            optional_parser(watch_streak_milestone_parser),
                        )
                    )

    def parse_video_player_stream_info_overlay_channel_data(self, response: Any):
        """
        Parses responses to VideoPlayerStreamInfoOverlayChannel requests.
        :param response: The response to parse.
        :return: The parsed response.
        :raises: GQLError: If the response contains errors or there is an issue parsing the response.
        """
        _, _, data = self.parse_base_response(response, True)
        with JsonParentContext("data"):
            return VideoPlayerStreamInfoOverlayChannelResponse(
                user=parse_expected_value(data, "user", optional_parser(user_parser)),
            )

    def parse_get_id_from_login_response(self, response: Any):
        """
        Parses responses to GetIDFromLogin requests.
        :param response: The response to parse.
        :return: The parsed response.
        :raises: GQLError: If the response contains errors or there is an issue parsing the response.
        """
        _, _, data = self.parse_base_response(response, True)
        with JsonParentContext("data"):
            user = parse_expected_value(data, "user", optional_parser(expect_dict))
            if user is None:
                return GetIdFromLoginResponse(_id="")
            return GetIdFromLoginResponse(
                _id=parse_expected_value(user, "id", expect_str)
            )

    def parse_mod_view_channel_response(self, response: Any):
        _, _, data = self.parse_base_response(response, True)
        with JsonParentContext("data"):
            user = parse_expected_value(data, "user", optional_parser(expect_dict))
            if user is None:
                return ModViewChannelResponse(None)
            with JsonParentContext("user"):
                viewer = parse_expected_value(
                    user, "self", optional_parser(expect_dict)
                )
                if viewer is None:
                    return ModViewChannelResponse(None)
                with JsonParentContext("self"):
                    return ModViewChannelResponse(
                        parse_expected_value(viewer, "isModerator", expect_bool)
                    )

    def parse_channel_follows_response(self, response: Any):
        """
        Parses responses to ChannelFollows requests.
        :param response: The response to parse.
        :return: The parsed response.
        :raises: GQLError: If the response contains errors or there is an issue parsing the response.
        """
        _, _, data = self.parse_base_response(response, True)
        with JsonParentContext("data"):
            user = parse_expected_value(data, "user", expect_dict)
            with JsonParentContext("user"):
                # Ignore the user layer, we don't need it right now
                return ChannelFollowsResponse(
                    _id=parse_expected_value(user, "id", expect_str),
                    follows=parse_expected_value(
                        user, "follows", paginated_parser(follow_parser)
                    ),
                )

    def parse_join_raid_response(self, response: Any):
        """
        Parses responses to JoinRaid requests.
        :param response: The response to parse.
        :raises: GQLError: If the response contains errors or there is an issue parsing the response.
        """
        self.parse_base_response(response, True)

    def parse_playback_access_token_response(self, response: Any):
        """
        Parses responses to PlaybackAccessToken requests.
        :param response: The response to parse.
        :return: The parsed response.
        :raises: GQLError: If the response contains errors or there is an issue parsing the response.
        """
        _, _, data = self.parse_base_response(response, True)
        with JsonParentContext("data"):
            # Ignore streamPlaybackAccessToken, it's the only value in data
            stream_playback_access_token = parse_expected_value(
                data, "streamPlaybackAccessToken", expect_dict
            )
            with JsonParentContext("streamPlaybackAccessToken"):
                return PlaybackAccessTokenResponse(
                    value=parse_expected_value(
                        stream_playback_access_token, "value", expect_str
                    ),
                    signature=parse_expected_value(
                        stream_playback_access_token, "signature", expect_str
                    ),
                    authorization=parse_expected_value(
                        stream_playback_access_token,
                        "authorization",
                        authorization_parser,
                    ),
                )

    def parse_channel_points_context_response(self, response: Any):
        """
        Parses responses to ChannelPointsContext requests.
        :param response: The response to parse.
        :return: The parsed response.
        :raises: GQLError: If the response contains errors or there is an issue parsing the response.
        """
        _, _, data = self.parse_base_response(response, True)
        with JsonParentContext("data"):
            return ChannelPointsContextResponse(
                community=parse_expected_value(
                    data, "community", optional_parser(community_parser)
                ),
            )

    def parse_make_prediction_response(self, response: Any):
        """
        Parses responses to MakePrediction requests.
        :param response: The response to parse.
        :return: The parsed response.
        :raises: GQLError: If the response contains errors or there is an issue parsing the response.
        """
        _, _, data = self.parse_base_response(response, True)
        with JsonParentContext("data"):
            make_prediction = parse_expected_value(data, "makePrediction", expect_dict)
            with JsonParentContext("makePrediction"):
                # Ignore makePrediction, it's the only value in data
                return Predictions.MakePredictionResponse(
                    error=parse_expected_value(
                        make_prediction,
                        "error",
                        optional_parser(prediction_error_parser),
                    ),
                )

    def parse_claim_community_points_response(self, response: Any):
        """
        Parses responses to ClaimCommunityPoints requests.
        :param response: The response to parse.
        :raises: GQLError: If the response contains errors or there is an issue parsing the response.
        """
        self.parse_base_response(response, True)

    def parse_community_moment_callout_claim_response(self, response: Any):
        """
        Parses responses to CommunityMomentCalloutClaims requests.
        :param response: The response to parse.
        :raises: GQLError: If the response contains errors or there is an issue parsing the response.
        """
        self.parse_base_response(response, True)

    def parse_drops_highlight_service_available_drops(self, response: Any):
        """
        Parses responses to DropsHighlightServiceAvailableDrops requests.
        :param response: The response to parse.
        :return: The parsed response.
        :raises: GQLError: If the response contains errors or there is an issue parsing the response.
        """
        _, _, data = self.parse_base_response(response, True)
        # We're only interested in the ids
        with JsonParentContext("data"):
            channel = parse_expected_value(data, "channel", expect_dict)
            with JsonParentContext("channel"):
                viewer_drop_campaigns = parse_expected_value(
                    channel, "viewerDropCampaigns", optional_parser(expect_list)
                )
                ids = []
                campaigns = []
                if viewer_drop_campaigns is not None:
                    for index, campaign in enumerate(viewer_drop_campaigns):
                        with JsonParentContext(index):
                            ids.append(parse_expected_value(campaign, "id", expect_str))
                            campaigns.append(copy.deepcopy(campaign))
                return DropsHighlightServiceAvailableDropsResponse(
                    ids,
                    campaigns,
                    campaigns_available=viewer_drop_campaigns is not None,
                )

    def parse_drop_channel_campaigns_progress(self, response: Any):
        """
        Parses responses to DropChannelCampaignsProgress requests.
        Each campaign is converted to the listing shape by
        campaign_from_channel_progress; malformed ones are dropped.
        :param response: The response to parse.
        :return: The parsed response.
        :raises: GQLError: If the response contains errors or there is an issue parsing the response.
        """
        _, _, data = self.parse_base_response(response, True)
        with JsonParentContext("data"):
            progress_campaigns = parse_expected_value(
                data, "channelDropCampaignsProgress", optional_parser(expect_list)
            )
            campaigns = []
            # Every campaign the tray lists, those the conversion leaves out
            # included (a quest whose groups all await a lane selection, say):
            # what the tray says of the game-tied quests (#563).
            listed_ids = []
            if progress_campaigns is not None:
                for campaign in progress_campaigns:
                    if isinstance(campaign, dict) and campaign.get("id") not in [
                        None,
                        "",
                    ]:
                        listed_ids.append(str(campaign["id"]))
                    converted = campaign_from_channel_progress(
                        campaign,
                        track_selections=self.track_selections,
                        game_tied_quests=self.game_tied_quests,
                    )
                    if converted is not None:
                        campaigns.append(converted)
            return DropsHighlightServiceAvailableDropsResponse(
                [campaign["id"] for campaign in campaigns],
                campaigns,
                campaigns_available=progress_campaigns is not None,
                listed_campaign_ids=listed_ids,
            )

    def parse_drop_current_session_response(self, response: Any):
        response = expect_dict(response)
        if response.get("errors"):
            # GraphQL may null data entirely, or return partial session data.
            # Both are failures; retain the errors without parsing the session.
            errors, _, _ = self.parse_base_response({**response, "data": {}}, False)
            return Drops.DropCurrentSessionResponse(errors=errors)
        _, _, data = self.parse_base_response(response, False)
        with JsonParentContext("data"):
            user = parse_expected_value(data, "currentUser", expect_dict)
            with JsonParentContext("currentUser"):
                session = parse_expected_value(
                    user, "dropCurrentSession", optional_parser(expect_dict)
                )
                if session is None:
                    return Drops.DropCurrentSessionResponse()
                # Only names History's channel for the drop: a missing or
                # odd value leaves it unknown and the minutes still count.
                channel = session.get("channel")
                channel = channel if isinstance(channel, dict) else {}
                channel_id = channel.get("id")
                channel_login = channel.get("name")
                return Drops.DropCurrentSessionResponse(
                    has_session=True,
                    channel_id=channel_id if isinstance(channel_id, str) else None,
                    channel_login=(
                        channel_login if isinstance(channel_login, str) else None
                    ),
                    drop_id=parse_value(session, "dropID", optional_parser(expect_str)),
                    current_minutes_watched=parse_value(
                        session, "currentMinutesWatched", optional_parser(expect_int)
                    ),
                    required_minutes_watched=parse_value(
                        session, "requiredMinutesWatched", optional_parser(expect_int)
                    ),
                )

    def parse_inventory_response(self, response: Any):
        """
        Parses responses to Inventory requests.
        :param response: The response to parse.
        :return: The parsed response.
        :raises: GQLError: If the response contains errors or there is an issue parsing the response.
        """
        errors, _, data = self.parse_base_response(response, False)
        # We're only interested in the campaigns
        with JsonParentContext("data"):

            def parse_inventory(inventory):
                raw_inventory = copy.deepcopy(inventory)
                campaigns = parse_value(
                    inventory,
                    "dropCampaignsInProgress",
                    optional_parser(list_parser(drop_campaign_in_progress_parser)),
                )
                return InventoryResponse(
                    campaigns, inventory=raw_inventory, errors=errors
                )

            return dig(data, ["currentUser", "inventory"], parse_inventory)

    def parse_viewer_drops_dashboard_response(self, response: Any):
        """
        Parses responses to ViewerDropsDashboard requests.
        :param response: The response to parse.
        :return: The parsed response.
        :raises: GQLError: If the response contains errors or there is an issue parsing the response.
        """
        _, _, data = self.parse_base_response(response, True)
        with JsonParentContext("data"):
            current_user = parse_expected_value(data, "currentUser", expect_dict)
            with JsonParentContext("currentUser"):
                return Drops.ViewerDropsDashboardResponse(
                    campaigns=parse_value(
                        current_user,
                        "dropCampaigns",
                        optional_parser(list_parser(drop_campaign_dashboard_parser)),
                    ),
                    raw_response=response,
                )

    def parse_drop_campaign_details_response(self, response: Any):
        """
        Parses responses to DropCampaignDetails requests.
        :param response: The response to parse.
        :return: The parsed response.
        :raises: GQLError: If the response contains errors or there is an issue parsing the response.
        """
        _, _, data = self.parse_base_response(response, True)
        # We're only interested in the campaign
        with JsonParentContext("data"):
            user = parse_expected_value(data, "user", expect_dict)
            with JsonParentContext("user"):
                return Drops.DropCampaignDetailsResponse(
                    campaign=parse_expected_value(
                        user, "dropCampaign", drop_campaign_details_parser
                    ),
                    raw_campaign=copy.deepcopy(user.get("dropCampaign")),
                )

    def parse_drop_page_claim_drop_rewards(
        self, response: Any, status_optional: bool = False
    ):
        """
        Parses responses to DropPage_ClaimDropRewards requests.
        :param response: The response to parse.
        :param status_optional: Whether a claimDropRewards payload may come
            without a status (missing or null), read as None. Off by default:
            a Drop claim's payload must say its status. Reward group (quest)
            claims turn it on (see parse_reward_group_claim_drop_rewards).
        :return: The parsed response.
        :raises: GQLError: If the response contains errors or there is an issue parsing the response.
        """
        _, _, data = self.parse_base_response(response, True)
        status = None
        is_user_account_connected = None
        with JsonParentContext("data"):
            claim_drop_rewards = parse_expected_value(
                data, "claimDropRewards", optional_parser(expect_dict)
            )
            # Apparently this can be None but I couldn't find a case where it was
            if claim_drop_rewards is not None:
                with JsonParentContext("claimDropRewards"):
                    if status_optional:
                        status = parse_value(
                            claim_drop_rewards, "status", optional_parser(expect_str)
                        )
                    else:
                        status = parse_expected_value(
                            claim_drop_rewards, "status", expect_str
                        )
                    is_user_account_connected = parse_value(
                        claim_drop_rewards,
                        "isUserAccountConnected",
                        optional_parser(expect_bool),
                    )

            data_errors = parse_value(data, "errors", optional_parser(expect_list))
            return Drops.DropsPageClaimDropsResponse(
                status,
                data_errors,
                is_user_account_connected,
                claim_present=claim_drop_rewards is not None,
            )

    def parse_reward_group_claim_drop_rewards(self, response: Any):
        """
        Parses responses to DropPage_ClaimDropRewards requests that claim a
        reward group (quest): like parse_drop_page_claim_drop_rewards, but a
        payload without a status is read rather than refused, so the caller
        can tell it (claim_present True, status None) from a null payload.
        :param response: The response to parse.
        :return: The parsed response.
        :raises: GQLError: If the response contains errors or there is an issue parsing the response.
        """
        return self.parse_drop_page_claim_drop_rewards(response, status_optional=True)

    def parse_user_points_contribution(
        self, response: Any
    ) -> ChannelPointsContext.UserPointsContributionResponse:
        """
        Parses responses to UserPointsContribution requests.
        :param response: The response to parse.
        :return: The parsed response.
        :raises: GQLError: If the response contains errors or there is an issue parsing the response.
        """
        _, _, data = self.parse_base_response(response, True)
        with JsonParentContext("data"):
            return dig(
                data,
                ["user", "channel", "self", "communityPoints"],
                lambda community_points: ChannelPointsContext.UserPointsContributionResponse(
                    goal_contributions=parse_expected_value(
                        community_points,
                        "goalContributions",
                        list_parser(goal_contribution_parser),
                    ),
                ),
            )

    def parse_contribute_community_points_community_goal(
        self, response: Any
    ) -> ContributeToCommunityGoalResponse:
        """
        Parses responses to ContributeCommunityPointsCommunityGoal requests. Doesn't return anything, we're more
        interested in the errors.
        :param response: The response to parse.
        :raises: GQLError: If the response contains errors or there is an issue parsing the response.
        """
        _, _, data = self.parse_base_response(response, True)
        with JsonParentContext("data"):
            contribute = parse_expected_value(
                data, "contributeCommunityPointsCommunityGoal", expect_dict
            )
            with JsonParentContext("contributeCommunityPointsCommunityGoal"):
                return ContributeToCommunityGoalResponse(
                    error=parse_expected_value(
                        contribute, "error", optional_parser(expect_str)
                    ),
                )
