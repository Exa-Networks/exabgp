"""keepalive.py

Created by Thomas Mangin on 2009-08-25.
Copyright (c) 2017-2017 Exa Networks. All rights reserved.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from exabgp.bgp.timer import SendTimer

if TYPE_CHECKING:
    from exabgp.reactor.protocol import Protocol


# =========================================================================== KA
#


class KA:
    """Async keepalive handler.

    Tracks when keepalives need to be sent and provides an async method to send them.
    """

    def __init__(self, session: Any, proto: Protocol) -> None:
        self._proto = proto
        self.send_timer: SendTimer = SendTimer(session, proto.negotiated.holdtime)
        # RFC 4271 8.2.2: what the session sends restarts it, the UPDATEs included
        proto.keepalive_timer = self.send_timer

    async def send_if_needed(self) -> bool:
        """Send keepalive if the timer indicates one is needed.

        Returns:
            True if a keepalive was sent, False otherwise.

        Raises:
            NetworkError: If the connection was lost, as any other message we send.
        """
        if not self.send_timer.need_ka():
            return False

        # not turned into a Hold Timer Expired: there is nobody left to send it to, and RFC
        # 4724 4.2 keeps the routes of a peer whose connection was lost, not of one notified
        await self._proto.new_keepalive()
        return True
