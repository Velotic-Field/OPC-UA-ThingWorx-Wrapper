"""
asyncua side: connect, decode custom struct types, and emit JSON-safe
snapshots into a thread-safe queue.

A "snapshot" is one fully-decoded struct value at a point in time, tagged
with its mapping rule. The push worker drains the queue and pushes to TWX.
"""

from __future__ import annotations

import asyncio
import logging
import queue
import threading
from dataclasses import dataclass, field
from typing import Any

from asyncua import Client, ua

from opcua_bridge.config import (
    FieldRule, MappingCfg, ScanGroupCfg, ServerCfg, ThingRule,
    builtin_scan_groups,
)
from opcua_bridge.encoder import encode

log = logging.getLogger(__name__)


@dataclass
class Snapshot:
    rule: ThingRule
    value: Any                                  # encoded dict (JSON-safe)
    fields: list[FieldRule] | None = None       # scalar mode: only these fields changed


@dataclass
class BridgeContext:
    """Shared state between the reader thread and the pusher thread.

    The reader publishes the asyncio loop and the resolved ``(thing, prop)
    -> asyncua Node`` map here so the pusher's TWX-side write handlers can
    dispatch ``node.write_value(...)`` back across the thread boundary via
    ``asyncio.run_coroutine_threadsafe``.
    """
    loop: asyncio.AbstractEventLoop | None = None
    _nodes: dict[tuple[str, str], Any] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def set_node(self, thing: str, prop: str, node: Any) -> None:
        with self._lock:
            self._nodes[(thing, prop)] = node

    def get_node(self, thing: str, prop: str) -> Any:
        with self._lock:
            return self._nodes.get((thing, prop))

    def clear(self) -> None:
        with self._lock:
            self._nodes.clear()


# ---------------------------------------------------------------------------
# Security / auth helpers
# ---------------------------------------------------------------------------

async def _apply_security(client: Client, cfg: ServerCfg) -> None:
    sec = cfg.security
    if sec.policy and sec.policy != "None":
        if not (sec.client_cert and sec.client_key):
            raise ValueError("security.policy != None requires client_cert and client_key")
        await client.set_security_string(
            f"{sec.policy},{sec.mode},{sec.client_cert},{sec.client_key}"
        )

    if cfg.auth.mode == "username":
        client.set_user(cfg.auth.username or "")
        client.set_password(cfg.auth.password or "")
    # 'certificate' uses the same client cert configured above; nothing extra.

    client.application_uri = cfg.application_uri
    client.session_timeout = cfg.session.timeout_ms


# ---------------------------------------------------------------------------
# Subscription handler
# ---------------------------------------------------------------------------

class _SharedSubHandler:
    """One handler per shared subscription. Routes data change notifications
    to the correct (rule, field) by NodeId so we can pack many rules onto a
    single OPC-UA subscription instead of one-subscription-per-rule.

    Servers commonly cap the total number of subscriptions per session
    (BadTooManySubscriptions). Sharing keeps us at one subscription per
    distinct ``publishing_interval_ms`` value across the whole mapping.
    """

    def __init__(self, sink: queue.Queue):
        self._sink = sink
        self._scalars: dict[str, tuple[ThingRule, FieldRule]] = {}
        self._structs: dict[str, ThingRule] = {}

    def register_scalar(self, nodeid_str: str, rule: ThingRule, field: FieldRule) -> None:
        self._scalars[nodeid_str] = (rule, field)

    def register_struct(self, nodeid_str: str, rule: ThingRule) -> None:
        self._structs[nodeid_str] = rule

    def datachange_notification(self, node, val, data):
        try:
            key = node.nodeid.to_string()
            scalar = self._scalars.get(key)
            if scalar is not None:
                rule, f = scalar
                self._sink.put_nowait(
                    Snapshot(rule, {f.source: encode(val)}, fields=[f]))
                return
            struct_rule = self._structs.get(key)
            if struct_rule is not None:
                self._sink.put_nowait(Snapshot(struct_rule, encode(val)))
        except Exception:
            log.exception("encode failed for %s", node)


# ---------------------------------------------------------------------------
# Poll loop
# ---------------------------------------------------------------------------

async def _poll_one(client: Client, rule: ThingRule, sink: queue.Queue,
                    interval_s: float) -> None:
    node = client.get_node(rule.node)
    while True:
        try:
            val = await node.read_value()
            sink.put_nowait(Snapshot(rule, encode(val)))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("poll failed for %s", rule.node)
        await asyncio.sleep(interval_s)


# ---------------------------------------------------------------------------
# Scalar mode: parent Object node + child Variables (one per field)
# ---------------------------------------------------------------------------

async def _resolve_browse_path(parent, source: str, parent_ns: int):
    """Walk a dotted BrowseName path from ``parent`` to the target Node.

    ``source`` may be a single BrowseName (``FillLevelSetPoint``) or a dotted
    path (``Heat.InputArguments``) when the target is nested under a Method or
    sub-Object. asyncua's ``get_child`` defaults each segment to namespace 0
    when it has no ``ns:`` prefix, but most servers (UnifiedAutomation's
    UADemo / UA-CPP) put BrowseNames in the parent's namespace — yet standard
    children like ``InputArguments`` stay in namespace 0. We therefore resolve
    one segment at a time, trying the literal name first and then the
    parent-namespace-prefixed form, so mixed-namespace paths still resolve.

    Returns the resolved Node, or ``None`` if any segment is missing.
    """
    node = parent
    for seg in source.split("."):
        seg_name = seg.split("[", 1)[0]
        candidates = [seg]
        if ":" not in seg_name and parent_ns != 0:
            candidates.append(f"{parent_ns}:{seg}")
        nxt = None
        last_err: Exception | None = None
        for cand in candidates:
            try:
                nxt = await node.get_child([cand])
                break
            except Exception as e:
                last_err = e
        if nxt is None:
            raise last_err or ValueError(f"segment {seg!r} not found")
        node = nxt
    return node


async def _resolve_scalar_children(client: Client, rule: ThingRule):
    """Resolve each field source to a child Node under rule.node.

    See ``_resolve_browse_path`` for the per-segment namespace fallback that
    lets both ``FillLevelSetPoint`` and ``Heat.InputArguments`` resolve.
    """
    parent = client.get_node(rule.node)
    parent_ns = parent.nodeid.NamespaceIndex
    resolved: list[tuple[FieldRule, Any]] = []
    for f in rule.fields:
        try:
            child = await _resolve_browse_path(parent, f.source, parent_ns)
        except Exception as e:
            log.warning("scalar: %s child '%s' not found (%s)",
                        rule.node, f.source, e)
            continue
        resolved.append((f, child))
    return resolved


async def _poll_scalar(rule: ThingRule,
                       sink: queue.Queue,
                       children: list[tuple[FieldRule, Any]],
                       interval_s: float) -> None:
    if not children:
        return
    while True:
        for f, ch in children:
            try:
                val = await ch.read_value()
                sink.put_nowait(Snapshot(rule, {f.source: encode(val)}, fields=[f]))
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("scalar poll %s.%s failed", rule.node, f.source)
        await asyncio.sleep(interval_s)


# ---------------------------------------------------------------------------
# Top-level run
# ---------------------------------------------------------------------------

def _resolve_scan_group(rule: ThingRule,
                        defaults_scan_group: str,
                        scan_groups: dict[str, ScanGroupCfg],
                        field: FieldRule | None = None) -> ScanGroupCfg:
    """Field overrides Rule overrides Defaults.

    The named group must exist in ``scan_groups`` (loaded from bridge.yaml);
    if not, the bridge falls back to the defaults scan group, and if that's
    also missing or invalid the built-in ``normal`` group is used.
    """
    sg_name = (
        (field.scan_group if field is not None else None)
        or rule.scan_group
        or defaults_scan_group
    )
    if sg_name in scan_groups:
        return scan_groups[sg_name]
    log.warning("unknown scan_group %r on %s.%s — using built-in 'normal'",
                sg_name, rule.thing,
                field.property if field is not None else "*")
    return ScanGroupCfg(mode="subscription", publishing_interval_ms=1000)


def _bucket_key(sg: ScanGroupCfg) -> tuple[str, float]:
    """Group items that can share the same subscription / poll task."""
    if sg.mode == "subscription":
        return ("subscription", float(sg.publishing_interval_ms))
    return ("poll", float(sg.poll_interval_s))


async def run(server_cfg: ServerCfg,
              mapping_cfg: MappingCfg,
              sink: queue.Queue,
              stop_event: asyncio.Event,
              ctx: BridgeContext | None = None,
              scan_groups: dict[str, ScanGroupCfg] | None = None) -> None:
    """
    Connect, install subscriptions / poll tasks, and block until stop_event is set.
    Reconnects with exponential backoff from server_cfg.session.reconnect_backoff_s.

    If ``ctx`` is supplied, the running asyncio loop and resolved scalar Nodes
    are published there so the pusher can dispatch TWX-initiated writes back
    to OPC-UA via ``asyncio.run_coroutine_threadsafe``.

    ``scan_groups`` is the named-scan-class table loaded from bridge.yaml.
    Rules and fields reference entries by name; absent groups fall back to
    each rule's legacy ``read_mode``/intervals.
    """
    if scan_groups is None:
        scan_groups = builtin_scan_groups()
    defaults_scan_group = mapping_cfg.defaults.scan_group

    backoff = server_cfg.session.reconnect_backoff_s or [5]
    attempt = 0
    while not stop_event.is_set():
        try:
            log.info("connecting to %s", server_cfg.endpoint)
            client = Client(url=server_cfg.endpoint, timeout=4)
            await _apply_security(client, server_cfg)
            async with client:
                log.info("connected; loading custom data type definitions")
                await client.load_data_type_definitions()

                if ctx is not None:
                    ctx.loop = asyncio.get_running_loop()
                    ctx.clear()

                tasks: list[asyncio.Task] = []
                subs = []
                # interval_ms -> list of (sub, handler). We share a sub across
                # many rules to stay under BadTooManySubscriptions, AND we open
                # additional subs when a single one fills up to stay under
                # BadTooManyMonitoredItems. Server-dependent; we adapt at runtime.
                shared_subs: dict[int, list[tuple[Any, _SharedSubHandler]]] = {}

                async def _open_new_sub(interval_ms: int):
                    h = _SharedSubHandler(sink)
                    s = await client.create_subscription(interval_ms, h)
                    shared_subs.setdefault(interval_ms, []).append((s, h))
                    subs.append(s)
                    return s, h

                async def _subscribe_with_split(interval_ms: int, items):
                    """items = list of (asyncua Node, register_fn(handler)).

                    Tries the active sub for this interval; on a server-side
                    capacity error opens a new sub and retries once. Routing
                    entries are installed on whichever handler accepts the
                    monitored items, so notifications always land on the
                    correct (rule, field).
                    """
                    if not items:
                        return
                    bucket = shared_subs.setdefault(interval_ms, [])
                    if not bucket:
                        await _open_new_sub(interval_ms)
                    sub, handler = bucket[-1]
                    nodes = [n for n, _ in items]
                    try:
                        await sub.subscribe_data_change(nodes)
                        for _, reg in items:
                            reg(handler)
                        return
                    except Exception as e:
                        if "TooMany" not in str(e):
                            raise
                    sub, handler = await _open_new_sub(interval_ms)
                    await sub.subscribe_data_change(nodes)
                    for _, reg in items:
                        reg(handler)

                skipped = 0
                for rule in mapping_cfg.things:
                    try:
                        if rule.mode == "scalar":
                            children = await _resolve_scalar_children(client, rule)
                            if ctx is not None:
                                for f, ch in children:
                                    ctx.set_node(rule.thing, f.property, ch)

                            # Bucket fields by their effective (mode, interval).
                            # Most rules end up with one bucket; rules that
                            # mix scan_groups across fields get split cleanly.
                            buckets: dict[tuple[str, float], list[tuple[FieldRule, Any]]] = {}
                            for f, ch in children:
                                sg = _resolve_scan_group(
                                    rule, defaults_scan_group, scan_groups, field=f)
                                buckets.setdefault(_bucket_key(sg), []).append((f, ch))

                            for (mode, interval), group in buckets.items():
                                if mode == "subscription":
                                    items = []
                                    for f, ch in group:
                                        nodeid_str = ch.nodeid.to_string()
                                        items.append((ch, lambda h, _n=nodeid_str, _r=rule, _f=f:
                                                      h.register_scalar(_n, _r, _f)))
                                    await _subscribe_with_split(int(interval), items)
                                    log.info("subscribed (scalar): %s -> %s "
                                             "(%d fields @ %d ms)",
                                             rule.node, rule.thing, len(group), int(interval))
                                else:
                                    tasks.append(asyncio.create_task(
                                        _poll_scalar(rule, sink, group, interval)))
                                    log.info("polling    (scalar): %s -> %s "
                                             "(%d fields @ %ss)",
                                             rule.node, rule.thing, len(group), interval)
                        else:
                            node = client.get_node(rule.node)
                            sg = _resolve_scan_group(
                                rule, defaults_scan_group, scan_groups)
                            if sg.mode == "subscription":
                                nodeid_str = node.nodeid.to_string()
                                await _subscribe_with_split(
                                    sg.publishing_interval_ms,
                                    [(node, lambda h, _n=nodeid_str, _r=rule:
                                      h.register_struct(_n, _r))])
                                log.info("subscribed (struct): %s -> %s @ %d ms",
                                         rule.node, rule.thing, sg.publishing_interval_ms)
                            else:
                                tasks.append(asyncio.create_task(
                                    _poll_one(client, rule, sink, sg.poll_interval_s)))
                                log.info("polling    (struct): %s -> %s @ %ss",
                                         rule.node, rule.thing, sg.poll_interval_s)
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        skipped += 1
                        log.warning("skipping rule %s -> %s: %s",
                                    rule.node, rule.thing, e)

                if skipped:
                    log.warning("setup complete with %d rule(s) skipped; %d active "
                                "subscription(s), %d poll task(s)",
                                skipped, len(subs), len(tasks))

                attempt = 0
                stopper = asyncio.create_task(stop_event.wait())
                done, _ = await asyncio.wait(
                    [stopper, *tasks], return_when=asyncio.FIRST_COMPLETED
                )

                for t in tasks:
                    t.cancel()
                for s in subs:
                    try:
                        await s.delete()
                    except Exception:
                        pass
                if stop_event.is_set():
                    return
        except asyncio.CancelledError:
            raise
        except Exception as e:
            wait = backoff[min(attempt, len(backoff) - 1)]
            attempt += 1
            log.warning("connection failed (%s); retry in %ss", e, wait)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=wait)
                return
            except asyncio.TimeoutError:
                continue
