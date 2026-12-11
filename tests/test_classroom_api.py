import asyncio
import hashlib
import re
import unittest
from pathlib import Path

from langchain_core.embeddings import Embeddings
from qdrant_client import QdrantClient

from gurukul_ai.retrieval import MathsPdfIndex

STOP_WORDS = {
    "a",
    "an",
    "and",
    "are",
    "as",
    "at",
    "be",
    "can",
    "do",
    "for",
    "from",
    "how",
    "i",
    "in",
    "is",
    "it",
    "me",
    "of",
    "on",
    "or",
    "please",
    "the",
    "to",
    "who",
    "with",
    "you",
}


class DeterministicEmbeddings(Embeddings):
    def __init__(self) -> None:
        self.document_calls = 0

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        self.document_calls += 1
        return [self.embed_query(text) for text in texts]

    def embed_query(self, text: str) -> list[float]:
        vector = [0.0] * 4096
        for token in re.findall(r"[a-z0-9]+", text.casefold()):
            if token in STOP_WORDS:
                continue
            index = int(hashlib.sha256(token.encode()).hexdigest()[:8], 16) % len(
                vector
            )
            vector[index] += 1.0
        return vector


class MathsPdfIndexTests(unittest.TestCase):
    def test_search_is_grade_scoped_and_excludes_answer_keys(self) -> None:
        client = QdrantClient(":memory:")
        try:
            index = asyncio.run(
                MathsPdfIndex.from_pdf(
                    Path("Maths.pdf"),
                    DeterministicEmbeddings(),
                    client,
                    collection_name="test_maths_pdf",
                    embedding_id="test-embedding-model",
                )
            )
            grade_five_results = asyncio.run(
                index.search("adding unlike fractions", 5)
            )
            grade_six_results = asyncio.run(
                index.search("adding unlike fractions", 6)
            )
        finally:
            client.close()

        self.assertTrue(grade_five_results)
        self.assertTrue(all(result.grade_level == 5 for result in grade_five_results))
        self.assertTrue(all(result.grade_level == 6 for result in grade_six_results))
        self.assertTrue(
            all(
                "answer key" not in result.content.casefold()
                for result in grade_five_results + grade_six_results
            )
        )

    def test_science_pdf_indexes_grade_scoped_lesson_content(self) -> None:
        client = QdrantClient(":memory:")
        try:
            index = asyncio.run(
                MathsPdfIndex.from_pdf(
                    Path("Science.pdf"),
                    DeterministicEmbeddings(),
                    client,
                    collection_name="test_science_pdf",
                    embedding_id="test-embedding-model",
                    subject_name="Science",
                    document_prefix="science",
                )
            )
            results = asyncio.run(
                index.search("living things plants animals", 1)
            )
        finally:
            client.close()

        self.assertTrue(results)
        self.assertTrue(all(result.grade_level == 1 for result in results))
        self.assertTrue(all(result.document_id.startswith("science-") for result in results))
        self.assertTrue(
            any("living" in result.lesson_title.casefold() for result in results)
        )

    def test_english_pdf_indexes_grade_scoped_lesson_content(self) -> None:
        client = QdrantClient(":memory:")
        try:
            index = asyncio.run(
                MathsPdfIndex.from_pdf(
                    Path("English.pdf"),
                    DeterministicEmbeddings(),
                    client,
                    collection_name="test_english_pdf",
                    embedding_id="test-embedding-model",
                    subject_name="English",
                    document_prefix="english",
                )
            )
            results = asyncio.run(index.search("nouns sentences capital letters", 1))
        finally:
            client.close()

        self.assertTrue(results)
        self.assertTrue(all(result.grade_level == 1 for result in results))
        self.assertTrue(
            all(result.document_id.startswith("english-") for result in results)
        )
        self.assertTrue(
            any("sentence" in result.lesson_title.casefold() for result in results)
        )

    def test_existing_qdrant_index_is_reused_without_reembedding(self) -> None:
        client = QdrantClient(":memory:")
        embeddings = DeterministicEmbeddings()

        async def index_twice() -> tuple[MathsPdfIndex, MathsPdfIndex, int]:
            first = await MathsPdfIndex.from_pdf(
                Path("Maths.pdf"),
                embeddings,
                client,
                collection_name="test_maths_pdf_reuse",
                embedding_id="test-embedding-model",
            )
            calls_after_first_index = embeddings.document_calls
            second = await MathsPdfIndex.from_pdf(
                Path("Maths.pdf"),
                embeddings,
                client,
                collection_name="test_maths_pdf_reuse",
                embedding_id="test-embedding-model",
            )
            return first, second, calls_after_first_index

        try:
            first, second, calls_after_first_index = asyncio.run(index_twice())
        finally:
            client.close()

        self.assertEqual(first.chunk_count, second.chunk_count)
        self.assertEqual(embeddings.document_calls, calls_after_first_index)

    def test_search_current_lesson_rejects_unrelated_questions(self) -> None:
        client = QdrantClient(":memory:")
        try:
            index = asyncio.run(
                MathsPdfIndex.from_pdf(
                    Path("Maths.pdf"),
                    DeterministicEmbeddings(),
                    client,
                    collection_name="test_maths_pdf_lesson_scope",
                    embedding_id="test-embedding-model",
                )
            )
            relevant_sources, is_relevant = asyncio.run(
                index.search_current_lesson(
                    "How do I add unlike fractions?",
                    "Fractions",
                    5,
                )
            )
            irrelevant_sources, is_irrelevant = asyncio.run(
                index.search_current_lesson(
                    "Who is the prime minister of Noida?",
                    "Fractions",
                    5,
                )
            )
            other_lesson_sources, is_other_lesson_relevant = asyncio.run(
                index.search_current_lesson(
                    "How do I find the area of a triangle?",
                    "Fractions",
                    5,
                )
            )
        finally:
            client.close()

        self.assertTrue(is_relevant)
        self.assertTrue(relevant_sources)
        self.assertFalse(is_irrelevant)
        self.assertFalse(irrelevant_sources)
        self.assertFalse(is_other_lesson_relevant)
        self.assertFalse(other_lesson_sources)


if __name__ == "__main__":
    unittest.main()
