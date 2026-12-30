import json
import logging
import asyncio
import time
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, HTTPException, UploadFile, File, Form, Response, status
from fastapi.responses import JSONResponse

from config import settings
from state_manager import HubStateManager, DEFAULT_CLIENT
from spotify import SpotifyClient, SpotifyPollError
from plex import PlexWebhookHandler

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
# Silence verbose HTTP request logging from httpx/httpcore polling
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


MAX_UPLOAD_BYTES = 10 * 1024 * 1024
# A whole request (image or Plex thumb plus form fields) may exceed one image by a little, but never by much
MAX_REQUEST_BYTES = MAX_UPLOAD_BYTES + 2 * 1024 * 1024


class BodyLimitMiddleware:
    """Refuses oversized request bodies up front or while they stream in, before form parsing buffers them."""

    def __init__(self, app, max_bytes: int):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        declared = dict(scope["headers"]).get(b"content-length", b"")
        if declared.isdigit() and int(declared) > self.max_bytes:
            await JSONResponse(status_code=413, content={"error": "Request body is too large"})(scope, receive, send)
            return

        received = 0

        async def limited_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    raise HTTPException(status_code=413, detail="Request body is too large")
            return message

        await self.app(scope, limited_receive, send)


async def read_upload(upload: UploadFile) -> Optional[bytes]:
    """Reads an uploaded file and closes it; None when it is larger than MAX_UPLOAD_BYTES."""
    try:
        data = await upload.read(MAX_UPLOAD_BYTES + 1)
    finally:
        await upload.close()
    return None if len(data) > MAX_UPLOAD_BYTES else data


class EndpointFilter(logging.Filter):
    """Filter out health check requests from access logs to prevent log spam."""
    def filter(self, record: logging.LogRecord) -> bool:
        return "GET /health" not in record.getMessage()


logging.getLogger("uvicorn.access").addFilter(EndpointFilter())

logger = logging.getLogger("tuneshine-hub")

state_mgr = HubStateManager(
    settings.clean_tuneshine_host,
    clear_delay=settings.clear_delay,
    heartbeat_timeout=settings.heartbeat_timeout,
    idle_timeout=settings.client_idle_timeout,
)
spotify_client = SpotifyClient(
    client_id=settings.spotify_client_id,
    client_secret=settings.spotify_client_secret,
    refresh_token=settings.spotify_refresh_token,
)
plex_handler = PlexWebhookHandler(settings)
PLEX_CLIENT = "plex"
# Seconds of continuous Spotify poll failures before Spotify is treated as stopped
SPOTIFY_FAILURE_STOP_AFTER = 60.0


async def spotify_polling_worker():
    """Background task that polls Spotify for currently playing tracks with adaptive idle backoff."""
    if not settings.spotify_enabled or not spotify_client.is_configured:
        logger.info("Spotify background polling is disabled or not configured")
        return

    logger.info(
        f"Spotify polling worker started (active: {settings.spotify_poll_interval}s, "
        f"idle: {settings.spotify_idle_poll_interval}s, idle delay: {settings.spotify_idle_delay}s)"
    )

    last_active_time = 0.0
    was_idle = True
    failing_since: Optional[float] = None
    failure_stopped = False

    while True:
        sleep_duration = settings.spotify_poll_interval
        try:
            if spotify_client.is_rate_limited:
                cooldown = max(1.0, spotify_client.rate_limit_remaining)
                logger.info(f"Spotify rate-limit active, sleeping for {cooldown:.1f}s")
                await asyncio.sleep(cooldown)
                continue

            try:
                track = await spotify_client.get_currently_playing()
            except SpotifyPollError as e:
                # Unknown state: keep the current display through short failures, but treat a failure that
                # outlasts SPOTIFY_FAILURE_STOP_AFTER (revoked token, long outage) as a stop so it cannot freeze
                now = time.time()
                if failing_since is None:
                    failing_since = now
                    logger.warning(f"Spotify poll failed, keeping current state until it recovers: {e}")
                elif not failure_stopped and now - failing_since >= SPOTIFY_FAILURE_STOP_AFTER:
                    logger.warning(f"Spotify polling has failed for {SPOTIFY_FAILURE_STOP_AFTER:.0f}s; treating Spotify as stopped: {e}")
                    failure_stopped = True
                    await state_mgr.on_spotify_stopped()
                await asyncio.sleep(settings.spotify_idle_poll_interval if was_idle else settings.spotify_poll_interval)
                continue
            if failing_since is not None:
                logger.info("Spotify polling recovered")
                failing_since = None
                failure_stopped = False
            now = time.time()

            if track:
                last_active_time = now
                if was_idle:
                    logger.info("Spotify playback detected, switched to active polling")
                    was_idle = False

                if not state_mgr.is_spotify_track_playing(track.id):
                    image_data = await spotify_client.fetch_image(track.image_url)
                    if image_data:
                        metadata = {
                            "trackName": track.name,
                            "artistName": track.artist,
                            "albumName": track.album,
                            "serviceName": settings.spotify_servicename,
                            "itemId": track.id,
                        }
                        await state_mgr.on_spotify_playing(track.id, image_data, metadata)
            else:
                await state_mgr.on_spotify_stopped()

            # Determine polling interval based on idle duration
            now = time.time()
            is_idle = (now - last_active_time) >= settings.spotify_idle_delay
            if is_idle and not was_idle:
                logger.info(
                    f"Spotify idle for {settings.spotify_idle_delay}s, switched to idle polling ({settings.spotify_idle_poll_interval}s)"
                )
                was_idle = True

            sleep_duration = settings.spotify_idle_poll_interval if is_idle else settings.spotify_poll_interval

        except Exception as e:
            logger.error(f"Error in Spotify polling loop: {e}")
            sleep_duration = settings.spotify_idle_poll_interval

        await asyncio.sleep(sleep_duration)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Ensure healthcheck filter is attached to uvicorn access logger
    logging.getLogger("uvicorn.access").addFilter(EndpointFilter())

    # Startup
    logger.info(f"Starting Tuneshine Hub (Target: {settings.clean_tuneshine_host or 'Not Configured'})")
    polling_task = asyncio.create_task(spotify_polling_worker())

    yield

    # Shutdown
    polling_task.cancel()
    try:
        await polling_task
    except asyncio.CancelledError:
        pass

    await spotify_client.close()
    await plex_handler.close()
    await state_mgr.close()
    logger.info("Tuneshine Hub shutdown complete")


app = FastAPI(
    title="Tuneshine Hub",
    description="Central coordination service for Tuneshine ecosystem",
    version="0.2.14",
    lifespan=lifespan,
)
app.add_middleware(BodyLimitMiddleware, max_bytes=MAX_REQUEST_BYTES)


@app.post("/image", summary="Upload artwork and metadata to display")
async def post_image(
    image: UploadFile = File(...),
    metadata: Optional[str] = Form(None),
    source: str = DEFAULT_CLIENT,
):
    """
    Standard Tuneshine drop-in endpoint.
    Accepts multipart form-data with 'image' and 'metadata'.
    The optional 'source' query parameter (e.g. ?source=windows) gives each client its own playback slot.
    """
    raw_image = await read_upload(image)
    if raw_image is None:
        return JSONResponse(status_code=413, content={"error": "Image is larger than 10 MB"})
    if not raw_image:
        return JSONResponse(status_code=400, content={"error": "Empty image payload"})

    parsed_meta = {}
    if metadata:
        try:
            parsed_meta = json.loads(metadata)
        except Exception:
            parsed_meta = {}
        if not isinstance(parsed_meta, dict):
            parsed_meta = {}

    if not await state_mgr.on_external_playing(raw_image, parsed_meta, client=source or DEFAULT_CLIENT):
        return JSONResponse(status_code=400, content={"error": "Image could not be read"})
    return Response(status_code=status.HTTP_200_OK)


@app.delete("/image", summary="Clear display")
async def delete_image(source: str = DEFAULT_CLIENT):
    """
    Standard Tuneshine drop-in endpoint.
    Stops the given client; the display falls back to another playing client or Spotify, or clears.
    """
    await state_mgr.on_external_stopped(client=source or DEFAULT_CLIENT)
    return Response(status_code=status.HTTP_200_OK)


@app.post("/heartbeat", summary="Client playback heartbeat")
@app.put("/image", summary="Client playback heartbeat (alias)")
async def heartbeat(source: Optional[str] = DEFAULT_CLIENT):
    """
    Periodic heartbeat from active desktop companion or client.
    Resets the watchdog timer to prevent display from freezing if client abruptly disconnects.
    """
    refreshed = await state_mgr.on_heartbeat(source=source or DEFAULT_CLIENT)
    return {"status": "ok" if refreshed else "ignored", "active_source": state_mgr.active_source}


@app.post("/webhook/plex", summary="Plex Media Server Webhook")
@app.post("/plex", summary="Plex Media Server Webhook (Short alias)")
async def plex_webhook(
    payload: str = Form(...),
    thumb: Optional[UploadFile] = File(None),
):
    """
    Receives webhook events from Plex Media Server (Plex Pass).
    Filters by music track, allowed users, allowed libraries, and players.
    """
    parsed = plex_handler.parse_payload(payload)
    if not parsed:
        return JSONResponse(status_code=400, content={"error": "Invalid or missing JSON in 'payload'"})

    allowed, reason = plex_handler.is_event_allowed(parsed)
    if not allowed:
        logger.debug(f"Plex webhook ignored: {reason}")
        return JSONResponse(status_code=200, content={"status": "ignored", "reason": reason})

    event = parsed.get("event")
    meta = plex_handler.extract_track_metadata(parsed)

    if event in ("media.play", "media.resume", "media.scrobble"):
        raw_image = None
        if thumb:
            raw_image = await read_upload(thumb)

        if not raw_image:
            thumb_path = (parsed.get("Metadata") or {}).get("thumb")
            if thumb_path:
                raw_image = await plex_handler.fetch_remote_artwork(thumb_path)

        if not raw_image:
            logger.warning("Plex webhook: No artwork found in webhook attachment or PMS")
            return JSONResponse(status_code=200, content={"status": "ignored", "reason": "no artwork available"})

        if not await state_mgr.on_external_playing(raw_image, meta, client=PLEX_CLIENT):
            return JSONResponse(status_code=200, content={"status": "ignored", "reason": "unreadable artwork"})
        return JSONResponse(status_code=200, content={"status": "playing", "metadata": meta})

    elif event in ("media.pause", "media.stop"):
        await state_mgr.on_external_stopped(client=PLEX_CLIENT)
        return JSONResponse(status_code=200, content={"status": "stopped"})

    return JSONResponse(status_code=200, content={"status": "ignored", "reason": f"unhandled event '{event}'"})


@app.get("/health", summary="Health check")
async def health_check():
    return {
        "status": "ok",
        "version": app.version,
        "tuneshine_host": settings.clean_tuneshine_host,
        "configured": state_mgr.is_configured,
    }


@app.get("/state", summary="Current playback state")
async def get_state():
    return {
        "active_source": state_mgr.active_source,
        "active_client": state_mgr.active_client,
        "external_playing": any(c["is_playing"] for c in state_mgr.clients.values()),
        "spotify_playing": state_mgr.spotify_state["is_playing"],
        "tuneshine_host": settings.clean_tuneshine_host,
    }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=settings.port, reload=False)

