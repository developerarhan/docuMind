from typing import Any

from langchain.tools import ToolRuntime
from langchain_core.tools import tool

from ai_engine.chains.structured import questions_structured_chain
from ai_engine.tools.context_helper import get_document_context


@tool
def generate_questions(runtime: ToolRuntime[Any, Any]) -> str:
    """
    Extract the five most important questions from the retrieved document context.
    Use this tool when the user asks to extract important questions from a document.
    Takes no arguments: the document text is injected automatically from runtime context.

    Returns:
        str: Five important questions extracted from the document.
    """
    text = get_document_context(runtime)
    if not text:
        return "No document text was provided to generate questions."

    response = questions_structured_chain.invoke({
        "text": text
    })

    return "\n\n".join(
        f"{i}. {question}"
        for i, question in enumerate(response.questions, start=1)
    )
