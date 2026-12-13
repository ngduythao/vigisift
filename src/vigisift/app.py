import asyncio
import base64
import hashlib
import hmac
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from functools import partial
from pathlib import Path

from fastapi import Depends, FastAPI, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from vigisift import background, bootstrap
from vigisift.config import Settings, load_settings
from vigisift.features import topics
from vigisift.features.alerts import jobs as alert_jobs
from vigisift.features.alerts.handlers import on_review
from vigisift.features.alerts.routes import router as alerts_router
from vigisift.features.assistant.routes import router as assistant_router
from vigisift.features.auth.guard import require_operator
from vigisift.features.auth.origin import same_origin
from vigisift.features.auth.routes import router as auth_router
from vigisift.features.costs.routes import router as costs_router
from vigisift.features.devices import jobs as device_jobs
from vigisift.features.devices.handlers import on_ack, on_status
from vigisift.features.devices.routes import router as devices_router
from vigisift.features.health.pipeline import pipeline_status
from vigisift.features.retention import jobs as retention_jobs
from vigisift.features.review.routes import router as review_router
from vigisift.features.rules import jobs as rule_jobs
from vigisift.features.rules.routes import router as rules_router
from vigisift.features.telemetry.handlers import on_telemetry
from vigisift.features.telemetry.hub import EventHub
from vigisift.features.telemetry.routes import router as telemetry_router
from vigisift.infra.cache.events import RedisEventBus
from vigisift.infra.db.database import apply_schema, create_engine
from vigisift.ports.frigate import FrigateApi
from vigisift.ports.llm import ChatModel
from vigisift.ports.messaging import MqttClient
from vigisift.ports.rule_check import IndicatorPicker
from vigisift.ports.vision import ClipBoxer
from vigisift.runtime import Runtime

log = logging.getLogger(__name__)

# API instances in the same group share messages instead of each handling its
# own copy. STATUS is the exception: it is retained, the broker doesn't send
# retained messages to shared subscriptions, and every instance needs to know
# who is online as soon as it starts.
SHARED_GROUP = "vigisift"

WEB_DIR = Path(__file__).with_name("web")
INDEX_HTML = WEB_DIR / "index.html"


def _inline_hashes(page: str, tag: str) -> list[str]:
    blocks = re.findall(rf"<{tag}>(.*?)</{tag}>", page, flags=re.DOTALL)
    # A tag with attributes (`<script type=module>`) wouldn't match, its hash would be missing,
    # and the page would load blank: fail at startup instead.
    if len(blocks) != len(re.findall(rf"<{tag}[\s>]", page)):
        raise RuntimeError(f"index.html: every <{tag}> must be a plain inline block")
    return [
        f"'sha256-{base64.b64encode(hashlib.sha256(b.encode()).digest()).decode()}'" for b in blocks
    ]


def _matches(if_none_match: str | None, etag: str) -> bool:
    """RFC 9110 weak comparison: a list of tags, `W/` ignored, or `*`."""
    if not if_none_match:
        return False
    tags = {tag.strip().removeprefix("W/") for tag in if_none_match.split(",")}
    return "*" in tags or etag in tags


def page_policy(page: str) -> str:
    """The Content-Security-Policy for the console page.

    The page is one file with its script and style inline, so they're allowed by hash, not by
    'unsafe-inline': injected markup could run nothing. Everything else comes from this origin,
    the clip plays from a blob: URL, and no other site may frame the page (clickjacking the
    verdict or confirm buttons).
    """
    return "; ".join(
        [
            "default-src 'self'",
            f"script-src {' '.join(_inline_hashes(page, 'script'))}",
            f"style-src {' '.join(_inline_hashes(page, 'style'))}",
            "img-src 'self' data: blob:",
            "media-src 'self' blob:",
            "connect-src 'self'",
            "object-src 'none'",
            "base-uri 'none'",
            "form-action 'self'",
            "frame-ancestors 'none'",
        ]
    )


def subscribe(runtime: Runtime) -> None:
    runtime.mqtt.subscribe(topics.TELEMETRY, partial(on_telemetry, runtime), SHARED_GROUP)
    runtime.mqtt.subscribe(topics.ACK, partial(on_ack, runtime), SHARED_GROUP)
    runtime.mqtt.subscribe(topics.FRIGATE_REVIEWS, partial(on_review, runtime), SHARED_GROUP)
    # One worker: a device's online/offline must be applied in the order it was sent.
    runtime.mqtt.subscribe(topics.STATUS, partial(on_status, runtime), workers=1)


def background_jobs(runtime: Runtime) -> list[background.Job]:
    return [
        *alert_jobs.background_jobs(runtime),
        *rule_jobs.background_jobs(runtime),
        *device_jobs.background_jobs(runtime),
        *retention_jobs.background_jobs(runtime),
    ]


def create_app(
    settings: Settings | None = None,
    mqtt: MqttClient | None = None,
    chat_model: ChatModel | None = None,
    frigate: FrigateApi | None = None,
    rule_picker: IndicatorPicker | None = None,
    clip_boxer: ClipBoxer | None = None,
) -> FastAPI:
    resolved = settings or load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # Each resource is closed on the way out, in reverse order, even if starting a later
        # one failed or closing another raised.
        async with AsyncExitStack() as stack:
            engine = create_engine(resolved)
            stack.push_async_callback(engine.dispose)
            await apply_schema(engine)
            redis = bootstrap.build_redis(resolved)
            stack.push_async_callback(redis.aclose)
            hub = EventHub()
            events = RedisEventBus(redis, hub.publish, resolved.events_channel)
            listener = asyncio.create_task(events.run(), name="events")
            stack.push_async_callback(background.stop, [listener])
            await events.wait_ready()
            # Built and registered for closing first: it starts a network thread at once, and a
            # later adapter failing to build mustn't leave that thread running.
            broker = mqtt or bootstrap.build_mqtt(resolved)
            stack.callback(broker.close)
            runtime = bootstrap.build_runtime(
                resolved,
                engine,
                redis,
                hub,
                events,
                mqtt=broker,
                frigate=frigate,
                chat_model=chat_model,
                rule_picker=rule_picker,
                clip_boxer=clip_boxer,
            )
            stack.push_async_callback(runtime.frigate.aclose)
            if runtime.rule_picker is not None:
                stack.push_async_callback(runtime.rule_picker.aclose)
            if runtime.clip_boxer is not None:
                stack.callback(runtime.clip_boxer.close)
            app.state.runtime = runtime
            subscribe(runtime)
            jobs = background.start(background_jobs(runtime))
            stack.push_async_callback(background.stop, jobs)
            yield

    # The API's own docs pages load Swagger from a CDN and describe every route to anyone:
    # off unless asked for (API_DOCS=true).
    docs = resolved.api_docs
    app = FastAPI(
        title="VigiSift",
        lifespan=lifespan,
        docs_url="/docs" if docs else None,
        redoc_url="/redoc" if docs else None,
        openapi_url="/openapi.json" if docs else None,
    )
    # Sign-in is the only open door; every other route needs a signed-in operator.
    # The WebSocket checks inside its route (a dependency can't return 401 there).
    app.include_router(auth_router)
    signed_in = [Depends(require_operator)]
    app.include_router(devices_router, dependencies=signed_in)
    app.include_router(telemetry_router)
    app.include_router(alerts_router, dependencies=signed_in)
    app.include_router(review_router, dependencies=signed_in)
    app.include_router(rules_router, dependencies=signed_in)
    app.include_router(costs_router, dependencies=signed_in)
    app.include_router(assistant_router, dependencies=signed_in)

    @app.middleware("http")
    async def same_origin_writes(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        """Block writes started from another page (CSRF), a second layer after SameSite cookies."""
        if request.method not in {"GET", "HEAD", "OPTIONS"} and not same_origin(
            request.headers.get("origin"),
            request.headers.get("sec-fetch-site"),
            request.headers.get("host"),
            resolved.public_origin,
        ):
            return JSONResponse({"detail": "cross_origin_request"}, status_code=403)
        return await call_next(request)

    # Registered last, so it wraps the others: their own answers (a 403) get the headers too.
    @app.middleware("http")
    async def security_headers(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        return response

    @app.get("/healthz", include_in_schema=False)
    async def healthz(request: Request) -> JSONResponse:
        """For the container's health check: 503 while MQTT or the event bus is down."""
        runtime: Runtime = request.app.state.runtime
        checks = {"mqtt": runtime.mqtt.is_connected(), "events": runtime.events.is_connected()}
        return JSONResponse(checks, status_code=200 if all(checks.values()) else 503)

    @app.get("/healthz/pipeline", include_in_schema=False)
    async def healthz_pipeline(request: Request) -> JSONResponse:
        """For a monitor (deploy/gatus): unreachable sites and missing AI summaries, behind a
        token since it tells which sites are blind. 503 when the check can't run."""
        runtime: Runtime = request.app.state.runtime
        token = runtime.settings.monitor_token
        if token is None:
            return JSONResponse({"detail": "Not Found"}, status_code=404)
        expected = f"Bearer {token.get_secret_value()}".encode()
        if not hmac.compare_digest(request.headers.get("authorization", "").encode(), expected):
            return JSONResponse({"detail": "Not authenticated"}, status_code=401)
        try:
            async with runtime.session() as session:
                status = await pipeline_status(
                    session, runtime.settings.frigate_reconcile_interval_sec
                )
        except Exception as error:
            # Down, starting, out of connections, a wrong password: all show as the database.
            log.warning("pipeline check can't read the database: %r", error, exc_info=True)
            # Empty lists, so the monitor's site and summary checks don't page for this too.
            body = {"database": False, "stale_sites": [], "sites_without_summaries": []}
            return JSONResponse(body, status_code=503)
        return JSONResponse({"database": True, **status.as_json()})

    # Read once and served from memory, with the policy hashed from these same bytes: a page
    # edited on disk without a restart can't drift from its hashes and go blank.
    page = INDEX_HTML.read_text(encoding="utf-8")
    page_headers = {
        # no-cache: the browser always asks again (cheap, with an ETag), so after each
        # deploy no operator stays on the old UI.
        "Cache-Control": "no-cache",
        "ETag": f'"{hashlib.sha256(page.encode()).hexdigest()[:32]}"',
        "Content-Security-Policy": page_policy(page),
    }

    @app.get("/", include_in_schema=False)
    async def index(request: Request) -> Response:
        if _matches(request.headers.get("if-none-match"), page_headers["ETag"]):
            return Response(status_code=304, headers=page_headers)
        return HTMLResponse(page, headers=page_headers)

    # Public because the sign-in page needs them too. Bundled, not loaded from a
    # CDN, so sites with restricted internet get them and nothing calls out.
    app.mount("/fonts", StaticFiles(directory=WEB_DIR / "fonts"), name="fonts")

    return app
