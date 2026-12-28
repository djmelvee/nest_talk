"""Client for the camera calls of the (undocumented) Google Home service."""

import asyncio
import base64
from dataclasses import dataclass
import uuid

import grpc

from .auth import AuthError, ConnectError, GoogleAuth
from .wire import Message, WireError, field

HOST = "googlehomefoyer-pa.googleapis.com:443"
PREFIX = "/google.internal.home.foyer.v1."
TIMEOUT = 15
MAX_MESSAGE = 10 * 1024 * 1024

APP_VERSION = "4.41.28.1"
CLIENT_ENVIRONMENT = base64.b64encode(
    field(1, 1) + field(2, field(2, APP_VERSION))
).decode()
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/27.2 Safari/605.1.15"
)
ORIGIN = "https://home.google.com"

DEVICE_TYPES = {"action.devices.types.CAMERA", "action.devices.types.DOORBELL"}

TALK_START = 1
TALK_STOP = 2

# Reasons Google gives when a camera refuses to stream
JOIN_REASONS = {
    2: "turned off by a user",
    3: "turned off by a schedule",
    4: "turned off because someone is home",
    8: "charging",
    10: "standby",
    11: "privacy switch",
    12: "too hot or too cold",
    13: "updating",
    15: "battery too low",
    17: "battery fault",
    100: "unreachable",
    102: "rebooting",
    103: "updating",
}


class ApiError(Exception):
    """A call to Google Home failed."""


@dataclass(frozen=True, slots=True)
class NestCamera:
    """A Nest camera or doorbell in Google Home."""

    google_id: str
    stream_id: str
    name: str
    model: str


@dataclass(frozen=True, slots=True)
class StreamAnswer:
    """The answer to a WebRTC offer."""

    stream_id: str
    sdp: str


def parse_cameras(response: Message) -> list[NestCamera]:
    """Find the Nest cameras in a GetHomeGraph response."""
    devices = response.messages(3)
    for home in response.messages(2):
        devices += home.messages(7)
        for room in home.messages(6):
            devices += room.messages(5)

    cameras: dict[str, NestCamera] = {}
    for device in devices:
        if device.text(6) not in DEVICE_TYPES:
            continue
        identity = device.message(1)
        google_id = identity.text(1)
        aliases = [identity.message(2), *device.message(39).messages(1)]
        stream_id = next(
            (
                alias.text(2)
                for alias in aliases
                if alias.text(2).startswith("DEVICE_")
                and (alias.text(1) == "PHX" or alias.text(1).startswith("nest"))
            ),
            None,
        )
        # Cameras of other brands in the home have no Nest ID
        if not google_id or not stream_id:
            continue
        name = device.message(18).text(1) or device.text(4) or "Nest camera"
        cameras[google_id] = NestCamera(
            google_id, stream_id, name.strip(), device.message(17).text(2)
        )
    return list(cameras.values())


class GoogleHomeClient:
    """Calls the Google Home service with the user's own sign-in."""

    def __init__(self, auth: GoogleAuth, channel: grpc.aio.Channel) -> None:
        """Initialize the client."""
        self._auth = auth
        self._channel = channel

    async def async_close(self) -> None:
        """Close the connection."""
        await self._channel.close()

    async def _call(self, service: str, method: str, request: bytes) -> Message:
        call = self._channel.unary_unary(f"{PREFIX}{service}/{method}")
        for attempt in range(2):
            token = await self._auth.async_get_token()
            try:
                response = await call(
                    request,
                    timeout=TIMEOUT,
                    metadata=(
                        ("authorization", f"Bearer {token}"),
                        ("request-id", str(uuid.uuid4())),
                        ("referer", ORIGIN),
                        ("origin", ORIGIN),
                        ("foyer-gha-environment", CLIENT_ENVIRONMENT),
                    ),
                )
                return Message(response)
            except grpc.aio.AioRpcError as err:
                if err.code() is grpc.StatusCode.UNAUTHENTICATED:
                    self._auth.invalidate()
                    if attempt == 0:
                        continue
                    raise AuthError("access token rejected") from None
                raise ApiError(f"{method} failed: {err.code().name}") from None
            except WireError as err:
                raise ApiError(f"{method} gave an unreadable answer") from err
        raise AssertionError("unreachable")

    async def async_get_cameras(self) -> list[NestCamera]:
        """Return the Nest cameras this account can see."""
        try:
            return parse_cameras(
                await self._call(
                    "StructuresService", "GetHomeGraph", field(3, str(uuid.uuid4()))
                )
            )
        except WireError as err:
            raise ApiError("GetHomeGraph gave an unreadable answer") from err

    async def async_wake(self, camera: NestCamera) -> None:
        """Tell the camera that someone is about to watch."""
        view = field(1, field(1, camera.google_id)) + field(2, 1)
        await self._call("CameraService", "SendCameraViewIntent", field(1, view))

    async def async_join(self, camera: NestCamera, offer: str) -> StreamAnswer:
        """Send a WebRTC offer and return the answer."""
        response = await self._call(
            "CameraService",
            "JoinStream",
            field(1, offer)
            + field(2, camera.stream_id)
            + field(3, "offer")
            + field(6, 1)  # default stream context
            + field(8, 2)  # full HD
            + field(9, 1),  # start playing
        )
        if status := response.number(8):
            reason = JOIN_REASONS.get(status, f"code {status}")
            raise ApiError(f"the camera is not available: {reason}")
        stream_id, sdp = response.text(3), response.text(1)
        if response.text(2) != "answer" or not stream_id or not sdp:
            raise ApiError("JoinStream returned no answer")
        return StreamAnswer(stream_id, sdp)

    async def async_extend(self, camera: NestCamera, stream_id: str) -> None:
        """Keep a stream alive."""
        response = await self._call(
            "CameraService",
            "JoinStream",
            field(2, camera.stream_id) + field(3, "extend") + field(4, stream_id),
        )
        if response.number(5) != 1:
            raise ApiError("the stream was not extended")

    async def async_end(self, camera: NestCamera, stream_id: str) -> None:
        """End a stream."""
        await self._call(
            "CameraService",
            "JoinStream",
            field(2, camera.stream_id)
            + field(3, "end")
            + field(4, stream_id)
            + field(7, 2),  # the user left
        )

    async def async_talk(
        self, camera: NestCamera, stream_id: str, command: int
    ) -> None:
        """Start or stop playing our audio on the camera's speaker."""
        await self._call(
            "CameraService",
            "SendTalkback",
            field(1, field(1, camera.google_id))
            + field(2, stream_id)
            + field(3, command),
        )


async def async_create_client(auth: GoogleAuth) -> GoogleHomeClient:
    """Create a client. Loading the certificates blocks, so not in the loop."""
    credentials = await asyncio.get_running_loop().run_in_executor(
        None, grpc.ssl_channel_credentials
    )
    channel = grpc.aio.secure_channel(
        HOST,
        credentials,
        options=(
            ("grpc.max_receive_message_length", MAX_MESSAGE),
            ("grpc.primary_user_agent", USER_AGENT),
        ),
    )
    return GoogleHomeClient(auth, channel)


__all__ = [
    "TALK_START",
    "TALK_STOP",
    "ApiError",
    "AuthError",
    "ConnectError",
    "GoogleHomeClient",
    "NestCamera",
    "async_create_client",
]
