import asyncio
import hashlib
import json
import re
import unittest
from pathlib import Path

import httpx
from fastapi.testclient import TestClient
from langchain_core.embeddings import Embeddings
from pydantic import SecretStr
from qdrant_client import QdrantClient

from gurukul_ai.config import Settings
from gurukul_ai.contracts import (
    ChatRunRequest,
    GeneratedChatContent,
    QuizExplanationRequest,
)
from gurukul_ai.main import create_app
from gurukul_ai.providers import OpenRouterProvider
from gurukul_ai.retrieval import MathsPdfIndex

SERVICE_KEY = "local-test-service-key-with-at-least-32-characters"


class TestEmbeddings(Embeddings):
    def __init__(self) -> None:
        self.document_embedding_calls = 0

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        self.document_embedding_calls += 1
        return [self.embed_query(text) for text in texts]

    def embed_query(self, text: str) -> list[float]:
        vector = [0.0] * 128
        for token in re.findall(r"[a-z0-9]+", text.casefold()):
            index = int(hashlib.sha256(token.encode()).hexdigest()[:8], 16) % len(
                vector
            )
            vector[index] += 1.0
        return vector


class RecordingProvider:
    def __init__(self) -> None:
        self.chat_calls = 0
        self.explanation_calls = 0

    async def generate_chat(self, request: ChatRunRequest) -> GeneratedChatContent:
        self.chat_calls += 1
        return GeneratedChatContent(
            answer=f"Let's learn {request.lesson_topic}.",
            citation_ids=[request.retrieved_chunks[0].source_id]
            if request.retrieved_chunks
            else [],
            lesson_topic=request.lesson_topic,
            lesson_position=request.lesson_position,
        )

    async def explain_quiz_result(self, _request: QuizExplanationRequest) -> str:
        del _request
        self.explanation_calls += 1
        return "Here is why that answer is correct."


def build_client(provider: RecordingProvider) -> TestClient:
    settings = Settings(
        _env_file=None,
        app_env="test",
        ai_service_auth_key=SecretStr(SERVICE_KEY),
        ai_provider="fake",
        embedding_provider="fake",
    )
    return TestClient(
        create_app(
            settings=settings,
            provider=provider,
            embeddings=TestEmbeddings(),
            vector_db_client=QdrantClient(":memory:"),
        )
    )


class ClassroomApiTests(unittest.TestCase):
    def test_pdf_index_reuses_qdrant_collection_without_reembedding(self) -> None:
        client = QdrantClient(":memory:")
        embeddings = TestEmbeddings()

        async def create_indexes() -> tuple[MathsPdfIndex, MathsPdfIndex, int]:
            first = await MathsPdfIndex.from_pdf(
                Path("Maths.pdf"),
                embeddings,
                client,
                collection_name="test_maths_pdf",
                embedding_id="test-embedding-model",
            )
            embedding_calls_after_first_index = embeddings.document_embedding_calls
            second = await MathsPdfIndex.from_pdf(
                Path("Maths.pdf"),
                embeddings,
                client,
                collection_name="test_maths_pdf",
                embedding_id="test-embedding-model",
            )
            return first, second, embedding_calls_after_first_index

        try:
            first, second, embedding_calls_after_first_index = asyncio.run(
                create_indexes()
            )
        finally:
            client.close()

        self.assertEqual(first.chunk_count, second.chunk_count)
        self.assertEqual(
            embeddings.document_embedding_calls, embedding_calls_after_first_index
        )

    def test_chat_uses_supplied_sources_and_is_idempotent(self) -> None:
        provider = RecordingProvider()
        payload = {
            "request_id": "req-test-chat-1",
            "idempotency_key": "classroom-turn-0001",
            "session_id": "session-1",
            "student_id": "student-1",
            "student_message": "What is a fraction?",
            "subject": "Mathematics",
            "grade_level": "5",
            "lesson_topic": "Fractions",
            "lesson_position": 2,
            "retrieved_chunks": [
                {
                    "source_id": "source-1",
                    "document_id": "pdf-1",
                    "document_title": "Math workbook",
                    "page_number": 4,
                    "content": "A fraction represents equal parts of a whole.",
                    "grade_level": 5,
                }
            ],
        }

        with build_client(provider) as client:
            first = client.post(
                "/internal/v1/chat/runs",
                json=payload,
                headers={"X-AI-Service-Key": SERVICE_KEY},
            )
            replay = client.post(
                "/internal/v1/chat/runs",
                json=payload,
                headers={"X-AI-Service-Key": SERVICE_KEY},
            )

        self.assertEqual(first.status_code, 200)
        self.assertTrue(first.json()["run_id"].startswith("run_"))
        self.assertEqual(first.json()["status"], "completed")
        self.assertEqual(first.json()["citations"][0]["source_id"], "source-1")
        self.assertEqual(first.json()["lesson_position"], 2)
        self.assertEqual(replay.json(), first.json())
        self.assertEqual(provider.chat_calls, 1)

    def test_reusing_idempotency_key_with_different_body_conflicts(self) -> None:
        provider = RecordingProvider()
        payload = {
            "request_id": "req-test-chat-2",
            "idempotency_key": "classroom-turn-0002",
            "conversation_id": "conversation-1",
            "student_id": "student-1",
            "student_message": "Explain fractions.",
            "grade_level": "5",
            "lesson_topic": "Fractions",
        }

        with build_client(provider) as client:
            first = client.post(
                "/internal/v1/chat/runs",
                json=payload,
                headers={"X-AI-Service-Key": SERVICE_KEY},
            )
            payload["student_message"] = "Explain decimals."
            second = client.post(
                "/internal/v1/chat/runs",
                json=payload,
                headers={"X-AI-Service-Key": SERVICE_KEY},
            )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 409)
        self.assertEqual(second.json()["error"]["code"], "IDEMPOTENCY_KEY_REUSED")
        self.assertEqual(provider.chat_calls, 1)

    def test_chat_rejects_missing_service_auth_with_contract_error(self) -> None:
        provider = RecordingProvider()
        with build_client(provider) as client:
            response = client.post(
                "/internal/v1/chat/runs",
                json={
                    "request_id": "req-test-chat-3",
                    "idempotency_key": "classroom-turn-0003",
                    "session_id": "session-1",
                    "student_id": "student-1",
                    "student_message": "Explain fractions.",
                    "grade_level": "5",
                    "lesson_topic": "Fractions",
                },
            )

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["error"]["code"], "AI_UNAUTHORIZED")

    def test_quiz_explanation_uses_backend_result_without_scoring(self) -> None:
        provider = RecordingProvider()
        with build_client(provider) as client:
            response = client.post(
                "/internal/v1/quiz/explain",
                headers={"X-AI-Service-Key": SERVICE_KEY},
                json={
                    "request_id": "req-test-quiz-1",
                    "idempotency_key": "quiz-explain-0001",
                    "session_id": "session-1",
                    "student_id": "student-1",
                    "grade_level": "5",
                    "question": "What is 1/2 + 1/2?",
                    "student_answer": "1",
                    "correct_answer": "1",
                    "is_correct": True,
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["explanation"], "Here is why that answer is correct."
        )
        self.assertEqual(provider.explanation_calls, 1)

    def test_retrieval_is_filtered_to_requested_grade_and_excludes_answer_keys(
        self,
    ) -> None:
        provider = RecordingProvider()
        with build_client(provider) as client:
            response = client.post(
                "/internal/v1/retrieval/search",
                headers={"X-AI-Service-Key": SERVICE_KEY},
                json={
                    "request_id": "req-retrieval-test",
                    "subject": "Mathematics",
                    "grade_level": 5,
                    "query": "adding unlike fractions",
                    "top_k": 4,
                },
            )

        self.assertEqual(response.status_code, 200)
        results = response.json()["results"]
        self.assertTrue(results)
        self.assertTrue(all(result["grade_level"] == 5 for result in results))
        self.assertTrue(
            any("Fractions: Addition" in result["lesson_title"] for result in results)
        )
        self.assertTrue(
            all("answer key" not in result["content"].casefold() for result in results)
        )

    def test_chat_automatically_retrieves_lessons_for_the_student_grade(self) -> None:
        provider = RecordingProvider()
        with build_client(provider) as client:
            response = client.post(
                "/internal/v1/chat/runs",
                headers={"X-AI-Service-Key": SERVICE_KEY},
                json={
                    "request_id": "req-auto-rag-test",
                    "idempotency_key": "classroom-rag-turn-0001",
                    "session_id": "session-1",
                    "student_id": "student-1",
                    "student_message": "How do I add fractions with unlike denominators?",
                    "grade_level": "5",
                    "lesson_topic": "Fractions",
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["citations"])
        self.assertIn(response.json()["citations"][0]["page_number"], (40, 41))

    def test_openrouter_uses_configured_base_url_and_model(self) -> None:
        observed: dict[str, object] = {}

        def respond(request: httpx.Request) -> httpx.Response:
            observed["url"] = str(request.url)
            observed["authorization"] = request.headers.get("Authorization")
            observed["payload"] = json.loads(request.content)
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": (
                                    '{"answer":"Fractions are equal parts.",'
                                    '"citation_ids":[],"mcq":null,'
                                    '"lesson_topic":"Fractions",'
                                    '"lesson_position":1}'
                                )
                            }
                        }
                    ]
                },
            )

        settings = Settings(
            _env_file=None,
            app_env="test",
            ai_service_auth_key=SecretStr(SERVICE_KEY),
            ai_provider="openrouter",
            openrouter_api_key=SecretStr("test-provider-key"),
            openrouter_base_url="https://router.example/api/v1",
            openrouter_model="approved/test-model",
        )
        request = ChatRunRequest(
            request_id="req-provider-test",
            idempotency_key="provider-test-0001",
            session_id="session-1",
            student_id="student-1",
            student_message="Explain fractions",
            grade_level="5",
            lesson_topic="Fractions",
        )

        async def run_provider() -> GeneratedChatContent:
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(respond)
            ) as client:
                provider = OpenRouterProvider(settings, client)
                return await provider.generate_chat(request)

        result = asyncio.run(run_provider())

        self.assertEqual(
            observed["url"],
            "https://router.example/api/v1/chat/completions",
        )
        self.assertEqual(observed["authorization"], "Bearer test-provider-key")
        observed_payload = observed["payload"]
        self.assertIsInstance(observed_payload, dict)
        self.assertEqual(observed_payload["model"], "approved/test-model")
        self.assertEqual(result.answer, "Fractions are equal parts.")


if __name__ == "__main__":
    unittest.main()
