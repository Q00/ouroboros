"""MCP envelope inspection shared by the VM transport parser."""

from collections.abc import Iterable, Mapping
import json
from types import SimpleNamespace
from typing import Any


def _mapping(value: Any) -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        return value
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        dumped = model_dump(by_alias=True, mode="json", exclude_none=False)
        if isinstance(dumped, Mapping):
            return dumped
    return {}


def _text_content_items(content: Any) -> tuple[str, ...]:
    if not isinstance(content, Iterable) or isinstance(content, (str, bytes, Mapping)):
        return ()
    texts: list[str] = []
    for item in content:
        if isinstance(item, Mapping):
            item_type = item.get("type")
            item_text = item.get("text")
        else:
            item_type = getattr(item, "type", None)
            item_text = getattr(item, "text", None)
        if getattr(item_type, "value", item_type) == "text" and isinstance(item_text, str):
            texts.append(item_text)
    return tuple(texts)


def _stable_envelope(raw: Any) -> Any:
    """Materialize one-shot content so payload and error checks see the same items."""
    mapped = _mapping(raw)
    content = mapped.get("content") if mapped else getattr(raw, "content", None)
    if not isinstance(content, Iterable) or isinstance(content, (str, bytes, Mapping)):
        return raw
    if type(content) in (list, tuple):
        return raw
    if mapped:
        return {**mapped, "content": tuple(content)}
    # Keep object precedence for the payload and both aliases for error inspection.
    return SimpleNamespace(
        content=tuple(content),
        isError=getattr(raw, "isError", False),
        is_error=getattr(raw, "is_error", False),
        structured_content=getattr(raw, "structured_content", None),
        structuredContent=getattr(raw, "structuredContent", None),
        meta=getattr(raw, "meta", None),
    )


def _is_error(raw: Any, payload: Mapping[str, Any]) -> bool:
    """An error at any supported layer cannot be overwritten by another layer."""
    outer = _mapping(raw)
    if not outer:
        outer = {
            "isError": getattr(raw, "isError", False),
            "is_error": getattr(raw, "is_error", False),
            "content": getattr(raw, "content", None),
            "structuredContent": getattr(raw, "structuredContent", None),
            "structured_content": getattr(raw, "structured_content", None),
            "meta": getattr(raw, "meta", None),
        }
    layers = [outer, payload]
    for key in ("structuredContent", "structured_content", "meta"):
        value = outer.get(key)
        if isinstance(value, Mapping):
            layers.append(value)
    for text in _text_content_items(outer.get("content")):
        try:
            value = json.loads(text)
        except (TypeError, ValueError):
            continue
        if isinstance(value, Mapping):
            layers.append(value)
    return any(
        bool(layer.get("isError")) or bool(layer.get("is_error")) or layer.get("error") is not None
        for layer in layers
    )
