"""Request logs and safe failure responses shared by the two catalog services."""

from asyncio import CancelledError
from collections.abc import Collection, Mapping
from time import perf_counter

from fastapi.responses import JSONResponse
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from worker.observability import EventLogger, elapsed_ms, log_context, request_id

_HTTP_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE"})


class CatalogRequestLog:
    def __init__(
        self,
        app: ASGIApp,
        *,
        logger: EventLogger,
        headers: Mapping[str, str] | None = None,
        quiet_routes: Collection[str] = ("/healthz",),
    ):
        self.app = app
        self.log = logger
        self.headers = headers or {}
        self.quiet_routes = quiet_routes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started = perf_counter()
        id_ = request_id()  # Don't echo a caller-supplied request ID into the logs.
        method = scope["method"] if scope["method"] in _HTTP_METHODS else "OTHER"
        status: int | None = None

        def route_template() -> str:
            # An unmatched path or malformed SKU may itself contain confidential input.
            return getattr(scope.get("route"), "path", "unmatched")

        async def send_with_id(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = MutableHeaders(scope=message)
                headers["X-Request-ID"] = id_
                for name, value in self.headers.items():
                    headers.setdefault(name, value)
            await send(message)

        with log_context(request_id=id_, method=method):
            try:
                await self.app(scope, receive, send_with_id)
            except CancelledError:
                self.log.info(
                    "catalog.request",
                    route=route_template(),
                    outcome="cancelled",
                    elapsed_ms=elapsed_ms(started),
                )
                raise
            except Exception as error:  # noqa: BLE001 - envelopes can contain search input or row data
                self.log.error(
                    "catalog.request",
                    route=route_template(),
                    outcome="failed",
                    status=500 if status is None else status,
                    response_started=status is not None,
                    error_type=type(error).__name__,
                    elapsed_ms=elapsed_ms(started),
                )
                if status is not None:
                    # A second response would corrupt the protocol. Let the server end the stream.
                    raise RuntimeError(
                        "Catalog response failed after headers were sent"
                    ) from None
                await JSONResponse(
                    {"detail": "Internal Server Error"},
                    status_code=500,
                    headers={"Cache-Control": "no-store"},
                )(scope, receive, send_with_id)
            else:
                route = route_template()
                report = (
                    self.log.debug
                    if route in self.quiet_routes and status in (200, 204)
                    else self.log.info
                )
                report(
                    "catalog.request",
                    route=route,
                    status=status,
                    outcome="rejected"
                    if status is not None and status >= 400
                    else "completed",
                    elapsed_ms=elapsed_ms(started),
                )
