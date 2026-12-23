# lmstudio.config | Feature inventory and demo notes

Reviewed against local revision `bc3f339` on `feature/go-wails`. This is a production reference for the presenter and editor. The main video follows one decision and leaves the more specialized features for close-ups or follow-up tutorials.

## 1. Launch and navigation

- **Windows desktop.** Launch `LMStudioConfig.exe`. Go and Wails host the interface in WebView2. The bundled build includes its own Python runtime and LM Studio SDK for test and benchmark work. The first launch extracts these locally. No separate local Python installation is needed for the bundled build.
- **Browser edition.** The original Python launchers remain available on Windows, macOS and Linux. The web server defaults to loopback port 8765 and checks the session token, host and origin. The desktop interface calls Go directly. The browser edition offers to install the optional SDK with confirmation.
- **Six tabs.** Models, Testing, Reports, Connection, Settings and History. The desktop app brings an existing instance forward on a second launch. Hover help explains individual controls.
- **Five themes.** System, Light, Dark, Charcoal and Midnight. The theme and preferred report view are remembered.
- **Local persistence.** Settings use JSON. History, preferences, results and recovery records use SQLite. The checkout build reuses the project's data directory. A relocated executable can use existing adjacent data or the user's app data folder. An environment override is available. Avoid operating both editions against the same data at once.

## 2. Connection and Settings

- Find LM Studio locally and on the local network. Discovery checks private IPv4 neighborhoods, normally port 1234, with configurable ports. It recognizes v1 and older v0 model-list responses, lists loaded models and removes duplicate local addresses.
- Choose a discovered host or enter the server URL manually. The connection test reports the HTTP service and file access separately. A working server connection alone does not grant access to per-model settings.
- For another machine, configure an SSH login, optional port, identity file and remote Python command. The remote host needs working key authentication, trusted host keys and Python 3. The helper is sent over SSH. The app can identify a machine across address changes and associate its history with that machine.
- Set a memory percentage, a fixed GiB allowance that overrides it, or a maximum context. Separate GGUF and MLX cache controls offer Auto or Never. Default memory share is 70%. GGUF defaults to Auto and MLX to Never.
- Discovery is user initiated. Avoid showing real addresses, machine names, usernames, private key locations or filesystem paths in public footage.

## 3. Models and optimization

- Scan LM Studio's library, including configured downloads, default folders and bundled models. Match hub entries to concrete files and folders. Use the CLI library list when available and fall back to files when needed. Show missing downloads, unavailable drives, embedding models and leftover configs.
- Identify multiple versions of a model and the one selected in LM Studio. Show model name, file, format, architecture and parameter information where available. Read GGUF headers and safetensors/MLX configuration and tensor metadata.
- Detect system memory, NVIDIA memory where available, and Apple unified memory and wired limits where supported. A manually set budget can fill gaps in detection.
- Estimate the space needed for weights, vision projection files, working memory and runtime overhead. Account for full, sliding, recurrent and linear attention, latent attention, reused layers and optional prediction layers. Show the source, confidence and warnings. Estimates for unusual models can be uncertain.
- Prefer a usable LM Studio GGUF estimate from two context lengths when available. Otherwise use architecture information. Select a practical context step, respecting model maximum and user cap. Warn when even the minimum may exceed the budget. With unknown cache cost or budget the app can leave context unchanged.
- Use 8-bit cache storage only when allowed and useful for reaching a longer context. Existing cache overrides may be removed to return to default precision. Experimental MLX cache quantization is opt-in. The model's downloaded weights are not re-quantized.
- Fill missing vendor temperature, top-k and top-p values from applicable GGUF files outside hub defaults. Keep existing user sampling choices, prompts, seeds and unrelated fields. No automatic changes to GPU offload or flash attention.
- Review current and proposed context, memory bars, changes with reasons, and both JSON texts. Changed versions start checked. Select individual changes at the model-file level, apply one model or apply selected models after confirmation. The defaults take effect on the next load.
- The speed summary links to model cards, shows recent relevant measurements and suggests a next experiment. A version at least 5% faster may be flagged. Changing which version LM Studio selects remains a manual choice.

**Important distinction.** The budget models one full-context session. Multiple long sessions, existing workloads and reserved memory affect real results. A context limit is capacity. Recall tests measure the ability to retrieve particular details.

## 4. History and recovery

- The first scan of a machine automatically records existing per-model configs. Manual backups are available. Backups include configs for absent models, which normal optimization leaves alone.
- Apply checks the live file against the scan. A stale scan or changed target calls for a rescan. The app records before/after text before writing, checks JSON and destination paths, replaces files using temporary files and verifies the result.
- History shows dated snapshots, target, operation, notes, file counts and file-level changes. Inspect before/after text. Restore a file, undo a batch or restore a backup. Restoring a file that originally did not exist can remove it. Restores create new history, so they can be undone.
- Cross-machine restores receive a warning. Work that temporarily swaps a config records a safety copy and pending restore. The next scan can recover an interrupted swap. Active jobs block conflicting operations.
- These are configuration backups. They do not copy model weights, chats or the whole computer.

## 5. Benchmarking and optional speed features

- **Benchmark.** Load a test copy with proposed settings, run a fixed prompt of roughly 3,000 tokens, measure loading, first response and generation speed, then unload it. Existing models may occupy memory and prevent the test copy from loading.
- **Before and after.** Compare current versus proposed settings, or recover the prior state from the most recent matching apply. The app temporarily swaps files, waits for changes to settle and restores them. Inspect charts and tables for reading, writing, first response, context and memory. The comparison uses an 8K test context. Avoid loading the same model manually during a swap.
- **Draft MTP.** Detect extra prediction layers and missing weights. Compare off and on using summary and code prompts, inspect accepted drafts, speed gain and recommendation. Choosing MTP changes the proposal and includes its memory cost. Apply is separate. Tests of other variants can temporarily swap a settings file.
- **Draft models.** For eligible GGUF variants, compare running alone with up to three smaller selected GGUF candidates with matching vocabulary fingerprints and at most half the target's estimated weight size. Compare speed and acceptance. The user chooses a recommended draft in LM Studio. The app does not enable one automatically.
- Draft and MTP benchmarks use 8K context. Improvements below 5% are treated cautiously. A result is specific to the model, hardware and workload tested.

## 6. Testing and background work

Choose Quick, Standard, Full or a custom set. Select all models, selected versions only, none or individual files. The app shows likely duration, applicability, skip explanations, long-run warnings and past runs. Estimates use measured speed where available. Tests can take minutes or hours.

| Preset adds | Test | What the viewer should understand |
|---|---|---|
| Quick | Generation speed | Three answers show average speed and variation, first response and loading. |
| Quick | Real memory use | Change in whole-computer memory at 16K versus the estimate. Shared weights can invalidate this measurement. |
| Quick | Instruction following | Seven exact rules such as length, case and formatting. |
| Quick | Structured output | Four JSON exercises check structure, types, values and escaping. |
| Quick | Tool calling | Seven simulated requests check tool choice and arguments. No real tools run. |
| Standard | Prompt reading | Reading rate and delay before an answer at 1K and 8K. |
| Standard | Recall | Find three hidden codes around 10%, 50% and 90% through 8K and 32K inputs. |
| Standard | Reasoning | Ten short logic, math and related questions. |
| Standard | Coding | Six output predictions, a Python syntax and signature check, and a SQL check. Generated code is never executed. |
| Standard | Multiple requests | Total and individual speed at one, two and four requests. |
| Full | Longer prompt reading | Reading speed and first response at 32K. |
| Full | Longer recall | Retrieval at 128K and 256K when the model and available memory permit. |
| Full | Draft MTP | Compare built-in extra prediction layers off and on. |
| Full | Draft models | Compare eligible smaller helpers against the model running alone. |

Standard includes Quick. Full includes both. Fixed grading makes these useful repeatable checks. The small sample sizes limit broader conclusions.

- Jobs queue one at a time. The progress panel shows stage, elapsed time, estimated time left, progress, logs and Stop. Switch tabs or minimize while working. Keep the desktop app open. It attempts to keep Windows or macOS awake.
- Completed results are retained if stopped. The runner attempts to unload its own test copy and restore temporary changes. The app records failed, skipped, cancelled and interrupted work. Other loaded models and computer activity can affect timings.

## 7. Simple reports

- Default view with four summary cards for writing speed, coding, long documents and automation. Close results can include an explanation of which tied option writes faster.
- Compare any subset of versions across eight priorities. Everyday tasks use instructions and reasoning. Coding uses coding exercises. Documents use the same recall length. Automation uses tools, JSON and instructions. Writing speed estimates time for 500 tokens. Starting quickly uses first response at 8K. Memory compares measured increases. Balance combines five question categories and writing speed.
- The initial document length is the longest with at least two valid measurements, falling back to 32K. Approximate English word counts are illustrative. Document lengths can be changed.
- The latest attempt determines eligibility. Failed or missing results stay out of rankings. A measured zero is a real result. Separate benchmark prompts stay out of suite rankings. Mismatched contexts or question counts can block a recommendation. Results over 30 days old are flagged.
- Differences under 5% on rate comparisons and up to five percentage points on accuracy are treated as close. Balance favors faster writing within five points of the highest average. These are display rules, not statistical confidence tests.
- Model cards give strengths, limitations, test grades and counts, timing, capacity, retrieval by length, measured versus estimated memory, budget warnings and drafting results. Question grades start at 90% for Excellent, 75% for Good and 50% for Mixed.
- Review missing tests before running them, jump to model settings, compare versions, open the relevant advanced chart, read a guide to each chart or expand the glossary. Print the summary, comparison and model card through the print dialog, including a PDF destination where available.

## 8. Advanced reports

The original view remains accessible. It can use previous successful results and separate benchmarks where indicated. Its adjustable agent score treats missing components as zero. That score and the Simple automation comparison answer different questions.

| # | View | Purpose |
|---|---|---|
| 1 | Overview leaderboard | Sort key metrics and see leading values. |
| 2 | Fastest models | Compare writing speed and its measured range. |
| 3 | Prompt reading speed | Compare input processing by length. |
| 4 | Time to first word | Compare delays before answers begin. |
| 5 | Largest context | Separate model maximum, current setting and successful recall. |
| 6 | Long-context recall map | Inspect details found at each length. |
| 7 | Memory footprint | See weights, working memory, overhead and budget. |
| 8 | Measured vs estimated memory | Compare actual system change with the estimate. |
| 9 | Speed per GB | Compare output relative to model weight size. |
| 10 | Quality scorecard | Inspect results by category and missed items. |
| 11 | Speed vs quality | Look for fast, accurate options and competing trade-offs. |
| 12 | Best for agents | Adjust the importance of tools, recall, speed, context and formatting. |
| 13 | Several requests at once | Compare combined throughput as demand increases. |
| 14 | Load time | Compare startup delays. |
| 15 | Speed-up gains | Inspect MTP, draft-model and alternative-version gains or losses. |
| 16 | Variant face-off | Compare versions in the same model family. |
| 17 | Speed over time | Look for changes across repeated speed tests. |

Refresh, filter selected versions, navigate by report, inspect hover details, switch supported charts to tables and export available CSV data. The Windows desktop offers a native save dialog.

## Traceability

Working references include `README.md`, `desktop.go`, `models.go`, `optimizer.go`, `scan.go`, `transport.go`, `history.go`, `reports.go`, `lmconfig/catalogue.json`, `lmconfig/suite.py`, `lmconfig/sdk_support.py`, `lmconfig/jobs.py` and the four frontend files under `lmconfig/static` that define navigation and reports. The included video plan uses a subset of this inventory.
