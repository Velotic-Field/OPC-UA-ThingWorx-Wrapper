"""
ThingWorx side: a worker thread that drains Snapshots from the queue,
batches them within a debounce window, and pushes through the wrapper.

One Thing per OPC-UA struct. Properties are registered once at startup so
the SDK knows their BaseType (the platform Thing must already exist with
those properties — base RemoteThing template).
"""

from __future__ import annotations

import asyncio
import logging
import queue
import threading
import time
from typing import Any

from thingworx import BaseType, MsgCode, Thing, ThingWorxClient, ThingWorxError

from opcua_bridge.config import MappingCfg
from opcua_bridge.mapping import apply, rebuild_value, resolve_base_type
from opcua_bridge.reader import BridgeContext, Snapshot

log = logging.getLogger(__name__)

WRITE_TIMEOUT_S = 5.0


def _make_opcua_write_handler(ctx: BridgeContext, thing_name: str, prop_name: str):
    """Build a property handler that forwards TWX writes to OPC-UA.

    The SDK fires this on its tasker thread; asyncua nodes only work on the
    reader's asyncio loop, so we cross threads via run_coroutine_threadsafe.
    """
    def handle(_entity: str, _prop: str, value: Any, is_write: bool) -> int:
        if not is_write:
            return int(MsgCode.SUCCESS)
        loop = ctx.loop
        node = ctx.get_node(thing_name, prop_name)
        if loop is None or node is None:
            log.warning("write %s.%s rejected: bridge not yet ready "
                        "(loop=%s, node=%s)",
                        thing_name, prop_name,
                        loop is not None, node is not None)
            return int(MsgCode.INVALID_REQUEST)
        try:
            fut = asyncio.run_coroutine_threadsafe(
                node.write_value(value), loop)
            fut.result(timeout=WRITE_TIMEOUT_S)
            log.info("write %s.%s = %r", thing_name, prop_name, value)
            return int(MsgCode.SUCCESS)
        except Exception as e:
            log.error("write %s.%s failed: %s", thing_name, prop_name, e)
            return int(MsgCode.INVALID_REQUEST)
    return handle


def _build_things(client: ThingWorxClient,
                  mapping_cfg: MappingCfg,
                  ctx: BridgeContext | None = None) -> dict[str, Thing]:
    """Create a Thing per mapping rule and register its properties locally."""
    things: dict[str, Thing] = {}
    for rule in mapping_cfg.things:
        if rule.thing in things:
            log.warning("duplicate Thing in mapping: %s — keeping first", rule.thing)
            continue
        if not rule.fields:
            # Anchor Thing (tree-only, no scalars / no struct fields). The
            # platform Thing exists for the Network hierarchy only; nothing
            # to bind or push at runtime.
            log.debug("skipping anchor Thing %s (no fields)", rule.thing)
            continue
        t = Thing(client, rule.thing)
        for f in rule.fields:
            try:
                base_type = resolve_base_type(f.type)
            except ValueError as e:
                log.error("schema %s.%s: %s", rule.thing, f.property, e)
                continue
            handler = None
            if f.writable and ctx is not None and rule.mode == "scalar":
                handler = _make_opcua_write_handler(ctx, rule.thing, f.property)
            elif f.writable and rule.mode != "scalar":
                log.warning("writable=true ignored for %s.%s: only scalar-mode "
                            "rules support write-back", rule.thing, f.property)
            try:
                t.register_property(f.property, base_type,
                                    push_type="ALWAYS", handler=handler)
            except ThingWorxError as e:
                log.error("register_property %s.%s failed: %s",
                          rule.thing, f.property, e)
        try:
            t.bind()
        except ThingWorxError as e:
            # Bind metadata push may complain on RemoteThing if a property is
            # missing on the platform; we keep going so other Things still work.
            log.warning("bind('%s') warning: %s", rule.thing, e)
        things[rule.thing] = t
    return things


def _drain(sink: queue.Queue,
           debounce_ms: int,
           stop_event: threading.Event,
           idle_poll_s: float = 0.5,
           max_idle_s: float | None = None) -> dict[str, list[Snapshot]]:
    """
    Wait for the first item (with a periodic timeout so stop_event stays
    responsive on Windows where Ctrl+C doesn't interrupt blocking gets).
    Once we have one, drain whatever else arrives within the debounce window.

    If ``max_idle_s`` is set and no item arrives within that window, return an
    empty dict so the caller can run periodic work (e.g. value re-push) even
    when every mapped tag is constant and the queue stays empty.

    Per Thing we keep:
      * struct snapshots (no .fields)  -> only the latest is kept
      * scalar snapshots (with .fields) -> all are kept and applied in order
    """
    pending: dict[str, list[Snapshot]] = {}

    def _add(snap: Snapshot) -> None:
        bucket = pending.setdefault(snap.rule.thing, [])
        if snap.fields is None:                       # struct: replace
            bucket.clear()
            bucket.append(snap)
        else:                                         # scalar: append
            bucket.append(snap)

    # Wait for the first item, polling stop_event periodically.
    waited = 0.0
    while not stop_event.is_set():
        try:
            _add(sink.get(timeout=idle_poll_s))
            break
        except queue.Empty:
            waited += idle_poll_s
            if max_idle_s is not None and waited >= max_idle_s:
                return pending                        # empty -> idle tick
            continue
    if stop_event.is_set():
        return pending

    deadline = time.monotonic() + debounce_ms / 1000.0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            _add(sink.get(timeout=remaining))
        except queue.Empty:
            break
    return pending


def push_loop(client: ThingWorxClient,
              mapping_cfg: MappingCfg,
              sink: queue.Queue,
              stop_event: threading.Event,
              ctx: BridgeContext | None = None) -> None:
    things = _build_things(client, mapping_cfg, ctx)
    debounce_ms = mapping_cfg.defaults.push_batch_ms
    republish_s = mapping_cfg.defaults.republish_interval_s

    # Latest value per (thing, prop). OPC-UA delivers a constant tag (e.g. a
    # setpoint) only once, so we re-assert these on a timer to survive a
    # RemoteThing resync that drops the one-shot initial push. We cache
    # (base_type, value, rebuild): scalars reuse `value`, while INFOTABLE
    # values must be rebuilt each push (the SDK zero-copies/consumes them).
    last_values: dict[str, dict[str, tuple[Any, Any, Any]]] = {}
    next_republish = time.monotonic() + republish_s if republish_s else None

    while not stop_event.is_set():
        try:
            batch = _drain(sink, debounce_ms, stop_event, max_idle_s=1.0)
        except Exception:
            log.exception("drain failed")
            continue

        for thing_name, snaps in batch.items():
            t = things.get(thing_name)
            if t is None:
                log.warning("no Thing for %s — skipping", thing_name)
                continue
            cache = last_values.setdefault(thing_name, {})
            n_props = 0
            for snap in snaps:
                for _, prop, base_type, value, rebuild in apply(
                        snap.rule, snap.value, snap.fields, mapping_cfg.datashapes):
                    try:
                        t.set_subscribed_property(prop, value, base_type=base_type)
                        # Don't keep a consumed InfoTable husk; cache rebuild info.
                        cache[prop] = (base_type, None if rebuild else value, rebuild)
                        n_props += 1
                    except Exception as e:
                        log.error("set %s.%s failed: %s", thing_name, prop, e)
            if n_props:
                try:
                    t.push_subscribed_properties()
                    log.debug("pushed %s (%d updates)", thing_name, n_props)
                except Exception as e:
                    log.error("push %s failed: %s", thing_name, e)

        # Periodic re-assert of the last known value of every property, so
        # constant tags always populate even after a platform resync.
        if next_republish is not None and time.monotonic() >= next_republish:
            _republish(things, last_values)
            next_republish = time.monotonic() + republish_s


def _republish(things: dict[str, Thing],
               last_values: dict[str, dict[str, tuple[Any, Any, Any]]]) -> None:
    """Re-push the latest cached value of every property to the platform."""
    for thing_name, cache in last_values.items():
        t = things.get(thing_name)
        if t is None or not cache:
            continue
        n = 0
        for prop, (base_type, value, rebuild) in cache.items():
            try:
                fresh = rebuild_value(base_type, value, rebuild)
                t.set_subscribed_property(prop, fresh, base_type=base_type)
                n += 1
            except Exception as e:
                log.error("re-assert %s.%s failed: %s", thing_name, prop, e)
        if n:
            try:
                t.push_subscribed_properties()
                log.debug("re-pushed %s (%d properties)", thing_name, n)
            except Exception as e:
                log.error("re-push %s failed: %s", thing_name, e)
