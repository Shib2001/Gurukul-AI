import asyncio
import hashlib
import json
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import TypeVar

from pydantic import BaseModel
from redis.asyncio import Redis
from redis.exceptions import RedisError

from gurukul_ai.providers import AIServiceError

ResponseT = TypeVar("ResponseT", bound=BaseModel)


class MemoryIdempotencyStore:
    def __init__(self, ttl_seconds: int, maximum_entries: int = 512) -> None:
        self._ttl_seconds = ttl_seconds
        self._maximum_entries = maximum_entries
        self._entries: dict[str, tuple[float, str, str]] = {}
        self._lock = asyncio.Lock()

    async def execute(
        self,
        scope: str,
        key: str,
        fingerprint: str,
        operation: Callable[[], Awaitable[ResponseT]],
        response_model: type[ResponseT],
    ) -> ResponseT:
        storage_key = self._make_key(scope, key)
        async with self._lock:
            self._remove_expired()
            cached = self._entries.get(storage_key)
            if cached is not None:
                _, stored_fingerprint, body = cached
                self._verify_fingerprint(stored_fingerprint, fingerprint)
                return response_model.model_validate_json(body)

            response = await operation()
            self._entries[storage_key] = (
                time.monotonic() + self._ttl_seconds,
                fingerprint,
                response.model_dump_json(),
            )
            if len(self._entries) > self._maximum_entries:
                oldest_key = min(
                    self._entries, key=lambda entry_key: self._entries[entry_key][0]
                )
                del self._entries[oldest_key]
            return response

    def _remove_expired(self) -> None:
        now = time.monotonic()
        expired = [
            key for key, entry in self._entries.items() if entry[0] <= now
        ]
        for key in expired:
            del self._entries[key]

    @staticmethod
    def _make_key(scope: str, key: str) -> str:
        return hashlib.sha256(f"{scope}:{key}".encode()).hexdigest()

    @staticmethod
    def _verify_fingerprint(stored: str, current: str) -> None:
        if stored != current:
            raise AIServiceError(
                "IDEMPOTENCY_KEY_REUSED",
                "This idempotency key was already used for a different request.",
                status_code=409,
                retryable=False,
            )


class RedisIdempotencyStore:
    _RELEASE_LOCK_SCRIPT = """
    if redis.call('get', KEYS[1]) == ARGV[1] then
        return redis.call('del', KEYS[1])
    end
    return 0
    """

    def __init__(
        self,
        redis: Redis,
        ttl_seconds: int,
        lock_seconds: int = 90,
    ) -> None:
        self._redis = redis
        self._ttl_seconds = ttl_seconds
        self._lock_seconds = lock_seconds

    async def execute(
        self,
        scope: str,
        key: str,
        fingerprint: str,
        operation: Callable[[], Awaitable[ResponseT]],
        response_model: type[ResponseT],
    ) -> ResponseT:
        try:
            return await self._execute(
                scope, key, fingerprint, operation, response_model
            )
        except RedisError as exc:
            raise AIServiceError(
                "AI_DEPENDENCY_UNAVAILABLE",
                "The idempotency service is temporarily unavailable.",
                status_code=503,
                retryable=True,
            ) from exc

    async def _execute(
        self,
        scope: str,
        key: str,
        fingerprint: str,
        operation: Callable[[], Awaitable[ResponseT]],
        response_model: type[ResponseT],
    ) -> ResponseT:
        digest = hashlib.sha256(f"{scope}:{key}".encode()).hexdigest()
        result_key = f"gurukul:ai:idempotency:v1:{digest}"
        lock_key = f"{result_key}:lock"

        cached = await self._read_result(result_key, fingerprint, response_model)
        if cached is not None:
            return cached

        lock_token = uuid.uuid4().hex
        lock_acquired = await self._redis.set(
            lock_key, lock_token, ex=self._lock_seconds, nx=True
        )
        if not lock_acquired:
            for _ in range(50):
                await asyncio.sleep(0.1)
                cached = await self._read_result(
                    result_key, fingerprint, response_model
                )
                if cached is not None:
                    return cached
            raise AIServiceError(
                "REQUEST_IN_PROGRESS",
                "A request with this idempotency key is still being processed.",
                status_code=409,
                retryable=True,
            )

        try:
            response = await operation()
            record = json.dumps(
                {
                    "fingerprint": fingerprint,
                    "response": response.model_dump(mode="json"),
                },
                separators=(",", ":"),
            )
            await self._redis.set(result_key, record, ex=self._ttl_seconds)
            return response
        finally:
            await self._redis.eval(
                self._RELEASE_LOCK_SCRIPT, 1, lock_key, lock_token
            )

    async def _read_result(
        self,
        result_key: str,
        fingerprint: str,
        response_model: type[ResponseT],
    ) -> ResponseT | None:
        serialized = await self._redis.get(result_key)
        if serialized is None:
            return None

        record = json.loads(serialized)
        self._verify_fingerprint(record["fingerprint"], fingerprint)
        return response_model.model_validate(record["response"])

    @staticmethod
    def _verify_fingerprint(stored: str, current: str) -> None:
        if stored != current:
            raise AIServiceError(
                "IDEMPOTENCY_KEY_REUSED",
                "This idempotency key was already used for a different request.",
                status_code=409,
                retryable=False,
            )
