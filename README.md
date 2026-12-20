# lmstudio.config

A local web app that finds your LM Studio, reads every model in its library, and writes a tuned per-model configuration for each one. Every configuration it replaces is first saved to a local SQLite database, so any earlier setup can be restored with one click.

Runs on Windows, macOS and Linux. It needs Python 3.10 or newer and nothing else; the core uses only the standard library.

## What it does

- **Finds LM Studio.** Scans this computer and the local network for an LM Studio server (port 1234 by default) and fills in the URL for you. If the scan doesn't find it, enter the host and port in **Settings**.
- **Reads your library.** Lists every downloaded model and variant, along with each model's architecture (layers, attention layout, KV heads, sliding windows, experts) and the per-model defaults LM Studio currently has saved.
- **Calculates settings.** Works out the KV-cache cost per token from each model's own architecture, then picks the largest context window that fits your memory budget alongside the weights. It also turns on flash attention and full GPU offload for GGUF models, adds KV-cache quantization only where it's needed to reach long contexts, and fills in the vendor's sampling defaults where LM Studio has none.
- **Backs up before it writes.** The current config of every model is saved to `lmconfig.db` before anything changes. The **History** page shows every snapshot and restores any of them. A restore backs up the current state first, so it can be undone too.
- **Benchmarks (optional).** Loads a model with the proposed settings and measures time to first token and tokens per second. This needs the LM Studio Python SDK (`lmstudio`); if it's missing, the app offers to install it and installs only after you confirm.

## Why it uses SSH for remote machines

LM Studio's HTTP API can list and load models, but it can't save a model's default settings. Those live in files on the machine that runs LM Studio (`~/.lmstudio/.internal/user-concrete-model-default-config/`). So:

- **LM Studio on this computer:** the app reads and writes those files directly.
- **LM Studio on another computer:** the app uses OpenSSH (built into Windows 10+, macOS and Linux) to run a small helper script there with that machine's `python3`. Key-based SSH login must already work, for example `ssh user@host` with no password prompt.

Because the settings are saved in LM Studio's own files, they apply wherever the model gets loaded: LM Studio's UI, the API, `lms load` and just-in-time loading.

## Quick start

```bash
# Windows
run.bat

# macOS / Linux
./run.sh
```

The launcher creates a `.venv`, starts the server and opens http://127.0.0.1:8765 in your browser.

## Safety

- Nothing is written until you click **Apply**, and every apply is preceded by a backup.
- Settings you added yourself that the optimizer doesn't manage are kept as they are.
- Configs for models that are no longer in your library are never touched.
