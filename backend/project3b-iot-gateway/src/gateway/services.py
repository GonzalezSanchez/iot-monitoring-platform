"""Gateway business logic — the service layer between routes and repository.

Routes only translate HTTP to service calls and service errors to status codes
(see main.py); every rule of the device flow lives here.

Single-process by design (docs/project3-prd.md §2): the rate limiter and the
device cache are in-memory, so the gateway must run as one uvicorn process.
Several workers would each get their own limits and cache.
"""

import asyncio
import json
import logging
import time
import uuid
from datetime import UTC, datetime
from typing import Any, Protocol, cast

from aiokafka.errors import KafkaError, MessageSizeTooLargeError
from common.models import (
    AuthResponse,
    DeviceStatus,
    DeviceStatusResponse,
    MessageRequest,
    MessageResponse,
    RegisterRequest,
    RegisterResponse,
)

from gateway import config, repository, security
from gateway.rate_limiter import RateLimiter

logger = logging.getLogger("gateway")


class Producer(Protocol):
    async def send_and_wait(self, topic: str, value: bytes, key: bytes | None = None) -> Any: ...

    async def stop(self) -> None: ...


class ServiceError(Exception):
    """Base class; main.py maps each subclass to an HTTP status code."""

    detail = "Service error"

    def __init__(self, detail: str | None = None) -> None:
        super().__init__(detail or self.detail)
        self.detail = detail or self.detail


class DeviceAlreadyRegistered(ServiceError):
    detail = "Device already registered"


class InvalidCredentials(ServiceError):
    detail = "Invalid credentials"


class UnknownDevice(ServiceError):
    detail = "Unknown device"


class DeviceNotFound(ServiceError):
    detail = "Unknown device"


class DeviceSuspended(ServiceError):
    detail = "Device suspended"


class TokenDeviceMismatch(ServiceError):
    detail = "Token does not match device_id"


class PayloadTooLarge(ServiceError):
    detail = "Payload too large"


class RateLimited(ServiceError):
    detail = "Rate limit exceeded"


class BrokerUnavailable(ServiceError):
    detail = "Message broker unavailable"


def _utc_now_ms() -> str:
    """ISO-8601 UTC with millisecond precision — fine enough to measure latency."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class GatewayService:
    def __init__(self, limiter: RateLimiter) -> None:
        self.limiter = limiter
        # Set by the connect loop in main.py once Kafka is reachable
        self.producer: Producer | None = None
        # device_id -> (device item, cached_at); keeps the message hot path off DynamoDB.
        # Side effect: a suspension written to the table takes up to
        # DEVICE_CACHE_TTL_SECONDS to reach the message path.
        self._cache: dict[str, tuple[dict[str, Any], float]] = {}

    # --- device cache -------------------------------------------------------

    def clear_cache(self) -> None:
        self._cache.clear()

    async def _fresh_device(self, device_id: str) -> dict[str, Any] | None:
        """Read the device; on a cache miss also refresh last_seen.

        Touching once per cache period keeps last_seen accurate to within
        DEVICE_CACHE_TTL_SECONDS for devices that only send messages, at one
        DynamoDB write per device per period instead of one per message.
        """
        cached = self._cache.get(device_id)
        if cached and time.monotonic() - cached[1] < config.DEVICE_CACHE_TTL_SECONDS:
            return cached[0]
        device = await asyncio.to_thread(repository.get_device, device_id)
        if not device:
            self._cache.pop(device_id, None)
            return None
        if device["status"] != "suspended":
            touched = await asyncio.to_thread(repository.touch_device, device_id)
            if not touched:
                # suspended between our read and the touch
                device = dict(device, status="suspended")
        self._cache[device_id] = (device, time.monotonic())
        return device

    # --- use cases ----------------------------------------------------------

    async def register(self, body: RegisterRequest) -> RegisterResponse:
        api_key = security.generate_api_key()
        api_key_hash = await asyncio.to_thread(security.hash_api_key, api_key)
        try:
            await asyncio.to_thread(
                repository.create_device,
                body.device_id,
                body.device_type,
                api_key_hash,
                body.metadata,
            )
        except repository.DeviceAlreadyExists as exc:
            raise DeviceAlreadyRegistered() from exc
        return RegisterResponse(device_id=body.device_id, api_key=api_key, status="registered")

    async def authenticate(self, device_id: str, api_key: str) -> AuthResponse:
        device = await asyncio.to_thread(repository.get_device, device_id)
        if not device or not await asyncio.to_thread(
            security.verify_api_key, api_key, device["api_key_hash"]
        ):
            raise InvalidCredentials()
        if device["status"] == "suspended":
            raise DeviceSuspended()
        if not await asyncio.to_thread(repository.touch_device, device_id):
            raise DeviceSuspended()
        self._cache.pop(device_id, None)
        return AuthResponse(
            access_token=security.issue_token(device_id), expires_in=config.JWT_EXPIRY_SECONDS
        )

    async def accept_message(self, token_device: str, body: MessageRequest) -> MessageResponse:
        if body.device_id != token_device:
            raise TokenDeviceMismatch()
        if len(body.payload) > config.MAX_PAYLOAD_FIELDS:
            raise PayloadTooLarge()

        device = await self._fresh_device(token_device)
        if not device:
            raise UnknownDevice()
        if device["status"] == "suspended":
            raise DeviceSuspended()

        if not self.limiter.allow(token_device, device["device_type"]):
            raise RateLimited()

        producer = self.producer
        if producer is None:
            raise BrokerUnavailable()

        message_id = str(uuid.uuid4())
        event = {
            "schema_version": config.SCHEMA_VERSION,
            "message_id": message_id,
            "device_id": body.device_id,
            "device_type": device["device_type"],
            # location makes the topic message self-contained: the consumer maps it
            # to room_id without needing access to the Devices table
            "location": (device.get("metadata") or {}).get("location"),
            "payload": body.payload,
            "timestamp": body.timestamp.isoformat(),
            "received_at": _utc_now_ms(),
        }
        try:
            await producer.send_and_wait(
                config.TOPIC_SENSOR_EVENTS,
                json.dumps(event).encode(),
                key=body.device_id.encode(),
            )
        except MessageSizeTooLargeError as exc:
            raise PayloadTooLarge() from exc
        except KafkaError as exc:
            logger.warning("Kafka send failed for %s: %s", body.device_id, exc)
            raise BrokerUnavailable() from exc
        return MessageResponse(message_id=message_id)

    async def device_status(self, token_device: str, device_id: str) -> DeviceStatusResponse:
        if device_id != token_device:
            raise TokenDeviceMismatch()
        device = await asyncio.to_thread(repository.get_device, device_id)
        if not device:
            raise DeviceNotFound()
        return DeviceStatusResponse(
            device_id=device_id,
            status=effective_status(device),
            last_seen=device.get("last_seen"),
            rate_limit_per_minute=self.limiter.limit_for(device["device_type"]),
            rate_limit_remaining=self.limiter.remaining(device_id, device["device_type"]),
        )


def effective_status(device: dict[str, Any], now: datetime | None = None) -> DeviceStatus:
    """The stored status, except that an online device not seen for
    OFFLINE_AFTER_SECONDS is reported as offline.

    Derived on read instead of written by a background sweep: nothing has to
    run on a schedule, and the stored status stays owned by auth/suspension.
    """
    status = cast(DeviceStatus, device["status"])
    last_seen = device.get("last_seen")
    if status != "online" or not last_seen:
        return status
    try:
        seen = datetime.fromisoformat(str(last_seen).replace("Z", "+00:00"))
    except ValueError:
        return status
    if seen.tzinfo is None:
        seen = seen.replace(tzinfo=UTC)
    age = ((now or datetime.now(UTC)) - seen).total_seconds()
    return "offline" if age > config.OFFLINE_AFTER_SECONDS else status
