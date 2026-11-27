## Mathematics classroom AI service

This service exposes internal, service-authenticated classroom APIs. The
browser must call the backend, never this service directly. The backend remains
the system of record for sessions, messages, lesson progress, and MCQ scores.

### Run locally

Start the local Qdrant vector database from the backend project directory:

```powershell
Set-Location C:\Users\Admin\Gurukul-Backend
docker compose up -d qdrant
```

The backend Compose project stores Qdrant data in a named volume so indexed
vectors survive AI service restarts. Local Qdrant does not require an API key.
Then run the AI service from the Gurukul-AI directory:

```powershell
Set-Location C:\Users\Admin\Gurukul-AI
uv run gurukul-ai
```

The API runs on `http://127.0.0.1:8001`.

### Internal endpoints

- `GET /internal/v1/health/live`
- `POST /internal/v1/retrieval/search`
- `POST /internal/v1/chat/runs`
- `POST /internal/v1/quiz/explain`

`Maths.pdf` is parsed at startup and split into overlapping lesson chunks.
LangChain embeddings index those chunks in Qdrant, with grade, lesson, and PDF
page metadata. Retrieval uses Qdrant vector similarity and a grade filter,
preserves citation metadata, and excludes answer-key pages. The PDF content
hash and embedding model identify the persistent index, so an unchanged index
is reused after service restarts. Chat automatically retrieves lesson context;
the backend may also supply approved, grade-tagged `retrieved_chunks`.

The chat-generation provider defaults to `fake` for local development.
Semantic PDF retrieval uses OpenRouter embeddings by default, so the first
indexing run requires an OpenRouter API key and makes embedding requests for
the PDF. Qdrant defaults to `http://localhost:6333`; set `QDRANT_URL` and
optionally `QDRANT_API_KEY` when using a hosted instance.
Tests can inject deterministic embeddings and do not call external services.

Set `OPENROUTER_BASE_URL`, `OPENROUTER_API_KEY`, and
`OPENROUTER_EMBEDDING_MODEL` in `.env` for vector indexing. To use OpenRouter
for answer generation too, set `AI_PROVIDER=openrouter` and configure
`OPENROUTER_MODEL`. These model identifiers are operator configuration, never
client input. Never commit `.env` or expose provider credentials to the
backend or browser.

Set `AI_SERVICE_AUTH_KEY` in `.env` to the same value configured in the
backend. In production, configure Redis for cross-instance idempotency.