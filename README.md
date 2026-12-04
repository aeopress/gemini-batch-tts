# gemini-batch-tts

![gemini-batch-tts batch synthesis and timestamp-aligned silence splitting pipeline](./assets/readme-hero.png)

A batch text-to-speech tool that works as both an Antigravity (`agy`) skill and a standalone CLI. It calls `gemini-3.8-flash-tts` through the official `gemini-api` CLI, merges multiple lines sharing the same voice into a single request, and splits the audio back into individual WAV files using timestamp alignment and silence-valley snapping. This cuts request volume under Tier 1 limits (10 RPM and daily caps) without clipping speech or misaligning lines.

## Core capabilities

- Cuts TTS request count by 70-85%. Lines are grouped by `(voice, style, language)` and joined in batches of 6-8 with `<long pause>` for a single `gemini-3.8-flash-tts` call. A content-hash cache skips synthesis for lines that already exist.
- Splits batched audio without clipping speech. The default `--verify transcribe` mode calls `gemini-3.5-transcribe` (a separate model that does not use your TTS 10 RPM quota) to get segment timestamps, aligns each expected line with dynamic programming, snaps cut points to `-40 dB` silence valleys, keeps `0.15s` lead and `0.30s` tail padding, and checks that cut edges stay below `-28 dB`. Any line that fails verification falls back to a single-line TTS call.
- Supports all Gemini voice modes:
  - Prebuilt voices (`Zephyr`, `Kore`, `Puck`, `Aoede`, `Alnilam`)
  - Custom voice IDs (`voice_<id>`, listed via `gemini-api voices list`)
  - Named voice alias files (`--voices-file` loads a personal JSON map pairing `voice_<id>` with custom style prompts)
  - Two-speaker dialogue (`--multi-speaker "Alice=Kore,Bob=Puck"`, also works with custom `voice_<id>` and aliases)
- Handles cross-project custom voice keys. Custom `voice_<id>` resources are scoped to the Google AI Studio project key that created them; pass `--env-file` or `--api-key` to avoid HTTP 404 errors across projects.
- Supports both `gemini-3.8-flash-tts` and `gemini-3.8-flash-lite-tts`. Use the default `gemini-3.8-flash-tts` for expressive narration and multi-speaker dialogue, pass `--model gemini-3.8-flash-lite-tts` for high-volume single-speaker batches at lower audio token cost, or add `--fallback-model` to switch to `gemini-3.8-flash-lite-tts` automatically if the primary model hits `429 RESOURCE_EXHAUSTED` quota limits.
- Requires no external Python packages. The script uses only the Python 3 standard library alongside the local `gemini-api` CLI and `ffmpeg`.

## Requirements

- Python 3.10+
- [`gemini-api` CLI](https://ai.google.dev/) (authenticated, or with `GEMINI_API_KEY` set)
- `ffmpeg` (on macOS: `brew install ffmpeg`)

## Installation

### Option 1: install as a project or global agent skill (Antigravity / Claude Code)

Copy `skills/gemini-batch-tts` into your workspace `.agents/skills/` directory or your global skills folder:

```bash
# Project-local install
cp -R skills/gemini-batch-tts /path/to/your-project/.agents/skills/

# Global install (Antigravity)
cp -R skills/gemini-batch-tts ~/.gemini/config/skills/
```

Start a new conversation and the agent will detect and load `gemini-batch-tts` automatically.

### Option 2: run as a standalone CLI

```bash
git clone https://github.com/aeopress/gemini-batch-tts.git
cd gemini-batch-tts
python3 skills/gemini-batch-tts/scripts/batch_tts.py --help
```

## Quick start

### 1. List registered voice aliases

```bash
python3 skills/gemini-batch-tts/scripts/batch_tts.py --list-voices
```

### 2. Preview batching and request counts without calling the API

```bash
python3 skills/gemini-batch-tts/scripts/batch_tts.py \
  --input lines.txt --voice Zephyr --out-dir ./tts_out --dry-run
```

### 3. Batch-synthesize lines and split into individual WAV clips

Input can be a plain text file (one line per utterance, `#` for comments), a JSON array of strings or `{id, text, voice, style, language}` objects, `--stdin`, or repeated `--text` flags:

```bash
# Batch-synthesize with a prebuilt voice and merge into one MP3 (0.6s gap between lines)
python3 skills/gemini-batch-tts/scripts/batch_tts.py \
  --text "Question 1. Where is the bank?" \
  --text "Question 2. Are there any seats available?" \
  --text "Question 3. What will they eat for lunch?" \
  --voice Zephyr \
  --out-dir ./tts_out \
  --concat ./tts_out/merged.mp3 --gap 0.6
```

### 4. Use a custom voice ID or personal alias file

```bash
# Pass a custom voice_<id> and a project .env file
python3 skills/gemini-batch-tts/scripts/batch_tts.py \
  --input script.txt \
  --voice voice_your_custom_id \
  --style "Speak in clear Taiwan Mandarin at a natural pace." \
  --env-file /path/to/.env \
  --out-dir ./tts_out

# Or load a personal voices.json (see skills/gemini-batch-tts/references/voices.json)
python3 skills/gemini-batch-tts/scripts/batch_tts.py \
  --input script.txt \
  --voices-file ~/.config/gemini-batch-tts/voices.json \
  --voice my-character \
  --out-dir ./tts_out
```

### 5. Synthesize two-speaker dialogue

```bash
python3 skills/gemini-batch-tts/scripts/batch_tts.py \
  --text "Man: Let's order pizza! Woman: Actually, how about beef noodles instead?" \
  --multi-speaker "Man=Puck,Woman=Kore" \
  --language en-US \
  --out-dir ./tts_out
```

### 6. Use Flash-Lite TTS or automatic quota fallback

`gemini-3.8-flash-lite-tts` shares the same voice schema (prebuilt voices and custom `voice_<id>`) at 33% lower audio output token cost. You can select it directly or enable it as an opt-in fallback when `gemini-3.8-flash-tts` hits `429 RESOURCE_EXHAUSTED`:

```bash
# Synthesize directly with gemini-3.8-flash-lite-tts
python3 skills/gemini-batch-tts/scripts/batch_tts.py \
  --input lines.txt --voice Zephyr \
  --model gemini-3.8-flash-lite-tts \
  --out-dir ./tts_out

# Start with gemini-3.8-flash-tts and fall back to gemini-3.8-flash-lite-tts on quota exhaustion
python3 skills/gemini-batch-tts/scripts/batch_tts.py \
  --input lines.txt --voice Zephyr \
  --fallback-model \
  --out-dir ./tts_out
```

When fallback triggers, the script stays on the fallback model for the rest of the run, stores those clips under the fallback model's own cache key so primary-model cache stays separate, and records which model produced each clip in `manifest.json`.

## Output files

When a run finishes, `--out-dir` contains:

- `<item_id>.wav`: 24 kHz mono 16-bit PCM WAV (re-encoded to fix raw Gemini WAV header compatibility issues)
- `.cache/`: content-hash cache keyed by model, voice, style, language, and text so repeated runs make 0 API calls
- `manifest.json`: per-clip report with file path, duration, split method (`transcribe-split`, `cache`, or `single-fallback`), synthesis model, text similarity, and cut-edge volume (dB)

## Project structure

```text
gemini-batch-tts/
├── LICENSE
├── README.md
├── assets/
│   ├── readme-hero.png
│   └── social-preview.png
├── plugin.json
└── skills/
    └── gemini-batch-tts/
        ├── SKILL.md
        ├── references/
        │   └── voices.json
        └── scripts/
            └── batch_tts.py
```

## License

MIT © [aeopress](https://github.com/aeopress)
