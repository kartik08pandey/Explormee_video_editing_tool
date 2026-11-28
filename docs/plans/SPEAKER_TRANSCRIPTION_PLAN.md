# Implementation Plan: Local Speech-to-Text + Speaker Labels with VibeVoice-ASR

Status: **proposed (rev 3)**, no code written yet.
Rev 3 change: **replaces the Parakeet + Nemotron/Sortformer two-model design** with Microsoft's **VibeVoice-ASR** family. It produces *who* (speaker), *when* (timestamps) and *what* (text) in one model and one pass, and has ggml/C++ runtimes that run natively on Windows and macOS. The NeMo, ONNX and alignment work from rev 2 is dropped.

Legend: ✅ read from model cards / READMEs / papers on 2026-10-17. ❓ unverified, must be confirmed in the Phase 0 spike before relying on it.

---

## 0. Target use (confirmed 2026-10-17)

| Item | Value |
| --- | --- |
| Test machine | Windows 11, Intel i5-12450H (8 cores / 12 threads, AVX2), **16 GB RAM**, RTX 3050 4 GB. **CPU only** for the first round. |
| Speakers | Always **2**. |
| Content type A | **Sessions, ~1 hour** (indoor meeting recordings; local samples are 45 min and 71 min, 16 kHz mono AAC). |
| Content type B | **Street shoots, ~10 min**, outdoor noise. |
| First model to test | **VibeVoice-ASR-BitNet on CPU.** The 7B tier is deferred until BitNet results are in. |

### Phase 0 results: BitNet on CPU, Windows (2026-10-17)

Setup: VibeASR.cpp @ `c4334009` built with w64devkit 2.10.1 (GCC 16.2, `-static`, so no DLLs needed), models from `microsoft/VibeVoice-ASR-BitNet` (VAE I8_S 0.70 GB + LM I2_S/Q6_K 0.99 GB). Spike folder `C:\Users\karti\Desktop\vibeasr-spike` was deleted on 2026-11-28 when the feature was parked. Test clips: a 38.6 s two-voice English clip made with Windows TTS (David/Zira, 6 known turns), and slices of the 45-min session recording.

| Check | Result |
| --- | --- |
| Builds and runs on Windows CPU | ✅ Yes (MinGW, static `asr_infer.exe`, 5.7 MB). |
| **Speaker labels + timestamps** (`--prompt-format json`) | ❌ **No.** The model emits end-of-sequence immediately (1 token, empty output) with greedy and with sampling, with and without `--context`. **R1 confirmed: BitNet is transcript-only.** |
| Plain transcript (`--prompt-format text`) | ✅ Word-perfect on the English TTS clip. No timestamps, no speaker turns. |
| Session audio (30 s slice) | ⚠️ Garbled with repetition loops ("This is not a matter of asking you to ask me" ×4) and mangled non-English words. The session seems to be partly non-English; BitNet's listed languages are en/zh/fr/it/ko/pt/vi only. |
| **Max clip length** | ❌ The VAE encoder allocates its whole compute arena up front, ≈ **0.24 GB per second of audio**: 30 s ≈ 7 GB OK, 38.6 s = 9.3 GB (fails when other apps use RAM), 60 s = 14.3 GB, 10 min = 138 GB. On 16 GB, **chunks must be ≤ ~25 s.** Upstream's own demo uses 10 s chunks with 2.5 s overlap. |
| Speed, 38.6 s clip, i5-12450H | RTF **0.60 at 4 threads**, 0.69 at 6, 0.85 at 8, 1.58 at 10 (E-cores and hyper-threads hurt). ~70% of the time is the VAE encoder. Estimated 1-h session ≈ 36 min, 10-min street shoot ≈ 6 min. |

**Conclusion:** BitNet on VibeASR.cpp can't produce speaker labels or timestamps. It works only as a short-chunk, English-centric plain transcriber. Speaker labels need the **7B VibeVoice-ASR** (vibevoice.cpp), which is the next spike.

Consequences: `--max-speakers` defaults to 2 (folding any extra speaker the model invents). Sessions over 60 min must be chunked (§5.3), and with only 2 speakers, cross-chunk speaker re-linking is a 2×2 choice that can be resolved with a simple heuristic or a one-click "swap speakers" in the UI. Street shoots fit in one pass on either tier.

## 1. Decisions taken in this plan

| # | Decision | Why |
| --- | --- | --- |
| D1 | **One model family: VibeVoice-ASR.** No separate diarizer, no word-to-speaker alignment step. | ✅ The model is trained to emit `[{"Start","End","Speaker","Content"}, …]` directly. That removes the hardest and most fragile part of rev 2. |
| D2 | **Default tier "Fast": VibeVoice-ASR-BitNet** (Qwen2.5-1.5B decoder, ternary weights, 1.58 GB) on **VibeASR.cpp** (`asr_infer`). | ✅ MIT, CPU-only by design, AVX2 (x86) + NEON (ARM) kernels, benchmarked on Apple M4 (RTF ≈ 0.2 at 4 threads) and Intel i7-13700 (≈ 0.37). Runs on any laptop, no GPU needed. ❓ Whether it emits speakers/timestamps (see §2, risk R1). |
| D3 | **Quality tier "Accurate": VibeVoice-ASR 7B** (Q4_K / Q8_0 GGUF) on **vibevoice.cpp** (`vibevoice-cli asr`). | ✅ Documented JSON output with `Start/End/Speaker/Content`; 60-min single pass; ggml backends (CPU, CUDA; Metal/Vulkan via ggml ❓). Used when speaker labels matter most or when BitNet can't produce them. |
| D4 | **Both tiers are native binaries in `bin/`, called as subprocesses.** | Same pattern as FFmpeg in the editor: no torch, no venv, cancel via `register_proc`, GPU memory freed on exit. |
| D5 | **We build and publish the binaries ourselves** (GitHub Actions → this repo's Releases), pinned to upstream commits, SHA-256 checked on download. | ✅ Neither upstream project publishes prebuilt releases. Users must not need CMake/MinGW. |
| D6 | **Reference backend: Hugging Face Transformers `VibeVoiceAsrForConditionalGeneration`**, dev-only. | ✅ Official, documented output format. Runs on Windows/macOS/Colab with torch. Produces golden outputs for the C++ tiers. Not shipped. |
| D7 | **Code in `speech/` in this repo, standalone CLI first, editor integration after.** Python side needs only the standard library + `numpy`/`soundfile` (for silence detection when chunking). | Keeps one repo and one launcher; runs on the editor's existing Python. |
| D8 | **Models downloaded on first use** into git-ignored `models/`. | No large files in git. Both models are **MIT**, no HF login/terms expected ❓. |

## 2. What the research established

| Topic | Finding | Effect on plan |
| --- | --- | --- |
| Base model | ✅ VibeVoice-ASR (~7B LLM + acoustic/semantic tokenizers, 24 kHz input, 7.5 Hz tokens). Up to **60 min in one pass** within 64K tokens; joint ASR + diarization + timestamps; 50+ languages with code-switching; **hotwords/context prompt**; MIT. | One call gives everything the clipper needs. Hotwords become a user feature (names, jargon). |
| Output | ✅ JSON-like string: `[{"Start":0,"End":15.43,"Speaker":0,"Content":"…"}, …]`. Segment-level only, **no word timestamps**. | Data contract is segment-based (§4). SRT cue splitting is approximate inside a segment. |
| BitNet model | ✅ VAE encoder I8_S (0.65 GB) + LM I2_S/Q6_K (0.92 GB). WER 1–4 pts worse than 7B on most sets (e.g. LibriSpeech-clean 2.41 vs 2.17), but much worse on meetings (AISHELL4 27.5 vs 19.8, AMI-ihm 21.4 vs 17.4). Tested only on **5–40 s clips**; **offline only**; **no DER reported**. | Good for clean single-speaker content. Multi-speaker meetings likely need the 7B tier. Long-audio behaviour unknown → spike. |
| BitNet speakers | ⚠️ The VibeASR.cpp Gradio demo runs `asr_infer … --prompt-format text` and treats stdout as **plain text**; a JSON path exists only in its streaming merge code. A third-party tutorial states the C++ binary is raw-text only. | **Biggest open question (R1).** If BitNet can't emit speakers/timestamps, the Fast tier becomes "transcript only" and speaker features require the 7B tier. |
| VibeASR.cpp platforms | ✅ CMake + GCC/Clang. **Windows: MinGW-w64 only, MSVC unsupported**; macOS via Xcode CLT; no GPU path. CLI: `--vae-model --lm-model --audio -t --max-tokens --greedy/--temperature --top-p --context --prompt-format`; timing on stderr. | Build in CI with MinGW (Windows) and clang (macOS arm64). |
| vibevoice.cpp platforms | ✅ ggml port (MIT). `vibevoice-cli asr --model … --tokenizer … --audio … [--max-new-tokens]`, JSON on stdout. CUDA via `VIBEVOICE_BACKEND=cuda`. 68.5 s sample: CPU Ryzen 9950X3D Q4_K RTF 2.2, CUDA GB10 RTF 0.41. Windows/macOS builds not documented. Models on HF `mudler/vibevoice.cpp-models` (Q8_0 ≈ 13 GB). | 7B on **CPU is slower than real time** even on a top desktop CPU. Needs a GPU (CUDA) or Apple Metal to be practical. ❓ Windows build, Metal support. |
| Alternative runtime | ✅ `Ar4ikov/vibevoice.c` merged BitNet support (2026-09-19): AVX2/VNNI/NEON CPU kernels **plus CUDA** (sm_80+, RTX 3050 = sm_86), **MSVC Windows build tested**, RTX 3090 RTF ≈ 0.01 on a 32-min file using 4.2 GB VRAM, CPU ~2× faster than VibeASR.cpp. | Strong candidate to replace VibeASR.cpp as the Fast-tier runtime on Windows. Evaluated in Phase 0. |
| 7B on 4 GB VRAM | Q4_K weights ≈ 4.5 GB (CrispASR figure) > RTX 3050's 4 GB. | 7B on the Windows laptop = CPU (slow) or partial offload ❓. On the M5, unified memory makes it viable if RAM ≥ 16 GB ❓. |
| Licences | ✅ Models MIT; VibeASR.cpp MIT; vibevoice.cpp MIT (code); vibevoice.c ❓. | `speech/LICENSES.md` with MIT notices. Much simpler than rev 2. |

## 3. Architecture

```
               ┌───────────────── speech/ (pure Python, py3.10+) ──────────────────┐
video/audio ──►│ audio/extractor   FFmpeg → 24 kHz mono 16-bit WAV                  │
               │ chunker           only if duration > tier limit (see §5.3)          │
               │ backends/                                                          │
               │   bitnet_cpp  → subprocess bin/asr_infer[.exe]       (Fast)        │
               │   vibevoice_cpp → subprocess bin/vibevoice-cli[.exe] (Accurate)    │
               │   hf_reference  → py + torch, dev-only               (golden)      │
               │ parser            tolerant JSON-ish → list[Segment]                │
               │ postprocess       validate, clamp, de-dup, merge, relabel          │
               │ writers           transcript.json / .srt / .txt                    │
               └────────────────────────────────────────────────────────────────────┘
```

Selection: `--tier fast|accurate|auto`. `auto` = `accurate` if a supported GPU/Metal is available and the model is installed, else `fast`. Each backend declares capabilities (`speakers`, `timestamps`, `max_seconds`, `devices`) so the pipeline adapts. For example, if `fast` has `speakers=False`, the output says so and the UI hides speaker features.

### Layout

```
speech/
├── pyproject.toml           # core deps: numpy, soundfile; extras: [reference] (torch, transformers), [dev]
├── README.md, LICENSES.md
├── speech/
│   ├── __main__.py, cli.py  # python -m speech --input … --output …
│   ├── config.py, types.py, pipeline.py
│   ├── audio/extractor.py
│   ├── backends/{base,registry,bitnet_cpp,vibevoice_cpp,hf_reference}.py
│   ├── parser.py            # raw model text → segments (shared by all backends)
│   ├── chunking.py          # long-audio split + merge
│   ├── postprocess.py
│   ├── writers/{json,srt,txt}_writer.py
│   ├── setup/fetch.py       # download binaries + models, verify SHA-256
│   └── utils/{device,timing,memory}.py
├── benchmarks/benchmark.py
├── tools/make_golden.py     # hf_reference on fixtures → tests/golden/*.json
└── tests/{unit,backend,fixtures,golden}/
.github/workflows/speech-binaries.yml   # builds asr_infer + vibevoice-cli for win-x64, macos-arm64
```

## 4. Data contracts

```python
@dataclass(frozen=True)
class Segment:     start: float; end: float; speaker: str | None; text: str
                   approximate: bool = False      # timings estimated (e.g. chunk-boundary repair)
@dataclass(frozen=True)
class Transcript:  duration: float; segments: tuple[Segment, ...]; speakers: tuple[str, ...]
                   meta: dict                      # tier, backend, model files, device, threads, versions, chunked
```

- Float seconds from the start of the original media; rounding only in writers.
- `speaker=None` when the backend can't label speakers. Labels are `Speaker 1…N` by first appearance.
- JSON = `duration`, `speakers`, `segments`, `meta`. Backends return these types only.

## 5. Component plans

### 5.1 Audio extractor
`ffmpeg -i in -vn -ac 1 -ar 24000 -c:a pcm_s16le out.wav` (✅ 24 kHz per paper and HF docs; ❓ the DataCamp tutorial says `asr_infer` expects 16 kHz, so confirm in Phase 0 and make the rate a backend property). Reuse the editor's `bin/` FFmpeg lookup. Duration via ffprobe.

### 5.2 Backends
- **bitnet_cpp (Fast).** `asr_infer --vae-model … --lm-model … --audio … -t N --max-tokens M --greedy --prompt-format <json|text> [--context "hotwords"]`. Parse stdout with the shared parser; parse RTF/duration from stderr for `meta`. `M` scales with audio duration. If Phase 0 picks `vibevoice.c` instead, only this wrapper changes.
- **vibevoice_cpp (Accurate).** `vibevoice-cli asr --model vibevoice-asr-q4_k.gguf --tokenizer tokenizer.gguf --audio … --max-new-tokens M`, `VIBEVOICE_BACKEND=cuda|metal|cpu`. Stdout JSON → parser.
- **hf_reference (dev).** `processor.apply_transcription_request(audio, prompt=hotwords)` → `generate` → `decode(return_format="raw")` → same parser, so golden files test the parser too.
- All subprocesses: `Popen`, stream stderr for progress, kill on cancel, hard timeout = k × duration.

### 5.3 Long audio
- **Accurate tier:** single pass up to 60 min (model limit ✅). Above that, split into ≤ 55-min chunks at the quietest point within ±5 s of the boundary, with a 10 s overlap.
- **Fast tier:** chunk length is set from the Phase 0 measurement (the paper only tested ≤ 40 s ❓). Start with 5 min and raise it if quality holds.
- **Merge:** shift times by the chunk offset; resolve the overlap by keeping segments whose midpoint falls before the overlap midpoint.
- **Speaker identity across chunks is not preserved** (the model numbers speakers per call, and re-linking would need a speaker-embedding model, which is the second model we are avoiding). Mitigation: as few chunks as possible; `meta.chunked=true`; in the editor, speakers can be **renamed/merged by the user** (cheap UI, see Phase 5). Speakers are relabelled `Speaker 1…N` per chunk with a chunk prefix only when chunked (e.g. `A·Speaker 1`).

### 5.4 Parser (core; built and tested first)
LLM output is "JSON-like", not guaranteed JSON. The parser must:
1. Strip chat tokens (`<|im_start|>assistant`, `<|im_end|>`, `<|endoftext|>`).
2. Try `json.loads`; on failure, extract `{…}` objects with a tolerant regex. A **truncated** final object (hit max tokens) is dropped and reported in `meta.warnings`.
3. Accept key variants (`Start/start`, `Speaker` as int or str) and plain-text output (whole text → one segment, `speaker=None`, `start=0, end=duration`, `approximate=True`).

### 5.5 Post-processing
Sort by start; clamp to `[0, duration]`; fix `end < start`; drop empty text; collapse **repetition loops** (same text repeated ≥ 3× consecutively, a known LLM-ASR failure); merge same-speaker segments with gaps < 0.3 s if the result stays < 30 s; relabel speakers by first appearance; optional `--max-speakers` folds the lowest-talk-time speakers into their nearest neighbour in time.

### 5.6 Writers
- **JSON** (above).
- **SRT:** `[Speaker N] text`, ≤ 42 chars × 2 lines. Long segments are split into cues with time distributed by character count (marked approximate in JSON; SRT has no flag).
- **TXT:** `[HH:MM:SS] Speaker N: text`, plus `--txt-precise` (`MM:SS.cc - MM:SS.cc`) that the editor's `/split` can consume directly.

### 5.7 Setup / distribution
- CI workflow builds, per pinned upstream commit: `asr_infer` (VibeASR.cpp or vibevoice.c) and `vibevoice-cli` for **windows-x64** (MinGW for VibeASR.cpp; MSVC/CUDA for the others if supported) and **macos-arm64** (Metal where available). It uploads the builds to Releases with SHA-256 files.
- `python -m speech setup [--tier fast|accurate]` downloads the matching binary + model files (BitNet ≈ 1.6 GB; 7B Q4_K ≈ 5 GB ❓) into `bin/` and `models/`, verifies hashes, and prints licences. `--model-dir` for offline machines.
- MinGW builds must be **statically linked** (`-static-libgcc -static-libstdc++`), because the upstream README says the MinGW `bin` must otherwise be on PATH at runtime.

### 5.8 CLI, utilities, benchmark
- `python -m speech --input video.mp4 --output ./out [--tier auto|fast|accurate] [--device auto|cuda|metal|cpu] [--threads N] [--hotwords "Kartik, FFmpeg"] [--max-speakers N] [--keep-wav] [--json-progress]`
- `device.py`: OS, CPU features (AVX2/NEON), CUDA GPU + VRAM, Apple Silicon/RAM, and which tiers are runnable.
- `memory.py`: peak RSS via `psutil` (subprocess tree); VRAM via `nvidia-smi` sampling.
- `benchmarks/benchmark.py`: tier × device × {1, 10, 30 min} → load time, RTF, peak RAM/VRAM, WER/cpWER vs golden.

## 6. Phases

| Phase | Work | Needs models? | Gate / output |
| --- | --- | --- | --- |
| **0. Spike** (1–2 days) | On **Windows + RTX 3050** and the **M5**: build/run VibeASR.cpp, `vibevoice.c` (BitNet) and vibevoice.cpp (7B Q4_K). For each: does it run, RTF, RAM/VRAM, **does BitNet emit Speaker/Start/End with `--prompt-format json`** (R1), longest clip that stays accurate, input sample rate, 7B on 4 GB VRAM (offload?) and on Metal. Run `hf_reference` once (Colab is fine) on the same clips. | Yes | Decision record: Fast-tier runtime, whether Fast has speakers, Accurate-tier device per platform, chunk lengths. |
| **1. Core** | Scaffold, types, config, extractor, **parser**, post-processing, chunker, writers, unit tests on recorded raw outputs + synthetic data. | **No**, runs alongside Phase 0 | Unit tests green on Windows and macOS. |
| **2. Golden data** | Fixtures (§7) → `hf_reference` → `tests/golden/*.json`. | Colab / any GPU | Reference transcripts checked in. |
| **3. Backends + setup** | `bitnet_cpp.py`, `vibevoice_cpp.py`, registry, CI build workflow, `setup/fetch.py`, CLI, progress events. | Yes | `python -m speech` works end to end on Windows and the M5 for each tier that Phase 0 approved. |
| **4. Benchmark + validation** | Benchmark table, full test matrix, `speech/examples/`, README with measured numbers. | Yes | Definition of done (§10). |
| **5. Editor integration** (follow-up PR) | `POST /transcribe` → `create_task('transcribe', …)` → `python -m speech --json-progress` subprocess → `transcript.json` in the session folder. Sidebar tool: tier choice, hotwords, speaker rename/merge, "clips by speaker" generating ranges for the existing `/split`. | – | Separate PR, follows CLAUDE.md task-system and path-safety rules. |

## 7. Testing

**Unit (everywhere, no models):** parser on recorded raw outputs (valid JSON, truncated, chat tokens, plain text, key variants, repetition loops); post-processing (clamping, merges, relabel, max-speaker folding); chunk offset + overlap merge maths; writers (hours, rounding carry such as 59.9996 s, SRT cue splitting, no zero-length cues).

**Backend tests (opt-in, per tier, vs golden):**

| Case | Fixture |
| --- | --- |
| 1 speaker | single public-domain utterance |
| 2 speakers + switching | concatenated utterances from different speakers (join points = reference boundaries) |
| 3+ speakers | 3–5 voices concatenated |
| Silence | known silent gaps; no segments inside them |
| Overlap | two utterances mixed at a known offset; record what the model does (single-stream output can't represent overlap) |
| Long audio | 30 / 60 / 75 min; speaker consistency within a pass, chunk merge beyond 60 min, flat memory |
| Hotwords | clip with rare proper nouns, with and without `--hotwords` |
| Timestamp accuracy | segment boundaries vs known join points; tolerance set after measuring (target ≤ 300 ms, since there are no word timestamps) |

Metrics: WER (`jiwer`), **cpWER** for speaker-attributed accuracy, and boundary error. Dev-only deps. Tolerances vs golden are set after Phase 2. Plus one real multi-speaker recording reviewed by hand.

## 8. Performance and memory

- Fast tier on CPU: expect RTF ≈ 0.2–0.4 at 4 threads (✅ M4 / i7 numbers), i.e. a 10-min video in roughly 2–4 min. Default `--threads` = physical cores − 1 to keep the editor responsive.
- Accurate tier: practical only with CUDA (enough VRAM) or Metal. On the RTX 3050 (4 GB) the Q4_K model probably does not fit, so measure CPU and partial offload, and warn in the UI if RTF > 1.
- RAM: 7B Q4_K needs ≈ 5–6 GB plus KV cache for a 60-min context (≈ 27K audio tokens + output tokens) ❓. Measure, and cap the single-pass length on machines with less RAM.
- Subprocess backends release all memory on exit.

## 9. Platform matrix (target; confirmed in Phase 0)

| Platform | Fast tier | Accurate tier |
| --- | --- | --- |
| Windows 11, i5-12450H, 16 GB RAM, RTX 3050 4 GB | **BitNet, CPU AVX2 (tested first)**; CUDA via vibevoice.c later ❓ | 7B Q4_K: fits 16 GB RAM on CPU but likely slower than real time ❓ |
| macOS on Apple M5 | BitNet, CPU NEON ✅ (M4 benchmarked) | 7B Q4_K on Metal ❓ |
| Any machine, no GPU | BitNet, CPU | 7B on CPU, slower than real time; offered with a warning |

## 10. Definition of done

- `python -m speech --input video.mp4 --output out/` produces JSON, SRT and TXT on **native Windows** and on the **M5**. No torch, WSL2 or compiler is needed by users.
- Speaker labels and timestamps are available on both machines through at least one tier, and the README states which.
- Unit tests pass on both OSes; backend tests pass vs golden within tolerance.
- Benchmark table filled with measured numbers per platform/tier.
- README documents install, tiers, licences, the 60-min single-pass limit and the cross-chunk speaker caveat.

## 11. Risks

| # | Risk | Likelihood | Mitigation |
| --- | --- | --- | --- |
| R1 | BitNet / VibeASR.cpp outputs **plain text only** (no speakers/timestamps) | **Confirmed 2026-10-17** (§0) | Phase 0 tests `--prompt-format json` and `vibevoice.c` first. If it's confirmed: Fast = transcript only, speaker features use the Accurate tier. |
| R2 | 7B too slow on the Windows laptop (4 GB VRAM) | High | Measure partial offload. Otherwise Accurate runs on CPU with a time estimate, or users run it on the M5. |
| R3 | vibevoice.cpp doesn't build on Windows or lacks Metal | Medium | Spike first; ggml supports both in principle; contribute fixes upstream or pin a fork. |
| R4 | BitNet quality drops on long audio (tested ≤ 40 s) | Medium | Chunk length set from measurements; Accurate tier for long recordings. |
| R5 | Malformed / looping LLM output | Medium | Tolerant parser, repetition collapse, max-token budget from duration, `meta.warnings`. |
| R6 | Speaker IDs inconsistent across chunks (> 60 min, or Fast-tier chunks) | Medium | Minimise chunks; flag `chunked`; user rename/merge in the editor. |
| R7 | Upstream CLIs change | Medium | Pin commits; we build our own binaries; parser tests on recorded outputs. |
| R8 | Weaker accuracy on meetings / accented speech (BitNet AISHELL4 +7.6 WER) | Medium | Document; recommend Accurate tier for meetings; hotwords. |

## 12. Still needed from you

1. RAM on the M5.
2. A 10-min street-shoot sample (the local samples are both sessions).

## Sources

- VibeVoice-ASR-BitNet model card: <https://huggingface.co/microsoft/VibeVoice-ASR-BitNet>
- VibeVoice-ASR-BitNet technical report: <https://arxiv.org/html/2607.21075v1>
- VibeASR.cpp: <https://github.com/microsoft/VibeASR.cpp> (Gradio demo: `demo/gradio_asr_demo.py`)
- vibevoice.cpp: <https://github.com/mudler/vibevoice.cpp>, models: <https://huggingface.co/mudler/vibevoice.cpp-models>
- vibevoice.c BitNet + CUDA PR: <https://github.com/Ar4ikov/vibevoice.c/pull/24>
- Transformers VibeVoice ASR docs: <https://huggingface.co/docs/transformers/model_doc/vibevoice_asr>
- VibeVoice-ASR technical report: <https://www.arxiv.org/pdf/2601.18184>
- VibeVoice repo: <https://github.com/microsoft/VibeVoice>
- CrispASR 7B GGUF discussion: <https://huggingface.co/microsoft/VibeVoice-ASR/discussions/25>
- DataCamp VibeASR.cpp tutorial: <https://www.datacamp.com/tutorial/how-to-run-local-speech-to-text-on-cpu-with-vibeasr-cpp>
