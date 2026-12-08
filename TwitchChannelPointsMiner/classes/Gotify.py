from textwrap import dedent

import requests

from TwitchChannelPointsMiner.classes.NotificationError import (
    SendResult,
    format_request_failure,
)
from TwitchChannelPointsMiner.classes.Settings import Events


class Gotify(object):
    __slots__ = ["endpoint", "priority", "events"]

    def __init__(self, endpoint: str, priority: int, events: list):
        self.endpoint = endpoint
        self.priority = priority
        self.events = [str(e) for e in events]

    def send(self, message: str, event: Events) -> SendResult:
        if str(event) in self.events:
            try:
                response = requests.post(
                    url=self.endpoint,
                    data={
                        "message": dedent(message),
                        "priority": self.priority,
                    },
                    timeout=(5, 15),
                )
                response.raise_for_status()
                return SendResult(True, None)
            except requests.RequestException as error:
                return SendResult(False, format_request_failure("Gotify", error))
        return SendResult(False, "This event is not enabled for Gotify.")
