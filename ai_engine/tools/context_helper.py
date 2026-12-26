def get_document_context(runtime) -> str:
    """Safely extract document_context from LangGraph ToolRuntime context."""
    context = getattr(runtime, "context", None) if runtime is not None else None
    if isinstance(context, dict):
        return str(context.get("document_context") or "").strip()
    if context is not None:
        return str(getattr(context, "document_context", "") or "").strip()
    return ""
