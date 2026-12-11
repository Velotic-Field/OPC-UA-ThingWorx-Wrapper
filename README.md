# opcua_bridge

An OPC-UA → ThingWorx bridge built on top of [`thingworx-python`](../README.md)
and [`asyncua`](https://github.com/FreeOpcUa/opcua-asyncio).

It connects to an OPC-UA server, reads scalar tags and custom struct types,
encodes everything into a JSON-safe form, and pushes the values into matching
**ThingWorx Things** through subscribed properties. Writes from TWX flow back
to OPC-UA on tags marked `writable: true`.

```
                      ┌─────────────────┐                   ┌─────────────────┐
   OPC-UA server ◄───►│ asyncua reader  │── snapshots ─────►│ pusher (TWX C   │◄───► ThingWorx
                      │ (async, thread) │   queue           │  SDK, sync)     │
                      └─────────────────┘◄── writes ────────└─────────────────┘
```

Key features:

- **One config file** (`bridge.yaml`) holds the OPC-UA endpoint, TWX
  connection, scan groups, and logging.
- **Scan groups** (`fast`/`normal`/`slow`/`audit`/…) — name your scan rates
  once, assign per Thing or per field. OT-standard pattern.
- **Bidirectional binding** — TWX property writes are forwarded to OPC-UA for
  any field flagged `writable: true`. Auto-detected by discover.
- **Discover** walks the OPC-UA address space and writes a starter
  `mapping.yaml`, with namespace-aware child lookup, array detection, and
  configurable subtree exclusion.
- **Adaptive subscriptions** — items are grouped under a small number of
  shared OPC-UA subscriptions, automatically split when a server's
  per-subscription cap is hit. Stays under `BadTooManySubscriptions` and
  `BadTooManyMonitoredItems`.
- **Resilient setup** — a broken node or unknown type skips that one rule
  with a warning; the bridge keeps running.

---

## Install

From the repo root:

```powershell
# Pulls in asyncua + pyyaml via the [opc] extra of the wrapper
pip install -e ".[opc]"
```

You also need the native ThingWorx C SDK reachable at runtime — see the
wrapper's [README](../README.md#native-library--where-the-wrapper-looks-for-twcsdk).

---

## Quick start

```powershell
# 1. Edit bridge.yaml with your OPC-UA endpoint + TWX AppKey
edit opcua_bridge/config/bridge.yaml

# 2. Walk the OPC-UA server, generate mapping.yaml
python -m opcua_bridge.discover

# 3. Generate TWX import XML (Things + DataShapes + optional Project/Network)
python -m opcua_bridge.export_twx

# 4. Import everything into ThingWorx in the right order
python -m opcua_bridge.import_to_twx
#    (or, in Composer: import _project.xml, _datashapes.xml, things/, _network.xml)

# 5. Run the bridge
python -m opcua_bridge
```

Steps 2–4 are one-time setup. After that, only `python -m opcua_bridge` runs
day-to-day. Re-run discover + export + import when the OPC-UA address space
changes.

---

## Configuration

Two YAML files at runtime:

| File | Purpose | Auto-generated? |
|---|---|---|
| `opcua_bridge/config/bridge.yaml` | OPC-UA endpoint, TWX connection, scan groups, logging | No — you edit it |
| `opcua_bridge/config/mapping.yaml` | Per-Thing rules | Yes (`discover`) |

Two tooling-only files:

| File | Used by | Purpose |
|---|---|---|
| `opcua_bridge/config/discover.yaml` | `opcua_bridge.discover` | Discovery scope, filters, prefixes |
| `opcua_bridge/config/export_twx.yaml` | `opcua_bridge.export_twx` | TWX XML output options |

### `bridge.yaml`

```yaml
opcua:
  endpoint: "opc.tcp://server:48020"
  application_uri: "urn:thingworx:opcua-bridge"

  security:
    policy: "None"      # None | Basic256Sha256 | Aes128_Sha256_RsaOaep | Aes256_Sha256_RsaPss
    mode:   "None"      # None | Sign | SignAndEncrypt
    client_cert: null   # required when policy != None
    client_key:  null
    server_cert: null
    trust_server_cert: false

  auth:
    mode: "anonymous"   # anonymous | username | certificate
    username: null
    password: null

  session:
    timeout_ms: 60000
    keepalive_ms: 5000
    reconnect_backoff_s: [1, 2, 5, 10, 30]

thingworx:
  host:    "localhost"
  port:    8016         # 8016 = HTTP/WS, 443/8443 = HTTPS/WSS
  app_key: "..."
  gateway_name: "OpcUaBridgeGateway"

  encryption:     false
  self_signed_ok: true
  connect_timeout_ms: 10000
  connect_retries:    3
  log_level: "WARN"     # ALL | TRACE | DEBUG | INFO | WARN | ERROR | FORCE

mapping: "opcua_bridge/config/mapping.yaml"

scan_groups:
  fast:    { mode: subscription, publishing_interval_ms: 250  }
  normal:  { mode: subscription, publishing_interval_ms: 1000 }
  slow:    { mode: subscription, publishing_interval_ms: 5000 }
  audit:   { mode: poll,         poll_interval_s: 60          }

logging:
  bridge:  "INFO"       # bridge module console output
  asyncua: "WARNING"    # asyncua console+file (DEBUG dumps raw UA traffic)
  file:    "INFO"       # what gets captured to out/opcua.log
```

The TWX platform URL is implicit: `<scheme>://<host>:<port>/Thingworx/`.

### Scan groups

Scan groups are named tag-rate classes — the OT pattern used by KEPServerEX,
Matrikon, ABB, Honeywell, etc. You define them once in `bridge.yaml` and
reference them by name in `mapping.yaml`. Each scan group has a mode
(`subscription` or `poll`) and one interval.

```yaml
# bridge.yaml
scan_groups:
  fast:   { mode: subscription, publishing_interval_ms: 250  }
  normal: { mode: subscription, publishing_interval_ms: 1000 }
  slow:   { mode: subscription, publishing_interval_ms: 5000 }
  audit:  { mode: poll,         poll_interval_s: 60          }
```

```yaml
# mapping.yaml
defaults:
  scan_group: normal           # any rule without one uses this
  push_batch_ms: 250
  republish_interval_s: 30     # re-assert every property this often (0 = off)

things:
  - node:  "ns=4;s=Demo.BoilerDemo.Boiler1"
    thing: "Boiler1"
    scan_group: fast           # whole Thing on fast
    fields:
      Temperature: { property: Temperature, type: NUMBER }
      SetPoint:    { property: SetPoint,    type: NUMBER,
                     writable: true, scan_group: audit }   # field override
```

Resolution order: **field > rule > defaults**. Unknown names log a warning
and fall back to the built-in `normal` group (subscription @ 1000 ms).

At startup the bridge logs the active groups:

```
INFO opcua_bridge | scan groups: fast(subscription@250ms),
                                  normal(subscription@1000ms),
                                  slow(subscription@5000ms),
                                  audit(poll@60s)
```

### Mapping rules

```yaml
things:
  - node:  "ns=2;s=Channel1.Device1.Motor1"   # OPC-UA NodeId
    thing: "Motor_Line1_M1"                   # TWX Thing name (must match platform)
    parent: ""                                # parent Thing in TWX Network ("" = root)
    mode:   scalar                            # struct | scalar
    scan_group: fast                          # optional; defaults.scan_group otherwise
    fields:
      Temperature: { property: Temperature, type: NUMBER }
      Vibration.X: { property: VibrationX,  type: NUMBER }
      Status:      { property: State,       type: STRING, transform: enum_name }
      LastSeen:    { property: LastSeen,    type: DATETIME }
      SetPoint:    { property: SetPoint,    type: NUMBER, writable: true }
```

#### Field rule reference

```yaml
SourcePath: { property: TwxName, type: BASETYPE, transform: <optional>,
              writable: <optional>, scan_group: <optional> }
```

- **SourcePath** — for `mode: scalar` this is the BrowseName of the child
  Variable under `node`. For `mode: struct` it's a dotted path inside the
  encoded struct (e.g. `Vibration.X`, `Items[0].Name`).
- **type** — one of `STRING`, `NUMBER`, `INTEGER`, `LONG`, `BOOLEAN`,
  `DATETIME`, `JSON`, `BLOB`, `INFOTABLE`. Must match the property's BaseType
  on the platform. `INFOTABLE` is for complex OPC-UA values — arrays of
  structs (e.g. a method's `InputArguments`) become a multi-row InfoTable; a
  single struct becomes a one-row InfoTable. Nested containers are
  JSON-serialized into a cell.
- **datashape** (INFOTABLE only) — name of an entry in the top-level
  `datashapes:` section. Both the platform DataShape entity (emitted by
  `export_twx`) and the InfoTable the bridge builds at runtime use it, so the
  pushed table matches the property's declared DataShape. Auto-emitted by
  `discover` — **one DataShape per property**, named `<Thing>.<Property>_DS`,
  so shapes can differ per property even when two properties share an OPC-UA
  struct type.

#### DataShapes

INFOTABLE properties need a DataShape. `discover` derives one per INFOTABLE
property and writes a `datashapes:` block above `things:`. Complex struct
children of a value Variable (e.g. an analog item's `EURange` / `EngineeringUnits`,
which the walk reaches by descending into the Variable) are captured too, with
a dotted source path:

```yaml
datashapes:
  UADemo.Boiler1.Heat_InputArguments_DS:
    Name:            STRING
    DataType:        STRING
    ValueRank:       INTEGER
    ArrayDimensions: JSON
    Description:     STRING
  UADemo.Boiler1_FillLevelSensor.FillLevel_EURange_DS:
    Low:  NUMBER
    High: NUMBER

things:
  - node: "ns=4;s=Demo.BoilerDemo.Boiler1"
    thing: "UADemo.Boiler1"
    fields:
      Heat.InputArguments: { property: Heat_InputArguments, type: INFOTABLE,
                             datashape: UADemo.Boiler1.Heat_InputArguments_DS }
  - node: "ns=4;s=Demo.BoilerDemo.Boiler1.FillLevelSensor"
    thing: "UADemo.Boiler1_FillLevelSensor"
    fields:
      FillLevel.EURange: { property: FillLevel_EURange, type: INFOTABLE,
                           datashape: UADemo.Boiler1_FillLevelSensor.FillLevel_EURange_DS }
```

`export_twx` renders each DataShape into `out/_datashapes.xml` and sets
`aspect.dataShape` on the matching property.
- **transform** (optional):

  | name         | input → output                                           |
  |--------------|----------------------------------------------------------|
  | `enum_name`  | `{name, value}` dict → `name` string                     |
  | `enum_int`   | `{name, value}` dict → `value` int                       |
  | `nodeid_str` | NodeId object/string → `"ns=2;s=…"` string               |
  | `iso8601`    | datetime → ISO-8601 string                               |
  | `base64`     | bytes → base64 (already done by the encoder for `bytes`) |
  | `json`       | any → `json.dumps(...)` string                           |

- **writable** (scalar mode only) — when `true`, TWX property writes are
  forwarded to the OPC-UA tag via `node.write_value(...)`. Auto-emitted by
  discover from `UserAccessLevel`'s `CurrentWrite` bit.
- **scan_group** — overrides the rule's `scan_group`. Use this to put one
  specific field on a different rate than the rest of the Thing.

#### How the encoder handles complex OPC-UA types

Complex values map to `type: INFOTABLE` — arrays of structs become a multi-row
table (one row per element), a single struct a one-row table. `discover`
auto-detects all of these:

- struct-array variables (`ValueRank >= 0`),
- every Method's `InputArguments` / `OutputArguments`,
- scalar struct variables, and
- complex struct children of a value Variable (e.g. `FillLevel.EURange`,
  `FillLevel.EngineeringUnits`).

Each gets an `INFOTABLE` field with a dotted source path (e.g.
`Heat.InputArguments`, `FillLevel.EURange`) that the reader resolves
segment-by-segment across namespaces.

| OPC-UA type     | JSON form                                  |
|-----------------|--------------------------------------------|
| custom struct   | dict of `{field_name: encoded_value}`      |
| `NodeId`        | `"ns=2;s=…"`                               |
| `DateTime`      | ISO-8601 with timezone                     |
| `Variant`       | unwrapped to inner value                   |
| `ByteString`    | base64 string                              |
| `LocalizedText` | `Text` field only                          |
| `QualifiedName` | `"<ns>:<name>"`                            |
| `StatusCode`    | `{name, value}`                            |
| Enum            | `{name, value}`                            |

---

## Bidirectional writes (TWX → OPC-UA)

Set `writable: true` on a scalar field and TWX writes to that property are
forwarded to the OPC-UA tag:

```yaml
fields:
  TemperatureSetPoint: { property: TemperatureSetPoint, type: NUMBER,
                         writable: true }
```

How it works:

1. Bridge registers a property handler on the Thing with the C SDK.
2. When TWX writes, the SDK fires the handler on its tasker thread.
3. Handler crosses into the asyncio loop via `asyncio.run_coroutine_threadsafe`
   and calls `node.write_value(value)` on the resolved asyncua node.
4. Result returned as `SUCCESS` or `INVALID_REQUEST` (timeout: 5 s).

Bridge log on write:

```
INFO opcua_bridge.pusher | write Boiler1.TemperatureSetPoint = 95.0
```

Notes:

- Only **scalar mode** supports writes — per-field round-trips aren't
  meaningful for struct values.
- Discover auto-detects writability from `UserAccessLevel`. Remove
  `writable: true` from any field you don't want TWX to be able to write.
- The corresponding TWX property must have `isReadOnly: false`.

---

## Logging

Three independent levels in `bridge.yaml`:

```yaml
logging:
  bridge:  "INFO"      # bridge module console output
  asyncua: "WARNING"   # asyncua console+file (DEBUG bloats opcua.log fast)
  file:    "INFO"      # what's captured to out/opcua.log
```

Override per-run via CLI:

```powershell
# Day-to-day
python -m opcua_bridge

# Investigate a connection / subscription issue
python -m opcua_bridge --asyncua-log-level DEBUG --file-log-level DEBUG

# Watch bridge events live without UA noise
python -m opcua_bridge --log-level DEBUG

# Quietest possible — only errors
python -m opcua_bridge --log-level WARNING --file-log-level WARNING
```

The file log lives at `opcua_bridge/out/opcua.log`. Defaults keep it small;
only set `--asyncua-log-level DEBUG` when you actually need protocol-level
detail.

---

## Run

```powershell
python -m opcua_bridge
```

Flags:

| Flag | Purpose |
|---|---|
| `--config PATH` | Alternate bridge.yaml |
| `--mapping PATH` | Alternate mapping.yaml (overrides bridge.yaml's `mapping:`) |
| `--log-level LEVEL` | Override `logging.bridge` |
| `--asyncua-log-level LEVEL` | Override `logging.asyncua` |
| `--file-log-level LEVEL` | Override `logging.file` |

Stop the bridge with **Ctrl+C** or by typing `q` / `quit` / `exit` and Enter.

Startup log looks like:

```
INFO opcua_bridge | config: opcua_bridge\config\bridge.yaml
INFO opcua_bridge | loaded 14 Thing rule(s) from opcua_bridge/config/mapping.yaml
INFO opcua_bridge | scan groups: fast(subscription@250ms), normal(subscription@1000ms), ...
INFO opcua_bridge | twx target: http://localhost:8016/Thingworx (gateway=OpcUaBridgeGateway)
INFO opcua_bridge | twx connected: True
INFO opcua_bridge.reader | connecting to opc.tcp://server:48020
INFO opcua_bridge.reader | connected; loading custom data type definitions
INFO opcua_bridge.reader | subscribed (scalar): ns=4;s=Demo.Boiler -> Boiler (3 fields @ 250 ms)
...
```

---

## Discovering structs and scalars from a live server

One command walks the server and writes a `mapping.yaml` skeleton:

```powershell
python -m opcua_bridge.discover
```

All knobs live in [`config/discover.yaml`](config/discover.yaml):

```yaml
bridge: "opcua_bridge/config/bridge.yaml"     # OPC-UA endpoint + security
output: "opcua_bridge/config/mapping.yaml"
overwrite: true

root:      null          # null = Objects folder | e.g. "ns=4;s=Demo.BoilerDemo"
namespace: null          # null = all namespaces | e.g. 4
max_depth: 20

# Noise control
skip_server: true        # prune the Server diagnostics subtree (i=2253)
skip_arrays: true        # skip OPC-UA array variables (TWX RemoteThings are scalar)
emit_empty_folders: true # keep folder Things that anchor descendants (Network mode)

# Subtree exclusion — drop these and everything beneath them
exclude:
  - "ns=4;s=Demo.Massfolder_Static"
  - "ns=4;s=Demo.Massfolder_Dynamic"
  # - "ns=4;s=Demo.CTT"

# What to emit
include_structs: true    # Variable nodes whose value is a custom struct → mode: struct
include_scalars: true    # Object nodes with scalar Variable children    → mode: scalar
flatten_structs: false   # struct mode: expand nested structs into dotted source paths

# TWX naming
thing_prefix: "OpcUa_"   # avoid TWX reserved names like "Server"

logging:
  bridge:  "INFO"
  asyncua: "WARNING"
  file:    "INFO"
```

CLI overrides:

```powershell
python -m opcua_bridge.discover --log-level DEBUG --asyncua-log-level DEBUG
```

### What one cycle produces

A single walk emits **both** struct and scalar Things, distinguished by `mode:`:

- struct-typed (`ExtensionObject`) Variable children → one `mode: struct` Thing each
- scalar Variable children of an Object → one `mode: scalar` Thing with all
  child Variables as fields
- folder Objects → recurse

The output looks like:

```yaml
defaults:
  scan_group: normal
  push_batch_ms: 250

things:
  - node:   "ns=4;s=Demo.BoilerDemo.Boiler1"
    thing:  "OpcUa_Demo_BoilerDemo_Boiler1"
    parent: "OpcUa_Demo_BoilerDemo"
    mode:   scalar
    fields:
      FillLevelSetPoint:   { property: FillLevelSetPoint,   type: NUMBER, writable: true }
      HeaterStatus:        { property: HeaterStatus,        type: INTEGER }
      TemperatureSetPoint: { property: TemperatureSetPoint, type: NUMBER, writable: true }
```

### What discover auto-detects

- **Writability** (`writable: true`) — reads `UserAccessLevel`/`AccessLevel`
  and checks the `CurrentWrite` bit.
- **Arrays** — reads `ValueRank`; arrays are skipped when `skip_arrays: true`.
- **Namespace fallback** — child BrowseNames in the parent's namespace are
  resolved transparently at runtime (`UADemo`-style servers).

### Avoiding TWX reserved-name collisions

A few names are effectively reserved by TWX (most commonly `Server`).
Importing a Thing called `Server` silently fails and breaks any Network
that references it:

```
Unable to process import: Invalid Entity Referenced As Source in Network ... : Server
```

Fix: set `thing_prefix:` in `discover.yaml` and re-discover. The prefix is
applied to every Thing name **and** every parent reference, so the bridge,
Thing XML, and Network XML all agree.

### Always review the output

- Python `int` defaults to `INTEGER`; switch to `LONG` if Int64 is possible.
- Not every detected Thing is worth pushing to TWX — trim what you don't want.
- For UADemo / KEPServer, set `root: "ns=N;s=Demo"` and `namespace: N` to cut
  noise, or use `exclude:` for surgical removal.

---

## Generating the ThingWorx import XML

Each Thing in `mapping.yaml` must already exist on the platform as a
`RemoteThing` with the matching properties. To bootstrap them all from
`mapping.yaml`:

```powershell
python -m opcua_bridge.export_twx
```

Uses [`opcua_bridge/config/export_twx.yaml`](config/export_twx.yaml).

```yaml
mapping: "opcua_bridge/config/mapping.yaml"

# Pick exactly one:
output: null                                  # single bundle file
output_dir: "opcua_bridge/out/things/"        # one file per Thing

project: "OpcUaBridge"                        # auto-emitted to _project.xml
tags: []                                      # e.g. ["OpcUaBridge:Auto"]

network: "OpcUaBridgeNetwork"                 # auto-emitted to _network.xml
network_description: "Auto-generated tree of OPC-UA structure"

defaults:
  template: "RemoteThing"
  description_template: "Auto-generated by opcua_bridge for OPC-UA node {node}"

  property_aspects:
    dataChangeType:      "VALUE"              # VALUE | ALWAYS | NEVER | OFF
    dataChangeThreshold: 0
    isPersistent:        false
    isLogged:            false                # true to enable history
    isReadOnly:          false
    defaultValue:        ""
    cacheTime:           0
```

### Bundle vs per-Thing

| Layout | Set in YAML | Composer import |
|---|---|---|
| Single bundle | `output: …xml` | Import / Export → Import → From File |
| One file per Thing | `output_dir: …` | Import / Export → Import → From Folder |

Per-Thing filenames are `<ThingName>.xml` — clean for git diffs and for
cherry-picking individual Things across environments.

### Composer import order

When `project:` and `network:` are set, the export writes three things and
**order matters**:

```
opcua_bridge/out/
  _project.xml             ← import 1st
  _datashapes.xml          ← import 2nd (only if INFOTABLE fields exist)
  things/                  ← import 3rd (folder)
    Demo_Boiler.xml
    Demo_Static_Arrays.xml
    ...
  _network.xml             ← import 4th
```

1. **`_project.xml`** — creates the Project so `projectName=` on the Things
   actually attaches.
2. **`_datashapes.xml`** — creates the DataShapes that INFOTABLE properties
   reference via `aspect.dataShape`. Must exist before the Things import, or
   the references won't resolve.
3. **`things/`** (folder import) — creates every Thing with its property
   definitions and remote bindings.
4. **`_network.xml`** — creates the Network and its `<Connection>` edges.

The Network XML must be a separate transaction from the Things because TWX
validates Network connections against entities **already in the database**.
If `_network.xml` is in the same transaction as the Things, validation
fails before the Things persist and the whole import rolls back.

After import, open Composer's **Network Manager** to see the OPC-UA tree
mirrored as a TWX hierarchy.

---

## Importing into ThingWorx

Rather than importing each file by hand in Composer, import the whole set in
dependency order with one command:

```powershell
python -m opcua_bridge.import_to_twx
```

It reads the ThingWorx connection from `bridge.yaml` (`thingworx:` section)
and the file layout from `export_twx.yaml`, then POSTs each file to the
platform's `/Thingworx/Importer` servlet (the same path Composer's "Import
From File" uses) in this order:

```
_project.xml  ->  _datashapes.xml  ->  things/*.xml  ->  _network.xml
```

Each step validates against entities already in the database, so the importer
**stops at the first failure** rather than compounding it. Flags:

| Flag | Purpose |
|---|---|
| `--config PATH` | Alternate bridge.yaml (ThingWorx connection) |
| `--export-config PATH` | Alternate export_twx.yaml (file layout) |
| `--dry-run` | Print the files in import order without sending them |
| `--log-level LEVEL` | DEBUG / INFO / WARNING / ERROR |

Full one-time setup is therefore:

```powershell
python -m opcua_bridge.discover       # walk server -> mapping.yaml
python -m opcua_bridge.export_twx     # mapping.yaml -> XML
python -m opcua_bridge.import_to_twx  # XML -> ThingWorx
```

---

## Platform prerequisites (RemoteThing)

The bridge does **not** create properties on the platform at runtime. Each
Thing in `mapping.yaml` must already exist as a `RemoteThing` (or descendant
template) with all referenced properties:

- Property name = the `property:` value in the rule
- Base Type     = the `type:` value in the rule
- For writable fields: `isReadOnly: false`
- Optional: `isLogged: true` to enable history

If a property is missing on the platform, the SDK push succeeds locally but
the value won't appear; check the platform's RemoteThing log.

The simplest way to satisfy this is just to import the XML produced by
`export_twx` — every Thing comes out with the right template, properties,
and remote bindings.

---

## Architecture (files)

| File | Responsibility |
|---|---|
| `config.py` | YAML loaders + dataclasses (`BridgeCfg`, `ScanGroupCfg`, `ThingRule`, …) |
| `encoder.py` | OPC-UA value → JSON-safe dict, with handlers for `ua.*` types |
| `mapping.py` | Apply rules → `(thing, prop, base_type, value)` tuples |
| `reader.py` | asyncio loop: connect, subscribe / poll, drop snapshots into a queue |
| `pusher.py` | Sync thread: drain queue, batch, push via the C SDK wrapper |
| `bridge.py` | argparse + thread orchestration + signal handling |
| `_logging.py` | Per-component file/console log routing |
| `discover.py` | Walk the OPC-UA address space and emit `mapping.yaml` |
| `export_twx.py` | Render `mapping.yaml` → TWX import XML (Things + DataShapes + Project + Network) |
| `import_to_twx.py` | POST the export XML to ThingWorx's Importer servlet in dependency order |

The asyncua loop runs in its own thread and communicates with the TWX push
worker through a `queue.Queue` of `Snapshot(rule, encoded, fields)`. Writes
from TWX back to OPC-UA cross the same boundary via
`asyncio.run_coroutine_threadsafe`.

### Subscription scaling

The bridge groups monitored items by their effective `(mode, interval)` —
so most rules share a single subscription per scan group. When a single
subscription fills up (server returns `BadTooManyMonitoredItems`), the
bridge opens another subscription on the same interval and retries. That
keeps the total subscription count low (avoiding
`BadTooManySubscriptions`) while still handling thousands of monitored items.

---

## Troubleshooting

**`load_data_type_definitions` errors / `ExtensionObject` shows up**
The server didn't expose the type dictionary you're trying to read, or the
struct uses a custom encoding. The encoder falls back to a base64 dump of
the body in `_enc_extension_object` so you can at least see the bytes.

**A constant tag (e.g. a setpoint) shows no value in TWX**
OPC-UA subscriptions deliver an unchanging tag only once — at subscription
creation. The bridge pushes it once; if that single push races the
RemoteThing's initial-state sync it's dropped and, because the value never
changes, never re-sent. Continuously-changing tags self-heal on their next
change. Fix: leave `defaults.republish_interval_s` non-zero (default 30 s) so
the bridge periodically re-asserts the latest value of every property.

**Subscription fires but nothing is pushed**
Run with `--log-level DEBUG`. Most common cause: the `source` path doesn't
match the encoded dict — print `encoded` once from `pusher._build_things`
to see the actual field names.

**`set_subscribed_property … failed: wrong type` or `Cannot convert <class 'list'> to DATETIME`**
The mapped tag is an OPC-UA array but the field type is scalar. Discover
should have skipped these (`skip_arrays: true` is the default); if they're
in `mapping.yaml`, delete them or re-run discover.

**Many `bind('X') warning: Entity not found` lines**
Things in `mapping.yaml` don't exist on the platform. Either import the XML
produced by `export_twx`, or trim `mapping.yaml` to only what TWX has.

**`BadTooManyMonitoredItems` repeatedly**
A single rule with too many fields exceeds the server's per-subscription
item cap. Trim the rule's fields or move some to a different `scan_group`.

**Write from TWX silently does nothing**
Check the field has `writable: true` in `mapping.yaml`, the property on
TWX has `isReadOnly: false`, and the OPC-UA tag's `UserAccessLevel` actually
exposes `CurrentWrite` for the connecting user. Bridge logs each write at
INFO; missing log line = handler not even invoked (check the property's
remote binding on TWX).

**`set_security_string` fails with file-not-found**
Cert paths in `bridge.yaml`'s `opcua.security` are resolved relative to the
current working directory. Use absolute paths or `cd` to the project root
first.

<!-- VELOTIC-LEGAL-START (INTERIM) -->
### Disclaimer
This sample code is not a Velotic product, is not supported by Velotic, and has not been reviewed for security. Velotic will not accept support cases for it and has no obligation to maintain, update or fix it. It was written for specific product versions at a specific point in time and may not work with other versions. You assume all risk of using it, including security risk.

### License
MIT License

Copyright (c) 2026 InnovatePro Management USA LLC d/b/a Velotic

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
<!-- VELOTIC-LEGAL-END -->
