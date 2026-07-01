"""
Convert decoded OPC-UA values (custom structs, enums, asyncua ua.* types)
into JSON-safe Python primitives.

asyncua's ``client.load_data_type_definitions()`` produces dataclass-style
classes for custom structs, so the simplest reliable walk is:
  - dataclasses        -> dict of {field_name: encode(field_value)}
  - asyncua ua.*       -> registered handler (NodeId, DateTime, Variant, ...)
  - IntEnum            -> {"name": e.name, "value": int(e)}
  - list/tuple         -> list of encoded items
  - dict               -> dict of encoded values
  - everything else    -> as-is
"""

from __future__ import annotations

import base64
import dataclasses
import enum
from datetime import datetime, timezone
from typing import Any

from asyncua import ua


# ---------------------------------------------------------------------------
# Type-specific encoders
# ---------------------------------------------------------------------------

def _enc_nodeid(v: ua.NodeId) -> str:
    # The canonical "ns=2;s=Foo" form
    return v.to_string()


def _enc_datetime(v: datetime) -> str:
    if v.tzinfo is None:
        v = v.replace(tzinfo=timezone.utc)
    return v.isoformat()


def _enc_variant(v: ua.Variant) -> Any:
    # Unwrap and recurse on the inner value
    return encode(v.Value)


def _enc_localized_text(v: ua.LocalizedText) -> str | None:
    return v.Text


def _enc_qualified_name(v: ua.QualifiedName) -> str:
    return f"{v.NamespaceIndex}:{v.Name}"


def _enc_status_code(v: ua.StatusCode) -> dict[str, Any]:
    return {"name": v.name, "value": int(v.value)}


def _enc_extension_object(v: ua.ExtensionObject) -> dict[str, Any] | None:
    # An undecoded ExtensionObject (no DataTypeDefinition loaded). Best-effort dump.
    return {
        "TypeId": _enc_nodeid(v.TypeId) if v.TypeId else None,
        "Body": base64.b64encode(v.Body).decode("ascii") if v.Body else None,
    }


_HANDLERS: dict[type, Any] = {
    ua.NodeId: _enc_nodeid,
    ua.ExpandedNodeId: _enc_nodeid,
    ua.LocalizedText: _enc_localized_text,
    ua.QualifiedName: _enc_qualified_name,
    ua.StatusCode: _enc_status_code,
    ua.Variant: _enc_variant,
    ua.ExtensionObject: _enc_extension_object,
}


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def encode(value: Any) -> Any:
    """Recursively convert an asyncua value into a JSON-safe Python primitive."""
    if value is None:
        return None

    # Direct registered handler match
    handler = _HANDLERS.get(type(value))
    if handler is not None:
        return handler(value)

    # Subclass match (asyncua often subclasses NodeId etc.)
    for cls, fn in _HANDLERS.items():
        if isinstance(value, cls):
            return fn(value)

    # Datetime is not in the asyncua module but is a common field type
    if isinstance(value, datetime):
        return _enc_datetime(value)

    # Bytes -> base64
    if isinstance(value, (bytes, bytearray)):
        return base64.b64encode(bytes(value)).decode("ascii")

    # Enums
    if isinstance(value, enum.Enum):
        return {"name": value.name, "value": int(value) if isinstance(value, enum.IntEnum) else value.value}

    # asyncua-generated struct classes (dataclasses)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: encode(getattr(value, f.name)) for f in dataclasses.fields(value)}

    # Containers
    if isinstance(value, (list, tuple)):
        return [encode(x) for x in value]
    if isinstance(value, dict):
        return {k: encode(v) for k, v in value.items()}

    # Primitives pass through
    if isinstance(value, (str, int, float, bool)):
        return value

    # Fallback: stringify so we never explode the pipeline
    return str(value)


# ---------------------------------------------------------------------------
# Dotted-path lookup over the encoded dict
# ---------------------------------------------------------------------------

def get_path(obj: Any, dotted: str) -> Any:
    """
    Resolve "Vibration.X" or "Items[0].Name" against an encoded dict.

    Supports:  .Field   [index]
    Returns None if any segment is missing.
    """
    cur = obj
    buf = ""
    i = 0
    n = len(dotted)
    while i < n:
        ch = dotted[i]
        if ch == ".":
            if buf:
                cur = _step(cur, buf)
                buf = ""
            i += 1
        elif ch == "[":
            if buf:
                cur = _step(cur, buf)
                buf = ""
            j = dotted.index("]", i)
            idx = int(dotted[i + 1:j])
            if not isinstance(cur, list) or idx >= len(cur):
                return None
            cur = cur[idx]
            i = j + 1
        else:
            buf += ch
            i += 1
        if cur is None:
            return None
    if buf:
        cur = _step(cur, buf)
    return cur


def _step(cur: Any, key: str) -> Any:
    if isinstance(cur, dict):
        return cur.get(key)
    return None
