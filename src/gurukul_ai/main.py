import asyncio
import hashlib
import re
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from hmac import compare_digest

import httpx
from fastapi import FastAPI, Header, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from langchain_core.embeddings import Embeddings
from langchain_openai import OpenAIEmbeddings
from qdrant_client import QdrantClient
from redis.asyncio import Redis

from gurukul_ai.config import Settings
from gurukul_ai.contracts import (
    ChatRunRequest,
    ChatRunResponse,
    Citation,
    ErrorResponse,
    QuizExplanationRequest,
    QuizExplanationResponse,
    RetrievalSearchRequest,
    RetrievalSearchResponse,
)
from gurukul_ai.idempotency import MemoryIdempotencyStore, RedisIdempotencyStore
from gurukul_ai.providers import (
    AIProvider,
    AIServiceError,
    FakeProvider,
    OpenRouterProvider,
)
from gurukul_ai.retrieval import MathsPdfIndex

REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{1,100}$")


def create_app(
    settings: Settings | None = None,
    provider: AIProvider | None = None,
    embeddings: Embeddings | None = None,
    vector_db_client: QdrantClient | None = None,
) -> FastAPI:
    injected_provider = provider
    injected_embeddings = embeddings
    injected_vector_db_client = vector_db_client

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncGenerator[None, None]:
        app_settings = settings or Settings()
        application.state.settings = app_settings
        timeout = httpx.Timeout(app_settings.ai_request_timeout_seconds)
        http_client = httpx.AsyncClient(timeout=timeout)
        redis_client: Redis | None = None
        qdrant_client: QdrantClient | None = None

        try:
            if injected_provider is not None:
                application.state.ai_provider = injected_provider
            elif app_settings.ai_provider == "openrouter":
                application.state.ai_provider = OpenRouterProvider(
                    app_settings, http_client
                )
            else:
                application.state.ai_provider = FakeProvider()

            if injected_embeddings is not None:
                embedding_function = injected_embeddings
            elif app_settings.embedding_provider == "openrouter":
                if app_settings.openrouter_api_key is None:
                    raise RuntimeError(
                        "OPENROUTER_API_KEY is required for semantic PDF retrieval"
                    )
                embedding_function = OpenAIEmbeddings(
                    model=app_settings.openrouter_embedding_model,
                    api_key=app_settings.openrouter_api_key.get_secret_value(),
                    base_url=str(app_settings.openrouter_base_url),
                    http_async_client=http_client,
                    check_embedding_ctx_length=False,
                    chunk_size=64,
                    max_retries=1,
                )
            else:
                raise RuntimeError(
                    "Inject an embeddings implementation when using "
                    "EMBEDDING_PROVIDER=fake"
                )

            if injected_vector_db_client is not None:
                qdrant_client = injected_vector_db_client
            else:
                qdrant_client = QdrantClient(
                    url=str(app_settings.qdrant_url),
                    api_key=(
                        app_settings.qdrant_api_key.get_secret_value()
                        if app_settings.qdrant_api_key is not None
                        else None
                    ),
                )

            application.state.lesson_index = await MathsPdfIndex.from_pdf(
                app_settings.maths_pdf_path,
                embedding_function,
                qdrant_client,
                collection_name=app_settings.qdrant_collection_name,
                embedding_id=(
                    f"{app_settings.embedding_provider}:"
                    f"{app_settings.openrouter_base_url}:"
                    f"{app_settings.openrouter_embedding_model}"
                    if app_settings.embedding_provider == "openrouter"
                    else type(embedding_function).__qualname__
                ),
            )

            if app_settings.redis_url:
                redis_client = Redis.from_url(
                    app_settings.redis_url,
                    decode_responses=True,
                    socket_connect_timeout=2,
                    socket_timeout=2,
                )
                application.state.idempotency_store = RedisIdempotencyStore(
                    redis_client,
                    app_settings.idempotency_ttl_seconds,
                    lock_seconds=int(app_settings.ai_request_timeout_seconds) + 10,
                )
            elif app_settings.app_env in ("development", "test"):
                application.state.idempotency_store = MemoryIdempotencyStore(
                    app_settings.idempotency_ttl_seconds
                )
            else:
                raise RuntimeError("REDIS_URL is required outside development and test")

            application.state.http_client = http_client
            yield
        finally:
            if redis_client is not None:
                await redis_client.aclose()
            if qdrant_client is not None:
                await asyncio.to_thread(qdrant_client.close)
            await http_client.aclose()

    app = FastAPI(title="Gurukul AI", version="1.0.0", lifespan=lifespan)

    @app.middleware("http")
    async def add_request_id(request: Request, call_next):
        supplied_request_id = request.headers.get("X-Request-ID", "")
        request_id = (
            supplied_request_id
            if REQUEST_ID_PATTERN.fullmatch(supplied_request_id)
            else f"req_{uuid.uuid4().hex}"
        )
        request.state.request_id = request_id
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        return response

    @app.exception_handler(AIServiceError)
    async def handle_ai_service_error(
        request: Request, exc: AIServiceError
    ) -> JSONResponse:
        body = ErrorResponse(
            error={
                "code": exc.code,
                "message": exc.message,
                "retryable": exc.retryable,
                "request_id": request.state.request_id,
            }
        )
        return JSONResponse(
            status_code=exc.status_code,
            content=body.model_dump(mode="json"),
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request, _exc: RequestValidationError
    ) -> JSONResponse:
        del _exc
        body = ErrorResponse(
            error={
                "code": "AI_INVALID_REQUEST",
                "message": "The request does not match the AI service contract.",
                "retryable": False,
                "request_id": request.state.request_id,
            }
        )
        return JSONResponse(status_code=422, content=body.model_dump(mode="json"))

    def verify_service_key(request: Request, x_ai_service_key: str | None) -> None:
        expected = request.app.state.settings.ai_service_auth_key.get_secret_value()
        if x_ai_service_key is None or not compare_digest(x_ai_service_key, expected):
            raise AIServiceError(
                "AI_UNAUTHORIZED",
                "The calling service is not authorized.",
                status_code=status.HTTP_401_UNAUTHORIZED,
                retryable=False,
            )

    @app.get("/internal/v1/health/live")
    async def health_live() -> dict[str, str]:
        return {"status": "ok"}

    @app.post(
        "/internal/v1/retrieval/search",
        response_model=RetrievalSearchResponse,
    )
    async def retrieval_search(
        http_request: Request,
        request: RetrievalSearchRequest,
        x_ai_service_key: str | None = Header(default=None, alias="X-AI-Service-Key"),
    ) -> RetrievalSearchResponse:
        verify_service_key(http_request, x_ai_service_key)
        if request.subject.casefold() not in ("mathematics", "math"):
            raise AIServiceError(
                "AI_INVALID_REQUEST",
                "The classroom MVP currently supports Mathematics only.",
                status_code=422,
                retryable=False,
            )
        results = await http_request.app.state.lesson_index.search(
            request.query,
            request.grade_level,
            lesson_topic=request.lesson_topic,
            top_k=request.top_k,
        )
        return RetrievalSearchResponse(results=results)

    @app.post(
        "/internal/v1/chat/runs",
        response_model=ChatRunResponse,
        responses={401: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
    )
    async def chat_run(
        http_request: Request,
        request: ChatRunRequest,
        x_ai_service_key: str | None = Header(default=None, alias="X-AI-Service-Key"),
    ) -> ChatRunResponse:
        verify_service_key(http_request, x_ai_service_key)
        if request.subject.casefold() not in ("mathematics", "math"):
            raise AIServiceError(
                "AI_INVALID_REQUEST",
                "The classroom MVP currently supports Mathematics only.",
                status_code=422,
                retryable=False,
            )

        async def generate() -> ChatRunResponse:
            chat_request = request
            if not chat_request.retrieved_chunks:
                retrieved_chunks = await http_request.app.state.lesson_index.search(
                    chat_request.student_message or chat_request.lesson_topic,
                    chat_request.grade_level,
                    lesson_topic=chat_request.lesson_topic,
                )
                chat_request = chat_request.model_copy(
                    update={"retrieved_chunks": retrieved_chunks}
                )
            generated = await http_request.app.state.ai_provider.generate_chat(
                chat_request
            )
            supplied_sources = {
                chunk.source_id: chunk for chunk in chat_request.retrieved_chunks
            }
            unknown_source_ids = set(generated.citation_ids) - set(supplied_sources)
            if unknown_source_ids:
                raise AIServiceError(
                    "AI_OUTPUT_INVALID",
                    "The generated answer referenced an unavailable source.",
                    status_code=502,
                    retryable=False,
                )

            citations = [
                Citation(
                    source_id=source_id,
                    document_id=supplied_sources[source_id].document_id,
                    document_title=supplied_sources[source_id].document_title,
                    page_number=supplied_sources[source_id].page_number,
                )
                for source_id in generated.citation_ids
            ]
            lesson_position = request.lesson_position
            if not request.student_message and lesson_position == 0:
                lesson_position = 1
            return ChatRunResponse(
                run_id=f"run_{uuid.uuid4().hex}",
                answer=generated.answer,
                citations=citations,
                mcq=generated.mcq,
                lesson_topic=generated.lesson_topic or request.lesson_topic,
                lesson_position=generated.lesson_position or lesson_position,
            )

        fingerprint = hashlib.sha256(
            request.model_dump_json().encode("utf-8")
        ).hexdigest()
        return await http_request.app.state.idempotency_store.execute(
            request.student_id,
            request.idempotency_key,
            fingerprint,
            generate,
            ChatRunResponse,
        )

    @app.post(
        "/internal/v1/quiz/explain",
        response_model=QuizExplanationResponse,
        responses={401: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
    )
    async def explain_quiz_result(
        http_request: Request,
        request: QuizExplanationRequest,
        x_ai_service_key: str | None = Header(default=None, alias="X-AI-Service-Key"),
    ) -> QuizExplanationResponse:
        verify_service_key(http_request, x_ai_service_key)

        async def generate() -> QuizExplanationResponse:
            explanation = await http_request.app.state.ai_provider.explain_quiz_result(
                request
            )
            return QuizExplanationResponse(explanation=explanation)

        fingerprint = hashlib.sha256(
            request.model_dump_json().encode("utf-8")
        ).hexdigest()
        return await http_request.app.state.idempotency_store.execute(
            request.student_id,
            request.idempotency_key,
            fingerprint,
            generate,
            QuizExplanationResponse,
        )

    return app


app = create_app()
