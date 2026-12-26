from collections import deque
import logging
import os
import threading
import time
from typing import List, Optional

from langchain_core.embeddings import Embeddings
import requests

logger = logging.getLogger(__name__)


class GeminiQuotaExceededError(RuntimeError):
    """Raised when Gemini's daily embedding quota (RPD) is exhausted."""


def estimate_tokens(text: str) -> int:
    """Conservative token estimate (~4 characters per token)."""
    if not text:
        return 1
    return max(1, (len(str(text)) + 3) // 4)


class GeminiEmbeddings(Embeddings):
    """
    Lightweight Gemini Embedding API client with token-aware batching,
    rolling 60s TPM pacing, Retry-After support, and daily quota detection.
    Uses direct HTTP requests without PyTorch.
    """

    def __init__(
        self,
        api_key: str = None,
        model_name: str = None,
        timeout: int = 30,
        dimensions: int = 768,
        max_tokens_per_minute: int = None,
        max_batch_tokens: int = None,
        max_batch_size: int = None,
    ):
        self.api_key = api_key or os.getenv("GEMINI_API_KEY")

        if not self.api_key:
            raise ValueError("GEMINI_API_KEY is required")

        raw_model = (
            model_name
            or os.getenv("GEMINI_EMBEDDING_MODEL")
            or "models/gemini-embedding-001"
        )
        self.model_name = (
            raw_model if raw_model.startswith("models/")
            else f"models/{raw_model}"
        )

        self.timeout = timeout
        self.dimensions = int(os.getenv("GEMINI_EMBEDDING_DIMENSIONS", dimensions))

        # Leave ~10k TPM headroom out of Gemini's 30k free-tier TPM for chat queries.
        self.max_tokens_per_minute = int(
            max_tokens_per_minute
            if max_tokens_per_minute is not None
            else os.getenv("GEMINI_EMBEDDING_TPM", "20000")
        )
        self.max_batch_tokens = int(
            max_batch_tokens
            if max_batch_tokens is not None
            else os.getenv("GEMINI_EMBEDDING_MAX_BATCH_TOKENS", "15000")
        )
        self.max_batch_size = int(
            max_batch_size
            if max_batch_size is not None
            else os.getenv("GEMINI_EMBEDDING_BATCH_SIZE", "25")
        )

        self._rate_lock = threading.Lock()
        self._token_history: deque[tuple[float, int]] = deque()

        base_url = (
            "https://generativelanguage.googleapis.com/v1beta/"
            f"{self.model_name}"
        )

        self.endpoint_single = f"{base_url}:embedContent"
        self.endpoint_batch = f"{base_url}:batchEmbedContents"

        self.headers = {
            "x-goog-api-key": self.api_key,
            "Content-Type": "application/json",
        }

        self.session = requests.Session()

        logger.info(
            "Initialized Gemini embeddings: model=%s, dimensions=%s, tpm_cap=%s, max_batch_size=%s, max_batch_tokens=%s",
            self.model_name,
            self.dimensions,
            self.max_tokens_per_minute,
            self.max_batch_size,
            self.max_batch_tokens,
        )

    def _wait_for_token_budget(self, token_count: int) -> None:
        """Throttle requests using a rolling 60-second token budget."""
        if self.max_tokens_per_minute <= 0:
            return

        window_seconds = 60.0
        while True:
            with self._rate_lock:
                now = time.monotonic()
                while self._token_history and now - self._token_history[0][0] >= window_seconds:
                    self._token_history.popleft()

                used_tokens = sum(tokens for _, tokens in self._token_history)
                if not self._token_history or used_tokens + token_count <= self.max_tokens_per_minute:
                    self._token_history.append((now, token_count))
                    return

                oldest_ts = self._token_history[0][0]
                wait_seconds = max(0.5, window_seconds - (now - oldest_ts) + 0.5)

            logger.info(
                "Gemini TPM pacing: waiting %.1fs before sending ~%s tokens (%s/%s used in last 60s)",
                wait_seconds,
                token_count,
                used_tokens,
                self.max_tokens_per_minute,
            )
            time.sleep(wait_seconds)

    @staticmethod
    def _is_daily_quota_error(response_text: str) -> bool:
        text = (response_text or "").lower()
        return (
            "perday" in text
            or "per day" in text
            or "per_day" in text
            or ("quota" in text and "daily" in text)
        )

    @staticmethod
    def _parse_retry_after(response) -> Optional[float]:
        header = response.headers.get("Retry-After") if hasattr(response, "headers") else None
        if not header:
            return None
        try:
            seconds = float(header.strip())
            return min(90.0, max(1.0, seconds))
        except (ValueError, TypeError):
            return None

    def _post(self, endpoint, payload):
        """HTTP request with retries for transient failures and daily quota detection."""
        rate_limit_delays = (15, 30, 60)

        for attempt in range(3):
            try:
                response = self.session.post(
                    endpoint,
                    headers=self.headers,
                    json=payload,
                    timeout=self.timeout,
                )

                # Do not retry permanent errors such as 400 or 404.
                if response.status_code in (400, 401, 403, 404):
                    raise RuntimeError(
                        f"Gemini API HTTP {response.status_code}: "
                        f"{response.text[:500]}"
                    )

                if response.status_code == 429:
                    if self._is_daily_quota_error(response.text):
                        logger.error(
                            "Gemini daily embedding quota exhausted: %s",
                            response.text[:500],
                        )
                        raise GeminiQuotaExceededError(
                            "Gemini daily embedding quota exhausted. Please try again tomorrow."
                        )

                    if attempt == 2:
                        response.raise_for_status()

                    delay = self._parse_retry_after(response) or rate_limit_delays[attempt]
                    logger.warning(
                        "Gemini API rate limited (429). Retrying in %.1fs (attempt %s/3)",
                        delay,
                        attempt + 1,
                    )
                    time.sleep(delay)
                    continue

                if response.status_code >= 500:
                    if attempt == 2:
                        response.raise_for_status()

                    delay = 2 ** attempt
                    logger.warning(
                        "Gemini API temporary error %s. Retrying in %ss (attempt %s/3)",
                        response.status_code,
                        delay,
                        attempt + 1,
                    )
                    time.sleep(delay)
                    continue

                response.raise_for_status()
                return response.json()

            except (requests.Timeout, requests.ConnectionError):
                if attempt == 2:
                    raise

                time.sleep(2 ** attempt)

        raise RuntimeError("Gemini API request failed")

    def _embedding_request(self, text, task_type):
        return {
            "model": self.model_name,
            "content": {
                "parts": [{"text": str(text)}]
            },
            "taskType": task_type,
            "outputDimensionality": self.dimensions,
        }

    def _build_token_aware_batches(self, texts: List[str]) -> List[tuple[List[str], int]]:
        batches: List[tuple[List[str], int]] = []
        current_batch: List[str] = []
        current_tokens = 0

        for text in texts:
            item_tokens = estimate_tokens(text)
            exceeds_size = len(current_batch) >= self.max_batch_size
            exceeds_tokens = current_batch and (current_tokens + item_tokens > self.max_batch_tokens)

            if exceeds_size or exceeds_tokens:
                batches.append((current_batch, current_tokens))
                current_batch = []
                current_tokens = 0

            current_batch.append(text)
            current_tokens += item_tokens

        if current_batch:
            batches.append((current_batch, current_tokens))

        return batches

    def embed_query(self, text: str) -> List[float]:
        if not text or not str(text).strip():
            raise ValueError("Cannot embed empty query")

        self._wait_for_token_budget(estimate_tokens(text))

        payload = self._embedding_request(
            text,
            "RETRIEVAL_QUERY",
        )

        data = self._post(self.endpoint_single, payload)

        values = data["embedding"]["values"]

        if len(values) != self.dimensions:
            raise RuntimeError(
                f"Unexpected embedding dimensions: {len(values)}"
            )

        return values

    def embed_documents(self, texts: List[str]) -> List[List[float]]:
        if not texts:
            return []

        batches = self._build_token_aware_batches(texts)
        all_embeddings: List[List[float]] = []
        processed = 0

        logger.info(
            "Embedding %s documents across %s token-aware batch(es)",
            len(texts),
            len(batches),
        )

        for batch_index, (chunk, batch_tokens) in enumerate(batches, start=1):
            self._wait_for_token_budget(batch_tokens)

            requests_list = [
                self._embedding_request(
                    text,
                    "RETRIEVAL_DOCUMENT",
                )
                for text in chunk
            ]

            payload = {
                "requests": requests_list
            }

            data = self._post(
                self.endpoint_batch,
                payload,
            )

            batch_vectors = [
                item["values"]
                for item in data["embeddings"]
            ]

            if len(batch_vectors) != len(chunk):
                raise RuntimeError(
                    "Gemini returned an unexpected number of embeddings"
                )

            for vector in batch_vectors:
                if len(vector) != self.dimensions:
                    raise RuntimeError(
                        f"Unexpected embedding dimensions: {len(vector)}"
                    )

            all_embeddings.extend(batch_vectors)
            processed += len(chunk)

            logger.info(
                "Embedded batch %s/%s (~%s tokens; %s/%s documents)",
                batch_index,
                len(batches),
                batch_tokens,
                processed,
                len(texts),
            )

        return all_embeddings
