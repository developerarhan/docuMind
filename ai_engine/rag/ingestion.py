import os
import logging
from langchain_community.document_loaders import PyPDFLoader
from langchain_core.documents import Document
from langchain_text_splitters import RecursiveCharacterTextSplitter

logger = logging.getLogger(__name__)

def load_document(file_path: str) -> list[Document]:
    extension = os.path.splitext(file_path)[1].lower()

    if not os.path.isfile(file_path):
        logger.error("File does not exist: %s", file_path)
        raise FileNotFoundError("File does not exist.")
    
    if extension != ".pdf": 
        logger.error("Invalid file extension: %s (expected .pdf)", extension)
        raise ValueError("Please upload a valid PDF document.")

    logger.debug("Loading PDF via PyPDFLoader from path: %s", file_path)
    loader = PyPDFLoader(file_path)

    documents = loader.load()
    logger.info("Loaded %s page(s) from %s", len(documents), file_path)

    return documents


MIN_CHUNK_CHARS = 30


def split_documents(documents: list[Document]):
    splitter = RecursiveCharacterTextSplitter(
        chunk_size=2000,
        chunk_overlap=150
    )

    raw_chunks = splitter.split_documents(documents)
    chunks = [
        chunk for chunk in raw_chunks
        if len(chunk.page_content.strip()) >= MIN_CHUNK_CHARS
    ]
    skipped = len(raw_chunks) - len(chunks)
    if skipped > 0:
        logger.info("Skipped %s empty/short chunk(s) (< %s chars)", skipped, MIN_CHUNK_CHARS)
    logger.debug("Split %s document page(s) into %s chunk(s)", len(documents), len(chunks))

    return chunks
