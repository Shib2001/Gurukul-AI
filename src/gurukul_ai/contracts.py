from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator


class ContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ChatHistoryItem(ContractModel):
    role: str = Field(pattern=r"^(user|assistant)$")
    content: str = Field(min_length=1, max_length=4000)


class RetrievedChunk(ContractModel):
    source_id: str = Field(min_length=1, max_length=100)
    document_id: str | None = Field(default=None, max_length=100)
    document_title: str = Field(min_length=1, max_length=300)
    page_number: int | None = Field(default=None, ge=1)
    content: str = Field(min_length=1, max_length=8000)
    grade_level: int = Field(ge=1, le=10)
    lesson_number: int | None = Field(default=None, ge=1, le=20)
    lesson_title: str | None = Field(default=None, max_length=300)


class ChatRunRequest(ContractModel):
    request_id: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9._:-]+$")
    idempotency_key: str = Field(min_length=8, max_length=100)
    session_id: str = Field(
        min_length=1,
        max_length=100,
        validation_alias=AliasChoices("session_id", "conversation_id"),
    )
    student_id: str = Field(min_length=1, max_length=100)
    student_message: str = Field(max_length=4000)
    subject: str = Field(default="Mathematics", min_length=1, max_length=100)
    grade_level: int = Field(ge=1, le=10)
    lesson_topic: str = Field(default="Fractions", min_length=1, max_length=200)
    lesson_position: int = Field(default=0, ge=0, le=1000)
    history: list[ChatHistoryItem] = Field(default_factory=list, max_length=20)
    retrieved_chunks: list[RetrievedChunk] = Field(default_factory=list, max_length=8)

    @model_validator(mode="after")
    def validate_message_content(self) -> "ChatRunRequest":
        if self.student_message and not self.student_message.strip():
            raise ValueError("student_message must not contain only whitespace")

        total_context_chars = sum(len(item.content) for item in self.history)
        total_context_chars += sum(
            len(chunk.content) for chunk in self.retrieved_chunks
        )
        if total_context_chars > 30000:
            raise ValueError(
                "The supplied conversation and lesson context is too large"
            )

        return self


class Citation(ContractModel):
    source_id: str
    document_id: str | None = None
    document_title: str
    page_number: int | None = None


class MCQOption(ContractModel):
    id: str
    text: str


class MCQData(ContractModel):
    question: str
    options: list[MCQOption] = Field(min_length=2, max_length=6)
    correct_option_id: str
    explanation: str

    @model_validator(mode="after")
    def validate_correct_option(self) -> "MCQData":
        option_ids = [option.id for option in self.options]
        if len(set(option_ids)) != len(option_ids):
            raise ValueError("MCQ option IDs must be unique")
        if self.correct_option_id not in option_ids:
            raise ValueError("correct_option_id must reference one of the options")
        return self


class ChatRunResponse(ContractModel):
    run_id: str = Field(min_length=1, max_length=100)
    status: str = Field(default="completed", pattern=r"^completed$")
    answer: str = Field(min_length=1)
    citations: list[Citation] = Field(default_factory=list, max_length=8)
    mcq: MCQData | None = None
    lesson_topic: str
    lesson_position: int = Field(ge=0)


class GeneratedChatContent(ContractModel):
    answer: str = Field(min_length=1, max_length=12000)
    citation_ids: list[str] = Field(default_factory=list, max_length=8)
    mcq: MCQData | None = None
    lesson_topic: str | None = Field(default=None, max_length=200)
    lesson_position: int | None = Field(default=None, ge=0, le=1000)


class QuizExplanationRequest(ContractModel):
    request_id: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9._:-]+$")
    idempotency_key: str = Field(min_length=8, max_length=100)
    session_id: str = Field(min_length=1, max_length=100)
    student_id: str = Field(min_length=1, max_length=100)
    grade_level: int = Field(ge=1, le=10)
    question: str = Field(min_length=1, max_length=2000)
    student_answer: str = Field(min_length=1, max_length=1000)
    correct_answer: str = Field(min_length=1, max_length=1000)
    is_correct: bool
    explanation: str = Field(default="", max_length=2000)


class QuizExplanationResponse(ContractModel):
    explanation: str = Field(min_length=1, max_length=6000)


class RetrievalSearchRequest(ContractModel):
    request_id: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9._:-]+$")
    subject: str = Field(default="Mathematics", min_length=1, max_length=100)
    grade_level: int = Field(ge=1, le=10)
    query: str = Field(min_length=1, max_length=2000)
    lesson_topic: str | None = Field(default=None, max_length=200)
    top_k: int = Field(default=4, ge=1, le=8)


class RetrievalSearchResponse(ContractModel):
    results: list[RetrievedChunk] = Field(default_factory=list, max_length=8)


class ErrorDetail(ContractModel):
    code: str
    message: str
    retryable: bool
    request_id: str


class ErrorResponse(ContractModel):
    error: ErrorDetail
