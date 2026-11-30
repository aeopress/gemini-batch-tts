# gemini-batch-tts

![gemini-batch-tts 批次語音合成與時間戳記靜音谷切分流程圖](./assets/readme-hero.png)

一個可同時用於 **Antigravity (`agy`) Skill** 與 **命令列 CLI** 的批次語音合成工具，透過官方 `gemini-api` CLI 呼叫 **`gemini-3.8-flash-tts`**，將同音色的多句文字合併為單次請求，再以時間戳記對齊與靜音谷底吸附精準切回獨立 WAV 音檔，大幅節省 Tier 1 每分鐘 10 次（10 RPM）與每日請求額度，同時防止切斷人聲或切錯句子。

## 核心特色

- **省下 70%–85% TTS 請求次數**：自動依 `(voice, style, language)` 分組，將每批 6–8 句以 `<long pause>` 合併送出單次 `gemini-3.8-flash-tts` 請求，並內建內容雜湊快取避免重複合成。
- **時間戳記對齊＋靜音谷吸附（不切人聲、不切錯句）**：預設 `--verify transcribe` 會呼叫 `gemini-3.5-transcribe`（獨立模型，不消耗 TTS 10 RPM 額度）取得分段時間戳記，以動態規劃對齊每句原文後吸附到 `-40 dB` 靜音谷底，保留字首 `0.15s` 與字尾 `0.30s` 緩衝，並驗證切口邊緣音量 `< -28 dB`；任一句驗證失敗即自動退回單句重算。
- **完整音色支援**：
  - 官方預設音色（如 `Zephyr`、`Kore`、`Puck`、`Aoede`、`Alnilam`）
  - 自訂音色 ID（`voice_<id>`，可用 `gemini-api voices list` 查詢）
  - 命名音色別名表（`--voices-file` 載入個人 JSON，一次綁定 `voice_<id>` 與專屬風格提示詞）
  - 雙人對話模式（`--multi-speaker "Alice=Kore,Bob=Puck"`，亦支援自訂 `voice_<id>` 與別名）
- **跨專案自訂音色金鑰支援**：自訂 `voice_<id>` 綁定於建立該音色的 Google AI Studio 專案金鑰，提供 `--env-file` 與 `--api-key` 避免跨專案呼叫時出現 HTTP 404。
- **零外部 Python 依賴**：純 Python 3 標準函式庫搭配本機 `gemini-api` CLI 與 `ffmpeg`。

## 環境需求

- Python 3.10+
- [`gemini-api` CLI](https://ai.google.dev/)（已登入或備有 `GEMINI_API_KEY`）
- `ffmpeg`（macOS 可透過 `brew install ffmpeg` 安裝）

## 安裝方式

### 方式一：安裝為專案或全域 Agent Skill（Antigravity / Claude Code）

將 `skills/gemini-batch-tts` 複製到工作區的 `.agents/skills/` 或全域技能目錄：

```bash
# 專案內使用
cp -R skills/gemini-batch-tts /path/to/your-project/.agents/skills/

# 全域使用（Antigravity）
cp -R skills/gemini-batch-tts ~/.gemini/config/skills/
```

重新開啟新對話後，代理即會自動偵測並載入 `gemini-batch-tts` 技能。

### 方式二：直接作為獨立 CLI 使用

```bash
git clone https://github.com/aeopress/gemini-batch-tts.git
cd gemini-batch-tts
python3 skills/gemini-batch-tts/scripts/batch_tts.py --help
```

## 快速上手

### 1. 查看已登錄的音色別名

```bash
python3 skills/gemini-batch-tts/scripts/batch_tts.py --list-voices
```

### 2. 預覽分批規劃與請求次數（不送出 API）

```bash
python3 skills/gemini-batch-tts/scripts/batch_tts.py \
  --input lines.txt --voice Zephyr --out-dir ./tts_out --dry-run
```

### 3. 批次合成並精準切回單句 WAV

支援純文字檔（每行一句，`#` 為註解）、JSON 陣列（字串或含 `id/text/voice/style/language` 之物件）、`--stdin` 或重複傳入 `--text`：

```bash
# 使用預設音色批次合成 + 合併輸出單一 MP3（每句間隔 0.6 秒）
python3 skills/gemini-batch-tts/scripts/batch_tts.py \
  --text "Question 1. Where is the bank?" \
  --text "Question 2. Are there any seats available?" \
  --text "Question 3. What will they eat for lunch?" \
  --voice Zephyr \
  --out-dir ./tts_out \
  --concat ./tts_out/merged.mp3 --gap 0.6
```

### 4. 使用自訂音色 ID 與個人音色別名表

```bash
# 直接傳入自訂 voice_<id> 與專案 .env
python3 skills/gemini-batch-tts/scripts/batch_tts.py \
  --input script.txt \
  --voice voice_your_custom_id \
  --style "Speak in clear Taiwan Mandarin at a natural pace." \
  --env-file /path/to/.env \
  --out-dir ./tts_out

# 或建立個人 my-voices.json（參考 skills/gemini-batch-tts/references/voices.json）
python3 skills/gemini-batch-tts/scripts/batch_tts.py \
  --input script.txt \
  --voices-file ~/.config/gemini-batch-tts/voices.json \
  --voice my-character \
  --out-dir ./tts_out
```

### 5. 雙人對話合成

```bash
python3 skills/gemini-batch-tts/scripts/batch_tts.py \
  --text "Man: Let's order pizza! Woman: Actually, how about beef noodles instead?" \
  --multi-speaker "Man=Puck,Woman=Kore" \
  --language en-US \
  --out-dir ./tts_out
```

## 輸出結構

執行完成後，`--out-dir` 會產出：
- `<item_id>.wav`：24 kHz mono 16-bit PCM WAV（已統一轉檔修正 Gemini 原始 WAV 檔頭相容問題）
- `.cache/`：內容雜湊快取，重複執行相同句子為 0 次 API 呼叫
- `manifest.json`：完整輸出清單，記錄每段音檔路徑、秒數、切分方式（`transcribe-split` / `cache` / `single-fallback`）、文字相似度與切口邊緣音量（dB）

## 專案目錄結構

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
