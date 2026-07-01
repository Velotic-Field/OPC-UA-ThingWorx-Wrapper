# OPC-UA → ThingWorx bridge — install & run

A short, copy-paste guide to **installing and running** the bridge using the
helper scripts in this folder. Every command here is run **from this
`OPC-UA-Bridge/` root folder**.

> For the full design, config-file reference, and the discover→export→import
> pipeline in depth, see [README.md](README.md). This file is just the
> install / how-to-run quickstart.

---

## Layout

```
OPC-UA-Bridge/              <- run everything from here
  opcua_bridge/             <- the Python package (python -m opcua_bridge)
    bridge.py reader.py pusher.py ...
    config/                 <- bridge.yaml, mapping.yaml, discover.yaml, export_twx.yaml
    out/                    <- generated TWX import XML
  twCSdk.dll                <- native SDK + the two OpenSSL DLLs
  libcrypto-3-x64.dll  libssl-3-x64.dll
  install.ps1  install.sh   <- setup
  run.ps1      run.sh       <- launch
  _env.ps1     _env.sh      <- internal: locates the venv + wrapper (don't run directly)
```

This folder sits next to two siblings under a shared parent:

```
<parent>/
  .venv/                    <- shared virtual environment
  ThingWorx Python wrapper/ <- the `thingworx` library (auto-discovered)
  OPC-UA-Bridge/            <- you are here
  Python Edge ML/
```

The scripts **auto-discover** the shared `.venv` and the sibling wrapper
project, so you don't need to hard-code any paths.

---

## 1. Install

**Windows (PowerShell):**

```powershell
.\install.ps1
```

**Linux / macOS (bash):**

```bash
chmod +x install.sh run.sh
./install.sh
```

This creates/reuses the shared `.venv` at the parent folder, finds the sibling
**ThingWorx Python wrapper** (or its built wheel) and installs it with the `opc`
extra (`asyncua`, `pyyaml`), then checks that the three native SDK DLLs
(`twCSdk.dll`, `libcrypto-3-x64.dll`, `libssl-3-x64.dll`) are present here.

Flags: `-Recreate` / `--recreate` to rebuild the venv, `-Python` / `--python` to
choose the base interpreter.

---

## 2. Run

The launcher accepts a command (default `bridge`). It makes the `opcua_bridge`
package importable, points the SDK loader at this folder, and runs from here so
the default `opcua_bridge/config/` paths resolve.

**Windows:**

```powershell
.\run.ps1               # run the live bridge
.\run.ps1 discover      # 1) walk the server -> opcua_bridge/config/mapping.yaml
.\run.ps1 export        # 2) mapping.yaml -> importable XML in opcua_bridge/out/
.\run.ps1 import        # 3) push the XML into ThingWorx (ordered)
```

**Linux / macOS:**

```bash
./run.sh                # run the live bridge
./run.sh discover
./run.sh export
./run.sh import
```

Extra arguments pass straight through, e.g.:

```powershell
.\run.ps1 bridge --log-level DEBUG
```

Stop the running bridge with `Ctrl+C`, or type `q` + Enter.

---

## 3. First-time pipeline

Before the live bridge has anything to push, build the mapping and create the
matching entities in ThingWorx:

1. Edit `opcua_bridge/config/bridge.yaml` — set your OPC-UA endpoint and
   ThingWorx host/port/app-key.
2. `.\run.ps1 discover` — generates `opcua_bridge/config/mapping.yaml` from the
   live OPC-UA address space.
3. Review/trim `opcua_bridge/config/mapping.yaml`.
4. `.\run.ps1 export` — renders the import XML into `opcua_bridge/out/`.
5. `.\run.ps1 import` — creates the Project, DataShapes, Things, and Network in
   ThingWorx (in the required order).
6. `.\run.ps1` — run the live bridge; values now flow OPC-UA → ThingWorx.

---

## 4. Troubleshooting

| Symptom | Fix |
|---|---|
| `Failed to load ThingWorx C SDK library` | Ensure all three DLLs (`twCSdk.dll`, `libcrypto-3-x64.dll`, `libssl-3-x64.dll`) are in this folder. The launcher sets `TWCSDK_LIB_PATH` here automatically. On Windows the OpenSSL pair is required. |
| `ModuleNotFoundError: opcua_bridge` / `thingworx` | Run via `run.ps1`/`run.sh` (they set `PYTHONPATH` and find the wrapper), or re-run `install.*`. |
| Install can't find the wrapper | The script looks for a sibling folder with `pyproject.toml` + `thingworx/`, or a sibling `dist/thingworx_python-*.whl`. Keep the wrapper next to this folder. |
| `connect()` hangs | TLS/cert mismatch — set `self_signed_ok: true` for dev TLS, or `encryption: false` for port 8016 in `bridge.yaml`. |

See [README.md](README.md) for the complete reference.
