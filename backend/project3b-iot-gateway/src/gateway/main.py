"""Project 3b-1 — device gateway (docs/project3-prd.md §6–§7).

Flow: register (api key, shown once) → auth (key → 1h JWT) → messages
(Bearer JWT → validate → rate-limit → produce to Kafka, key = device_id).

Routes stay thin: HTTP in, service call, service errors mapped to status codes.
The rules themselves live in services.py.
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

from aiokafka import AIOKafkaProducer
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from jwt import PyJWTError as JWTError

from common.models import (
    AuthRequest,
    AuthResponse,
    DeviceStatusResponse,
    MessageRequest,
    MessageResponse,
    RegisterRequest,
    RegisterResponse,
)
from gateway import config, security, services
from gateway.rate_limiter import RateLimiter

logger = logging.getLogger("gateway")

_STATUS_CODES: dict[type[services.ServiceError], int] = {
    services.DeviceAlreadyRegistered: 409,
    services.InvalidCredentials: 401,
    services.UnknownDevice: 401,
    services.DeviceNotFound: 404,
    services.DeviceSuspended: 403,
    services.TokenDeviceMismatch: 403,
    services.PayloadTooLarge: 422,
    services.RateLimited: 429,
    services.BrokerUnavailable: 503,
}


async def connect_producer(service: services.GatewayService) -> None:
    """Keep trying until Kafka is reachable, then hand the producer to the service.

    Runs in the background so the gateway starts (and serves /health) even when
    the broker is still booting; /messages answers 503 until this succeeds.
    Once connected, aiokafka reconnects on its own after broker restarts.
    """
    attempt = 0
    while service.producer is None:
        attempt += 1
        producer = AIOKafkaProducer(bootstrap_servers=config.KAFKA_BOOTSTRAP_SERVERS)
        try:
            await producer.start()
        except asyncio.CancelledError:
            with suppress(Exception):
                await producer.stop()
            raise
        except Exception as exc:
            with suppress(Exception):
                await producer.stop()
            if attempt == 1 or attempt % 12 == 0:
                logger.warning(
                    "Kafka not reachable at %s (attempt %d): %s — retrying every %.0fs",
                    config.KAFKA_BOOTSTRAP_SERVERS,
                    attempt,
                    exc,
                    config.KAFKA_RECONNECT_SECONDS,
                )
            await asyncio.sleep(config.KAFKA_RECONNECT_SECONDS)
            continue
        service.producer = producer
        logger.info("Kafka producer connected to %s", config.KAFKA_BOOTSTRAP_SERVERS)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    if not config.JWT_SECRET:
        raise RuntimeError("JWT_SECRET is not set — the gateway refuses to start without it")
    limits = config.load_rate_limits()
    service = services.GatewayService(RateLimiter(limits["default"], limits["per_type"]))
    app.state.service = service
    connector = asyncio.create_task(connect_producer(service))
    try:
        yield
    finally:
        connector.cancel()
        with suppress(asyncio.CancelledError):
            await connector
        if service.producer is not None:
            await service.producer.stop()


app = FastAPI(title="IoT Device Gateway", lifespan=lifespan)


@app.exception_handler(services.ServiceError)
async def service_error_handler(request: Request, exc: services.ServiceError) -> JSONResponse:
    status_code = _STATUS_CODES.get(type(exc), 500)
    return JSONResponse(status_code=status_code, content={"detail": exc.detail})


def get_service(request: Request) -> services.GatewayService:
    service: services.GatewayService = request.app.state.service
    return service


def authenticated_device(request: Request) -> str:
    """Extract and verify the Bearer JWT; return the device_id (sub)."""
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing bearer token")
    try:
        return security.verify_token(header.removeprefix("Bearer "))
    except JWTError:
        raise HTTPException(status_code=401, detail="Invalid or expired token")


@app.get("/health")
async def health(service: services.GatewayService = Depends(get_service)) -> dict[str, object]:
    return {
        "status": "ok",
        "service": "gateway",
        "kafka_connected": service.producer is not None,
    }


@app.post("/devices/register", response_model=RegisterResponse, status_code=201)
async def register(
    body: RegisterRequest, service: services.GatewayService = Depends(get_service)
) -> RegisterResponse:
    return await service.register(body)


@app.post("/devices/{device_id}/auth", response_model=AuthResponse)
async def auth(
    device_id: str, body: AuthRequest, service: services.GatewayService = Depends(get_service)
) -> AuthResponse:
    return await service.authenticate(device_id, body.api_key)


@app.post("/messages", response_model=MessageResponse, status_code=202)
async def messages(
    body: MessageRequest,
    token_device: str = Depends(authenticated_device),
    service: services.GatewayService = Depends(get_service),
) -> MessageResponse:
    return await service.accept_message(token_device, body)


@app.get("/devices/{device_id}/status", response_model=DeviceStatusResponse)
async def device_status(
    device_id: str,
    token_device: str = Depends(authenticated_device),
    service: services.GatewayService = Depends(get_service),
) -> DeviceStatusResponse:
    return await service.device_status(token_device, device_id)
