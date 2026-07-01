"""
Generate a ThingWorx 10 importable XML from `mapping.yaml`.

Usage:
  python -m opcua_bridge.export_twx
  python -m opcua_bridge.export_twx --config path/to/export_twx.yaml

Input  : opcua_bridge/config/mapping.yaml  (Things + properties)
Output : opcua_bridge/out/twx_things.xml   (importable in Composer)

Each rule in mapping.yaml becomes one <Thing> with template `RemoteThing` (by
default), and each field becomes a <PropertyDefinition> with the BaseType
declared in the mapping.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path
from typing import Optional
from datetime import datetime
from xml.dom import minidom
from xml.etree import ElementTree as ET


# TWX 9.7 b47 schema metadata applied to the <Entities> root element.
# If you import on a different TWX version and the importer rejects the
# document, adjust these to match your platform's own export.
_TWX_ENTITIES_ATTRS: dict[str, str] = {
    "build":                          "b47",
    "majorVersion":                   "9",
    "minorVersion":                   "7",
    "modelPersistenceProviderPackage": "PostgresPersistenceProviderPackage",
    "revision":                       "0",
    "schemaVersion":                  "1171",
    "universal":                      "",
}


def _now_twx_iso() -> str:
    """ISO-8601 with milliseconds and timezone, matching TWX export format."""
    return datetime.now().astimezone().isoformat(timespec="milliseconds")

from opcua_bridge.config import (
    DataShapeDef,
    ExportPropertyAspects,
    ExportTwxCfg,
    FieldRule,
    ThingRule,
    load_export_twx_cfg,
    load_mapping_cfg,
)
from opcua_bridge.mapping import resolve_base_type

log = logging.getLogger("opcua_bridge.export_twx")

DEFAULT_CONFIG = "opcua_bridge/config/export_twx.yaml"


# ---------------------------------------------------------------------------
# XML element builders
# ---------------------------------------------------------------------------

def _bool(v: bool) -> str:
    return "true" if v else "false"


# Numeric base types where dataChangeThreshold is meaningful.
_NUMERIC_BASE_TYPES = {"NUMBER", "INTEGER", "LONG"}


def _build_property(field: FieldRule,
                    ordinal: int,
                    aspects: ExportPropertyAspects) -> ET.Element:
    """
    PropertyDefinition matching TWX 9.7 Composer export. Attributes set in
    alphabetical order so they round-trip cleanly with TWX's own export.
    Crucially:
      * aspect.isRemote="true"     marks the property as remote-bound
      * isLocalOnly="false"        required by the TWX 9.7 deserializer
    """
    base_type_name = resolve_base_type(field.type).name        # e.g. "NUMBER"
    el = ET.Element("PropertyDefinition")
    el.set("aspect.cacheTime",       "0.0")
    el.set("aspect.dataChangeType",  aspects.dataChangeType)
    if base_type_name in _NUMERIC_BASE_TYPES:
        el.set("aspect.dataChangeThreshold", f"{float(aspects.dataChangeThreshold):.1f}")
    el.set("aspect.isLogged",     _bool(aspects.isLogged))
    el.set("aspect.isPersistent", _bool(aspects.isPersistent))
    el.set("aspect.isReadOnly",   _bool(aspects.isReadOnly))
    el.set("aspect.isRemote",     "true")
    if base_type_name == "INFOTABLE" and field.datashape:
        el.set("aspect.dataShape", field.datashape)
    el.set("baseType",    base_type_name)
    el.set("category",    "")
    el.set("description", "")
    el.set("isLocalOnly", "false")
    el.set("name",        field.property)
    el.set("ordinal",     str(ordinal))
    if str(aspects.defaultValue) != "":
        el.set("aspect.defaultValue", str(aspects.defaultValue))
    return el


def _build_remote_property_binding(field: FieldRule,
                                   aspects: ExportPropertyAspects) -> ET.Element:
    """
    One <RemotePropertyBinding> per field. The TWX-side property's value
    flows from the edge (the bridge), keyed by `sourceName`. We use the
    same name on both sides since the bridge pushes via that property name.

    The correct attribute name is `aspect.startType`, NOT `aspects` —
    TWX 9.7 rejects an `aspects` attribute (no error message, just an
    ArrayIndexOutOfBoundsException during deserialization).
    """
    el = ET.Element("RemotePropertyBinding")
    el.set("aspect.startType", "useDefaultValue")
    el.set("foldType",         "NONE")
    el.set("name",             field.property)
    el.set("pushThreshold",    f"{float(aspects.dataChangeThreshold):.1f}")
    el.set("pushType",         aspects.dataChangeType)
    el.set("sourceName",       field.property)
    el.set("timeout",          "0")
    return el


def _build_thing(rule: ThingRule, cfg: ExportTwxCfg) -> ET.Element:
    """
    Build a <Thing> matching the TWX 9.7 Composer export schema. Element
    order matters — the TWX deserializer reads children into a fixed-shape
    array. Attributes set alphabetically; children in the order TWX writes
    them when it exports a Thing.
    """
    description = cfg.defaults.description_template.format(
        node=rule.node, thing=rule.thing
    )

    thing = ET.Element("Thing")
    # ---- Attributes (alphabetical, matches Composer's export order) ----
    thing.set("description",          description)
    thing.set("documentationContent", "")
    thing.set("enabled",              "true")
    thing.set("homeMashup",           "")
    thing.set("identifier",           "")
    thing.set("inheritedValueStream", "")
    thing.set("lastModifiedDate",     _now_twx_iso())
    thing.set("name",                 rule.thing)
    thing.set("projectName",          cfg.project or "")
    thing.set("published",            "false")
    thing.set("tags",                 ",".join(cfg.tags))
    thing.set("thingTemplate",        cfg.defaults.template)
    thing.set("valueStream",          "")

    # ---- Children (order matters!) ----
    owner = ET.SubElement(thing, "Owner")
    owner.set("name", "Administrator")
    owner.set("type", "User")
    ET.SubElement(thing, "avatar")

    dtp = ET.SubElement(thing, "DesignTimePermissions")
    for action in ("Create", "Read", "Update", "Delete", "Metadata"):
        ET.SubElement(dtp, action)
    ET.SubElement(thing, "RunTimePermissions")
    visibility = ET.SubElement(thing, "VisibilityPermissions")
    ET.SubElement(visibility, "Visibility")

    ET.SubElement(thing, "ConfigurationTableDefinitions")
    ET.SubElement(thing, "ConfigurationTables")

    # ThingShape — properties / services / events / subscriptions live here
    shape = ET.SubElement(thing, "ThingShape")
    props = ET.SubElement(shape, "PropertyDefinitions")
    for i, f in enumerate(rule.fields):
        props.append(_build_property(f, i, cfg.defaults.property_aspects))
    ET.SubElement(shape, "ServiceDefinitions")
    ET.SubElement(shape, "EventDefinitions")
    ET.SubElement(shape, "ServiceMappings")
    ET.SubElement(shape, "ServiceImplementations")
    ET.SubElement(shape, "Subscriptions")          # MUST be inside ThingShape

    # Bindings (Property → RemoteProperty → RemoteService → RemoteEvent)
    ET.SubElement(thing, "PropertyBindings")
    rpbs = ET.SubElement(thing, "RemotePropertyBindings")
    for f in rule.fields:
        rpbs.append(_build_remote_property_binding(f, cfg.defaults.property_aspects))
    ET.SubElement(thing, "RemoteServiceBindings")
    ET.SubElement(thing, "RemoteEventBindings")

    ET.SubElement(thing, "ImplementedShapes")
    ET.SubElement(thing, "ThingProperties")

    return thing


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def _wrap(thing_elements: list[ET.Element] | None = None,
          network_element: ET.Element | None = None,
          project_element: ET.Element | None = None,
          datashape_elements: list[ET.Element] | None = None) -> str:
    """
    Wrap entity elements inside the standard <Entities>...</Entities> root,
    with TWX 9.7 schema metadata and standalone="no" in the XML declaration.
    """
    root = ET.Element("Entities")
    for k, v in _TWX_ENTITIES_ATTRS.items():
        root.set(k, v)

    if project_element is not None:
        projects = ET.SubElement(root, "Projects")
        projects.append(project_element)
    if datashape_elements:
        ds_el = ET.SubElement(root, "DataShapes")
        for d in datashape_elements:
            ds_el.append(d)
    if thing_elements:
        things_el = ET.SubElement(root, "Things")
        for t in thing_elements:
            things_el.append(t)
    if network_element is not None:
        networks_el = ET.SubElement(root, "Networks")
        networks_el.append(network_element)

    raw = ET.tostring(root, encoding="utf-8")
    out = minidom.parseString(raw).toprettyxml(indent="  ", encoding="UTF-8").decode("utf-8")
    return out.replace(
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<?xml version="1.0" encoding="UTF-8" standalone="no"?>',
        1,
    )


def _build_network(cfg: ExportTwxCfg, rules) -> ET.Element | None:
    """
    Build a <Network> element matching the TWX 9.7+ schema. Returns None
    when cfg.network is empty.

    Each parent->child edge becomes:
        <Connection connectionType="Contains" from="PARENT" to="CHILD"/>
    Each root is recorded as:
        <Connection connectionType="Contains" from=""        to="ROOT"/>
    Without `connectionType="Contains"` the import is silently rejected,
    even though the per-Thing import looks fine.
    """
    if not cfg.network:
        return None

    by_name = {r.thing for r in rules}

    network = ET.Element("Network")
    network.set("name",                 cfg.network)
    network.set("description",          cfg.network_description)
    network.set("documentationContent", "")
    network.set("homeMashup",           "")
    network.set("projectName",          cfg.project or "")
    network.set("tags",                 ",".join(cfg.tags))

    # TWX requires these structural blocks even when empty.
    dtp = ET.SubElement(network, "DesignTimePermissions")
    for action in ("Create", "Read", "Update", "Delete", "Metadata"):
        ET.SubElement(dtp, action)
    ET.SubElement(network, "RunTimePermissions")
    visibility = ET.SubElement(network, "VisibilityPermissions")
    ET.SubElement(visibility, "Visibility")
    ET.SubElement(network, "ConfigurationTableDefinitions")
    ET.SubElement(network, "ConfigurationTables")

    conns = ET.SubElement(network, "Connections")
    n_edges = 0
    n_roots = 0
    for r in rules:
        if r.thing not in by_name:
            continue
        if not r.parent:
            edge = ET.SubElement(conns, "Connection")
            edge.set("connectionType", "Contains")
            edge.set("from", "")
            edge.set("to",   r.thing)
            n_roots += 1
            continue
        if r.parent not in by_name:
            log.warning("Network: %r references unknown parent %r — skipping edge",
                        r.thing, r.parent)
            continue
        edge = ET.SubElement(conns, "Connection")
        edge.set("connectionType", "Contains")
        edge.set("from", r.parent)
        edge.set("to",   r.thing)
        n_edges += 1

    log.info("network %r: %d root(s), %d edge(s)", cfg.network, n_roots, n_edges)
    return network


def _build_project(cfg: ExportTwxCfg) -> ET.Element | None:
    """Build a TWX 9.7-compatible <Project> entity matching Composer's own export."""
    if not cfg.project:
        return None
    proj = ET.Element("Project")
    # Attributes (alphabetical to match Composer's export ordering)
    proj.set("artifactId",                 "")
    proj.set("aspect.projectType",         "Component")
    proj.set("dependsOn",                  '{"extensions":"","projects":""}')
    proj.set("description",                "Auto-generated by opcua_bridge.export_twx")
    proj.set("documentationContent",       "")
    proj.set("groupId",                    "")
    proj.set("homeMashup",                 "")
    proj.set("lastModifiedDate",           _now_twx_iso())
    proj.set("minPlatformVersion",         "")
    proj.set("name",                       cfg.project)
    proj.set("packageVersion",             "1.0.0")
    proj.set("projectName",                cfg.project)
    proj.set("publishResult",              "")
    proj.set("state",                      "DRAFT")
    proj.set("tags",                       "")

    owner = ET.SubElement(proj, "Owner")
    owner.set("name", "Administrator")
    owner.set("type", "User")
    ET.SubElement(proj, "avatar")

    dtp = ET.SubElement(proj, "DesignTimePermissions")
    for action in ("Create", "Read", "Update", "Delete", "Metadata"):
        ET.SubElement(dtp, action)
    ET.SubElement(proj, "RunTimePermissions")
    visibility = ET.SubElement(proj, "VisibilityPermissions")
    ET.SubElement(visibility, "Visibility")
    ET.SubElement(proj, "ConfigurationTableDefinitions")
    ET.SubElement(proj, "ConfigurationTables")
    return proj


def build_project_xml(cfg: ExportTwxCfg) -> str | None:
    """Standalone Project XML, imported BEFORE the Things so projectName attaches."""
    proj = _build_project(cfg)
    if proj is None:
        return None
    return _wrap(project_element=proj)


def _build_datashape(ds_def: "DataShapeDef", cfg: ExportTwxCfg) -> ET.Element:
    """Build a <DataShape> entity matching the TWX 9.7 Composer export schema.

    Backs the INFOTABLE properties that reference it via ``aspect.dataShape``.
    Element order mirrors the Thing/Project entities (the deserializer reads
    children into a fixed-shape array).
    """
    ds = ET.Element("DataShape")
    ds.set("description",          f"Auto-generated by opcua_bridge for OPC-UA struct {ds_def.name}")
    ds.set("documentationContent", "")
    ds.set("homeMashup",           "")
    ds.set("lastModifiedDate",     _now_twx_iso())
    ds.set("name",                 ds_def.name)
    ds.set("projectName",          cfg.project or "")
    ds.set("tags",                 ",".join(cfg.tags))

    owner = ET.SubElement(ds, "Owner")
    owner.set("name", "Administrator")
    owner.set("type", "User")
    ET.SubElement(ds, "avatar")
    dtp = ET.SubElement(ds, "DesignTimePermissions")
    for action in ("Create", "Read", "Update", "Delete", "Metadata"):
        ET.SubElement(dtp, action)
    ET.SubElement(ds, "RunTimePermissions")
    visibility = ET.SubElement(ds, "VisibilityPermissions")
    ET.SubElement(visibility, "Visibility")
    ET.SubElement(ds, "ConfigurationTableDefinitions")
    ET.SubElement(ds, "ConfigurationTables")

    fields = ET.SubElement(ds, "FieldDefinitions")
    for i, (col, twx_type) in enumerate(ds_def.fields):
        fd = ET.SubElement(fields, "FieldDefinition")
        fd.set("aspect.isPrimaryKey", "false")
        fd.set("baseType",    resolve_base_type(twx_type).name)
        fd.set("description", "")
        fd.set("name",        col)
        fd.set("ordinal",     str(i))
    return ds


def build_datashapes_xml(cfg: ExportTwxCfg) -> str | None:
    """Standalone DataShapes XML, imported BEFORE the Things so the INFOTABLE
    properties' ``aspect.dataShape`` references resolve. Returns None when the
    mapping declares no DataShapes."""
    mapping = load_mapping_cfg(cfg.mapping)
    if not mapping.datashapes:
        return None
    elements = [_build_datashape(ds, cfg) for ds in mapping.datashapes.values()]
    return _wrap(datashape_elements=elements)


def _dedup_rules(rules):
    """Yield rules in declaration order, skipping duplicate Thing names."""
    seen: set[str] = set()
    for r in rules:
        if r.thing in seen:
            log.warning("duplicate Thing name in mapping: %r — skipping", r.thing)
            continue
        seen.add(r.thing)
        yield r


def build_xml(cfg: ExportTwxCfg) -> tuple[str, int]:
    """Build the Things bundle (no Network — see build_network_xml())."""
    mapping = load_mapping_cfg(cfg.mapping)
    rules = list(_dedup_rules(mapping.things))
    elements = [_build_thing(r, cfg) for r in rules]
    return _wrap(elements, None), len(elements)


def build_xml_per_thing(cfg: ExportTwxCfg) -> list[tuple[str, str]]:
    """
    Build one XML document per Thing.
    The Network XML is written separately (see build_network_xml).
    Returns [(filename, xml_text)].
    """
    mapping = load_mapping_cfg(cfg.mapping)
    rules = list(_dedup_rules(mapping.things))
    return [(f"{r.thing}.xml", _wrap([_build_thing(r, cfg)])) for r in rules]


def build_network_xml(cfg: ExportTwxCfg) -> str | None:
    """
    Build a standalone Network XML. Returns None when cfg.network is empty.
    Imported in a SECOND step so the Things from build_xml*() exist before
    the Network's connections are resolved.
    """
    if not cfg.network:
        return None
    mapping = load_mapping_cfg(cfg.mapping)
    rules = list(_dedup_rules(mapping.things))
    network_el = _build_network(cfg, rules)
    if network_el is None:
        return None
    return _wrap([], network_el)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _parse(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="opcua_bridge.export_twx",
        description="Generate a ThingWorx 10 import XML from mapping.yaml",
    )
    p.add_argument("--config", default=DEFAULT_CONFIG,
                   help=f"Path to export_twx.yaml (default: {DEFAULT_CONFIG})")
    p.add_argument("--log-level", default="INFO",
                   choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    return p.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = _parse(argv if argv is not None else sys.argv[1:])
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)-7s %(name)s | %(message)s",
        stream=sys.stderr,
    )

    cfg = load_export_twx_cfg(args.config)
    target = cfg.output_dir or cfg.output
    log.info("mapping=%s -> %s template=%s project=%r",
             cfg.mapping, target, cfg.defaults.template, cfg.project)

    if cfg.output_dir:
        files = build_xml_per_thing(cfg)
        out_dir = Path(cfg.output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        for fname, xml_text in files:
            (out_dir / fname).write_text(xml_text, encoding="utf-8")
        log.info("wrote %d Thing file(s) to %s/", len(files), out_dir)
        network_target_dir = out_dir.parent          # sibling of things folder
    else:
        xml_text, n = build_xml(cfg)
        out = Path(cfg.output)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(xml_text, encoding="utf-8")
        log.info("wrote %d Thing(s) to %s", n, cfg.output)
        network_target_dir = out.parent

    # ---- Project XML (imported FIRST so projectName attaches to Things) ----
    project_xml = build_project_xml(cfg)
    if project_xml:
        proj_path = network_target_dir / "_project.xml"
        proj_path.parent.mkdir(parents=True, exist_ok=True)
        proj_path.write_text(project_xml, encoding="utf-8")
        log.info("wrote project XML to %s (import BEFORE Things)", proj_path)

    # ---- DataShapes XML (imported BEFORE Things so INFOTABLE properties'
    # aspect.dataShape references resolve) ----
    datashapes_xml = build_datashapes_xml(cfg)
    if datashapes_xml:
        ds_path = network_target_dir / "_datashapes.xml"
        ds_path.parent.mkdir(parents=True, exist_ok=True)
        ds_path.write_text(datashapes_xml, encoding="utf-8")
        log.info("wrote DataShapes XML to %s (import BEFORE Things)", ds_path)

    # ---- Network XML always goes to a SEPARATE file ----
    # so the user can import Things first, then the Network second.
    network_xml = build_network_xml(cfg)
    if network_xml:
        net_path = network_target_dir / "_network.xml"
        net_path.parent.mkdir(parents=True, exist_ok=True)
        net_path.write_text(network_xml, encoding="utf-8")
        log.info("wrote network XML to %s (import AFTER Things)", net_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
