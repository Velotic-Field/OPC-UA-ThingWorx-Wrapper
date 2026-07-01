"""
Apply mapping rules to an encoded struct dict, producing a list of
(thing_name, property, twx_value) tuples ready to push.

The encoder has already converted the OPC-UA value into JSON-safe Python.
Here we:
  - resolve the dotted source path
  - apply the optional 'transform'
  - coerce to the target ThingWorx BaseType
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any

from thingworx import BaseType, DataShape, InfoTable

from opcua_bridge.config import DataShapeDef, FieldRule, ThingRule
from opcua_bridge.encoder import get_path

log = logging.getLogger(__name__)

# Int32 bounds — ints outside this become LONG columns in an inferred DataShape.
_INT32_MIN, _INT32_MAX = -2_147_483_648, 2_147_483_647


# ---------------------------------------------------------------------------
# Transforms
# ---------------------------------------------------------------------------

def _transform(value: Any, name: str | None) -> Any:
    if name is None or value is None:
        return value
    if name == "enum_name":
        # Encoder represents enums as {"name": ..., "value": ...}
        return value["name"] if isinstance(value, dict) and "name" in value else value
    if name == "enum_int":
        return value["value"] if isinstance(value, dict) and "value" in value else value
    if name == "nodeid_str":
        return value if isinstance(value, str) else str(value)
    if name == "iso8601":
        if isinstance(value, datetime):
            return value.isoformat()
        return value
    if name == "base64":
        return value  # encoder already produces base64 for bytes
    if name == "json":
        return json.dumps(value, default=str)
    raise ValueError(f"unknown transform: {name!r}")


# ---------------------------------------------------------------------------
# BaseType coercion
# ---------------------------------------------------------------------------

_BASE_TYPE_MAP = {
    "STRING":    BaseType.STRING,
    "NUMBER":    BaseType.NUMBER,
    "INTEGER":   BaseType.INTEGER,
    "LONG":      BaseType.LONG,
    "BOOLEAN":   BaseType.BOOLEAN,
    "DATETIME":  BaseType.DATETIME,
    "JSON":      BaseType.JSON,
    "BLOB":      BaseType.BLOB,
    "INFOTABLE": BaseType.INFOTABLE,
}


def resolve_base_type(name: str) -> BaseType:
    try:
        return _BASE_TYPE_MAP[name.upper()]
    except KeyError:
        raise ValueError(
            f"unsupported BaseType in mapping: {name!r}. "
            f"Supported: {sorted(_BASE_TYPE_MAP)}"
        )


def _infer_column_type(value: Any) -> BaseType:
    """Pick a TWX BaseType for a single InfoTable column from a sample value."""
    if isinstance(value, bool):
        return BaseType.BOOLEAN
    if isinstance(value, int):
        return BaseType.LONG if (value < _INT32_MIN or value > _INT32_MAX) else BaseType.INTEGER
    if isinstance(value, float):
        return BaseType.NUMBER
    if isinstance(value, (dict, list)):
        return BaseType.JSON          # nested container -> JSON cell (serialized below)
    return BaseType.STRING


def _coerce_cell(value: Any, base_type: BaseType) -> Any:
    """Serialize one InfoTable cell to match its column's BaseType.

    Nested containers in a JSON column, and any non-string in a STRING column,
    are JSON-serialized; everything else passes through for the SDK to convert.
    """
    if value is None:
        return None
    if base_type in (BaseType.JSON, BaseType.STRING) and not isinstance(value, str):
        return json.dumps(value, default=str)
    return value


def _build_infotable(value: Any, ds_def: DataShapeDef | None = None) -> InfoTable | None:
    """Turn an encoded OPC-UA complex or array value into a TWX InfoTable.

    The encoder produces:
      * array of structs    -> list[dict]    (e.g. method InputArguments)
      * single struct        -> dict          -> a one-row table
      * array of scalars     -> list[scalar]  (e.g. Double[], Int32[], DateTime[])

    When ``ds_def`` is given (the mapping declared a DataShape for this field),
    the table is built with exactly those columns and types so it matches the
    platform property's DataShape:
      * struct rows fill the named columns;
      * a list of scalars with a single-column shape becomes one row per element.
    Without a declared shape, struct rows infer their columns from the union of
    row keys (first-seen order, BaseType from the first non-null sample) and a
    bare scalar list falls back to a one-column ``item`` STRING table.
    Nested containers become JSON-serialized cells.
    """
    if value is None:
        return None
    items = value if isinstance(value, list) else [value]
    dict_rows = [r for r in items if isinstance(r, dict)]

    # --- Struct payload: one row per dict, declared or inferred columns -------
    if dict_rows:
        if ds_def is not None:
            columns = [c for c, _ in ds_def.fields]
            col_types = {c: resolve_base_type(t) for c, t in ds_def.fields}
        else:
            columns = []
            seen: set[str] = set()
            for r in dict_rows:
                for k in r:
                    if k not in seen:
                        seen.add(k)
                        columns.append(k)
            col_types = {}
            for c in columns:
                bt = BaseType.STRING
                for r in dict_rows:
                    if r.get(c) is not None:
                        bt = _infer_column_type(r[c])
                        break
                col_types[c] = bt
        ds = DataShape()
        for c in columns:
            ds.add_entry(c, col_types[c])
        it = InfoTable(ds)
        for r in dict_rows:
            it.add_row({c: _coerce_cell(r.get(c), col_types[c]) for c in columns})
        return it

    # --- Scalar array with a single declared column: one row per element ------
    if ds_def is not None and len(ds_def.fields) == 1:
        col, col_type = ds_def.fields[0][0], resolve_base_type(ds_def.fields[0][1])
        ds = DataShape().add_entry(col, col_type)
        it = InfoTable(ds)
        for item in items:
            it.add_row({col: _coerce_cell(item, col_type)})
        return it

    # --- Declared multi-column shape but no rows: emit an empty typed table ---
    if ds_def is not None:
        ds = DataShape()
        for c, t in ds_def.fields:
            ds.add_entry(c, resolve_base_type(t))
        return InfoTable(ds)

    # --- No declared shape and a bare scalar payload: generic one-column table -
    ds = DataShape().add_entry("item", BaseType.STRING)
    it = InfoTable(ds)
    for item in items:
        it.add_row({"item": _coerce_cell(item, BaseType.STRING)})
    return it


def _coerce(value: Any, base_type: BaseType, ds_def: DataShapeDef | None = None) -> Any:
    """Best-effort coercion of an encoded value into a TWX-friendly Python value."""
    if value is None:
        return None
    if base_type is BaseType.STRING:
        return value if isinstance(value, str) else json.dumps(value, default=str)
    if base_type in (BaseType.NUMBER,):
        return float(value)
    if base_type in (BaseType.INTEGER, BaseType.LONG):
        return int(value)
    if base_type is BaseType.BOOLEAN:
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)
    if base_type is BaseType.JSON:
        return value if isinstance(value, (dict, list)) else {"value": value}
    if base_type is BaseType.INFOTABLE:
        return _build_infotable(value, ds_def)
    if base_type is BaseType.DATETIME:
        # The wrapper accepts datetime / int (epoch ms) / iso string. Pass through.
        return value
    if base_type is BaseType.BLOB:
        return value  # already base64 from encoder
    return value


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def apply(rule: ThingRule,
          encoded: Any,
          fields: list[FieldRule] | None = None,
          datashapes: dict[str, DataShapeDef] | None = None,
          ) -> list[tuple[str, str, BaseType, Any, Any]]:
    """
    Returns a list of (thing, property, base_type, value, rebuild) tuples.

    ``encoded`` is the JSON-safe dict produced by encoder.encode().
    ``fields`` overrides ``rule.fields`` (used by scalar-mode snapshots that
    only carry one changed field). ``datashapes`` is the mapping-level table
    used to shape INFOTABLE fields that name a ``datashape:``.

    ``value`` is ready to push *once*. ``rebuild`` is ``None`` for reusable
    scalar values, or ``(transformed, ds_def)`` for INFOTABLE fields — the SDK
    consumes (zero-copies) an InfoTable on push, leaving an empty husk, so a
    fresh InfoTable must be built from ``rebuild`` for any later re-push.
    """
    use = fields if fields is not None else rule.fields
    datashapes = datashapes or {}
    out: list[tuple[str, str, BaseType, Any, Any]] = []
    for f in use:
        try:
            # Scalar snapshots carry {f.source: value} keyed by the literal
            # source (which may contain dots, e.g. "Heat.InputArguments"), so a
            # direct key hit wins; struct snapshots fall back to dotted-path
            # navigation into the encoded struct.
            if isinstance(encoded, dict) and f.source in encoded:
                raw = encoded[f.source]
            else:
                raw = get_path(encoded, f.source)
            transformed = _transform(raw, f.transform)
            base_type = resolve_base_type(f.type)
            ds_def = datashapes.get(f.datashape) if f.datashape else None
            coerced = _coerce(transformed, base_type, ds_def)
        except Exception as e:
            log.warning("coerce %s.%s (type=%s) failed: %s",
                        rule.thing, f.property, f.type, e)
            continue
        rebuild = (transformed, ds_def) if base_type is BaseType.INFOTABLE else None
        out.append((rule.thing, f.property, base_type, coerced, rebuild))
    return out


def rebuild_value(base_type: BaseType, value: Any, rebuild: Any) -> Any:
    """Produce a fresh, push-once value from a cached entry.

    Scalars are reusable as-is; INFOTABLE values must be rebuilt because the
    SDK zero-copies (consumes) an InfoTable on push. ``rebuild`` is the
    ``(transformed, ds_def)`` pair returned by ``apply``.
    """
    if rebuild is None:
        return value
    transformed, ds_def = rebuild
    return _build_infotable(transformed, ds_def)


def schema_for_thing(rule: ThingRule) -> list[tuple[str, BaseType]]:
    """List of (property, base_type) — used at startup to register properties on the SDK."""
    return [(f.property, resolve_base_type(f.type)) for f in rule.fields]
