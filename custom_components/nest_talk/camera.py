"""Nest cameras with two-way audio."""

import asyncio
from dataclasses import dataclass, field
import logging
from pathlib import Path
from typing import override

from webrtc_models import RTCIceCandidateInit

from homeassistant.components.camera import (
    Camera,
    CameraEntityCapabilities,
    CameraEntityFeature,
    WebRTCAnswer,
    WebRTCClientConfiguration,
    WebRTCSendMessage,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import NestTalkConfigEntry
from .api import (
    TALK_START,
    TALK_STOP,
    ApiError,
    AuthError,
    ConnectError,
    GoogleHomeClient,
    NestCamera,
)
from .const import DOMAIN
from .sdp import add_candidates, fix_answer, wants_to_talk

_LOGGER = logging.getLogger(__name__)

PLACEHOLDER = Path(__file__).parent / "placeholder.png"

EXTEND_INTERVAL = 30
MAX_EXTEND_FAILURES = 3
# The browser sends its network candidates after the offer. Google's side does
# not strictly need them, so only wait for them briefly.
CANDIDATE_WAIT = 0.4
TALK_ATTEMPTS = 3
TALK_RETRY_DELAY = 1

CLIENT_ERRORS = (ApiError, AuthError, ConnectError)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: NestTalkConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the cameras."""
    placeholder = await hass.async_add_executor_job(PLACEHOLDER.read_bytes)
    async_add_entities(
        NestTalkCamera(entry, camera, placeholder)
        for camera in entry.runtime_data.cameras
    )


@dataclass
class Session:
    """One browser watching the camera."""

    candidates: list[tuple[int, str]] = field(default_factory=list)
    stream_id: str | None = None
    talking: bool = False
    closed: bool = False
    task: asyncio.Task[None] | None = None


class NestTalkCamera(Camera):
    """A Nest camera, streamed the way the Google Home app does it."""

    _attr_has_entity_name = True
    _attr_name = None
    _attr_brand = "Google Nest"
    _attr_supported_features = CameraEntityFeature.STREAM
    _attr_camera_entity_capabilities = CameraEntityCapabilities(two_way_audio=True)

    def __init__(
        self, entry: NestTalkConfigEntry, camera: NestCamera, placeholder: bytes
    ) -> None:
        """Initialize the camera."""
        super().__init__()
        self._entry = entry
        self._camera = camera
        self._placeholder = placeholder
        self._sessions: dict[str, Session] = {}
        self.content_type = "image/png"
        self._attr_unique_id = camera.google_id
        self._attr_model = camera.model or None
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, camera.google_id)},
            manufacturer="Google Nest",
            model=camera.model or None,
            name=f"{camera.name} Talk",
        )

    @property
    def _client(self) -> GoogleHomeClient:
        return self._entry.runtime_data.client

    @override
    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """Return a placeholder, the service has no snapshots."""
        return self._placeholder

    @callback
    @override
    def _async_get_webrtc_client_configuration(self) -> WebRTCClientConfiguration:
        """Google only answers offers that contain a data channel."""
        return WebRTCClientConfiguration(data_channel="webrtc-datachannel")

    @override
    async def async_handle_async_webrtc_offer(
        self, offer_sdp: str, session_id: str, send_message: WebRTCSendMessage
    ) -> None:
        """Start a stream."""
        session = self._sessions[session_id] = Session()
        try:
            await asyncio.gather(
                self._client.async_wake(self._camera), asyncio.sleep(CANDIDATE_WAIT)
            )
            if session.closed:
                return
            answer = await self._client.async_join(
                self._camera, add_candidates(offer_sdp, session.candidates)
            )
        except CLIENT_ERRORS as err:
            self._sessions.pop(session_id, None)
            if isinstance(err, AuthError):
                self._entry.async_start_reauth(self.hass)
            raise HomeAssistantError(f"Nest Talk: {err}") from err

        session.stream_id = answer.stream_id
        if session.closed:
            # The viewer left while Google was answering
            self._end(session)
            return
        send_message(WebRTCAnswer(fix_answer(answer.sdp)))
        session.task = self._entry.async_create_background_task(
            self.hass,
            self._run(session, answer.stream_id, wants_to_talk(offer_sdp)),
            f"{DOMAIN} stream",
        )

    async def _run(self, session: Session, stream_id: str, talk: bool) -> None:
        """Turn on the speaker if needed and keep the stream alive."""
        if talk:
            await self._start_talking(session, stream_id)
        failures = 0
        while failures < MAX_EXTEND_FAILURES:
            await asyncio.sleep(EXTEND_INTERVAL)
            try:
                await self._client.async_extend(self._camera, stream_id)
                failures = 0
            except CLIENT_ERRORS as err:
                failures += 1
                _LOGGER.debug("Could not extend the stream: %s", err)

    async def _start_talking(self, session: Session, stream_id: str) -> None:
        for attempt in range(1, TALK_ATTEMPTS + 1):
            # Set first, so a close during the call still stops the talkback
            session.talking = True
            try:
                await self._client.async_talk(self._camera, stream_id, TALK_START)
            except CLIENT_ERRORS as err:
                session.talking = False
                if attempt == TALK_ATTEMPTS:
                    _LOGGER.error("Could not turn on the doorbell speaker: %s", err)
                    return
                await asyncio.sleep(TALK_RETRY_DELAY)
            else:
                _LOGGER.debug("Talkback started")
                return

    @override
    async def async_on_webrtc_candidate(
        self, session_id: str, candidate: RTCIceCandidateInit
    ) -> None:
        """Collect the browser's candidates until the offer is sent."""
        if session := self._sessions.get(session_id):
            session.candidates.append(
                (candidate.sdp_m_line_index or 0, candidate.candidate)
            )

    @callback
    @override
    def close_webrtc_session(self, session_id: str) -> None:
        """Stop a stream."""
        if session := self._sessions.pop(session_id, None):
            session.closed = True
            if session.task:
                session.task.cancel()
            if session.stream_id:
                self._end(session)
        super().close_webrtc_session(session_id)

    @callback
    def _end(self, session: Session) -> None:
        """Tell Google that the viewer left."""
        self.hass.async_create_task(self._async_end(session), f"{DOMAIN} end stream")

    async def _async_end(self, session: Session) -> None:
        assert session.stream_id
        try:
            if session.talking:
                await self._client.async_talk(
                    self._camera, session.stream_id, TALK_STOP
                )
        except CLIENT_ERRORS as err:
            _LOGGER.debug("Could not stop the talkback: %s", err)
        try:
            await self._client.async_end(self._camera, session.stream_id)
        except CLIENT_ERRORS as err:
            _LOGGER.debug("Could not end the stream: %s", err)

    @override
    async def async_will_remove_from_hass(self) -> None:
        """End all streams before the connection closes."""
        await super().async_will_remove_from_hass()
        sessions = list(self._sessions.values())
        self._sessions.clear()
        for session in sessions:
            session.closed = True
            if session.task:
                session.task.cancel()
        await asyncio.gather(
            *(self._async_end(session) for session in sessions if session.stream_id)
        )
