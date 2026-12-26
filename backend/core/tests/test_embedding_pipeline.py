import io
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from langchain_core.documents import Document as LCDocument
from pypdf import PdfWriter

from ai_engine.rag.gemini_embeddings import (
    GeminiEmbeddings,
    GeminiQuotaExceededError,
)
from ai_engine.rag.ingestion import split_documents
from ai_engine.rag.retrieval import retrieve_documents
from ai_engine.rag.vector_store import create_vector_store
from core.models import Document
from core.serializers import DocumentUploadSerializer, MAX_PDF_PAGES
from core.tasks import process_document

User = get_user_model()


def _make_pdf_bytes(page_count: int) -> bytes:
    writer = PdfWriter()
    for _ in range(page_count):
        writer.add_blank_page(width=200, height=200)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


class GeminiEmbeddingsQuotaAndPacingTests(TestCase):
    def test_token_aware_batching_splits_by_token_budget(self):
        client = GeminiEmbeddings(
            api_key="test-key",
            max_batch_size=10,
            max_batch_tokens=100,
        )
        texts = ["a" * 200, "b" * 200, "c" * 200]  # ~50 tokens each
        batches = client._build_token_aware_batches(texts)
        self.assertEqual(len(batches), 2)
        self.assertEqual(len(batches[0][0]), 2)
        self.assertEqual(len(batches[1][0]), 1)

    @patch("ai_engine.rag.gemini_embeddings.time.sleep")
    @patch("ai_engine.rag.gemini_embeddings.time.monotonic")
    def test_tpm_pacing_sleeps_when_window_budget_exceeded(self, mock_monotonic, mock_sleep):
        # First call at t=10.0 records 1500 tokens; second call at t=12.0 needs 1000 (>2000 cap),
        # sleeps until window frees, then succeeds at t=71.0.
        mock_monotonic.side_effect = [10.0, 12.0, 71.0]
        client = GeminiEmbeddings(
            api_key="test-key",
            max_tokens_per_minute=2000,
        )

        client._wait_for_token_budget(1500)
        client._wait_for_token_budget(1000)

        mock_sleep.assert_called_once()
        sleep_arg = mock_sleep.call_args[0][0]
        self.assertGreater(sleep_arg, 50.0)

    def test_daily_quota_429_raises_without_retry(self):
        client = GeminiEmbeddings(api_key="test-key")
        resp = MagicMock()
        resp.status_code = 429
        resp.text = '{"error": {"message": "Quota exceeded for metric: embed_requests_per_day"}}'
        resp.headers = {}
        client.session.post = MagicMock(return_value=resp)

        with self.assertRaises(GeminiQuotaExceededError):
            client.embed_query("test query")

        self.assertEqual(client.session.post.call_count, 1)

    @patch("ai_engine.rag.gemini_embeddings.time.sleep")
    def test_transient_429_honors_retry_after_and_succeeds(self, mock_sleep):
        client = GeminiEmbeddings(api_key="test-key")

        rate_limited = MagicMock()
        rate_limited.status_code = 429
        rate_limited.text = "Rate limit exceeded per minute"
        rate_limited.headers = {"Retry-After": "12"}

        ok_resp = MagicMock()
        ok_resp.status_code = 200
        ok_resp.headers = {}
        ok_resp.json.return_value = {"embedding": {"values": [0.1] * 768}}

        client.session.post = MagicMock(side_effect=[rate_limited, ok_resp])

        vec = client.embed_query("retry test")
        self.assertEqual(len(vec), 768)
        mock_sleep.assert_called_once_with(12.0)


class VectorStoreResumableUpsertTests(TestCase):
    @patch("ai_engine.rag.vector_store.get_vector_store")
    def test_create_vector_store_skips_existing_chunks_and_batches_upserts(self, mock_get_vs):
        import hashlib

        chunks = [
            LCDocument(page_content=f"Valid chunk content number {i} with enough text.", metadata={"page": i})
            for i in range(4)
        ]
        existing_id_0 = hashlib.sha256(f"10:0:{chunks[0].page_content}".encode("utf-8")).hexdigest()
        existing_id_1 = hashlib.sha256(f"10:1:{chunks[1].page_content}".encode("utf-8")).hexdigest()

        mock_vs = MagicMock()
        mock_vs._collection.get.return_value = {"ids": [existing_id_0, existing_id_1]}
        mock_get_vs.return_value = mock_vs

        mock_emb = MagicMock()
        mock_emb.embed_documents.side_effect = lambda docs: [[0.5] * 4 for _ in docs]

        with patch.dict("os.environ", {"EMBEDDING_UPSERT_BATCH_SIZE": "1"}):
            create_vector_store(chunks, mock_emb, document_id=10, user_id=2)

        # Only chunks 2 and 3 should have been embedded and upserted (in 2 batches of 1)
        self.assertEqual(mock_emb.embed_documents.call_count, 2)
        self.assertEqual(mock_vs._collection.upsert.call_count, 2)
        embedded_texts = [call[0][0][0] for call in mock_emb.embed_documents.call_args_list]
        self.assertEqual(embedded_texts, [chunks[2].page_content, chunks[3].page_content])
        mock_vs._collection.delete.assert_not_called()


class IngestionAndRetrievalTests(TestCase):
    def test_split_documents_skips_short_chunks(self):
        docs = [
            LCDocument(page_content="   ", metadata={"page": 0}),
            LCDocument(page_content="Page 1", metadata={"page": 1}),
            LCDocument(page_content="This is meaningful document content that exceeds thirty characters.", metadata={"page": 2}),
        ]
        chunks = split_documents(docs)
        self.assertEqual(len(chunks), 1)
        self.assertIn("meaningful document content", chunks[0].page_content)

    def test_retrieve_documents_does_not_reembed_missing_chunk_vectors(self):
        mock_vs = MagicMock()
        mock_emb = MagicMock()
        mock_emb.embed_query.return_value = [1.0, 0.0]

        doc_present = LCDocument(page_content="Has vector", metadata={"chunk_id": "c1", "page": 0})
        doc_missing = LCDocument(page_content="Missing vector", metadata={"chunk_id": "c2", "page": 1})

        mock_vs.max_marginal_relevance_search_by_vector.return_value = [doc_present, doc_missing]
        mock_vs._collection.get.return_value = {
            "ids": ["c1"],
            "embeddings": [[1.0, 0.0]],
        }

        docs, scores = retrieve_documents(
            vector_store=mock_vs,
            question="Find it",
            embedding_model=mock_emb,
            document_id=1,
            user_id=1,
            threshold=0.60,
        )

        # embed_query called ONLY once (for the user question, never for doc_missing)
        mock_emb.embed_query.assert_called_once_with("Find it")
        self.assertEqual(len(docs), 1)
        self.assertEqual(docs[0].page_content, "Has vector")
        self.assertAlmostEqual(scores[0], 1.0, places=3)


class PdfPageLimitAndQuotaTaskTests(TestCase):
    def test_serializer_rejects_pdf_over_page_limit(self):
        pdf_bytes = _make_pdf_bytes(MAX_PDF_PAGES + 1)
        uploaded = SimpleUploadedFile("too_long.pdf", pdf_bytes, content_type="application/pdf")
        serializer = DocumentUploadSerializer(data={"title": "Long PDF", "file": uploaded})

        self.assertFalse(serializer.is_valid())
        self.assertIn(f"PDF cannot exceed {MAX_PDF_PAGES} pages.", str(serializer.errors["file"]))

    def test_serializer_accepts_pdf_at_page_limit(self):
        pdf_bytes = _make_pdf_bytes(MAX_PDF_PAGES)
        uploaded = SimpleUploadedFile("exact_limit.pdf", pdf_bytes, content_type="application/pdf")
        serializer = DocumentUploadSerializer(data={"title": "Exact Limit PDF", "file": uploaded})

        self.assertTrue(serializer.is_valid(), serializer.errors)

    @patch("ai_engine.rag.vector_store.create_vector_store")
    @patch("ai_engine.rag.embeddings.get_embedding_model")
    @patch("ai_engine.rag.ingestion.split_documents")
    @patch("ai_engine.rag.ingestion.load_document")
    def test_process_document_stops_retries_on_daily_quota_error(
        self, mock_load, mock_split, mock_get_emb, mock_create_vs
    ):
        user = User.objects.create_user(username="quota_user", password="password123")
        doc = Document.objects.create(
            user=user,
            title="Quota Doc",
            file="documents/sample.pdf",
            file_size=1024,
            status=Document.DocumentStatus.PENDING,
        )
        mock_load.return_value = [LCDocument(page_content="x" * 50)]
        mock_split.return_value = [LCDocument(page_content="x" * 50)]
        mock_create_vs.side_effect = GeminiQuotaExceededError("Daily quota exhausted")

        task = process_document
        task.request.retries = 0
        task.max_retries = 3

        with patch.object(task, "retry") as mock_retry:
            with self.assertRaises(GeminiQuotaExceededError):
                task(doc.id)

            mock_retry.assert_not_called()

        doc.refresh_from_db()
        self.assertEqual(doc.status, Document.DocumentStatus.FAILED)
