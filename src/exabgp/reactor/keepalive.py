"""peer.py

Created by Thomas Mangin on 2009-08-25.
Copyright (c) 2017-2017 Exa Networks. All rights reserved.
"""

from __future__ import annotations

from exabgp.bgp.timer import SendTimer
from exabgp.bgp.message import Notify


# =========================================================================== KA
#


class KA:
    def __init__(self, session, proto):
        self._generator = self._keepalive(proto)
        self.send_timer = SendTimer(session, proto.negotiated.holdtime)

    def _keepalive(self, proto):
        need_ka = False
        generator = None

        while True:
            # SEND KEEPALIVES
            need_ka |= self.send_timer.need_ka()

            if need_ka:
                if not generator:
                    generator = proto.new_keepalive()
                    need_ka = False

            if not generator:
                yield False
                continue

            # a NetworkError is left as it is: the connection is lost, as when any other message
            # finds it, and there is nobody left to send a NOTIFICATION to
            try:
                # try to close the generator and raise a StopIteration in one call
                next(generator)
                next(generator)
                # still running
                yield True
            except StopIteration:
                generator = None
                yield False

    def __call__(self):
        #  True  if we need or are trying
        #  False if we do not need to send one
        try:
            return next(self._generator)
        except StopIteration:
            raise Notify(4, 0, 'could not send keepalive') from None
