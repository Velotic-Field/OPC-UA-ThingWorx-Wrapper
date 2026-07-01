"""
Bridge entry point.

Wires together:
  - asyncua reader (in its own thread running an asyncio loop)
  - thread-safe queue
  - thingworx push worker (sync)

Run with:
  python -m opcua_bridge

Configuration files:
  --config   opcua_bridge/config/bridge.yaml   (opcua, thingworx, scan_groups,
                                                logging, mapping path)
  --mapping  opcua_bridge/config/mapping.yaml  (OPC-UA -> TWX rules; auto-generated)
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import queue
import signal
import sys
import threading
from pathlib import Path

from thingworx import LogLevel, ThingWorxClient

from opcua_bridge import reader
from opcua_bridge._logging import setup_opcua_file_logging
from opcua_bridge.config import load_bridge_cfg, load_mapping_cfg
from opcua_bridge.pusher import push_loop
from opcua_bridge.reader import BridgeContext

log = logging.getLogger("opcua_bridge")


_LOG_CHOICES = ["DEBUG", "INFO", "WARNING", "ERROR"]
DEFAULT_BRIDGE_CFG = "opcua_bridge/config/bridge.yaml"


def _parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="opcua_bridge",
                                description="OPC-UA -> ThingWorx bridge")
    p.add_argument("--config",  default=DEFAULT_BRIDGE_CFG,
                   help=f"Path to bridge.yaml (default: {DEFAULT_BRIDGE_CFG})")
    p.add_argument("--mapping", default=None,
                   help="Path to mapping.yaml (overrides bridge.yaml's 'mapping' key)")
    p.add_argument("--log-level", default=None, choices=_LOG_CHOICES,
                   help="Override bridge.yaml's logging.bridge")
    p.add_argument("--asyncua-log-level", default=None, choices=_LOG_CHOICES,
                   help="Override bridge.yaml's logging.asyncua")
    p.add_argument("--file-log-level", default=None, choices=_LOG_CHOICES,
                   help="Override bridge.yaml's logging.file")
    return p.parse_args(argv)


def _run_asyncua(loop: asyncio.AbstractEventLoop,
                 server_cfg, mapping_cfg, sink, stop_event_async, ctx,
                 scan_groups):
    asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(
            reader.run(server_cfg, mapping_cfg, sink, stop_event_async, ctx,
                       scan_groups))
    finally:
        loop.close()


def _resolve_log_level(name: str) -> LogLevel:
    try:
        return getattr(LogLevel, name.upper())
    except AttributeError:
        log.warning("unknown twx log_level %r — falling back to WARN", name)
        return LogLevel.WARN


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv if argv is not None else sys.argv[1:])

    bridge_cfg_path = Path(args.config)
    if not bridge_cfg_path.exists():
        raise SystemExit(f"bridge config not found: {bridge_cfg_path}\n"
                         f"Pass --config <path> or create the file from "
                         f"opcua_bridge/config/bridge.yaml.")
    bcfg = load_bridge_cfg(bridge_cfg_path)
    server_cfg   = bcfg.opcua
    twx_cfg      = bcfg.thingworx
    scan_groups  = bcfg.scan_groups
    logging_cfg  = bcfg.logging
    mapping_path = args.mapping or bcfg.mapping_path

    mapping_cfg = load_mapping_cfg(mapping_path)

    # CLI flags override YAML logging.
    log_bridge  = args.log_level         or logging_cfg.bridge
    log_asyncua = args.asyncua_log_level or logging_cfg.asyncua
    log_file    = args.file_log_level    or logging_cfg.file

    logging.basicConfig(
        level=getattr(logging, log_bridge),
        format="%(asctime)s %(levelname)-7s %(name)s | %(message)s",
    )
    logging.getLogger("asyncua").setLevel(getattr(logging, log_asyncua))

    opcua_log_path = setup_opcua_file_logging(
        level=getattr(logging, log_file),
        asyncua_level=getattr(logging, log_asyncua),
    )
    if opcua_log_path:
        log.info("OPC-UA traffic logged to %s (bridge=%s, asyncua=%s)",
                 opcua_log_path, log_file, log_asyncua)
    log.info("config: %s", bridge_cfg_path)
    log.info("loaded %d Thing rule(s) from %s", len(mapping_cfg.things), mapping_path)
    log.info("scan groups: %s",
             ", ".join(f"{name}({sg.mode}@"
                       f"{sg.publishing_interval_ms if sg.mode == 'subscription' else sg.poll_interval_s}"
                       f"{'ms' if sg.mode == 'subscription' else 's'})"
                       for name, sg in scan_groups.items()))
    log.info("twx target: %s://%s:%d/Thingworx (gateway=%s)",
             "https" if twx_cfg.encryption else "http",
             twx_cfg.host, twx_cfg.port, twx_cfg.gateway_name)

    sink: queue.Queue = queue.Queue(maxsize=10_000)
    stop_thread = threading.Event()
    asyncio_loop = asyncio.new_event_loop()
    stop_async = asyncio.Event()
    ctx = BridgeContext()

    def _shutdown(*_):
        if stop_thread.is_set():
            return
        log.info("shutdown requested")
        stop_thread.set()
        asyncio_loop.call_soon_threadsafe(stop_async.set)

    try:
        signal.signal(signal.SIGINT, _shutdown)
        signal.signal(signal.SIGTERM, _shutdown)
    except (ValueError, AttributeError):
        pass

    # ----- stdin "q"/"quit"/"exit" listener (background thread) -----
    def _stdin_quit_listener():
        try:
            for line in sys.stdin:
                if line.strip().lower() in ("q", "quit", "exit"):
                    print("Exit requested.")
                    _shutdown()
                    return
        except (EOFError, OSError):
            pass

    threading.Thread(
        target=_stdin_quit_listener,
        name="stdin-quit",
        daemon=True,
    ).start()
    print("Bridge running. Type 'q' (or 'quit' / 'exit') and Enter, "
          "or Ctrl+C, to stop.\n")

    with ThingWorxClient(
        host=twx_cfg.host,
        port=twx_cfg.port,
        app_key=twx_cfg.app_key,
        gateway_name=twx_cfg.gateway_name,
        encryption=twx_cfg.encryption,
        self_signed_ok=twx_cfg.self_signed_ok,
    ) as twx:
        twx.set_log_level(_resolve_log_level(twx_cfg.log_level))
        twx.connect(timeout=twx_cfg.connect_timeout_ms,
                    retries=twx_cfg.connect_retries)
        log.info("twx connected: %s", twx.is_connected)

        reader_thread = threading.Thread(
            target=_run_asyncua,
            args=(asyncio_loop, server_cfg, mapping_cfg, sink, stop_async, ctx,
                  scan_groups),
            name="opcua-reader",
            daemon=True,
        )
        reader_thread.start()

        try:
            push_loop(twx, mapping_cfg, sink, stop_thread, ctx)
        except KeyboardInterrupt:
            _shutdown()

        reader_thread.join(timeout=5)

    log.info("bye")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
