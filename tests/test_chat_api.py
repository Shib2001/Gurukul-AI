import asyncio
import hashlib
import json
import logging
import re
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from langchain_core.embeddings import Embeddings
from qdrant_client import QdrantClient

from gurukul_ai.config import Settings
from gurukul_ai.main import create_app
from gurukul_ai.providers import (
    OPENROUTER_MODEL,
    FakeLessonProvider,
    OpenRouterLessonProvider,
    ProviderFailure,
    ProviderResult,
    to_run_response,
)
from gurukul_ai.schemas import AIChatRunRequest, AIRetrievedSource


class MemoryRunStore:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.locks: dict[str, str] = {}
        self.expirations: dict[str, int] = {}

    async def get(self, key: str) -> str | None:
        return self.values.get(key)

    async def set(self, key: str, value: str, _ttl: int) -> None:
        self.values[key] = value
        self.expirations[key] = _ttl

    async def acquire(self, key: str, _value: str, _ttl: int) -> bool:
        if key in self.locks:
            return False
        self.locks[key] = _value
        self.expirations[key] = _ttl
        return True

    async def release(self, key: str) -> None:
        self.locks.pop(key, None)

    async def ping(self) -> bool:
        return True


class CountingProvider:
    def __init__(self) -> None:
        self.calls = 0
        self.requests: list[AIChatRunRequest] = []

    async def generate(self, request: AIChatRunRequest) -> ProviderResult:
        self.calls += 1
        self.requests.append(request)
        return await FakeLessonProvider().generate(request)


class DeterministicEmbeddings(Embeddings):
    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self.embed_query(text) for text in texts]

    def embed_query(self, text: str) -> list[float]:
        vector = [0.0] * 128
        for token in re.findall(r"[a-z0-9]+", text.casefold()):
            index = int(hashlib.sha256(token.encode()).hexdigest()[:8], 16) % len(
                vector
            )
            vector[index] += 1.0
        return vector


class EmptyLessonIndex:
    async def search(
        self, _query: str, _grade_level: int
    ) -> list[AIRetrievedSource]:
        del _query, _grade_level
        return []

    async def search_current_lesson(
        self,
        _query: str,
        _lesson_topic: str,
        _grade_level: int,
    ) -> tuple[list[AIRetrievedSource], bool]:
        return [], False


class RelevantLessonIndex(EmptyLessonIndex):
    async def search_current_lesson(
        self,
        _query: str,
        _lesson_topic: str,
        _grade_level: int,
    ) -> tuple[list[AIRetrievedSource], bool]:
        return [
            AIRetrievedSource(
                source_id="maths-source-1",
                document_id="maths-pdf-1",
                document_title="Grade 5 Mathematics",
                page_number=40,
                grade_level=5,
                lesson_title="Adding fractions",
                content="To add unlike fractions, first find a common denominator.",
            )
        ], True


def _request(operation: str = "lesson_start") -> dict[str, object]:
    request: dict[str, object] = {
        "contract_version": "2026-01",
        "request_id": f"req_{uuid4().hex}",
        "idempotency_key": f"conversation:{uuid4()}",
        "operation": operation,
        "user_ref": "opaque-user",
        "conversation_ref": "opaque-conversation",
        "teacher_bot_id": "teacher_math",
        "subject_id": "subject_math",
        "student_context": {
            "grade_level": "5",
            "language": "en",
            "learning_preferences": [],
        },
        "messages": [],
        "limits": {"max_output_tokens": 700, "deadline_ms": 20_000},
        "policy_versions": {
            "safety": "1",
            "teacher": "math-3",
            "retrieval": "2",
        },
    }
    if operation == "lesson_turn":
        request["messages"] = [
            {
                "role": "assistant",
                "content": "What fraction is one slice out of four?",
                "created_at": datetime.now(UTC).isoformat(),
            },
            {
                "role": "user",
                "content": "One fourth.",
                "created_at": datetime.now(UTC).isoformat(),
            },
        ]
        request["lesson_state"] = {
            "topic": "Fractions",
            "phase": "checking_understanding",
            "understanding": "not_assessed",
            "next_action": "ask_question",
        }
    return request


def _client(
    provider: CountingProvider | None = None,
    lesson_index: EmptyLessonIndex | None = None,
) -> tuple[TestClient, CountingProvider]:
    model_provider = provider or CountingProvider()
    app = create_app(
        settings=Settings(
            AI_SERVICE_AUTH_KEY="test-shared-secret",
            AI_PROVIDER="fake",
        ),
        provider=model_provider,
        run_store=MemoryRunStore(),
        lesson_index=lesson_index or EmptyLessonIndex(),
    )
    return TestClient(app), model_provider


def _headers(payload: dict[str, object]) -> dict[str, str]:
    return {
        "Authorization": "Bearer test-shared-secret",
        "X-Request-ID": str(payload["request_id"]),
        "Idempotency-Key": str(payload["idempotency_key"]),
    }


def test_lesson_start_matches_backend_json_contract() -> None:
    payload = _request()
    client, provider = _client()

    with client:
        response = client.post(
            "/internal/v1/chat/runs",
            json=payload,
            headers=_headers(payload),
        )

    assert response.status_code == 200
    body = response.json()
    assert body["contract_version"] == "2026-01"
    assert body["status"] == "completed"
    assert body["content"]["text"]
    assert body["lesson_progress"] == {
        "topic": "Fractions",
        "phase": "checking_understanding",
        "understanding": "not_assessed",
        "next_action": "ask_question",
    }
    assert provider.calls == 1


def test_lesson_turn_uses_saved_lesson_state_contract() -> None:
    payload = _request("lesson_turn")
    client, _ = _client()

    with client:
        response = client.post(
            "/internal/v1/chat/runs",
            json=payload,
            headers=_headers(payload),
        )

    assert response.status_code == 200
    assert response.json()["lesson_progress"]["topic"] == "Fractions"


def test_off_topic_turn_returns_static_response_without_calling_provider() -> None:
    payload = _request("lesson_turn")
    client, provider = _client()

    with client:
        first = client.post(
            "/internal/v1/chat/runs",
            json=payload,
            headers=_headers(payload),
        )
        retry = client.post(
            "/internal/v1/chat/runs",
            json=payload,
            headers=_headers(payload),
        )

    assert first.status_code == 200
    assert retry.json() == first.json()
    body = first.json()
    assert body["content"]["text"] == (
        "Sorry, I can't help with that question. I'm your Mathematics teacher "
        "for grade 5. Please ask me something related to the current lesson."
    )
    assert body["model"]["logical_route"] == "off_topic_fallback"
    assert body["lesson_progress"]["topic"] == "Fractions"
    assert body["usage"]["input_tokens"] == body["usage"]["output_tokens"] == 0
    assert provider.calls == 0


def test_current_lesson_question_reaches_provider() -> None:
    payload = _request("lesson_turn")
    client, provider = _client(lesson_index=RelevantLessonIndex())

    with client:
        response = client.post(
            "/internal/v1/chat/runs",
            json=payload,
            headers=_headers(payload),
        )

    assert response.status_code == 200
    assert provider.calls == 1
    assert provider.requests[0].retrieved_context[0].source_id == "maths-source-1"


def test_live_chat_retrieves_pdf_context_for_the_student_grade() -> None:
    provider = CountingProvider()
    vector_client = QdrantClient(":memory:")
    app = create_app(
        settings=Settings(
            AI_SERVICE_AUTH_KEY="test-shared-secret",
            AI_PROVIDER="fake",
        ),
        provider=provider,
        run_store=MemoryRunStore(),
        embeddings=DeterministicEmbeddings(),
        vector_db_client=vector_client,
    )
    payload = _request()

    try:
        with TestClient(app) as client:
            response = client.post(
                "/internal/v1/chat/runs",
                json=payload,
                headers=_headers(payload),
            )
    finally:
        vector_client.close()

    assert response.status_code == 200
    retrieved = provider.requests[0].retrieved_context
    assert retrieved
    assert all(source.grade_level == 5 for source in retrieved)
    assert response.json()["citations"]
    assert response.json()["citations"][0]["source_id"] == retrieved[0].source_id


def test_matching_idempotent_retry_reuses_exact_response() -> None:
    payload = _request()
    client, provider = _client()

    with client:
        first = client.post(
            "/internal/v1/chat/runs",
            json=payload,
            headers=_headers(payload),
        )
        second = client.post(
            "/internal/v1/chat/runs",
            json=payload,
            headers=_headers(payload),
        )

    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert provider.calls == 1


def test_idempotency_key_cannot_be_reused_for_different_request() -> None:
    payload = _request()
    changed = {**payload, "request_id": f"req_{uuid4().hex}"}
    client, provider = _client()

    with client:
        first = client.post(
            "/internal/v1/chat/runs",
            json=payload,
            headers=_headers(payload),
        )
        second = client.post(
            "/internal/v1/chat/runs",
            json=changed,
            headers=_headers(changed),
        )

    assert first.status_code == 200
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "AI_INVALID_REQUEST"
    assert provider.calls == 1


def test_backend_authentication_is_required() -> None:
    payload = _request()
    client, _ = _client()
    headers = _headers(payload)
    headers["Authorization"] = "Bearer wrong-secret"

    with client:
        response = client.post(
            "/internal/v1/chat/runs",
            json=payload,
            headers=headers,
        )

    assert response.status_code == 401


def test_openrouter_provider_uses_code_selected_model_without_model_env() -> None:
    payload = AIChatRunRequest.model_validate(_request()).model_copy(
        update={
            "retrieved_context": [
                AIRetrievedSource(
                    source_id="maths-source-1",
                    document_id="maths-pdf-1",
                    document_title="Grade 5 Mathematics",
                    page_number=40,
                    grade_level=5,
                    lesson_title="Adding fractions",
                    content="To add unlike fractions, first find a common denominator.",
                )
            ]
        }
    )
    observed: dict[str, object] = {}

    def handle_request(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        observed["model"] = body["model"]
        observed["authorization"] = request.headers["Authorization"]
        observed["messages"] = body["messages"]
        observed["provider"] = body["provider"]
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "text": "What fraction is one slice out of four?",
                                    "topic": "Fractions",
                                    "phase": "checking_understanding",
                                    "understanding": "not_assessed",
                                    "next_action": "ask_question",
                                    "safety_status": "allowed",
                                    "safety_flags": [],
                                    "citation_ids": ["maths-source-1"],
                                }
                            )
                        }
                    }
                ],
                "usage": {
                    "prompt_tokens": 25,
                    "completion_tokens": 18,
                    "cost": 0.0001,
                },
            },
            request=request,
        )

    async def run_provider() -> ProviderResult:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handle_request)
        ) as client:
            provider = OpenRouterLessonProvider(
                client,
                Settings(
                    _env_file=None,
                    OPENROUTER_API_KEY="test-key",
                    OPENROUTER_BASE_URL="https://router.test/v1",
                ),
            )
            return await provider.generate(payload)

    result = asyncio.run(run_provider())

    assert observed["model"] == OPENROUTER_MODEL
    assert observed["provider"] == {"require_parameters": True}
    assert observed["authorization"] == "Bearer test-key"
    assert result.input_tokens == 25
    assert result.output_tokens == 18
    assert "common denominator" in str(observed["messages"])
    assert "never a numbered list" in str(observed["messages"]).lower()
    response = to_run_response(payload, result)
    assert response["citations"] == [
        {
            "source_id": "maths-source-1",
            "document_id": "maths-pdf-1",
            "document_title": "Grade 5 Mathematics",
            "page_number": 40,
            "lesson_title": "Adding fractions",
        }
    ]


def test_openrouter_invalid_response_logs_safe_field_diagnostic(
    caplog: pytest.LogCaptureFixture,
) -> None:
    payload = AIChatRunRequest.model_validate(_request())
    generated_content = json.dumps(
        {
            "text": "Private generated content",
            "topic": "Fractions",
            "phase": "checking_understanding",
            "understanding": "not_assessed",
            "next_action": "ask_question",
            "safety_status": "allowed",
            "safety_flags": [],
            "citation_ids": [],
        }
    )

    def handle_request(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": generated_content}}],
                "usage": {"completion_tokens": 18},
            },
            request=request,
        )

    async def run_provider() -> ProviderResult:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handle_request)
        ) as client:
            provider = OpenRouterLessonProvider(
                client,
                Settings(
                    _env_file=None,
                    OPENROUTER_API_KEY="test-key",
                    OPENROUTER_BASE_URL="https://router.test/v1",
                ),
            )
            return await provider.generate(payload)

    with (
        caplog.at_level(logging.WARNING, logger="gurukul_ai.providers"),
        pytest.raises(ProviderFailure),
    ):
        asyncio.run(run_provider())

    assert "missing required response field 'prompt_tokens'" in caplog.text
    assert "Private generated content" not in caplog.text
    assert "test-key" not in caplog.text
