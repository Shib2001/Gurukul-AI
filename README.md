# Gurukul AI Service

The AI service provides internal Mathematics tutoring to Gurukul-Backend. It
retrieves grade-specific passages from `Maths.pdf` using LangChain embeddings
and Qdrant, then sends those passages to the configured chat model to ground
the answer and citations.

## Local setup

1. Start Redis and Qdrant from the backend repository:

   ```powershell
   Set-Location C:\Users\Admin\Gurukul-Backend
   docker compose up -d redis qdrant
   ```

2. From this repository, create `.env` from the example if needed:

   ```powershell
   Set-Location C:\Users\Admin\Gurukul-AI
   if (-not (Test-Path .env)) { Copy-Item .env.example .env }
   ```

3. Configure a real OpenRouter API key in `.env` and set
   `AI_SERVICE_AUTH_KEY` to the same private value used by Gurukul-Backend.
   `AI_PROVIDER=openrouter` enables model-generated, RAG-grounded answers.
   `AI_PROVIDER=fake` is only for local tests and returns a fixed sample answer.

4. Install the locked dependencies and run tests:

   ```powershell
   uv sync --locked
   uv run pytest
   uv run ruff check src tests
   ```

5. Start the AI service:

   ```powershell
   uv run uvicorn gurukul_ai.main:app --host 0.0.0.0 --port 8001 --reload
   ```

On the first start, the AI service parses `Maths.pdf`, splits lessons into
overlapping chunks, requests embeddings, and saves them in the persistent
Qdrant collection. Later starts reuse the index unless the PDF or embedding
model changes. Search is filtered to the student's grade, and citations refer
to the source lesson and PDF page.

For lesson turns, retrieval uses the student's grade and the active lesson.
OpenRouter chat responses are requested in strict JSON Schema format, including
the allowed lesson phase and next-action values, and are validated again by the
AI service before being returned.
When the model marks the active lesson complete, the AI response includes
four or five multiple-choice questions grounded in that lesson's retrieved
passages. Their source IDs are validated before the response is sent to the
backend, which stores the correct answers privately and scores student
submissions.

The backend runs in Docker and reaches the AI service through
`host.docker.internal:8001`; therefore the AI server must listen on
`0.0.0.0`. The Gurukul-Backend Compose configuration supplies that container
address. If the AI server runs on another host, set
`AI_SERVICE_DOCKER_URL` in the backend `.env` to that reachable address.

`QDRANT_URL=http://localhost:6333` is correct when running the AI service
directly on this computer. Local Qdrant does not need an API key. Keep provider
credentials in the AI service's `.env`, never in the browser or backend.