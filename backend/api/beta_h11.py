"""Per-connection write guard for the local, pinned Uvicorn h11 server."""
import time

import uvicorn
from uvicorn.protocols.http.flow_control import FlowControl
from uvicorn.protocols.http.h11_impl import H11Protocol

from application.private_receipt import Stop


class PrivateFlow(FlowControl):
    """Only arm the guard for one private ASGI event, never a whole keep-alive connection."""

    def __init__(self, transport):
        super().__init__(transport)
        self.recheck = None
        self.pauses = 0

    def pause_writing(self):
        self.pauses += 1
        super().pause_writing()

    async def drain(self):
        await super().drain()
        if self.recheck is not None:
            # Uvicorn 0.32.1 h11 sends synchronously from this return to transport.write.
            await self.recheck()

    async def write(self, send, message, delivery, snap, lease, prepare):
        async def authorize():
            previous = self.pauses
            await delivery.check(snap, lease)
            # h11 reads the event fields after drain. Refresh them after each wait.
            prepare(message)
            if time.monotonic() >= delivery.deadline:
                raise TimeoutError
            if self.pauses != previous or self.write_paused or self._transport.is_closing():
                raise Stop(503, "turn_unavailable")

        if self.recheck is not None:
            raise Stop(503, "turn_unavailable")
        self.recheck = authorize
        try:
            if self.write_paused:
                await self.drain()
            else:
                await authorize()
            await send(message)
        finally:
            self.recheck = None


def close_unfinished(cycle):
    # Uvicorn must not attempt a second send (including its automatic 500).
    cycle.disconnected = True
    cycle.transport.close()


class BetaH11(H11Protocol):
    def connection_made(self, transport):
        super().connection_made(transport)
        self.flow = PrivateFlow(transport)
        app = self.app

        async def serve(scope, receive, send):
            cycle = self.cycle
            if (scope["path"] == "/chat" and uvicorn.__version__ == "0.32.1"
                    and cycle is not None and getattr(send, "__self__", None) is cycle
                    and cycle.scope is scope and cycle.flow is self.flow):
                scope["pw.h11"] = cycle
            try:
                await app(scope, receive, send)
            finally:
                scope.pop("pw.h11", None)

        self.app = serve
