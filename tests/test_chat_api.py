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
    ModelOutput,
    OpenRouterLessonProvider,
    OpenRouterSpeechProvider,
    ProviderFailure,
    ProviderResult,
    _system_prompt,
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


class FakeSpeechProvider:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    async def generate(self, text: str, request_id: str) -> bytes:
        self.calls.append((text, request_id))
        return b"fake-mp3-audio"


class CompletedLessonProvider(CountingProvider):
    def __init__(self, question_count: int = 4) -> None:
        super().__init__()
        self.question_count = question_count

    async def generate(self, request: AIChatRunRequest) -> ProviderResult:
        self.calls += 1
        self.requests.append(request)
        return ProviderResult(
            output=ModelOutput(
                text="You have completed this lesson.",
                topic="Adding fractions",
                phase="completed",
                understanding="correct",
                next_action="complete",
                mcqs=[
                    {
                        "question": f"Question {index}?",
                        "options": [
                            {"id": "A", "text": "Correct"},
                            {"id": "B", "text": "Incorrect"},
                            {"id": "C", "text": "Incorrect"},
                            {"id": "D", "text": "Incorrect"},
                        ],
                        "correct_option_id": "A",
                        "hint": "Look for the shared unit.",
                        "explanation": "This follows from the lesson passage.",
                        "citation_ids": [
                            request.retrieved_context[0].source_id
                            if request.retrieved_context
                            else "maths-source-1"
                        ],
                    }
                    for index in range(1, self.question_count + 1)
                ],
            ),
            input_tokens=20,
            output_tokens=150,
            estimated_cost=0.001,
        )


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
        self,
        _query: str,
        _grade_level: int,
        *,
        lesson_topic: str | None = None,
        top_k: int = 4,
    ) -> list[AIRetrievedSource]:
        del _query, _grade_level, lesson_topic, top_k
        return []

    async def search_current_lesson(
        self,
        _query: str,
        _lesson_topic: str,
        _grade_level: int,
    ) -> tuple[list[AIRetrievedSource], bool]:
        return [], False


class RecordingLessonIndex(EmptyLessonIndex):
    def __init__(self, subject_name: str = "Science") -> None:
        self.subject_name = subject_name
        self.searches: list[tuple[str, int, str | None, int]] = []

    async def search(
        self,
        query: str,
        grade_level: int,
        *,
        lesson_topic: str | None = None,
        top_k: int = 4,
    ) -> list[AIRetrievedSource]:
        self.searches.append((query, grade_level, lesson_topic, top_k))
        return [
            AIRetrievedSource(
                source_id=f"{self.subject_name.casefold()}-source-1",
                document_id=f"{self.subject_name.casefold()}-test",
                document_title=f"{self.subject_name} lessons",
                page_number=7,
                content=(
                    "A sentence expresses a complete thought."
                    if self.subject_name == "English"
                    else "Living things grow and need air, water, and food."
                ),
                grade_level=grade_level,
                lesson_number=1,
                lesson_title=(
                    "Writing Clear Sentences"
                    if self.subject_name == "English"
                    else "Living and Non-living Things"
                ),
            )
        ]


class RelevantLessonIndex(EmptyLessonIndex):
    def __init__(self) -> None:
        self.current_lesson_queries: list[tuple[str, str, int]] = []

    async def search_current_lesson(
        self,
        query: str,
        lesson_topic: str,
        grade_level: int,
    ) -> tuple[list[AIRetrievedSource], bool]:
        self.current_lesson_queries.append((query, lesson_topic, grade_level))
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


class GradeScopedLessonIndex(EmptyLessonIndex):
    async def search(
        self, _query: str, _grade_level: int
    ) -> list[AIRetrievedSource]:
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
        ]


class PracticeLessonIndex(EmptyLessonIndex):
    def __init__(self) -> None:
        self.search_arguments: list[tuple[str, int, int]] = []

    async def search(
        self,
        query: str,
        grade_level: int,
        *,
        lesson_topic: str | None = None,
        top_k: int = 4,
    ) -> list[AIRetrievedSource]:
        del lesson_topic
        self.search_arguments.append((query, grade_level, top_k))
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
        ]


class InteractionStateProvider(CountingProvider):
    def __init__(self, interaction_state: str) -> None:
        super().__init__()
        self.interaction_state = interaction_state

    async def generate(self, request: AIChatRunRequest) -> ProviderResult:
        self.calls += 1
        self.requests.append(request)
        return ProviderResult(
            output=ModelOutput(
                text=(
                    "A common denominator lets us compare the fractions. "
                    "Did that answer your question? Would you like to continue "
                    "our lesson?"
                ),
                topic="Fractions",
                phase="checking_understanding",
                understanding="unclear",
                next_action="clarify",
                interaction_state=self.interaction_state,
            ),
            input_tokens=20,
            output_tokens=30,
            estimated_cost=0.001,
        )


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
            "interaction_state": "lesson",
        }
    return request


def _client(
    provider: CountingProvider | None = None,
    lesson_index: EmptyLessonIndex | None = None,
    speech_provider: FakeSpeechProvider | None = None,
    science_lesson_index: EmptyLessonIndex | None = None,
    english_lesson_index: EmptyLessonIndex | None = None,
) -> tuple[TestClient, CountingProvider]:
    model_provider = provider or CountingProvider()
    app = create_app(
        settings=Settings(
            AI_SERVICE_AUTH_KEY="test-shared-secret",
            AI_PROVIDER="fake",
        ),
        provider=model_provider,
        run_store=MemoryRunStore(),
        speech_provider=speech_provider,
        lesson_index=lesson_index or EmptyLessonIndex(),
        science_lesson_index=science_lesson_index,
        english_lesson_index=english_lesson_index,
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
    assert body["mcqs"] == []
    assert provider.calls == 1


def test_science_lesson_uses_science_index_and_science_teacher_prompt() -> None:
    payload = _request()
    payload["teacher_bot_id"] = "teacher_science"
    payload["subject_id"] = "subject_science"
    science_index = RecordingLessonIndex()
    client, provider = _client(science_lesson_index=science_index)

    with client:
        response = client.post(
            "/internal/v1/chat/runs",
            json=payload,
            headers=_headers(payload),
        )

    assert response.status_code == 200
    assert provider.requests[0].teacher_bot_id == "teacher_science"
    assert provider.requests[0].subject_id == "subject_science"
    assert provider.requests[0].retrieved_context[0].source_id == "science-source-1"
    assert len(science_index.searches) == 1
    assert science_index.searches[0][1] == 5
    prompt = _system_prompt(provider.requests[0])
    assert "Science teacher" in prompt
    assert "Mathematics teacher" not in prompt


def test_english_lesson_uses_english_index_and_english_teacher_prompt() -> None:
    payload = _request()
    payload["teacher_bot_id"] = "teacher_english"
    payload["subject_id"] = "subject_english"
    english_index = RecordingLessonIndex("English")
    client, provider = _client(english_lesson_index=english_index)

    with client:
        response = client.post(
            "/internal/v1/chat/runs",
            json=payload,
            headers=_headers(payload),
        )

    assert response.status_code == 200
    assert provider.requests[0].teacher_bot_id == "teacher_english"
    assert provider.requests[0].subject_id == "subject_english"
    assert provider.requests[0].retrieved_context[0].source_id == "english-source-1"
    assert len(english_index.searches) == 1
    assert english_index.searches[0][1] == 5
    prompt = _system_prompt(provider.requests[0])
    assert "English teacher" in prompt
    assert "Teach English skills" in prompt
    assert "Mathematics teacher" not in prompt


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


def test_unmatched_turn_still_reaches_provider_for_interruption_handling() -> None:
    payload = _request("lesson_turn")
    payload["messages"][-1]["content"] = "Can you explain decimals?"
    provider = InteractionStateProvider("awaiting_resume")
    client, provider = _client(provider)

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
    assert body["interaction_state"] == "awaiting_resume"
    assert body["lesson_progress"]["topic"] == "Fractions"
    assert provider.requests[0].retrieved_context == []
    assert provider.calls == 1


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


def test_separate_math_question_is_answered_without_advancing_lesson() -> None:
    payload = _request("lesson_turn")
    payload["messages"][-1]["content"] = "Can you explain decimals?"
    provider = InteractionStateProvider("awaiting_resume")
    client, provider = _client(
        provider=provider,
        lesson_index=GradeScopedLessonIndex(),
    )

    with client:
        response = client.post(
            "/internal/v1/chat/runs",
            json=payload,
            headers=_headers(payload),
        )

    assert response.status_code == 200
    body = response.json()
    assert body["interaction_state"] == "awaiting_resume"
    assert body["lesson_progress"]["topic"] == "Fractions"
    assert body["mcqs"] == []
    assert provider.calls == 1


def test_resume_confirmation_turn_gets_lesson_context() -> None:
    payload = _request("lesson_turn")
    payload["messages"][-1]["content"] = "Yes, please continue."
    payload["lesson_state"]["interaction_state"] = "awaiting_resume"
    provider = InteractionStateProvider("lesson")
    client, provider = _client(
        provider=provider,
        lesson_index=GradeScopedLessonIndex(),
    )

    with client:
        response = client.post(
            "/internal/v1/chat/runs",
            json=payload,
            headers=_headers(payload),
        )

    assert response.status_code == 200
    assert response.json()["interaction_state"] == "lesson"
    assert provider.requests[0].lesson_state["interaction_state"] == "awaiting_resume"
    assert provider.requests[0].retrieved_context[0].source_id == "maths-source-1"


def test_end_lesson_request_retrieves_current_lesson_not_command_text() -> None:
    payload = _request("lesson_turn")
    payload["messages"][-1]["content"] = "end lesson"
    payload["lesson_state"]["end_lesson_requested"] = True
    lesson_index = RelevantLessonIndex()
    client, provider = _client(lesson_index=lesson_index)

    with client:
        response = client.post(
            "/internal/v1/chat/runs",
            json=payload,
            headers=_headers(payload),
        )

    assert response.status_code == 200
    assert lesson_index.current_lesson_queries == [("Fractions", "Fractions", 5)]
    assert provider.requests[0].lesson_state["end_lesson_requested"] is True
    assert provider.requests[0].retrieved_context[0].source_id == "maths-source-1"


@pytest.mark.parametrize(
    ("interaction_state", "expected_instruction"),
    [
        ("lesson", "answer it briefly without advancing the saved lesson"),
        ("awaiting_resume", "clearly agrees to resume"),
    ],
)
def test_system_prompt_guides_pause_and_resume(
    interaction_state: str,
    expected_instruction: str,
) -> None:
    payload = AIChatRunRequest.model_validate(_request("lesson_turn")).model_copy(
        update={
            "lesson_state": {
                "topic": "Fractions",
                "interaction_state": interaction_state,
            }
        }
    )

    prompt = _system_prompt(payload)

    assert expected_instruction in prompt
    assert "Did that answer your question? Would you like to continue our lesson?" in prompt


def test_system_prompt_ends_lesson_from_discussed_concepts_on_request() -> None:
    payload = AIChatRunRequest.model_validate(_request("lesson_turn")).model_copy(
        update={
            "lesson_state": {
                "topic": "Fractions",
                "interaction_state": "awaiting_resume",
                "end_lesson_requested": True,
            }
        }
    )

    prompt = _system_prompt(payload)

    assert "End the current lesson now and generate its final quiz." in prompt
    assert "concepts that were actually taught or discussed" in prompt
    assert "supplied PDF passages" in prompt
    assert "interaction_state to lesson" in prompt


@pytest.mark.parametrize("question_count", [4, 5])
def test_completed_lesson_returns_only_grounded_mcqs(question_count: int) -> None:
    payload = _request("lesson_turn")
    client, _ = _client(
        provider=CompletedLessonProvider(question_count),
        lesson_index=RelevantLessonIndex(),
    )

    with client:
        response = client.post(
            "/internal/v1/chat/runs",
            json=payload,
            headers=_headers(payload),
        )

    assert response.status_code == 200
    mcqs = response.json()["mcqs"]
    assert len(mcqs) == question_count
    assert all(len(mcq["options"]) == 4 for mcq in mcqs)
    assert all(mcq["citation_ids"] == ["maths-source-1"] for mcq in mcqs)
    assert all("correct_option_id" in mcq for mcq in mcqs)


def test_independent_practice_quiz_retrieves_for_grade_and_returns_mcq_citations() -> None:
    payload = _request("lesson_turn")
    payload["lesson_state"] = {
        "topic": "Grade 5 Mathematics curriculum topics and worked examples",
        "practice_quiz_requested": True,
        "practice_question_count": 4,
    }
    lesson_index = PracticeLessonIndex()
    client, provider = _client(
        provider=CompletedLessonProvider(4),
        lesson_index=lesson_index,
    )

    with client:
        response = client.post(
            "/internal/v1/chat/runs",
            json=payload,
            headers=_headers(payload),
        )

    assert response.status_code == 200
    assert lesson_index.search_arguments == [
        ("Grade 5 Mathematics curriculum topics and worked examples", 5, 8)
    ]
    assert provider.requests[0].retrieved_context[0].source_id == "maths-source-1"
    assert len(response.json()["mcqs"]) == 4
    assert response.json()["citations"][0]["source_id"] == "maths-source-1"
    assert response.json()["mcqs"][0]["hint"]


def test_english_independent_practice_uses_english_index_and_prompt() -> None:
    payload = _request("lesson_turn")
    payload["teacher_bot_id"] = "teacher_english"
    payload["subject_id"] = "subject_english"
    payload["lesson_state"] = {
        "topic": "Grade 5 English curriculum topics, concepts, and worked examples",
        "practice_quiz_requested": True,
        "practice_question_count": 4,
    }
    english_index = RecordingLessonIndex("English")
    client, provider = _client(
        provider=CompletedLessonProvider(4),
        english_lesson_index=english_index,
    )

    with client:
        response = client.post(
            "/internal/v1/chat/runs",
            json=payload,
            headers=_headers(payload),
        )

    assert response.status_code == 200
    assert provider.requests[0].subject_id == "subject_english"
    assert english_index.searches == [
        (
            "Grade 5 English curriculum topics, concepts, and worked examples",
            5,
            None,
            8,
        )
    ]
    assert provider.requests[0].retrieved_context[0].source_id == "english-source-1"
    assert response.json()["mcqs"][0]["citation_ids"] == ["english-source-1"]
    assert response.json()["citations"][0]["source_id"] == "english-source-1"
    prompt = _system_prompt(provider.requests[0])
    assert "English teacher" in prompt
    assert "English PDF passages" in prompt


def test_independent_practice_quiz_supports_ten_questions() -> None:
    payload = _request("lesson_turn")
    payload["lesson_state"] = {
        "topic": "Grade 5 Mathematics curriculum topics and worked examples",
        "practice_quiz_requested": True,
        "practice_question_count": 10,
    }
    client, provider = _client(
        provider=CompletedLessonProvider(10),
        lesson_index=PracticeLessonIndex(),
    )

    with client:
        response = client.post(
            "/internal/v1/chat/runs",
            json=payload,
            headers=_headers(payload),
        )

    assert response.status_code == 200
    assert len(response.json()["mcqs"]) == 10
    assert len(provider.requests[0].retrieved_context) > 0


def test_independent_practice_requires_retrieved_material() -> None:
    payload = _request("lesson_turn")
    payload["lesson_state"] = {
        "topic": "Grade 5 Mathematics curriculum topics",
        "practice_quiz_requested": True,
        "practice_question_count": 4,
    }
    client, provider = _client()

    with client:
        response = client.post(
            "/internal/v1/chat/runs",
            json=payload,
            headers=_headers(payload),
        )

    assert response.status_code == 422
    assert provider.calls == 0


def test_independent_practice_rejects_question_count_above_ten() -> None:
    payload = _request("lesson_turn")
    payload["lesson_state"] = {
        "topic": "Grade 5 Mathematics curriculum topics",
        "practice_quiz_requested": True,
        "practice_question_count": 11,
    }
    client, provider = _client(lesson_index=PracticeLessonIndex())

    with client:
        response = client.post(
            "/internal/v1/chat/runs",
            json=payload,
            headers=_headers(payload),
        )

    assert response.status_code == 422
    assert response.json()["error"]["message"] == (
        "Choose a question count from 1 to 10."
    )
    assert provider.calls == 0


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


def test_backend_authentication_is_required(
    caplog: pytest.LogCaptureFixture,
) -> None:
    payload = _request()
    client, _ = _client()
    headers = _headers(payload)
    headers["Authorization"] = "Bearer wrong-secret"

    with caplog.at_level(logging.WARNING, logger="gurukul_ai.main"), client:
        response = client.post(
            "/internal/v1/chat/runs",
            json=payload,
            headers=headers,
        )

    assert response.status_code == 401
    assert "backend and AI service keys do not match" in caplog.text
    assert payload["request_id"] in caplog.text


def test_internal_speech_route_returns_audio_and_requires_service_auth() -> None:
    speech_provider = FakeSpeechProvider()
    client, _ = _client(speech_provider=speech_provider)

    with client:
        rejected = client.post(
            "/internal/v1/audio/speech",
            json={"text": "Let’s learn about fractions."},
        )
        response = client.post(
            "/internal/v1/audio/speech",
            json={"text": "Let’s learn about fractions."},
            headers={
                "Authorization": "Bearer test-shared-secret",
                "X-Request-ID": "speech-request-1",
            },
        )
        audio_schema = client.get("/openapi.json").json()["paths"][
            "/internal/v1/audio/speech"
        ]["post"]["responses"]["200"]["content"]["audio/mpeg"]["schema"]

    assert rejected.status_code == 401
    assert response.status_code == 200
    assert response.content == b"fake-mp3-audio"
    assert response.headers["content-type"] == "audio/mpeg"
    assert response.headers["cache-control"] == "private, no-store"
    assert audio_schema == {"type": "string", "format": "binary"}
    assert speech_provider.calls == [
        ("Let’s learn about fractions.", "speech-request-1")
    ]


@pytest.mark.parametrize(
    ("voice_api_key", "expected_api_key"),
    [
        ("", "test-openrouter-key"),
        ("test-voice-key", "test-voice-key"),
    ],
)
def test_openrouter_speech_provider_uses_configured_model_and_voice(
    voice_api_key: str,
    expected_api_key: str,
) -> None:
    observed: dict[str, object] = {}

    def handle_request(request: httpx.Request) -> httpx.Response:
        observed["url"] = str(request.url)
        observed["authorization"] = request.headers["Authorization"]
        observed["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            content=b"mp3-audio",
            headers={"Content-Type": "audio/mpeg"},
            request=request,
        )

    async def run() -> bytes:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handle_request)
        ) as http_client:
            speech_provider = OpenRouterSpeechProvider(
                http_client,
                Settings(
                    OPENROUTER_API_KEY="test-openrouter-key",
                    OPENROUTER_TTS_API_KEY=voice_api_key,
                    OPENROUTER_BASE_URL="https://openrouter.test/api/v1",
                    OPENROUTER_TTS_MODEL="test/tts",
                ),
            )
            return await speech_provider.generate("Hello, learner.", "speech-123")

    assert asyncio.run(run()) == b"mp3-audio"
    assert observed["url"] == "https://openrouter.test/api/v1/audio/speech"
    assert observed["authorization"] == f"Bearer {expected_api_key}"
    assert observed["body"] == {
        "model": "test/tts",
        "input": (
            "Speak as an older male teacher, with a warm, calm, "
            "clear voice and gentle, unhurried pacing. Read this response "
            "naturally: Hello, learner."
        ),
        "speed": 0.9,
        "response_format": "mp3",
    }


def test_openrouter_speech_provider_explains_payment_required_without_retrying() -> None:
    def handle_request(request: httpx.Request) -> httpx.Response:
        return httpx.Response(402, request=request)

    async def run() -> None:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handle_request)
        ) as http_client:
            speech_provider = OpenRouterSpeechProvider(
                http_client,
                Settings(
                    OPENROUTER_API_KEY="test-openrouter-key",
                    OPENROUTER_BASE_URL="https://openrouter.test/api/v1",
                ),
            )
            await speech_provider.generate("Hello, learner.", "speech-402")

    with pytest.raises(ProviderFailure) as failure:
        asyncio.run(run())

    assert failure.value.status_code == 503
    assert failure.value.retryable is False
    assert "OpenRouter account needs credits or a higher spending limit" in (
        failure.value.message
    )


def test_openrouter_speech_provider_uses_free_model_by_default() -> None:
    observed: dict[str, object] = {}

    def handle_request(request: httpx.Request) -> httpx.Response:
        observed["model"] = json.loads(request.content)["model"]
        return httpx.Response(
            200,
            content=b"mp3-audio",
            headers={"Content-Type": "audio/mpeg"},
            request=request,
        )

    async def run() -> bytes:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handle_request)
        ) as http_client:
            speech_provider = OpenRouterSpeechProvider(
                http_client,
                Settings(_env_file=None, OPENROUTER_API_KEY="test-openrouter-key"),
            )
            return await speech_provider.generate("Hello, learner.", "speech-free")

    assert asyncio.run(run()) == b"mp3-audio"
    assert observed["model"] == "fish-audio/s3-pro:free"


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
        observed["response_format"] = body["response_format"]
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
    response_format = observed["response_format"]
    assert isinstance(response_format, dict)
    assert response_format["type"] == "json_schema"
    json_schema = response_format["json_schema"]
    assert isinstance(json_schema, dict)
    assert json_schema["strict"] is True
    schema = json_schema["schema"]
    assert isinstance(schema, dict)
    properties = schema["properties"]
    assert isinstance(properties, dict)
    assert properties["phase"]["enum"] == [
        "teaching",
        "checking_understanding",
        "completed",
    ]
    assert properties["next_action"]["enum"] == [
        "ask_question",
        "continue",
        "reteach",
        "clarify",
        "complete",
    ]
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


@pytest.mark.parametrize(
    ("field", "invalid_value", "valid_values"),
    [
        (
            "phase",
            "interruption",
            ("teaching", "checking_understanding", "completed"),
        ),
        (
            "next_action",
            "pause",
            ("ask_question", "continue", "reteach", "clarify", "complete"),
        ),
    ],
)
def test_openrouter_invalid_response_logs_safe_field_diagnostic(
    caplog: pytest.LogCaptureFixture,
    field: str,
    invalid_value: str,
    valid_values: tuple[str, ...],
) -> None:
    payload = AIChatRunRequest.model_validate(_request())
    output = {
        "text": "Private generated content",
        "topic": "Fractions",
        "phase": "checking_understanding",
        "understanding": "not_assessed",
        "next_action": "ask_question",
        "safety_status": "allowed",
        "safety_flags": [],
        "citation_ids": [],
    }
    output[field] = invalid_value
    generated_content = json.dumps(output)

    def handle_request(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": generated_content}}],
                "usage": {"prompt_tokens": 25, "completion_tokens": 18},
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
        caplog.at_level(logging.ERROR, logger="gurukul_ai.providers"),
        pytest.raises(ProviderFailure),
    ):
        asyncio.run(run_provider())

    assert f"{field} (literal_error:" in caplog.text
    assert f"received {field}='{invalid_value}'" in caplog.text
    assert all(value in caplog.text for value in valid_values)
    assert "Private generated content" not in caplog.text
    assert "test-key" not in caplog.text
