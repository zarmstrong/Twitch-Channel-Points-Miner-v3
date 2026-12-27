from typing import Any

# Twitch endpoints
URL = "https://www.twitch.tv"  # Browser, Apps
# URL = "https://m.twitch.tv"               # Mobile Browser
# URL = "https://android.tv.twitch.tv"      # TV
IRC = "irc.chat.twitch.tv"
IRC_PORT = 6667
IRC_TLS_PORT = 6697
WEBSOCKET = "wss://pubsub-edge.twitch.tv/v1"
HERMES_WEBSOCKET = "wss://hermes.twitch.tv/v1"
CLIENT_ID = "ue6666qo983tsx6so1t0vnawi233wa"  # TV
# CLIENT_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"      # Browser
# CLIENT_ID = "r8s4dac0uhzifbpu9sjdiwzctle17ff"     # Mobile Browser
# CLIENT_ID = "kd1unb4b3q4t58fwlpcbzcbnm76a8fp"     # Android App
# CLIENT_ID = "851cqzxpb9bqu9z6galo155du"           # iOS App
# Opt-in login (MINER_CONFIG android_login=True). Twitch withholds the Drops
# dashboard and DropCampaignDetails from the TV client, but returns them to
# the Android app client (issue #229).
ANDROID_CLIENT_ID = "kd1unb4b3q4t58fwlpcbzcbnm76a8fp"
ANDROID_LOGIN_URL = (
    "https://id.twitch.tv/oauth2/authorize"
    f"?client_id={ANDROID_CLIENT_ID}&response_type=token"
    "&redirect_uri=https://www.twitch.tv/"
)
# Environment variable holding the redirect URL (or bare token) for headless
# runs, e.g. Docker, where nobody can paste at a prompt.
ANDROID_LOGIN_ENV_VAR = "TWITCH_ANDROID_LOGIN"
DROP_ID = "c2542d6d-cd10-4532-919b-3d19f30a768b"
# CLIENT_VERSION = "32d439b2-bd5b-4e35-b82a-fae10b04da70"  # Android App
CLIENT_VERSION = "ef928475-9403-42f2-8a34-55784bd08e16"  # Browser

# Twitch counts a broadcast that starts less than 30 minutes after the previous
# one ended as the same stream for watch-streak purposes.
WATCH_STREAK_STREAM_GAP_SECONDS = 30 * 60
# How far the host clock may be from Twitch's (NTP keeps it well within this).
# A gap between broadcasts is only trusted as a continuation when it is twice
# this much under the line: its two ends can each be a local reading, taken
# before and after a clock correction, so each can be off by this much in
# opposite directions.
WATCH_STREAK_CLOCK_SKEW_SECONDS = 2 * 60
# watch_streak_max_minutes: how long a pending streak that Twitch never
# confirms may hold a watch slot (and bypass points_limit) per broadcast.
WATCH_STREAK_MAX_MINUTES_DEFAULT = 20
WATCH_STREAK_MAX_MINUTES_MIN = 11
WATCH_STREAK_MAX_MINUTES_MAX = 60
# watch_streak_retry_rounds: how many times that budget is given per
# broadcast, with a rest in between. 1 gives the streak up after the first.
WATCH_STREAK_RETRY_ROUNDS_DEFAULT = 1
WATCH_STREAK_RETRY_ROUNDS_MIN = 1
WATCH_STREAK_RETRY_ROUNDS_MAX = 10
# watch_event_transport: how the minute watcher sends minute-watched events.
# "spade" posts them to the channel's spade URL, "gql" sends them through the
# sendSpadeEvents GQL mutation Twitch's web client uses.
WATCH_EVENT_TRANSPORTS = ("spade", "gql")
WATCH_EVENT_TRANSPORT_DEFAULT = "gql"
# push_transport: the socket Twitch's live events (bonus claims, raids,
# predictions, stream up and down) arrive on. "pubsub" is the classic PubSub
# socket, "hermes" the one Twitch's web client uses.
PUSH_TRANSPORTS = ("pubsub", "hermes")
PUSH_TRANSPORT_DEFAULT = "pubsub"
# Topics per connection. PubSub allows 50. Hermes refused the 151st
# subscription on a connection (#565).
PUBSUB_TOPICS_PER_SOCKET = 50
HERMES_TOPICS_PER_SOCKET = 100
# Hermes's answer to an account topic it won't give this login, where PubSub
# answers ERR_BADAUTH.
HERMES_UNAUTHORIZED = "SUB007"

USER_AGENTS = {
    "Windows": {
        "CHROME": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/108.0.0.0 Safari/537.36",
        "FIREFOX": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:84.0) Gecko/20100101 Firefox/84.0",
    },
    "Linux": {
        "CHROME": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/88.0.4324.96 Safari/537.36",
        "FIREFOX": "Mozilla/5.0 (X11; Linux x86_64; rv:85.0) Gecko/20100101 Firefox/85.0",
    },
    "Android": {
        # "App": "Dalvik/2.1.0 (Linux; U; Android 7.1.2; SM-G975N Build/N2G48C) tv.twitch.android.app/13.4.1/1304010"
        "App": "Dalvik/2.1.0 (Linux; U; Android 7.1.2; SM-G977N Build/LMY48Z) tv.twitch.android.app/14.3.2/1403020",
        "TV": "Mozilla/5.0 (Linux; Android 7.1; Smart Box C1) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/108.0.0.0 Safari/537.36",
    },
}

GITHUB_REPOSITORY_URL = "https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3"
GITHUB_LATEST_RELEASE_API = "https://api.github.com/repos/zarmstrong/Twitch-Channel-Points-Miner-v3/releases/latest"


class GQLOperations:
    url = "https://gql.twitch.tv/gql"
    integrity_url = "https://gql.twitch.tv/integrity"
    WithIsStreamLiveQuery: dict[str, Any] = {
        "operationName": "WithIsStreamLiveQuery",
        "extensions": {
            "persistedQuery": {
                "version": 1,
                "sha256Hash": "04e46329a6786ff3a81c01c50bfa5d725902507a0deb83b0edbf7abe7a3716ea",
            }
        },
    }
    RewardList: dict[str, Any] = {
        "operationName": "RewardList",
        "extensions": {
            "persistedQuery": {
                "version": 1,
                "sha256Hash": "0b1471876d7647993731b9e3c6a13bf304c67fb31d07f06a945d42286ee377c4",
            }
        },
    }
    PlaybackAccessToken: dict[str, Any] = {
        "operationName": "PlaybackAccessToken",
        "extensions": {
            "persistedQuery": {
                "version": 1,
                "sha256Hash": "ed230aa1e33e07eebb8928504583da78a5173989fadfb1ac94be06a04f3cdbe9",
            }
        },
    }
    VideoPlayerStreamInfoOverlayChannel: dict[str, Any] = {
        "operationName": "VideoPlayerStreamInfoOverlayChannel",
        "extensions": {
            "persistedQuery": {
                "version": 1,
                "sha256Hash": "198492e0857f6aedead9665c81c5a06d67b25b58034649687124083ff288597d",
            }
        },
    }
    DirectoryPage_Game: dict[str, Any] = {
        "operationName": "DirectoryPage_Game",
        "extensions": {
            "persistedQuery": {
                "version": 1,
                "sha256Hash": "c7c9d5aad09155c4161d2382092dc44610367f3536aac39019ec2582ae5065f9",
            }
        },
    }
    ClaimCommunityPoints: dict[str, Any] = {
        "operationName": "ClaimCommunityPoints",
        "extensions": {
            "persistedQuery": {
                "version": 1,
                "sha256Hash": "46aaeebe02c99afdf4fc97c7c0cba964124bf6b0af229395f1f6d1feed05b3d0",
            }
        },
    }
    CommunityMomentCallout_Claim: dict[str, Any] = {
        "operationName": "CommunityMomentCallout_Claim",
        "query": (
            "mutation CommunityMomentCallout_Claim("
            "$input: ClaimCommunityMomentInput!) {"
            "claimCommunityMoment(input: $input) { moment { id } }"
            "}"
        ),
    }
    DropsPage_ClaimDropRewards: dict[str, Any] = {
        "operationName": "DropsPage_ClaimDropRewards",
        "extensions": {
            "persistedQuery": {
                "version": 1,
                "sha256Hash": "a455deea71bdc9015b78eb49f4acfbce8baa7ccbedd28e549bb025bd0f751930",
            }
        },
    }
    ChannelPointsContext: dict[str, Any] = {
        "operationName": "ChannelPointsContext",
        "query": (
            "query ChannelPointsContext($channelLogin: String!) {"
            "community: user(login: $channelLogin) {"
            "channel {"
            "self { communityPoints {"
            "balance activeMultipliers { factor } availableClaim { id }"
            "} }"
            "communityPointsSettings { goals {"
            "id title isInStock pointsContributed amountNeeded "
            "perStreamUserMaximumContribution status"
            "} }"
            "}"
            "}"
            "}"
        ),
    }
    JoinRaid: dict[str, Any] = {
        "operationName": "JoinRaid",
        "extensions": {
            "persistedQuery": {
                "version": 1,
                "sha256Hash": "c6a332a86d1087fbbb1a8623aa01bd1313d2386e7c63be60fdb2d1901f01a4ae",
            }
        },
    }
    ModViewChannelQuery: dict[str, Any] = {
        "operationName": "ModViewChannelQuery",
        "query": (
            "query ModViewChannelQuery($channelLogin: String!) {"
            "user(login: $channelLogin) { self { isModerator } }"
            "}"
        ),
    }
    # Resolves under both the TV and the Android login. `banStatus` is null
    # when the account is not banned in the channel.
    ChannelBanStatus: dict[str, Any] = {
        "operationName": "ChannelBanStatus",
        "query": (
            "query ChannelBanStatus($channelID: ID!) {"
            "user(id: $channelID) { id self { banStatus { isPermanent expiresAt } } }"
            "}"
        ),
    }
    GameSlug: dict[str, Any] = {
        "operationName": "GameSlug",
        "query": "query GameSlug($id: ID!) { game(id: $id) { id slug } }",
    }
    CategoryGame: dict[str, Any] = {
        "operationName": "CategoryGame",
        "query": (
            "query CategoryGame($slug: String!) {"
            "game(slug: $slug) { id name displayName }"
            "}"
        ),
    }
    # Minute-watched events the way Twitch's web client sends them (with
    # watch_event_transport="gql"): a gzipped, base64-encoded event list.
    SendSpadeEvents: dict[str, Any] = {
        "operationName": "SendEvents",
        "query": (
            "mutation SendEvents($input: SendSpadeEventsInput!) "
            "{ sendSpadeEvents(input: $input) { statusCode } }"
        ),
    }
    # The reward groups of a reward campaign (a quest, sitewide or tied to
    # one game), which name the categories it counts in. Hand-written:
    # Twitch's web client only has it as a fragment of campaign-specific
    # operations.
    RewardCampaignDetails: dict[str, Any] = {
        "operationName": "RewardCampaignDetails",
        "query": (
            "query RewardCampaignDetails($id: ID!) {"
            "dropsCampaign(id: $id) {"
            "id name status startAt endAt game { id name } "
            "rewardGroups {"
            "id name track lane "
            "progressCriteria {"
            "requirementType requirements { minutesWatched subs } "
            "isRepeatable "
            "repeatableConfig {"
            "repeatableTimes resetIntervalSeconds shouldCompleteAllRepeatsToEarn"
            "} "
            "channels { id } categories { id displayName }"
            "} "
            "rewards { id name distributionType thumbnailURL "
            "pool { rewards { id name thumbnailURL dropDetail { badge { id } } } } }"
            "}"
            "}"
            "}"
        ),
    }
    # The lane the account selected on each quest track (as reward groups
    # name it in rewardGroups.track). A track without a selection is left out
    # of the answer. Hand-written, like RewardCampaignDetails. Only read: the
    # miner never selects a lane.
    RewardTrackSelections: dict[str, Any] = {
        "operationName": "RewardTrackSelections",
        "query": (
            "query RewardTrackSelections($tracks: [ID!]!) { "
            "trackSelections(tracks: $tracks) { id track lane } }"
        ),
    }
    DropCurrentSessionContext: dict[str, Any] = {
        "operationName": "DropCurrentSessionContext",
        "variables": {"channelID": "", "channelLogin": ""},
        "extensions": {
            "persistedQuery": {
                "version": 1,
                "sha256Hash": "4d06b702d25d652afb9ef835d2a550031f1cf762b193523a92166f40ea3d142b",
            }
        },
    }
    Inventory: dict[str, Any] = {
        "operationName": "Inventory",
        "variables": {"fetchRewardCampaigns": True},
        # "variables": {},
        "extensions": {
            "persistedQuery": {
                "version": 1,
                "sha256Hash": "d86775d0ef16a63a33ad52e80eaff963b2d5b72fada7c991504a57496e1d8e4b",
            }
        },
    }
    ViewerRewardDropInventory: dict[str, Any] = {
        "operationName": "ViewerRewardDropInventory",
        "variables": {},
        "extensions": {
            "persistedQuery": {
                "version": 1,
                "sha256Hash": "27e5625f916e910002e293a16fca17a9082848bd48d49c0f8aa34cdfd76ea5e5",
            }
        },
    }
    MakePrediction: dict[str, Any] = {
        "operationName": "MakePrediction",
        "extensions": {
            "persistedQuery": {
                "version": 1,
                "sha256Hash": "b44682ecc88358817009f20e69d75081b1e58825bb40aa53d5dbadcc17c881d8",
            }
        },
    }
    ViewerDropsDashboard: dict[str, Any] = {
        "operationName": "ViewerDropsDashboard",
        # "variables": {},
        "variables": {"fetchRewardCampaigns": True},
        "extensions": {
            "persistedQuery": {
                "version": 1,
                "sha256Hash": "d9cae7761dafab85908c85e6683cb4201b449e66ac3bb5e894f15ff12aeafaa7",
            }
        },
    }
    DropsHighlightService_AvailableDrops: dict[str, Any] = {
        "operationName": "DropsHighlightService_AvailableDrops",
        "variables": {"channelID": None},
        "extensions": {
            "persistedQuery": {
                "version": 1,
                "sha256Hash": "782dad0f032942260171d2d80a654f88bdd0c5a9dddc392e9bc92218a0f42d20",
            }
        },
    }
    DropChannelCampaignsProgress: dict[str, Any] = {
        "operationName": "DropChannelCampaignsProgress",
        "variables": {"channelID": None},
        "extensions": {
            "persistedQuery": {
                "version": 1,
                "sha256Hash": "3d9ce923899cbab5d7a8481da4e9918b1982a987bac68ac4347b5cf925a1d523",
            }
        },
    }
    DropCampaignDetails: dict[str, Any] = {
        "operationName": "DropCampaignDetails",
        "extensions": {
            "persistedQuery": {
                "version": 1,
                "sha256Hash": "039277bf98f3130929262cc7c6efd9c141ca3749cb6dca442fc8ead9a53f77c1",
            }
        },
    }
    GetIDFromLogin: dict[str, Any] = {
        "operationName": "GetIDFromLogin",
        "variables": {"login": None},
        "extensions": {
            "persistedQuery": {
                "version": 1,
                "sha256Hash": "94e82a7b1e3c21e186daa73ee2afc4b8f23bade1fbbff6fe8ac133f50a2f58ca",
            }
        },
    }
    ChannelFollows: dict[str, Any] = {
        "operationName": "ChannelFollows",
        "variables": {"limit": 100, "order": "ASC"},
        "extensions": {
            "persistedQuery": {
                "version": 1,
                "sha256Hash": "eecf815273d3d949e5cf0085cc5084cd8a1b5b7b6f7990cf43cb0beadf546907",
            }
        },
    }
    UserPointsContribution: dict[str, Any] = {
        "operationName": "UserPointsContribution",
        "extensions": {
            "persistedQuery": {
                "version": 1,
                "sha256Hash": "23ff2c2d60708379131178742327ead913b93b1bd6f665517a6d9085b73f661f",
            }
        },
    }
    ContributeCommunityPointsCommunityGoal: dict[str, Any] = {
        "operationName": "ContributeCommunityPointsCommunityGoal",
        "extensions": {
            "persistedQuery": {
                "version": 1,
                "sha256Hash": "5774f0ea5d89587d73021a2e03c3c44777d903840c608754a1be519f51e37bb6",
            }
        },
    }
    # Raw query text used when a persisted query hash is rejected
    # (PersistedQueryNotFound). Twitch ignores unused variables.
    raw_queries: dict[str, str] = {
        "DropsPage_ClaimDropRewards": "mutation DropsPage_ClaimDropRewards($input: ClaimDropRewardsInput!) { claimDropRewards(input: $input) { status isUserAccountConnected } }",
        "Inventory": "query Inventory { currentUser { inventory { dropCampaignsInProgress { id name status startAt endAt allow { channels { id } } self { isAccountConnected } game { id name displayName } timeBasedDrops { id name requiredMinutesWatched requiredSubs startAt endAt benefitEdges { benefit { id name } } self { dropInstanceID isClaimed currentMinutesWatched currentSubs hasPreconditionsMet } } } completedRewardCampaigns { id name startsAt endsAt status game { id slug displayName } } gameEventDrops { id name imageURL lastAwardedAt } } } }",
        "ViewerDropsDashboard": "query ViewerDropsDashboard { currentUser { dropCampaigns { id name status startAt endAt game { id name displayName } } } }",
        "DropCampaignDetails": "query DropCampaignDetails($dropID: ID!, $channelLogin: ID!) { user(id: $channelLogin) { id dropCampaign(id: $dropID) { id name status startAt endAt game { id name displayName slug } allow { channels { id name } } timeBasedDrops { id name requiredMinutesWatched requiredSubs startAt endAt benefitEdges { benefit { id name } } } } } }",
        "DropsHighlightService_AvailableDrops": "query DropsHighlightService_AvailableDrops($channelID: ID!) { channel(id: $channelID) { id viewerDropCampaigns { id name } } }",
        "ModViewChannelQuery": "query ModViewChannelQuery($channelLogin: String!) { user(login: $channelLogin) { id self { isModerator } } }",
    }
