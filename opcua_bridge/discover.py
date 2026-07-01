"""
Walk an OPC-UA server and emit a `mapping.yaml` skeleton.

One pass discovers BOTH:
  * Variables whose value is a custom struct        -> mode: struct
  * Object nodes that have scalar Variable children -> mode: scalar

Driven entirely by `opcua_bridge/config/discover.yaml`. Edit that file to
change root, namespace, output path, what to include, etc.

Usage:
  python -m opcua_bridge.discover
  python -m opcua_bridge.discover --config path/to/discover.yaml
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import enum
import logging
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Optional, get_args, get_origin

from asyncua import Client, ua

from opcua_bridge._logging import setup_opcua_file_logging
from opcua_bridge.config import (
    DiscoverCfg, load_bridge_cfg, load_discover_cfg,
)
from opcua_bridge.reader import _apply_security

log = logging.getLogger("opcua_bridge.discover")

# i=2253 = the standard "Server" object — root of all server diagnostics
_SERVER_NODE_ID = ua.NodeId(2253, 0)


# ---------------------------------------------------------------------------
# VariantType -> TWX BaseType (scalar mode)
# ---------------------------------------------------------------------------

_VARIANT_TWX: dict[Any, tuple[str, Optional[str]]] = {
    ua.VariantType.Boolean:        ("BOOLEAN",  None),
    ua.VariantType.SByte:          ("INTEGER",  None),
    ua.VariantType.Byte:           ("INTEGER",  None),
    ua.VariantType.Int16:          ("INTEGER",  None),
    ua.VariantType.UInt16:         ("INTEGER",  None),
    ua.VariantType.Int32:          ("INTEGER",  None),
    ua.VariantType.UInt32:         ("LONG",     None),
    ua.VariantType.Int64:          ("LONG",     None),
    ua.VariantType.UInt64:         ("LONG",     None),
    ua.VariantType.Float:          ("NUMBER",   None),
    ua.VariantType.Double:         ("NUMBER",   None),
    ua.VariantType.String:         ("STRING",   None),
    ua.VariantType.DateTime:       ("DATETIME", None),
    ua.VariantType.Guid:           ("STRING",   None),
    ua.VariantType.ByteString:     ("BLOB",     None),
    ua.VariantType.XmlElement:     ("STRING",   None),
    ua.VariantType.NodeId:         ("STRING",   "nodeid_str"),
    ua.VariantType.ExpandedNodeId: ("STRING",   "nodeid_str"),
    ua.VariantType.StatusCode:     ("JSON",     "json"),
    ua.VariantType.QualifiedName:  ("STRING",   None),
    ua.VariantType.LocalizedText:  ("STRING",   None),
    ua.VariantType.ExtensionObject:("JSON",     "json"),
    ua.VariantType.DataValue:      ("JSON",     "json"),
    ua.VariantType.Variant:        ("JSON",     "json"),
    ua.VariantType.DiagnosticInfo: ("JSON",     "json"),
}


def _variant_to_twx(vt: Any) -> tuple[str, Optional[str]]:
    return _VARIANT_TWX.get(vt, ("JSON", "json"))


# ---------------------------------------------------------------------------
# OPC-UA / Python type -> TWX BaseType inference
# ---------------------------------------------------------------------------

def _infer_twx(py_type: Any, flatten: bool) -> tuple[str, Optional[str]]:
    """
    Return (TWX BaseType name, optional transform).

    Falls back to (JSON, json) for anything we don't recognise.
    """
    # Strip Optional[T] / Union[T, None]
    origin = get_origin(py_type)
    if origin is not None:
        args = [a for a in get_args(py_type) if a is not type(None)]
        if origin in (list, tuple, set):
            return "JSON", "json"
        if len(args) == 1:
            return _infer_twx(args[0], flatten)

    # Concrete classes
    if py_type is bool:                     return "BOOLEAN",  None
    if py_type is int:                      return "INTEGER",  None     # may need LONG; user can adjust
    if py_type is float:                    return "NUMBER",   None
    if py_type is str:                      return "STRING",   None
    if py_type in (bytes, bytearray):       return "BLOB",     None
    if py_type is datetime:                 return "DATETIME", None

    # asyncua scalar wrappers
    if py_type in (ua.NodeId, ua.ExpandedNodeId): return "STRING", "nodeid_str"
    if py_type is ua.LocalizedText:               return "STRING", None
    if py_type is ua.QualifiedName:               return "STRING", None
    if py_type is ua.StatusCode:                  return "JSON",   "json"
    if py_type is ua.ByteString:                  return "BLOB",   None

    if isinstance(py_type, type):
        if issubclass(py_type, enum.Enum):        return "STRING", "enum_name"
        if dataclasses.is_dataclass(py_type):     return "JSON",   "json"

    return "JSON", "json"


# ---------------------------------------------------------------------------
# Walk a struct dataclass -> list of field rules
# ---------------------------------------------------------------------------

@dataclasses.dataclass
class _FieldEntry:
    source: str
    property: str
    type: str
    transform: Optional[str]
    writable: bool = False
    datashape: Optional[str] = None       # INFOTABLE fields: name of the DataShape to use


async def _read_writable(node) -> bool:
    """True iff the OPC-UA UserAccessLevel attribute has the CurrentWrite bit.

    Falls back to AccessLevel if UserAccessLevel is not available (some
    servers don't expose the user-scoped attribute on every node).
    """
    for attr in (ua.AttributeIds.UserAccessLevel, ua.AttributeIds.AccessLevel):
        try:
            dv = await node.read_attribute(attr)
            level = int(dv.Value.Value)
        except Exception:
            continue
        return bool(level & 0x02)         # 0x02 = CurrentWrite
    return False


async def _infotable_field(node, source: str,
                           datashapes: dict[str, list[tuple[str, str]]],
                           thing_name: str) -> "_FieldEntry":
    """Build an INFOTABLE field, registering a DataShape unique to this property.

    Each INFOTABLE property gets its own DataShape named
    ``<thing>.<property>_DS`` (e.g. ``UADemo.Boiler1.Heat_InputArguments_DS``)
    so shapes can differ per property even when two properties share an OPC-UA
    struct type. The columns are inferred from the *encoded* sample using the
    same column-type logic the runtime InfoTable builder uses, so the declared
    platform DataShape always matches the table the bridge pushes. If the value
    can't be read or isn't a struct, the field is emitted without a DataShape
    (a generic InfoTable).
    """
    from opcua_bridge.encoder import encode
    from opcua_bridge.mapping import _infer_column_type

    prop = _sanitize_prop(source)
    ds_name: Optional[str] = None
    try:
        val = await node.read_value()
        elems = val if isinstance(val, list) else [val]
        struct_elems = [e for e in elems
                        if dataclasses.is_dataclass(e) and not isinstance(e, type)]
        if struct_elems:
            rows = [encode(e) for e in struct_elems]
            rows = [r for r in rows if isinstance(r, dict)]
            cols: list[str] = []
            seen: set[str] = set()
            for r in rows:
                for k in r:
                    if k not in seen:
                        seen.add(k)
                        cols.append(k)
            shape: list[tuple[str, str]] = []
            for c in cols:
                bt_name = "STRING"
                for r in rows:
                    if r.get(c) is not None:
                        bt_name = _infer_column_type(r[c]).name
                        break
                shape.append((c, bt_name))
            ds_name = f"{thing_name}.{prop}_DS"
            datashapes[ds_name] = shape
    except Exception:
        pass
    return _FieldEntry(
        source=source,
        property=prop,
        type="INFOTABLE",
        transform=None,
        datashape=ds_name,
    )


async def _scalar_array_field(node, source: str, vt: Any,
                              datashapes: dict[str, list[tuple[str, str]]],
                              thing_name: str) -> "_FieldEntry":
    """Build an INFOTABLE field for a *primitive* (non-struct) OPC-UA array.

    A scalar array (``Double[]``, ``Int32[]``, ``DateTime[]``, …) can't fit a
    scalar TWX RemoteThing property — pushing a list to a scalar property faults
    at runtime. So, like struct arrays, we model it as a single-column InfoTable
    (one row per element) backed by a DataShape ``<thing>.<prop>_DS``. The column
    type is inferred from the *encoded* sample (the same logic the runtime
    InfoTable builder uses) so the declared platform DataShape always matches the
    table the bridge pushes; if the value can't be read it falls back to the
    element's declared VariantType mapping.
    """
    from opcua_bridge.encoder import encode
    from opcua_bridge.mapping import _infer_column_type

    prop = _sanitize_prop(source)
    col_type = _variant_to_twx(vt)[0]
    if col_type == "INFOTABLE":            # safety: scalars never declare this
        col_type = "JSON"
    try:
        val = await node.read_value()
        for e in (val if isinstance(val, list) else [val]):
            enc = encode(e)
            if enc is not None:
                col_type = _infer_column_type(enc).name
                break
    except Exception:
        pass
    ds_name = f"{thing_name}.{prop}_DS"
    datashapes[ds_name] = [(prop, col_type)]
    return _FieldEntry(
        source=source,
        property=prop,
        type="INFOTABLE",
        transform=None,
        datashape=ds_name,
    )


async def _method_arg_fields(method_node,
                             datashapes: dict[str, list[tuple[str, str]]],
                             thing_name: str) -> list["_FieldEntry"]:
    """Emit an INFOTABLE field for a Method's Input/OutputArguments.

    Method argument definitions are 1-D arrays of the standard ``Argument``
    struct — a natural fit for a TWX InfoTable. The source is the dotted
    BrowseName path ``<Method>.<InputArguments>`` which the reader resolves
    segment-by-segment (the Method is in the parent namespace, while
    ``InputArguments`` is the standard namespace-0 child).
    """
    out: list[_FieldEntry] = []
    try:
        m_bn = (await method_node.read_browse_name()).Name
    except Exception:
        return out
    for arg_name in ("InputArguments", "OutputArguments"):
        try:
            arg_node = await method_node.get_child([f"0:{arg_name}"])
        except Exception:
            continue                      # this method doesn't define them
        out.append(await _infotable_field(
            arg_node, f"{m_bn}.{arg_name}", datashapes, thing_name))
    return out


async def _complex_subfields(var_node, var_bn: str,
                             datashapes: dict[str, list[tuple[str, str]]],
                             thing_name: str, namespace: Optional[int]) -> list["_FieldEntry"]:
    """Capture complex (ExtensionObject) property children of a scalar Variable.

    Analog items expose structs as HasProperty children of the value Variable —
    e.g. ``FillLevel.EURange`` (``Range{Low, High}``) and
    ``FillLevel.EngineeringUnits`` (``EUInformation``). The main walk doesn't
    descend into Variable nodes, so these are otherwise lost. We emit each as an
    INFOTABLE field with a dotted source the reader resolves segment-by-segment.
    """
    out: list[_FieldEntry] = []
    try:
        children = await var_node.get_children()
    except Exception:
        return out
    for ch in children:
        try:
            if await ch.read_node_class() != ua.NodeClass.Variable:
                continue
            if namespace is not None and ch.nodeid.NamespaceIndex != namespace:
                continue
            if await ch.read_data_type_as_variant_type() != ua.VariantType.ExtensionObject:
                continue
            ch_bn = (await ch.read_browse_name()).Name
        except Exception:
            continue
        out.append(await _infotable_field(
            ch, f"{var_bn}.{ch_bn}", datashapes, thing_name))
    return out


async def _is_array_variable(node) -> bool:
    """True if the variable's ValueRank indicates an array.

    ValueRank semantics (OPC-UA Part 3):
      -1 = Scalar
      -2 = Any (Scalar or array — treat as scalar by default; can't know
            without reading the value)
      -3 = ScalarOrOneDimension
       0 = OneOrMoreDimensions
      >0 = explicit dimension count
    We treat ``rank >= 0`` as 'definitely an array'. -2/-3 stay as scalar.
    """
    try:
        dv = await node.read_attribute(ua.AttributeIds.ValueRank)
        rank = int(dv.Value.Value)
    except Exception:
        return False
    return rank >= 0


def _expand_struct(struct_cls: type,
                   prefix: str = "",
                   flatten: bool = False,
                   _seen: Optional[set] = None) -> list[_FieldEntry]:
    """Recursively walk dataclass fields. Cycle-safe."""
    _seen = _seen or set()
    if struct_cls in _seen:
        return []
    _seen.add(struct_cls)

    out: list[_FieldEntry] = []
    for fld in dataclasses.fields(struct_cls):
        py_type = fld.type
        # In some Python versions field.type is a string (PEP 563 / forward refs)
        if isinstance(py_type, str):
            try:
                py_type = eval(py_type, vars(sys.modules[struct_cls.__module__]))
            except Exception:
                py_type = Any

        source_path = f"{prefix}{fld.name}"
        prop_name = _sanitize_prop(source_path)

        # Recurse into nested dataclasses if --flatten and not an Enum
        if flatten and isinstance(py_type, type) \
                and dataclasses.is_dataclass(py_type) \
                and not issubclass(py_type, enum.Enum):
            out.extend(_expand_struct(py_type, prefix=source_path + ".",
                                      flatten=True, _seen=_seen))
            continue

        twx_type, transform = _infer_twx(py_type, flatten)
        out.append(_FieldEntry(source_path, prop_name, twx_type, transform))
    return out


_SAFE = re.compile(r"[^A-Za-z0-9_]")

def _sanitize_prop(name: str) -> str:
    return _SAFE.sub("_", name).strip("_") or "Value"


def _sanitize_thing(browse_name: str) -> str:
    return _SAFE.sub("_", browse_name).strip("_") or "Thing"


# ---------------------------------------------------------------------------
# Address-space walk
# ---------------------------------------------------------------------------

@dataclasses.dataclass
class _ThingHit:
    node_id: str
    thing: str
    fields: list[_FieldEntry]
    parent: str = ""            # parent Thing name in the TWX Network ("" = root)
    mode: str = "struct"        # struct | scalar


def _is_skipped(nid: ua.NodeId,
                skip_server: bool,
                exclude: set[str] | None = None) -> bool:
    if skip_server and nid == _SERVER_NODE_ID:
        return True
    if exclude and nid.to_string() in exclude:
        return True
    return False


async def _try_emit_struct(node,
                           hits: list[_ThingHit],
                           flatten: bool,
                           path: list[str],
                           parent_name: str,
                           prefix: str = "") -> None:
    """If `node`'s value decodes as a struct, append a struct-mode hit.
    Thing name is the joined `path` (root excluded), or the BrowseName when
    `path` is empty (e.g. root-as-Variable case). `prefix` is prepended to
    the resulting name."""
    try:
        val = await node.read_value()
    except Exception:
        return
    if not (dataclasses.is_dataclass(val) and not isinstance(val, type)):
        return
    if path:
        thing_name = prefix + _sanitize_thing("_".join(path))
    else:
        try:
            bn = await node.read_browse_name()
            thing_name = prefix + _sanitize_thing(bn.Name)
        except Exception:
            thing_name = prefix + _sanitize_thing(str(node.nodeid.Identifier))
    hits.append(_ThingHit(
        node_id=node.nodeid.to_string(),
        thing=thing_name,
        fields=_expand_struct(type(val), flatten=flatten),
        parent=parent_name,
        mode="struct",
    ))


def _filter_empty_chains(hits: list[_ThingHit]) -> list[_ThingHit]:
    """
    Drop folder Things that have no fields AND no descendants with fields.
    Keep all Things-with-fields and every ancestor that anchors them.
    """
    by_name = {h.thing: h for h in hits}
    keep: set[str] = set()
    queue = [h.thing for h in hits if h.fields]
    while queue:
        name = queue.pop()
        if name in keep or name not in by_name:
            continue
        keep.add(name)
        parent = by_name[name].parent
        if parent and parent not in keep:
            queue.append(parent)
    return [h for h in hits if h.thing in keep]


def _dedup_thing_names(hits: list[_ThingHit]) -> None:
    """Safety net: append _2, _3, ... to any Thing name that still collides."""
    seen: dict[str, int] = {}
    for h in hits:
        n = seen.get(h.thing, 0)
        if n:
            new_name = f"{h.thing}_{n + 1}"
            log.warning("dedup: renaming '%s' -> '%s' (node %s)",
                        h.thing, new_name, h.node_id)
            seen[h.thing] = n + 1
            h.thing = new_name
        else:
            seen[h.thing] = 1


async def _walk_all(client: Client, cfg: DiscoverCfg
                    ) -> tuple[list[_ThingHit], dict[str, list[tuple[str, str]]]]:
    """
    One pass that emits both struct Things and scalar Things, controlled by
    cfg.include_structs / cfg.include_scalars.

    Each emitted Thing is named after its full BrowseName chain from the
    walk root (root itself excluded), joined with '_'. Two structurally
    different paths therefore never collide:
        Demo.Static.Arrays   -> Demo_Static_Arrays
        Demo.Dynamic.Arrays  -> Demo_Dynamic_Arrays
    """
    root = client.get_node(cfg.root) if cfg.root else client.get_objects_node()
    hits: list[_ThingHit] = []
    datashapes: dict[str, list[tuple[str, str]]] = {}
    visited: set = set()
    exclude: set[str] = set(cfg.exclude or [])

    async def _walk(node, depth: int, parent_path: list[str], parent_name: str):
        if depth > cfg.max_depth:
            return
        nid = node.nodeid
        if _is_skipped(nid, cfg.skip_server, exclude):
            return
        key = (nid.NamespaceIndex, str(nid.Identifier))
        if key in visited:
            return
        visited.add(key)

        try:
            ncls = await node.read_node_class()
        except Exception:
            return

        # Build this node's path. The walk root (depth 0) is intentionally
        # excluded so names don't all start with "Objects_" or "Demo_".
        if depth == 0:
            my_path = list(parent_path)
        else:
            try:
                my_bn = (await node.read_browse_name()).Name
            except Exception:
                my_bn = str(nid.Identifier)
            my_path = parent_path + [my_bn]

        my_name = (cfg.thing_prefix + _sanitize_thing("_".join(my_path))) if my_path else ""

        # If the root itself is a Variable, try to emit it as a struct Thing.
        if ncls == ua.NodeClass.Variable:
            if cfg.include_structs \
                    and (cfg.namespace is None or nid.NamespaceIndex == cfg.namespace):
                await _try_emit_struct(node, hits, cfg.flatten_structs,
                                       my_path, parent_name, cfg.thing_prefix)
            return

        scalar_fields: list[_FieldEntry] = []
        sub_objects = []
        try:
            children = await node.get_children()
        except Exception:
            return

        for ch in children:
            try:
                ch_cls = await ch.read_node_class()
            except Exception:
                continue

            if ch_cls == ua.NodeClass.Variable:
                if _is_skipped(ch.nodeid, cfg.skip_server, exclude):
                    continue
                if cfg.namespace is not None and ch.nodeid.NamespaceIndex != cfg.namespace:
                    continue
                try:
                    vt = await ch.read_data_type_as_variant_type()
                except Exception:
                    continue
                if vt == ua.VariantType.ExtensionObject:
                    if cfg.include_structs:
                        try:
                            ch_bn = (await ch.read_browse_name()).Name
                        except Exception:
                            ch_bn = str(ch.nodeid.Identifier)
                        if await _is_array_variable(ch):
                            # Array of structs -> an INFOTABLE field on this Object
                            # (one row per struct element).
                            scalar_fields.append(await _infotable_field(
                                ch, ch_bn, datashapes, my_name))
                        else:
                            # Scalar struct -> a one-row INFOTABLE field.
                            scalar_fields.append(await _infotable_field(
                                ch, ch_bn, datashapes, my_name))
                else:
                    if cfg.include_scalars:
                        is_array = await _is_array_variable(ch)
                        if is_array and cfg.skip_arrays:
                            log.debug("skipping array variable %s",
                                      ch.nodeid.to_string())
                            continue
                        try:
                            bn = await ch.read_browse_name()
                        except Exception:
                            continue
                        if is_array:
                            # Primitive array -> single-column INFOTABLE so the
                            # list lands in a DataShape rather than faulting a
                            # scalar property.
                            scalar_fields.append(await _scalar_array_field(
                                ch, bn.Name, vt, datashapes, my_name))
                            continue
                        twx_type, transform = _variant_to_twx(vt)
                        scalar_fields.append(_FieldEntry(
                            source=bn.Name,
                            property=_sanitize_prop(bn.Name),
                            type=twx_type,
                            transform=transform,
                            writable=await _read_writable(ch),
                        ))
                        # Capture complex (struct) HasProperty children of this
                        # scalar Variable, e.g. FillLevel.EURange / .EngineeringUnits.
                        if cfg.include_structs:
                            scalar_fields.extend(await _complex_subfields(
                                ch, bn.Name, datashapes, my_name, cfg.namespace))
            elif ch_cls == ua.NodeClass.Method:
                if cfg.include_structs:
                    if cfg.namespace is not None and ch.nodeid.NamespaceIndex != cfg.namespace:
                        continue
                    scalar_fields.extend(
                        await _method_arg_fields(ch, datashapes, my_name))
            elif ch_cls in (ua.NodeClass.Object, ua.NodeClass.View):
                sub_objects.append(ch)

        # Emit a Thing for this Object if either:
        #   * it has scalar fields, OR
        #   * emit_empty_folders is on (will be pruned later if no descendant qualifies)
        ns_ok = (cfg.namespace is None or nid.NamespaceIndex == cfg.namespace)
        emit_this = ns_ok and depth >= 1 and (
            (cfg.include_scalars and scalar_fields)
            or cfg.emit_empty_folders
        )
        if emit_this:
            hits.append(_ThingHit(
                node_id=nid.to_string(),
                thing=my_name or (cfg.thing_prefix + _sanitize_thing(str(nid.Identifier))),
                fields=scalar_fields if cfg.include_scalars else [],
                parent=parent_name,
                mode="scalar",
            ))

        for ch in sub_objects:
            await _walk(ch, depth + 1, my_path, my_name)

    await _walk(root, 0, [], "")
    if cfg.emit_empty_folders:
        before = len(hits)
        hits[:] = _filter_empty_chains(hits)
        log.debug("filter_empty_chains: kept %d / %d", len(hits), before)
    _dedup_thing_names(hits)

    # Drop DataShapes no surviving field references (pruning may have removed
    # the only Thing that used one).
    referenced = {f.datashape for h in hits for f in h.fields if f.datashape}
    datashapes = {name: cols for name, cols in datashapes.items() if name in referenced}
    return hits, datashapes


# ---------------------------------------------------------------------------
# YAML rendering (manual to keep field rules in compact flow style)
# ---------------------------------------------------------------------------

_NEEDS_QUOTE = re.compile(r"[^A-Za-z_][^A-Za-z0-9_.]*|^[0-9]")

def _yaml_key(source: str) -> str:
    """Quote a YAML mapping key only when necessary (colons, spaces, leading digits)."""
    if not source:
        return '""'
    if any(c in source for c in (":", " ", "#", "{", "}", "[", "]", ",", "&", "*", "!", "|", ">", "'", '"', "%", "@", "`")):
        return '"' + source.replace('"', '\\"') + '"'
    if source[0].isdigit():
        return '"' + source + '"'
    return source


def _render(hits: list[_ThingHit], source_endpoint: str,
            datashapes: dict[str, list[tuple[str, str]]] | None = None) -> str:
    datashapes = datashapes or {}
    n_struct = sum(1 for h in hits if h.mode == "struct")
    n_scalar = sum(1 for h in hits if h.mode == "scalar")
    lines = [
        "# Auto-generated by opcua_bridge.discover",
        f"# Source : {source_endpoint}",
        f"# Date   : {datetime.now().isoformat(timespec='seconds')}",
        f"# Things : {len(hits)}  (struct: {n_struct}, scalar: {n_scalar}), "
        f"DataShapes: {len(datashapes)}",
        "#",
        "# Review and edit before use:",
        "#   * assign scan_group: per Thing or per field (fast | normal | slow |",
        "#     audit | ...; defined in bridge.yaml's scan_groups block)",
        "#   * pick INTEGER vs LONG where Python int is ambiguous",
        "#   * trim fields you don't need",
        "#   * 'writable: true' is auto-emitted from OPC-UA UserAccessLevel;",
        "#     remove it on tags you don't want TWX to be able to write back",
        "#   * 'datashapes:' back INFOTABLE properties — both the platform",
        "#     DataShape (export_twx) and the runtime InfoTable use them",
        "",
        "defaults:",
        "  scan_group: normal",
        "  push_batch_ms: 250",
        "",
    ]
    if datashapes:
        lines.append("datashapes:")
        for ds_name, cols in datashapes.items():
            lines.append(f"  {_yaml_key(ds_name)}:")
            for col, twx_type in cols:
                lines.append(f"    {_yaml_key(col)}: {twx_type}")
        lines.append("")
    lines.append("things:")
    if not hits:
        lines.append("  []  # no matching nodes found under the requested root")
    for h in hits:
        lines.append(f'  - node:   "{h.node_id}"')
        lines.append(f'    thing:  "{h.thing}"')
        lines.append(f'    parent: "{h.parent}"')
        if h.mode != "struct":
            lines.append(f'    mode:   {h.mode}')
        if not h.fields:
            lines.append( "    fields: {}")
            continue
        lines.append( "    fields:")
        for f in h.fields:
            key = _yaml_key(f.source)
            attrs = [f"property: {f.property}", f"type: {f.type}"]
            if f.transform:
                attrs.append(f"transform: {f.transform}")
            if f.writable:
                attrs.append("writable: true")
            if f.datashape:
                attrs.append(f"datashape: {f.datashape}")
            lines.append(f"      {key}: {{ {', '.join(attrs)} }}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


# ---------------------------------------------------------------------------
# Async entry point
# ---------------------------------------------------------------------------

async def _run(cfg: DiscoverCfg) -> str:
    server_cfg = load_bridge_cfg(cfg.bridge).opcua
    client = Client(url=server_cfg.endpoint, timeout=10)
    await _apply_security(client, server_cfg)
    log.info("connecting to %s", server_cfg.endpoint)
    async with client:
        log.info("loading custom data type definitions")
        try:
            await client.load_data_type_definitions()
        except Exception as e:
            log.warning("load_data_type_definitions failed (%s) — "
                        "structs may decode as ExtensionObject", e)
        log.info("walking root=%s ns=%s depth<=%d structs=%s scalars=%s skip-server=%s",
                 cfg.root or "Objects", cfg.namespace, cfg.max_depth,
                 cfg.include_structs, cfg.include_scalars, cfg.skip_server)
        hits, datashapes = await _walk_all(client, cfg)

    log.info("found %d Thing(s), %d DataShape(s)", len(hits), len(datashapes))
    return _render(hits, server_cfg.endpoint, datashapes)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

DEFAULT_CONFIG = "opcua_bridge/config/discover.yaml"


def _parse(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="opcua_bridge.discover",
        description="Discover OPC-UA structs and scalars; emit a mapping.yaml skeleton. "
                    "All settings live in the discover.yaml file.",
    )
    p.add_argument("--config", default=DEFAULT_CONFIG,
                   help=f"Path to discover.yaml (default: {DEFAULT_CONFIG})")
    _LOG_CHOICES = ["DEBUG", "INFO", "WARNING", "ERROR"]
    p.add_argument("--log-level", default=None, choices=_LOG_CHOICES,
                   help="Override discover.yaml's logging.bridge")
    p.add_argument("--asyncua-log-level", default=None, choices=_LOG_CHOICES,
                   help="Override discover.yaml's logging.asyncua")
    p.add_argument("--file-log-level", default=None, choices=_LOG_CHOICES,
                   help="Override discover.yaml's logging.file")
    return p.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = _parse(argv if argv is not None else sys.argv[1:])
    cfg = load_discover_cfg(args.config)

    # CLI flags override discover.yaml's logging block.
    log_bridge  = args.log_level         or cfg.logging.bridge
    log_asyncua = args.asyncua_log_level or cfg.logging.asyncua
    log_file    = args.file_log_level    or cfg.logging.file

    logging.basicConfig(
        level=getattr(logging, log_bridge),
        format="%(asctime)s %(levelname)-7s %(name)s | %(message)s",
        stream=sys.stderr,                      # keep stdout clean for YAML
    )
    logging.getLogger("asyncua").setLevel(getattr(logging, log_asyncua))

    opcua_log_path = setup_opcua_file_logging(
        level=getattr(logging, log_file),
        asyncua_level=getattr(logging, log_asyncua),
    )
    if opcua_log_path:
        log.info("OPC-UA traffic logged to %s (discover=%s, asyncua=%s)",
                 opcua_log_path, log_file, log_asyncua)

    log.info("loaded discover config from %s", args.config)

    if cfg.output and Path(cfg.output).exists() and not cfg.overwrite:
        print(f"refusing to overwrite {cfg.output} — set 'overwrite: true' in {args.config}",
              file=sys.stderr)
        return 2

    try:
        yaml_text = asyncio.run(_run(cfg))
    except KeyboardInterrupt:
        return 130

    if cfg.output:
        Path(cfg.output).write_text(yaml_text, encoding="utf-8")
        print(f"wrote {cfg.output}", file=sys.stderr)
    else:
        sys.stdout.write(yaml_text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
