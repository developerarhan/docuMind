from typing import Any

from langchain.tools import ToolRuntime
from langchain_core.tools import tool

from ai_engine.chains.structured import summary_structured_chain
from ai_engine.tools.context_helper import get_document_context


@tool
def summarize_document(runtime: ToolRuntime[Any, Any]) -> str:
    """
    Summarize the retrieved document context into a concise, structured summary.
    Use this tool when the user asks to summarize a document.
    Takes no arguments: the document text is injected automatically from runtime context.

    Returns:
        str: A concise summary of the document.
    """
    text = get_document_context(runtime)
    if not text:
        return "No document text was provided to summarize."

    response = summary_structured_chain.invoke({
        "text": text
    })

    return response.summary
