import json
import math

from TwitchChannelPointsMiner.utils import server_time


class Message(object):
    __slots__ = [
        "topic",
        "topic_user",
        "message",
        "type",
        "data",
        "timestamp",
        "channel_id",
        "identifier",
    ]

    def __init__(self, data):
        self.topic, self.topic_user = data["topic"].split(".")

        self.message = json.loads(data["message"])
        self.type = self.message["type"]

        self.data = self.message["data"] if "data" in self.message else None

        self.timestamp = self.__get_timestamp()
        self.channel_id = self.__get_channel_id()

        self.identifier = f"{self.type}.{self.topic}.{self.channel_id}"
        if self.topic == "user-drop-events" and isinstance(self.data, dict):
            # Per user, not per channel: messages for different drops can be
            # sent together (same type, channel and timestamp), so the drop
            # tells them apart for WebSocketsPool's duplicate check. A message
            # without a drop id falls back to its drop instance id. The two
            # prefixes differ from the first character, so a drop id can't
            # match an instance id's identifier. An instance id is
            # "<user>#<campaign>#<drop>", one per drop on this per-user
            # topic, so a message with a drop id needs no instance id too.
            drop_id = self.__id_text(self.data.get("drop_id"))
            drop_instance_id = self.__id_text(self.data.get("drop_instance_id"))
            if drop_id:
                self.identifier += f".drop:{drop_id}"
            elif drop_instance_id:
                self.identifier += f".instance:{drop_instance_id}"
        elif (
            self.topic == "community-points-user-v1"
            and self.type == "points-earned"
            and isinstance(self.data, dict)
        ):
            # Different payouts on one channel can share a timestamp (a
            # bonus CLAIM and a WATCH): the payout's reason and points tell
            # them apart for WebSocketsPool's duplicate check, while a copy
            # from a second PubSub connection still matches. The balance
            # after the payout tells apart two payouts that also share the
            # reason and points (two WATCH of 10): it grows with each one but
            # is the same in a copy. Without a balance, such a pair still
            # counts once.
            point_gain = self.data.get("point_gain")
            if isinstance(point_gain, dict):
                reason_code = self.__id_text(point_gain.get("reason_code"))
                total_points = self.__amount_text(point_gain.get("total_points"))
                if reason_code or total_points:
                    self.identifier += f".gain:{reason_code}:{total_points}"
            balance = self.data.get("balance")
            if isinstance(balance, dict):
                balance_points = self.__amount_text(balance.get("balance"))
                if balance_points:
                    self.identifier += f".balance:{balance_points}"

    @staticmethod
    def __id_text(value):
        # A string or an integer (not a bool) id, as text; anything else, or
        # an empty string, is no id.
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            return str(value)
        if isinstance(value, str):
            return value.strip() or None
        return None

    @staticmethod
    def __amount_text(value):
        # A points amount as text: an integer, or a finite float (10.0 reads
        # as "10"); anything else is no amount.
        if isinstance(value, float) and math.isfinite(value):
            return str(int(value)) if value.is_integer() else repr(value)
        if isinstance(value, int) and not isinstance(value, bool):
            return str(value)
        return None

    def __repr__(self):
        return f"{self.message}"

    def __str__(self):
        return f"{self.message}"

    def __get_timestamp(self):
        return (
            server_time(self.message)
            if self.data is None
            else (
                self.data["timestamp"]
                if "timestamp" in self.data
                else server_time(self.data)
            )
        )

    def __get_channel_id(self):
        return (
            self.topic_user
            if self.data is None
            else (
                self.data["prediction"]["channel_id"]
                if "prediction" in self.data
                else (
                    self.data["claim"]["channel_id"]
                    if "claim" in self.data
                    else (
                        self.data["channel_id"]
                        if "channel_id" in self.data
                        else (
                            self.data["balance"]["channel_id"]
                            if "balance" in self.data
                            else self.topic_user
                        )
                    )
                )
            )
        )
