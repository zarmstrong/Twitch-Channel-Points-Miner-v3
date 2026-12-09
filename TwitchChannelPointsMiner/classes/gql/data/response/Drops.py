from datetime import datetime

from TwitchChannelPointsMiner.classes.gql.data.response.Games import Game


class TimeBasedDropDetails:
    def __init__(
        self,
        _id: str,
        name: str,
        end_at: datetime,
        start_at: datetime,
        benefits: list[str],
        required_minutes_watched: int,
        required_subs: int,
    ):
        self.id = _id
        self.name = name
        self.end_at = end_at
        self.start_at = start_at
        self.benefits = benefits
        self.required_minutes_watched = required_minutes_watched
        self.required_subs = required_subs

    def __repr__(self):
        return f"TimeBasedDropDetails({self.__dict__})"


class TimeBasedDropInProgress:
    class SelfEdge:
        def __init__(
            self,
            has_preconditions_met: bool,
            current_minutes_watched: int,
            current_subs: int,
            drop_instance_id: str | None,
            is_claimed: bool,
        ):
            self.has_preconditions_met = has_preconditions_met
            self.current_minutes_watched = current_minutes_watched
            self.current_subs = current_subs
            self.drop_instance_id = drop_instance_id
            self.is_claimed = is_claimed

        def __repr__(self):
            return f"SelfEdge({self.__dict__})"

    def __init__(
        self,
        _id: str,
        name: str,
        end_at: datetime,
        start_at: datetime,
        benefits: list[str],
        required_minutes_watched: int,
        required_subs: int,
        self_edge: SelfEdge,
    ):
        self.id = _id
        self.name = name
        self.end_at = end_at
        self.start_at = start_at
        self.benefits = benefits
        self.required_minutes_watched = required_minutes_watched
        self.required_subs = required_subs
        self.self_edge = self_edge

    def __repr__(self):
        return f"TimeBasedDropInProgress({self.__dict__})"


class GameDetails(Game):
    def __init__(self, _id: str, slug: str, display_name: str):
        super().__init__(_id)
        self.slug = slug
        self.display_name = display_name

    def __repr__(self):
        return f"GameDetails({self.__dict__})"


class DropCampaignDetails:
    def __init__(
        self,
        _id: str,
        name: str,
        status: str,
        game: GameDetails,
        allow_channel_ids: list[str] | None,
        start_at: datetime,
        end_at: datetime,
        time_based_drops: list[TimeBasedDropDetails],
    ):
        self.id = _id
        self.name = name
        self.status = status
        self.game = game
        self.allow_channel_ids = allow_channel_ids
        self.start_at = start_at
        self.end_at = end_at
        self.time_based_drops = time_based_drops

    def __repr__(self):
        return f"DropCampaignDetails({self.__dict__})"


class DropCampaignDashboard:
    def __init__(self, _id: str, status: str):
        self.id = _id
        self.status = status

    def __repr__(self):
        return f"DropCampaignDashboard({self.__dict__})"


class DropCampaignInProgress:
    def __init__(self, _id: str, time_based_drops: list[TimeBasedDropInProgress]):
        self.id = _id
        self.time_based_drops = time_based_drops

    def __repr__(self):
        return f"DropCampaign({self.__dict__})"


class DropsHighlightServiceAvailableDropsResponse:
    def __init__(
        self,
        ids: list[str],
        campaigns: list[dict] | None = None,
        campaigns_available: bool = False,
        lane_held_campaigns: list[dict] | None = None,
    ):
        self.ids = ids
        self.campaigns = campaigns or []
        self.campaigns_available = campaigns_available
        # Quests of a DropChannelCampaignsProgress answer that converted to
        # nothing only because their groups are on lanes not selected, as
        # empty records (see RewardCampaign.lane_held_reward_campaign). Not
        # among campaigns or ids: they only replace records stored before.
        self.lane_held_campaigns = lane_held_campaigns or []

    def __repr__(self):
        return f"DropsHighlightServiceAvailableDropsResponse({self.__dict__})"


class InventoryResponse:
    def __init__(
        self,
        campaigns: list[DropCampaignInProgress] | None,
        inventory: dict | None = None,
        errors: list | None = None,
    ):
        self.campaigns = campaigns
        self.inventory = inventory or {}
        self.errors = errors or []

    def __repr__(self):
        return f"InventoryResponse({self.__dict__})"


class ViewerDropsDashboardResponse:
    def __init__(
        self,
        campaigns: list[DropCampaignDashboard] | None,
        raw_response: dict | None = None,
    ):
        self.campaigns = campaigns
        self.raw_response = raw_response or {}

    def __repr__(self):
        return f"ViewerDropsDashboardResponse({self.__dict__})"


class DropCampaignDetailsResponse:
    def __init__(self, campaign: DropCampaignDetails, raw_campaign: dict | None = None):
        self.campaign = campaign
        self.raw_campaign = raw_campaign or {}

    def __repr__(self):
        return f"DropCampaignDetailsResponse({self.__dict__})"


class DropsPageClaimDropsResponse:
    def __init__(
        self,
        status: str | None,
        errors: list | None,
        is_user_account_connected: bool | None = None,
        claim_present: bool | None = None,
    ):
        # The type of `errors` is unknown because I couldn't find an instance of it happening
        self.status = status
        self.errors = errors
        # False when the campaign's game account is not linked to Twitch: the
        # claim is accepted but the reward is not delivered. None when absent.
        self.is_user_account_connected = is_user_account_connected
        # Whether the response held a claimDropRewards payload (True) or a
        # null one (False). None when not known: a status without a payload
        # cannot happen, so only a missing status needs it.
        self.claim_present = claim_present

    def __repr__(self):
        return f"DropsPageClaimDropsResponse({self.__dict__})"


class DropCurrentSessionResponse:
    def __init__(
        self,
        has_session=False,
        drop_id=None,
        current_minutes_watched=None,
        required_minutes_watched=None,
        errors=None,
        channel_id=None,
        channel_login=None,
    ):
        self.has_session = has_session
        self.drop_id = drop_id
        self.current_minutes_watched = current_minutes_watched
        self.required_minutes_watched = required_minutes_watched
        self.errors = errors or []
        # The channel Twitch credits the session's progress to.  The session
        # is the account's: it can name a channel other than the one asked
        # about.
        self.channel_id = channel_id
        self.channel_login = channel_login
