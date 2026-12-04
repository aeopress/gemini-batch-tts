---
name: gemini-batch-tts
description: >-
  Batch-synthesize multiple text lines into separate WAV clips with gemini-3.8-flash-tts
  via gemini-api CLI, using <long pause> batching plus timestamp-aligned silence splitting
  to save Tier 1 API quota (10 RPM) without clipping speech. Supports prebuilt voices,
  custom voice_<id>, named voice aliases, and multi-speaker dialogue. Use when generating
  multiple TTS clips via CLI, agy, or gemini-api, or optimizing TTS request count.
---

# Gemini Batch TTS

Use [scripts/batch_tts.py](./scripts/batch_tts.py) to merge same-voice lines into batches of up to 6–8 items, synthesize once with `gemini-api tts` (`gemini-3.8-flash-tts`), and split back into individual 24 kHz mono PCM WAV clips verified by `gemini-3.5-transcribe` timestamps plus `ffmpeg silencedetect`.

## Model selection and quota fallback

- `gemini-3.8-flash-tts` (default): best choice for studio-grade narration, expressive direction, regional accents, and two-speaker dialogue.
- `gemini-3.8-flash-lite-tts` (`--model gemini-3.8-flash-lite-tts`): schema-compatible lighter model (same prebuilt voices and custom `voice_<id>`) with 33% lower audio output token cost; well-suited for high-volume single-speaker read-alouds, listening drills, or using a separate per-model RPD quota pool.
- `--fallback-model [MODEL]` (opt-in; defaults to `gemini-3.8-flash-lite-tts` when passed without a value): automatically switches to the fallback model if the primary model hits `429` / `RESOURCE_EXHAUSTED` quota limits, stays on the fallback model for remaining calls in the same run, isolates cache entries by the actual model used, and records per-clip `model` and top-level `models_used` in `manifest.json`.

## Voice lookup

Read [references/voices.json](./references/voices.json) only when you need alias names, prebuilt defaults, or custom voice template entries. Run `python3 scripts/batch_tts.py --list-voices` (from the skill directory) to inspect registered aliases, or pass `--voices-file /path/to/my-voices.json` to load private custom voice aliases.

Custom `voice_<id>` entries are scoped to the Google AI Studio project / API key that created them. If a custom voice returns HTTP 404 under the default `gemini-api` config, pass `--env-file /path/to/.env` (containing `GEMINI_API_KEY`) or `--api-key`.

## Workflow

1. **Prepare input** as a plain text file (one utterance per line), a JSON array of strings or `{"id", "text", "voice", "style", "language"}` objects, or repeatable `--text` flags.
2. **Preview batching plan (no network, runs in sandbox)**:
   ```bash
   python3 <skill-dir>/scripts/batch_tts.py \
     --input lines.txt --voice Zephyr --out-dir out/ --dry-run
   ```
   Confirm the planned API call count stays within quota.
3. **Synthesize and split (needs network and `gemini-api` auth)**:
   ```bash
   python3 <skill-dir>/scripts/batch_tts.py \
     --input lines.txt --voice Zephyr --out-dir out/ --verify transcribe
   ```
   - `--verify transcribe` (default): aligns each expected line against `gemini-3.5-transcribe` timestamps via dynamic programming, snaps cuts to `-40 dB` silence valleys with `0.15s` lead and `0.30s` tail padding, verifies edge silence (`< -28 dB`) and text similarity, and automatically falls back to single-clip TTS for any rejected line.
   - `--verify silence`: silence-valley splitting without calling transcribe (faster, no text-boundary check).
   - `--no-batch`: synthesize every line individually.
   - `--multi-speaker "Alice=Kore,Bob=Puck"`: two-speaker dialogue mode (aliases and custom `voice_<id>` are both supported).
   - `--model gemini-3.8-flash-lite-tts`: use the lower-cost Flash-Lite TTS model directly.
   - `--fallback-model`: opt-in quota fallback to `gemini-3.8-flash-lite-tts` on `429` / `RESOURCE_EXHAUSTED` errors.
   - `--concat out/merged.mp3 --gap 0.6`: optionally stitch verified clips into one MP3 with exact silence gaps.
4. **Verify completion**: inspect `out/manifest.json` (generated automatically) to confirm every clip exists, has `duration_sec > 0`, and passed verification (`method` is `transcribe-split`, `cache`, or `single-fallback`).

## Guardrails

- Keep `--batch-size` at `6` or `8` max; longer single-call batches risk mid-batch tone drift in `gemini-3.8-flash-tts`.
- Always distinguish live batch runs from synthetic concatenation tests when reporting verification results.
- Never copy or log raw `GEMINI_API_KEY` values into output files or chat replies.
