# lmstudio.config

**Tune every model in your LM Studio library for long-context work, with a full backup of every change and one-click restore.**

lmstudio.config runs as a Windows desktop application or a local web app. It finds LM Studio on this computer or another one on your network and reads your downloaded models. It estimates the longest context window that fits your memory budget and lets you save per-model defaults for chat, API requests, `lms load` and just-in-time loading.

Before it changes anything, it saves the previous configuration in a local SQLite database. The History page lists every backup, apply and restore, and can put back any earlier state of one file or all of them.

## Windows desktop

Open **`build\bin\LMStudioConfig.exe`** after building, or copy the executable to another Windows x64 computer with WebView2. No separate Python installation is needed. Open **Connection** to check your LM Studio server, then choose **Scan library** on the Models tab. Review proposals before applying them. You can minimize the window during tests.

The Go + Wails application embeds the frontend. Go handles discovery, hardware and model inspection, optimization, settings, SQLite history, backup and restore, SSH, reports and CSV export. The desktop UI calls Go directly without opening a local HTTP port. The executable includes a private CPython runtime, LM Studio SDK and the existing benchmark and test worker. On first use it unpacks the worker under `%LOCALAPPDATA%\LMStudioConfig`. SSH targets still need Python 3 and key-based login.

When launched from this checkout's `build\bin`, the app uses the existing `data\settings.json` and `data\lmconfig.db`. An executable elsewhere uses an existing adjacent `data` folder containing either file, or defaults to `%APPDATA%\LMStudioConfig`. Set `LMCONFIG_DATA_DIR` to override this location. Close the web app before using the desktop app with the same data, especially during tests that swap model settings.

### Build the Windows executable

Use Go 1.23.5 or compatible, Wails CLI 2.11.0 and the standard 64-bit CPython 3.14 distribution. From PowerShell in the checkout run

```powershell
py -3.14 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-worker.txt
go install github.com/wailsapp/wails/v2/cmd/wails@v2.11.0
.\build-desktop.ps1
```

The build script regenerates the private SDK archive, runs the tests, then builds the standalone executable. A plain `wails build` without the `bundled` tag is for development and uses the checkout's virtual environment. The original `run.bat` and `run.sh` launchers remain available for the browser version on Windows, macOS and Linux.

Free and open source under the [MIT License](LICENSE): use it however you like, but keep the "Copyright (c) 2026 Digital Gods" notice in any copy or project that includes it. See [License](#license).

---

## What it does

| Step | What happens |
|---|---|
| **Find** | Scans this computer and your local network (the /24 subnet of each network adapter) for LM Studio's server on port 1234, or any ports you list, and fills in the URL. If it can't find it, type the URL in **Settings**. |
| **Read** | Lists every model and variant LM Studio knows about. For each one it reads the architecture from the model files (`config.json` for MLX/safetensors, the GGUF header for GGUF), the vendor's sampling defaults, and the per-model defaults LM Studio has saved now. |
| **Calculate** | Works out how much KV-cache memory each token of context costs for that exact architecture, then picks the longest context that fits your memory budget next to the model's weights (details below). |
| **Show** | For every model: the current and proposed context, a memory bar (weights, KV cache at full context, runtime overhead, against your budget) and every setting that would change, with the reason. |
| **Back up and apply** | Click **Apply selected**. The current files are saved to the database first; then the new files are written and read back to confirm. |
| **Restore** | **History** lists every snapshot. Undo a whole apply, restore one file, or roll back to any backup. Restores are recorded too, so they can be undone. |
| **Benchmark** (optional) | Loads a model with the proposed settings, runs a fixed ~3,000-token prompt, and reports load time, time to first token and tokens per second, then unloads it. This uses LM Studio's Python SDK; if it isn't installed, the app offers to install it and installs only after you confirm. |
| **Compare before vs after** (optional) | Benchmarks a model with its original settings and with the new ones, and charts generation speed, prompt processing, time to first token, context and memory side by side, so you can keep the new settings or revert with one click. |
| **Draft MTP** (optional) | For models with multi-token-prediction layers, measures speed with Draft MTP off and on, and lets you turn it on only if it actually helps on your machine. |
| **Draft models** (optional) | Finds smaller models in your library that can draft tokens for a bigger one (same vocabulary), and measures whether any of them actually speeds it up. |
| **Testing** (optional) | Runs a suite of tests on the models you pick, in the background: speed, real memory use, prompt reading, long-context recall, parallel requests, tool calling, JSON, instruction following, reasoning, coding and the speed-ups. |
| **Reports** | Charts that compare your models: fastest, best for agents, largest usable context, memory, quality, speed vs quality, load time, speed-up gains, variant face-offs and speed over time. Every chart has a table view and a CSV download. |

### How settings are chosen

The goal is the longest usable context for coding agents, tool use and long documents, without ever running out of memory.

1. **Memory budget.** By default 70% of RAM on Apple Silicon (unified memory) or of GPU VRAM elsewhere, capped at the macOS GPU wired-memory limit if you've set one. You can change the percentage or set a fixed number of GiB in Settings.
2. **KV cost per token, from the real architecture.** Only full-attention layers grow with context. Sliding-window layers (Gemma, GPT-OSS and others) and linear or recurrent layers (Qwen 3.5/3.8 and others) cost a fixed amount, so hybrid models get far more context than a naive estimate would give them. For GGUF models the app also asks LM Studio's own estimator (`lms load --estimate-only`), which knows about tensors that are streamed from disk rather than held in memory.
3. **Context.** The largest standard size (…, 128K, 192K, 256K, 384K, 512K, …) whose full KV cache fits the budget, never above the model's maximum or your context cap.
4. **KV-cache quantization, only when it helps.** For GGUF models, if the model's maximum context doesn't fit at 16-bit, the app switches the K and V caches to 8-bit (`q8_0`, near-lossless), but only if that actually buys a longer context. MLX KV quantization is experimental in LM Studio, so it stays off unless you turn it on in Settings.
5. **Sampling defaults.** Models that LM Studio has no curated defaults for (for example a GGUF downloaded straight from Hugging Face) get the vendor's recommended temperature, top-k and top-p from the model file. A value you've already set is never overwritten.

Flash attention and GPU offload are left on LM Studio's automatic settings. In LM Studio 0.4 these already turn flash attention on for Apple and NVIDIA GPUs and offload every layer when the model fits.

### What it writes, and what it never touches

- It writes only LM Studio's per-model default files: `~/.lmstudio/.internal/user-concrete-model-default-config/**/*.json`. The helper refuses any path outside that folder and any file that isn't valid JSON.
- Settings you added yourself (system prompt, seed, reasoning options and so on) are kept. Only the settings listed above are changed.
- Config files for models no longer in your library are left alone, though they're included in the backups.
- Your first scan of each machine automatically backs up every existing per-model config file.

---

## Browser version requirements

- **Python 3.10 or newer** on the computer that runs the app.
- **LM Studio 0.4 or newer.**
- If LM Studio runs on a **different** computer: **key-based SSH login** to it (a password login won't work), and **Python 3** on that computer. Python 3 ships with recent macOS once the Command Line Tools are installed, and with most Linux distributions.

## Install the browser version on Windows

1. **Install Python.** Download it from <https://www.python.org/downloads/windows/> and tick **"Add python.exe to PATH"** during setup, or run this in PowerShell:
   ```powershell
   winget install Python.Python.3.12
   ```
2. **Get the app.** Either clone it:
   ```powershell
   git clone https://github.com/Digitalgods2/lmstudio.config.git
   cd lmstudio.config
   ```
   or click **Code → Download ZIP** on GitHub and unzip it.
3. **Start it.** Double-click `run.bat`, or run it from a terminal:
   ```powershell
   .\run.bat
   ```
   The first run creates a private Python environment in `.venv`. Your browser then opens at **http://127.0.0.1:8765**.

OpenSSH is built into Windows 10 and 11. If `ssh` isn't recognised, add it under **Settings → System → Optional features → OpenSSH Client**.

## Install on macOS

1. **Install Python 3** if you don't have it. Either install Apple's Command Line Tools:
   ```bash
   xcode-select --install
   ```
   or install Python with Homebrew:
   ```bash
   brew install python
   ```
2. **Get the app:**
   ```bash
   git clone https://github.com/Digitalgods2/lmstudio.config.git
   cd lmstudio.config
   ```
3. **Start it:**
   ```bash
   ./run.sh
   ```
   The first run creates `.venv`. Your browser then opens at **http://127.0.0.1:8765**.

On Linux, follow the macOS steps; you may need your distribution's `python3-venv` package.

**Options** (both launchers): `--port 9000` uses a different port; `--no-browser` stops the browser from opening.

---

## Connecting to LM Studio

### LM Studio on the same computer

Open the **Connection** tab and click **Find LM Studio**, then **Use this**. That's all.

### LM Studio on another computer (for example a Mac mini on your network)

1. **Let the finder see it.** In LM Studio on that computer, open the **Developer** tab, start the server, and turn on **Serve on Local Network**.
2. **Turn on SSH there.** On a Mac, go to **System Settings → General → Sharing → Remote Login**. On Windows, install the **OpenSSH Server** optional feature.
3. **Set up key login once** from the computer that runs this app:
   - macOS or Linux:
     ```bash
     ssh-keygen -t ed25519        # press Enter at each prompt if you don't have a key yet
     ssh-copy-id user@192.168.1.20
     ```
   - Windows (PowerShell):
     ```powershell
     ssh-keygen -t ed25519
     type $env:USERPROFILE\.ssh\id_ed25519.pub | ssh user@192.168.1.20 "mkdir -p ~/.ssh && cat >> ~/.ssh/authorized_keys"
     ```
4. **Trust the host key** by connecting once by hand and answering `yes` after checking the fingerprint:
   ```bash
   ssh user@192.168.1.20
   ```
   The app never accepts unknown host keys by itself.
5. In the app, click **Find LM Studio**, then **Use this** next to that computer. In **Settings**, check the SSH login (`user@host`) and click **Save**. Then go back to **Connection** and click **Test connection**. Both boxes should turn green.

### Why SSH?

LM Studio's HTTP API can list and load models, but it can't save a model's default settings; those are files on the computer that runs LM Studio. To edit them remotely, the app pipes a small read/write helper (`lmconfig/agent.py`, standard library only) through SSH to that computer's `python3`. Nothing is installed there and nothing stays behind.

---

## Using it

1. **Models → Scan library.** The first scan also backs up every existing config.
2. Review each model's proposed context, memory bar and list of changes. Click **View current file** or **View proposed file** to see the exact JSON.
3. Tick the models you want to change (all changed ones are ticked by default) and click **Apply selected**.
4. LM Studio picks up the new defaults the next time each model loads. Models that are already loaded keep their current settings until they're reloaded.
5. To undo, open **History** and click **Undo this snapshot**, or restore a single file.

**Benchmark** loads a second copy of the model while it runs, so make sure there's room for it next to anything already loaded.

The **Speed summary** at the top of the Models page shows each model's newest measured generation speed at its current settings, what Draft MTP and draft models did for it, and the next thing worth trying. Click a model's name to jump to its card.

Hover over any button, option or field to see what it does.

### Background tasks and progress

Benchmarks, comparisons and test runs run in the background, one at a time. A panel at the bottom right shows each task's current step, a progress bar, the time so far and the time left, and has a **Stop** button. The browser tab's title shows the percentage too. You can switch tabs or close the page and come back: the task keeps running as long as the app's own window (`run.bat` or `run.sh`) stays open, and the computer running the app is kept awake meanwhile.

**Stop** unloads the test copy of the model at once, puts back any settings file the task had swapped, and keeps every result finished so far. If the app is closed in the middle of a task that had swapped a settings file, the next scan puts that file back and records it in History. Applying or restoring settings waits until no task is running.

### Testing

Open **Testing**, pick a preset (or tick tests yourself), pick models and click **Run tests**. Each test shows a time estimate for the models you picked, based on their measured speed; longer runs get a clear warning. The models are tested one at a time: each is loaded as a test copy next to whatever you already have loaded, then unloaded. Models you loaded yourself are left alone, and LM Studio refuses any load that won't fit in memory, in which case those tests are skipped with the reason.

| Test | What it measures | Preset |
|---|---|---|
| Generation speed | Tokens per second over three ~400-word answers, the spread between runs, time to first word and load time | Quick |
| Real memory use | The change in the computer's used memory with the model loaded at a 16K test context, next to the app's estimate. Skipped when you already have the same model loaded, because a test copy shares its weights | Quick |
| Instruction following | 7 exact format rules (one word, three bullets, lowercase, word limit, closing word, two sentences with a set opening, a sorted list) | Quick |
| Structured output (JSON) | 4 requests for JSON of a given shape, one needing escaped quotes and a backslash | Quick |
| Tool calling | 7 requests with three made-up tools: the right tool with valid arguments, two calls when two are needed, no call when none is needed, and asking rather than inventing missing details. Nothing is actually called | Quick |
| Prompt reading speed | Time to first word and reading rate for 1K and 8K-token prompts | Standard |
| Long-context recall (8K, 32K) | Hides three codes at 10%, 50% and 90% of a long document and asks for them back | Standard |
| Reasoning and maths | 10 short problems with exact answers | Standard |
| Coding | 6 "what does this code print?" questions, a Python function checked for valid syntax and name, and an SQL query. Code a model writes is never run | Standard |
| Several requests at once | Total and per-request speed with 1, 2 and 4 requests at the same time | Standard |
| Prompt reading at 32K | The reading test with a 32K-token prompt | Full |
| Long-context recall (128K, 256K) | The recall test at 128K and 256K, where the model and memory allow | Full |
| Draft MTP / draft-model speed-up | The same tests as the buttons on the Models page | Full |

Quality answers are graded by fixed rules in `lmconfig/suite.py`, with the model's thinking separated from its answer. The question sets are small, so treat the scores as a way to rank your own models, not as a substitute for published benchmarks. Every result is stored in the history database with its date; the reports use each model's newest result.

### Reports

**Simple reports** opens first. The app remembers whether you prefer Simple or Advanced. Choose a task to compare your models, narrow the list under **Choose models**, then select a name for its report card. **Print / Save PDF** opens the print dialog for the summary, current comparison and model card. Select a PDF destination to save a copy.

Simple reports use the latest attempt at each required test. A failed, skipped or missing measurement stays out of the ranking. Quick benchmarks appear separately because the prompt differs. The document comparison starts at the longest length with at least two valid results when available. You can change the length. **Choose missing tests** opens Testing for review and never starts a run by itself.

For speed, wait time and memory, differences under 5% count as close. For question tests, results within five percentage points count as close. The balanced comparison favors faster writing among those near the best average across all five question categories. Dates over 30 days old are flagged for review. Small test sets give limited evidence.

**Advanced reports** retains the four headline figures, sortable overview, detailed charts, adjustable scoring and CSV exports. It uses the latest successful measurements, which can include earlier attempts. The charts cover the following questions.

- **Fastest models**: generation speed, with the slowest and fastest run.
- **Prompt reading speed** and **Time to first word** at 1K, 8K and 32K tokens.
- **Largest context: allowed vs proven**: the model's maximum, your setting and the longest document in which it found all three codes.
- **Long-context recall map**: codes found at each length.
- **Memory footprint at your settings** (weights, KV cache and runtime against your budget) and **Measured vs estimated memory**.
- **Speed per GB of memory**.
- **Quality scorecard** by category (hover a cell to see which questions it missed) and **Speed vs quality**, which rings the models that nothing else beats on both.
- **Best for agents**: a weighted score from tool calling, recall, speed, context length and JSON/instructions. You can change the weights on the page.
- **Several requests at once**, **Load time**, **Speed-up gains** (Draft MTP, draft models, other variants), **Variant face-off** and **Speed over time**.

**Export all results (CSV)** downloads every stored result.

### Before vs after

Every model the app has changed gets a **Compare before vs after** button. It:

1. Saves a safety copy of the model's live settings file to History.
2. Writes the original settings (from the snapshot that changed them), loads the model, and runs two test prompts: a ~3,000-token summary and a short coding task.
3. Does the same with the new settings.
4. Puts the live file back exactly as it was, and reads it back to check.

The chart shows, for each setting file: generation speed (tokens/s), prompt processing speed, time to first token, context window and memory needed at full context. Differences within ±3% are shown as "about the same", because repeated runs of the same settings vary by about 2%. Speeds are measured at the same 8K test context for both, so they compare like with like; context and memory come from each file. Then click **Keep new config** or **Revert to original**. A revert is recorded in History, so it can be undone too. Click **Show as table** for the exact numbers.

If a model hasn't been changed yet, the comparison is between its current settings and the proposed ones.

### Draft MTP (multi-token prediction)

Some models ship small extra layers that draft several tokens at once, which the main model then checks. LM Studio calls this Draft MTP. Whether it helps depends on the model, the runtime and your hardware, so the app measures it instead of guessing:

- **Benchmark MTP** loads the model twice at 8K context (MTP off, then on), runs the same two prompts, and reports the speed change and how many drafted tokens were accepted.
- MTP is recommended only if LM Studio actually produced draft tokens *and* generation got at least 5% faster.
- **Use MTP** adds `llm.load.speculativeDecoding.draftMtp` to the proposed settings and re-sizes the context, because the MTP layers keep their own KV cache. Nothing is written until you click **Apply selected**.

For example, on an M5 Pro Mac mini, a Qwen 4 35B-A3B GGUF ran 8% faster with MTP (43% of drafts accepted), while Inkling 2 Mini (MLX) produced no draft tokens at all, so MTP did nothing for it on that runtime.

### Draft models (speculative decoding)

A small model that uses exactly the same vocabulary can guess the next few tokens, which the big model then checks in one step. The app finds these pairs for you:

- For every GGUF model it fingerprints the vocabulary and lists library models with the identical vocabulary that are at most half its size (LM Studio loads a draft model by its key, so only each model's selected variant counts).
- **Benchmark draft models** loads the model alone, then with each compatible draft (up to three), at 8K context with Draft MTP off, runs the same two prompts, and reports the speed change and how many drafted tokens were accepted. It changes no settings.
- A draft model is recommended only if generation got at least 5% faster. To use it, pick it under Speculative Decoding in LM Studio's settings for that model.

Draft models help most when the big model is dense and slow per token. For example, on an M5 Pro Mac mini, Qwen 3.5 0.8B made Qwen 4 35B-A3B about 30% *slower*: that model only uses about 3B of its weights per token, so the draft costs nearly as much as it saves. MLX models aren't offered draft models, because LM Studio's MLX engine refuses them for vision models and for models loaded with more than one parallel prediction.

## Settings reference

| Setting | Default | Meaning |
|---|---|---|
| LM Studio URL | `http://127.0.0.1:1234` | Where the LM Studio server is. |
| Ports to scan | `1234` | Ports the finder tries, for example `1234 1235`. |
| File access | This computer | Or **SSH** with `user@host`, optional port, optional key file, and the remote Python command. |
| Memory budget % | 70 | Share of RAM (unified memory) or VRAM the model and its full KV cache may use. |
| Memory budget GiB | 0 (off) | A fixed budget that overrides the percentage. |
| Context cap | 0 (model maximum) | Upper limit for every model, for example 131072. |
| GGUF KV quantization | Auto | 8-bit K/V cache only when it allows a longer context. |
| MLX KV quantization | Never | Same, for MLX models (experimental in LM Studio). |
| Theme | System | Picker in the top-right corner: System (follows your OS), Light, Dark, Charcoal or Midnight. Remembered between runs. |

## Browser version security

- The web UI listens on **127.0.0.1 only**, so it can't be reached from your network.
- Every API call needs a random token, created fresh on each start, that lives in the page. Other websites can't read it, and requests whose `Host` or `Origin` doesn't match are refused. This blocks cross-site request forgery and DNS-rebinding attacks.
- A strict Content-Security-Policy is applied, and the page never inserts model names or file contents as HTML.
- SSH runs in batch mode with key authentication only. The app never asks for, stores or sends a password, and never accepts unknown host keys. SSH targets and the remote Python command are checked against strict patterns, so option or shell injection is rejected.
- The remote helper writes only `.json` files inside LM Studio's per-model config folder, and checks that every file is valid JSON before writing any of them.
- The SDK is installed only after you confirm, with a pinned version range (`lmstudio>=1.5,<2`), into the app's own `.venv`.
- Your settings and history are stored in `data/` next to the app. That folder is git-ignored and never leaves your computer.

## Limitations

- **MLX memory estimates come from architecture math.** LM Studio's own estimator doesn't yet account for context length with MLX models. MLX allocates the KV cache as it's used, so a long context limit costs memory only once a conversation actually gets that long.
- **Parallel sessions.** LM Studio can run several requests per model at once (4 by default). The budget is sized for one session using the full context; if several long agent sessions hit the same model at the same time, lower the budget or the context cap.
- **Unusual architectures** (for example looped-layer models) are estimated conservatively and marked *low confidence* in the UI.
- **Variants that aren't selected are loaded by file name.** When a model has several variants (for example 4-bit and 8-bit), `lms load` only loads the one selected in **My Models**, so the app loads the others by their file or folder name through the SDK. Their Draft MTP test switches MTP in the variant's settings file for the test (backed up first, put back afterwards). Draft-model tests still need the selected variant. The app doesn't change which variant is selected; when another variant measures at least 5% faster, the speed summary tells you so you can select it in LM Studio.
- **Benchmark loads at the proposed context.** For a GGUF model that means reserving the full KV cache, so LM Studio may refuse the load if other models are using the memory. The MTP, draft-model and before/after tests use an 8K test context instead.
- **Draft MTP** is never turned on automatically: you choose it after benchmarking.
- **Draft models** are benchmarked for GGUF models only, and the app doesn't set them: you pick one in LM Studio if the benchmark recommends it.
- **Test results depend on what else is running.** Tests load a second copy of each model next to whatever you have loaded, so speeds are measured under your real conditions. For the cleanest numbers, unload other models in LM Studio first. Memory is measured for the whole computer, so other apps can nudge it.
- **Times are estimates.** Models that think before answering can take several times longer than the estimate on the quality tests, and the 128K and 256K recall tests can take many minutes each on slower models.
- **Comparisons briefly swap the settings file.** While a comparison runs (about a minute), don't load that model in LM Studio yourself, or it may pick up the "before" settings. The app waits a few seconds after each swap, because LM Studio can load the previous file if a model loads immediately after the file changes. Comparisons measured before that fix are marked on their card and left out of the speed summary.

## Development

```bash
python -m unittest discover -s tests -v
```

GitHub Actions runs them on Windows and macOS with Python 3.10 and 3.13 on every push. The tests cover the KV-cache maths, the optimizer's decisions, GGUF header parsing, the helper's path-safety checks, apply/restore round trips, the server's security guards, the background task runner, and every quality question's grading rule (a right and a wrong answer for each). They use only the standard library.

```
lmconfig/
  agent.py        helper that runs on the LM Studio machine (probe, estimate, read and write configs)
  transport.py    runs the helper in-process or over SSH
  optimizer.py    KV-cache model and per-model proposals
  discovery.py    LM Studio finder
  db.py           SQLite snapshot history
  sdk_support.py  SDK detection, install, benchmarks, Draft MTP, draft models and before/after comparisons
  suite.py        the test suite: tests, question sets and their grading rules, time estimates
  jobs.py         background tasks with progress, time left and stop
  server.py       local web server and JSON API
  static/         the web UI (HTML, CSS, JS)
run.bat / run.sh  launchers
```

## License

lmstudio.config is free and open source under the **MIT License**. The full text is in the [LICENSE](LICENSE) file.

Copyright (c) 2026 Digital Gods

In plain terms:

- **You may** use it, copy it, change it, share it and include it in your own projects, including commercial ones, free of charge.
- **You must** keep the copyright line above ("Copyright (c) 2026 Digital Gods") and the license text with every copy you share and in any project that includes all or a substantial part of this code, whether you've changed it or not.
- **No warranty:** the software comes as is, and the authors are not liable for any problem it causes.

This summary is for convenience. If it differs from the [LICENSE](LICENSE) file, the LICENSE file is what applies.
