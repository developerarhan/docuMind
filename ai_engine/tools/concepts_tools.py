from typing import Any

from langchain.tools import ToolRuntime
from langchain_core.tools import tool

from ai_engine.chains.structured import concepts_structured_chain
from ai_engine.tools.context_helper import get_document_context


@tool
def extract_concepts(runtime: ToolRuntime[Any, Any]) -> str:
    """
    Extract the five most important concepts from the retrieved document context,
    along with a brief explanation of each concept.
    Use this tool when the user asks to identify, extract, or understand the key concepts,
    important information, or major takeaways from a document.
    Takes no arguments: the document text is injected automatically from runtime context.

    Returns:
        str: Five key concepts extracted from the document, each accompanied by a concise
        explanation based strictly on the provided text.
    """
    text = get_document_context(runtime)
    if not text:
        return "No document text was provided to extract concepts."

    response = concepts_structured_chain.invoke({
        "text": text
    })

    return "\n\n".join(
        f"{i}. {concept.name}\n"
        f"   Explanation: {concept.explanation}"
        for i, concept in enumerate(response.concepts, start=1)
    )
