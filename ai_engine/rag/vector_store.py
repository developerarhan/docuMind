import os
import sys
import hashlib
import logging
from django.conf import settings

logger = logging.getLogger(__name__)


def get_vector_store(embedding_model):
    """
    Returns the vector store implementation.
    In production/Supabase deployment (when VECTOR_STORE_TYPE='pgvector' or USE_PGVECTOR='true'),
    uses PostgreSQL + pgvector so vector state is persistent across Render sleeping/restarts.
    In local dev / unit testing, defaults to local ChromaDB.
    """
    store_type = os.getenv("VECTOR_STORE_TYPE", "").lower()
    use_pg = os.getenv("USE_PGVECTOR", "").lower() in ("true", "1")
    is_test = "test" in sys.argv

    if (store_type == "pgvector" or use_pg) and not is_test:
        from ai_engine.rag.pgvector_store import PgVectorStore
        return PgVectorStore(embedding_function=embedding_model)

    from langchain_chroma import Chroma
    vector_store = Chroma(
        collection_name="documind_documents",
        embedding_function=embedding_model,
        persist_directory="./chroma_db"
    )

    return vector_store


def create_vector_store(chunks, embedding_model, document_id, user_id):
    if not chunks:
        raise ValueError("No chunks available for indexing.")

    vector_store = get_vector_store(embedding_model)

    ids = []
    documents = []
    metadatas = []

    for index, chunk in enumerate(chunks):
        chunk_id = hashlib.sha256(
            f"{document_id}:{index}:{chunk.page_content}".encode("utf-8")
        ).hexdigest()

        metadata = chunk.metadata.copy()
        metadata["document_id"] = document_id
        metadata["user_id"] = user_id
        metadata["chunk_id"] = chunk_id

        ids.append(chunk_id)
        documents.append(chunk.page_content)
        metadatas.append(metadata)

    existing = vector_store._collection.get(
        where={
            "$and": [
                {"document_id": document_id},
                {"user_id": user_id}
            ]
        },
        include=[]
    )

    existing_ids = set(existing.get("ids", []) or [])
    new_ids = set(ids)

    pending = [
        (chunk_id, doc_text, meta)
        for chunk_id, doc_text, meta in zip(ids, documents, metadatas)
        if chunk_id not in existing_ids
    ]

    skipped_existing = len(ids) - len(pending)
    if skipped_existing > 0:
        logger.info(
            "Resuming indexing for document %s: skipping %s already-indexed chunk(s), %s remaining",
            document_id,
            skipped_existing,
            len(pending),
        )

    batch_size = max(1, int(os.getenv("EMBEDDING_UPSERT_BATCH_SIZE", "25")))
    for start in range(0, len(pending), batch_size):
        batch = pending[start:start + batch_size]
        batch_ids = [item[0] for item in batch]
        batch_docs = [item[1] for item in batch]
        batch_metas = [item[2] for item in batch]

        batch_embeddings = embedding_model.embed_documents(batch_docs)

        vector_store._collection.upsert(
            ids=batch_ids,
            documents=batch_docs,
            metadatas=batch_metas,
            embeddings=batch_embeddings
        )
        logger.info(
            "Upserted batch %s-%s of %s pending chunk(s) for document %s",
            start + 1,
            start + len(batch),
            len(pending),
            document_id,
        )

    stale_ids = existing_ids - new_ids

    if stale_ids:
        vector_store._collection.delete(
            ids=list(stale_ids),
            where={
                "$and": [
                    {"document_id": document_id},
                    {"user_id": user_id}
                ]
            }
        )

    return vector_store


def get_document_chunks_by_id(vector_store, document_id, user_id, limit=6):
    """
    Retrieve document chunks directly by document_id and user_id.
    Used for global queries (e.g. summarization, concept extraction)
    where keyword-specific similarity scores might fall below standard thresholds.
    """
    from langchain_core.documents import Document

    collection = vector_store._collection
    result = collection.get(
        where={
            "$and": [
                {"document_id": document_id},
                {"user_id": user_id}
            ]
        },
        limit=limit,
        include=["documents", "metadatas"]
    )

    documents = result.get("documents", []) or []
    metadatas = result.get("metadatas", []) or []

    docs = []
    for text, meta in zip(documents, metadatas):
        docs.append(Document(page_content=text, metadata=meta or {}))

    return docs
