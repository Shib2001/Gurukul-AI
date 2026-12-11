import asyncio
import hashlib
import re
import uuid
from io import BytesIO
from pathlib import Path

from langchain_core.documents import Document
from langchain_core.embeddings import Embeddings
from langchain_qdrant import QdrantVectorStore
from langchain_text_splitters import RecursiveCharacterTextSplitter
from pypdf import PdfReader
from qdrant_client import QdrantClient, models

from gurukul_ai.contracts import RetrievedChunk

LESSON_HEADING = re.compile(r"(?m)^\s*Lesson\s+(\d+)\s*:\s*(.+?)\s*$")
GRADE_FOOTER = re.compile(r"(?im)^\s*Grade\s+(\d+)\s+Page\s+\d+\s*$")
GRADE_TITLE = re.compile(r"(?im)^\s*Grade\s+(\d+)\s*(?:[-:]\s*Answer Key)?\s*$")
ANSWER_KEY = re.compile(r"\banswer\s+key\b", re.IGNORECASE)
MIN_CURRENT_TOPIC_SCORE = 0.60
MIN_QUESTION_RELEVANCE_SCORE = 0.65


class LessonPdfIndex:
    def __init__(
        self,
        vector_store: QdrantVectorStore,
        *,
        document_id: str,
        document_title: str,
        lesson_count: int,
        chunk_count: int,
        subject_name: str,
    ) -> None:
        if chunk_count == 0:
            raise ValueError(f"The configured {subject_name} PDF contains no lessons")
        self._vector_store = vector_store
        self._document_id = document_id
        self._document_title = document_title
        self._lesson_count = lesson_count
        self._chunk_count = chunk_count
        self._subject_name = subject_name

    @classmethod
    async def from_pdf(
        cls,
        path: Path,
        embeddings: Embeddings,
        client: QdrantClient,
        *,
        collection_name: str,
        embedding_id: str,
        subject_name: str = "Mathematics",
        document_prefix: str = "maths",
        maximum_bytes: int = 10_000_000,
        maximum_pages: int = 500,
        chunk_size: int = 1000,
        chunk_overlap: int = 150,
    ) -> "LessonPdfIndex":
        (
            documents_by_grade,
            document_id,
            document_title,
            lesson_count,
        ) = await asyncio.to_thread(
            cls._load_lesson_documents,
            path,
            maximum_bytes,
            maximum_pages,
            chunk_size,
            chunk_overlap,
            subject_name,
            document_prefix,
        )

        documents = [
            document
            for grade_documents in documents_by_grade.values()
            for document in grade_documents
        ]
        chunk_count = len(documents)
        collection_fingerprint = hashlib.sha256(
            f"{document_id}:{embedding_id}".encode()
        ).hexdigest()[:24]
        indexed_collection = f"{collection_name}_{collection_fingerprint}"

        collection_exists = await asyncio.to_thread(
            client.collection_exists, indexed_collection
        )
        indexed_chunk_count = 0
        if collection_exists:
            indexed_chunk_count = await asyncio.to_thread(
                lambda: client.count(indexed_collection, exact=True).count
            )
        if indexed_chunk_count != chunk_count:
            if collection_exists:
                await asyncio.to_thread(client.delete_collection, indexed_collection)
            vector = (await embeddings.aembed_documents([documents[0].page_content]))[0]
            await asyncio.to_thread(
                client.create_collection,
                indexed_collection,
                vectors_config=models.VectorParams(
                    size=len(vector),
                    distance=models.Distance.COSINE,
                ),
            )
            vector_store = QdrantVectorStore(
                client=client,
                collection_name=indexed_collection,
                embedding=embeddings,
                validate_collection_config=False,
            )
            await vector_store.aadd_documents(
                documents=documents,
                ids=[
                    str(
                        uuid.uuid5(
                            uuid.NAMESPACE_URL, str(document.metadata["source_id"])
                        )
                    )
                    for document in documents
                ],
            )
        else:
            vector_store = QdrantVectorStore(
                client=client,
                collection_name=indexed_collection,
                embedding=embeddings,
                validate_collection_config=False,
            )

        return cls(
            vector_store,
            document_id=document_id,
            document_title=document_title,
            lesson_count=lesson_count,
            chunk_count=chunk_count,
            subject_name=subject_name,
        )

    @staticmethod
    def _load_lesson_documents(
        path: Path,
        maximum_bytes: int,
        maximum_pages: int,
        chunk_size: int,
        chunk_overlap: int,
        subject_name: str,
        document_prefix: str,
    ) -> tuple[dict[int, list[Document]], str, str, int]:
        pdf_bytes = path.read_bytes()
        if not pdf_bytes or len(pdf_bytes) > maximum_bytes:
            raise ValueError(
                f"The {subject_name} PDF is empty or exceeds the size limit"
            )

        reader = PdfReader(BytesIO(pdf_bytes))
        if reader.is_encrypted:
            raise ValueError(f"The {subject_name} PDF must not be encrypted")
        if len(reader.pages) > maximum_pages:
            raise ValueError(
                f"The {subject_name} PDF exceeds the page limit"
            )

        digest = hashlib.sha256(pdf_bytes).hexdigest()
        document_id = f"{document_prefix}-{digest[:20]}"
        document_title = path.name
        if reader.pages:
            title_lines = [
                line.strip()
                for line in (reader.pages[0].extract_text() or "").splitlines()
                if line.strip()
            ]
            if len(title_lines) > 1:
                document_title = title_lines[1][:300]

        splitter = RecursiveCharacterTextSplitter(
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
            add_start_index=True,
            separators=["\n\n", "\n", ". ", " ", ""],
        )
        documents_by_grade: dict[int, list[Document]] = {}
        lesson_keys: set[tuple[int, int, str]] = set()
        active_lessons: dict[int, tuple[int, str]] = {}
        extracted_page_count = 0

        for page_number, page in enumerate(reader.pages, start=1):
            page_text = page.extract_text() or ""
            if not page_text.strip():
                continue
            extracted_page_count += 1

            grade_match = GRADE_FOOTER.search(page_text)
            if grade_match is None:
                title_match = GRADE_TITLE.search(page_text)
                if title_match is not None and ANSWER_KEY.search(page_text):
                    active_lessons.pop(int(title_match.group(1)), None)
                continue

            grade_level = int(grade_match.group(1))
            if not 1 <= grade_level <= 10:
                continue
            if ANSWER_KEY.search(page_text):
                active_lessons.pop(grade_level, None)
                continue

            lesson_matches = list(LESSON_HEADING.finditer(page_text))
            page_sections: list[tuple[int, str, str]] = []
            if lesson_matches:
                for match_index, match in enumerate(lesson_matches):
                    section_end = (
                        lesson_matches[match_index + 1].start()
                        if match_index + 1 < len(lesson_matches)
                        else len(page_text)
                    )
                    section = page_text[match.start() : section_end]
                    section = GRADE_FOOTER.sub("", section)
                    section = re.sub(
                        rf"(?m)^\s*Gurukul-AI {re.escape(subject_name)}\s*\|.*$",
                        "",
                        section,
                    )
                    section = section.replace("\x7f", "-").strip()
                    if not section:
                        continue

                    lesson_number = int(match.group(1))
                    lesson_title = match.group(2).strip()
                    page_sections.append((lesson_number, lesson_title, section))
                    active_lessons[grade_level] = (lesson_number, lesson_title)
            else:
                active_lesson = active_lessons.get(grade_level)
                continuation = GRADE_FOOTER.sub("", page_text)
                continuation = re.sub(
                    rf"(?m)^\s*Gurukul-AI {re.escape(subject_name)}\s*\|.*$",
                    "",
                    continuation,
                )
                continuation = continuation.replace("\x7f", "-").strip()
                if active_lesson is not None and continuation:
                    lesson_number, lesson_title = active_lesson
                    page_sections.append((lesson_number, lesson_title, continuation))

            for lesson_number, lesson_title, section in page_sections:
                lesson_keys.add((grade_level, lesson_number, lesson_title))
                base_document = Document(
                    page_content=section,
                    metadata={
                        "grade_level": grade_level,
                        "lesson_number": lesson_number,
                        "lesson_title": lesson_title,
                        "document_id": document_id,
                        "document_title": document_title,
                        "page_number": page_number,
                    },
                )
                split_documents = splitter.split_documents([base_document])
                for chunk_number, chunk in enumerate(split_documents):
                    source_material = (
                        f"{document_id}:{grade_level}:{lesson_number}:"
                        f"{page_number}:{chunk_number}:{chunk.page_content}"
                    )
                    chunk.metadata["source_id"] = hashlib.sha256(
                        source_material.encode("utf-8")
                    ).hexdigest()[:20]
                    documents_by_grade.setdefault(grade_level, []).append(chunk)

        if extracted_page_count == 0:
            raise ValueError(
                f"No readable text was extracted from the {subject_name} PDF"
            )
        if not documents_by_grade:
            raise ValueError(
                f"No grade-tagged lesson sections were found in the {subject_name} PDF"
            )
        return documents_by_grade, document_id, document_title, len(lesson_keys)

    @property
    def document_id(self) -> str:
        return self._document_id

    @property
    def document_title(self) -> str:
        return self._document_title

    @property
    def lesson_count(self) -> int:
        return self._lesson_count

    @property
    def chunk_count(self) -> int:
        return self._chunk_count
    async def search(
        self,
        query: str,
        grade_level: int,
        *,
        lesson_topic: str | None = None,
        top_k: int = 4,
    ) -> list[RetrievedChunk]:
        if not 1 <= grade_level <= 10:
            raise ValueError("grade_level must be between 1 and 10")
        if not 1 <= top_k <= 8:
            raise ValueError("top_k must be between 1 and 8")

        search_query = "\n".join(
            part for part in (lesson_topic, query) if part and part.strip()
        )
        if not search_query:
            return []

        results = await self._vector_store.asimilarity_search(
            search_query,
            k=top_k,
            filter=self._grade_filter(grade_level),
        )
        return [self._to_retrieved_chunk(document) for document in results]

    async def search_current_lesson(
        self,
        query: str,
        lesson_topic: str,
        grade_level: int,
        *,
        top_k: int = 8,
    ) -> tuple[list[RetrievedChunk], bool]:
        if not 1 <= grade_level <= 10:
            raise ValueError("grade_level must be between 1 and 10")
        if not 1 <= top_k <= 8:
            raise ValueError("top_k must be between 1 and 8")
        if not query.strip() or not lesson_topic.strip():
            return [], False

        topic_matches = await self._vector_store.asimilarity_search_with_relevance_scores(
            lesson_topic,
            k=1,
            filter=self._grade_filter(grade_level),
        )
        if (
            not topic_matches
            or topic_matches[0][1] < MIN_CURRENT_TOPIC_SCORE
        ):
            return [], False

        active_lesson_title = topic_matches[0][0].metadata.get("lesson_title")
        if not isinstance(active_lesson_title, str) or not active_lesson_title:
            return [], False

        lesson_filter = models.Filter(
            must=[
                models.FieldCondition(
                    key="metadata.grade_level",
                    match=models.MatchValue(value=grade_level),
                ),
                models.FieldCondition(
                    key="metadata.lesson_title",
                    match=models.MatchValue(value=active_lesson_title),
                ),
            ]
        )
        question_matches = (
            await self._vector_store.asimilarity_search_with_relevance_scores(
                query,
                k=top_k,
                filter=lesson_filter,
            )
        )
        if (
            not question_matches
            or question_matches[0][1] < MIN_QUESTION_RELEVANCE_SCORE
        ):
            return [], False

        return [
            self._to_retrieved_chunk(document)
            for document, _score in question_matches
        ], True

    @staticmethod
    def _grade_filter(grade_level: int) -> models.Filter:
        return models.Filter(
            must=[
                models.FieldCondition(
                    key="metadata.grade_level",
                    match=models.MatchValue(value=grade_level),
                )
            ]
        )

    @staticmethod
    def _to_retrieved_chunk(document: Document) -> RetrievedChunk:
        return RetrievedChunk(
            source_id=str(document.metadata["source_id"]),
            document_id=str(document.metadata["document_id"]),
            document_title=str(document.metadata["document_title"]),
            page_number=int(document.metadata["page_number"]),
            content=document.page_content,
            grade_level=int(document.metadata["grade_level"]),
            lesson_number=int(document.metadata["lesson_number"]),
            lesson_title=str(document.metadata["lesson_title"]),
        )


MathsPdfIndex = LessonPdfIndex
