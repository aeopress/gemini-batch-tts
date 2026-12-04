#!/usr/bin/env python3
"""Gemini 3.8 Flash TTS 批次合成與精準切音 CLI 工具。

透過本機 gemini-api CLI 呼叫 gemini-3.8-flash-tts，將同音色多句文字以 <long pause>
合併為單次請求（每批預設 6 句，上限 8 句）節省 Tier 1 (10 RPM) 呼叫額度，再透過
gemini-api transcribe 時間戳記對齊 + ffmpeg silencedetect 靜音谷底吸附切回單句 WAV。

支援三種音色指定：
  1. 預設音色：--voice Zephyr / Kore / Puck
  2. 自訂音色 ID：--voice voice_your_custom_id --style "..."
  3. 命名別名（讀自 references/voices.json）：--voice example-custom
     也支援 --multi-speaker "Alice=Kore,Bob=Puck" 雙人對話。
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import wave
from dataclasses import asdict, dataclass
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_VOICES_FILE = SCRIPT_DIR.parent / "references" / "voices.json"

GEMINI_API_BIN = shutil.which("gemini-api") or str(Path.home() / ".local/bin/gemini-api")
FFMPEG_BIN = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"

DEFAULT_MODEL = "gemini-3.8-flash-tts"
DEFAULT_FALLBACK_MODEL = "gemini-3.8-flash-lite-tts"
DEFAULT_TRANSCRIBE_MODEL = "gemini-3.5-transcribe"
BATCH_SEPARATOR = " <long pause> "
BATCH_PAUSE_INSTRUCTION = (
    "Leave a clear, distinct two-second silent pause wherever <long pause> appears "
    "between separate items, and never speak the words 'long pause'."
)

# 切音安全緩衝參數
PAD_LEAD_SEC = 0.15
PAD_TAIL_SEC = 0.30
EDGE_CHECK_SEC = 0.08
EDGE_MAX_DB = -28.0
MIN_SIMILARITY = 0.55


@dataclass
class Utterance:
    item_id: str
    text: str
    voice: str
    style: str = ""
    language: str = ""
    multi_speaker: str = ""


@dataclass
class ClipResult:
    item_id: str
    text: str
    voice: str
    wav_path: str
    duration_sec: float
    method: str  # "cache" | "transcribe-split" | "silence-split" | "single" | "single-fallback" | "multi-speaker"
    model: str = ""
    similarity: float | None = None
    head_db: float | None = None
    tail_db: float | None = None


def load_voices_catalog(voices_file: Path) -> dict[str, dict]:
    if not voices_file.exists():
        return {}
    data = json.loads(voices_file.read_text(encoding="utf-8"))
    flat: dict[str, dict] = {}
    for section in ("prebuilt", "custom"):
        for alias, entry in data.get(section, {}).items():
            rec = dict(entry)
            rec["category"] = section
            flat[alias] = rec
    return flat


def resolve_voice(
    voice_spec: str,
    style_override: str,
    lang_override: str,
    catalog: dict[str, dict],
) -> tuple[str, str, str]:
    """回傳 (voice_id, style, language)。支援別名、prebuilt、或直接 voice_<id>。"""
    entry = catalog.get(voice_spec)
    if entry is None:
        # 大小寫不敏感查詢
        low = voice_spec.lower()
        for k, v in catalog.items():
            if k.lower() == low:
                entry = v
                break
    if entry:
        voice_id = entry["voice"]
        style = style_override if style_override else entry.get("style", "")
        lang = lang_override if lang_override else entry.get("language", "")
        return voice_id, style, lang
    return voice_spec, style_override, lang_override


def resolve_multi_speaker(spec: str, catalog: dict[str, dict]) -> str:
    """把 "Alice=Kore,Bob=Puck" 內的別名自動展開成實際 voice ID。"""
    parts = []
    for pair in spec.split(","):
        pair = pair.strip()
        if not pair or "=" not in pair:
            continue
        spk, v_raw = pair.split("=", 1)
        v_id, _, _ = resolve_voice(v_raw.strip(), "", "", catalog)
        parts.append(f"{spk.strip()}={v_id}")
    return ",".join(parts)


def load_api_key(api_key_arg: str | None, env_file: Path | None) -> str | None:
    if api_key_arg:
        return api_key_arg.strip()
    if env_file:
        if not env_file.exists():
            raise FileNotFoundError(f"找不到 env 檔案：{env_file}")
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == "GEMINI_API_KEY" and v.strip():
                return v.strip().strip('"').strip("'")
        raise ValueError(f"{env_file} 內未找到 GEMINI_API_KEY。")
    return None


def load_utterances(
    args: argparse.Namespace,
    catalog: dict[str, dict],
) -> list[Utterance]:
    raw_items: list[dict] = []

    if args.text:
        for idx, t in enumerate(args.text, 1):
            raw_items.append({"id": f"line_{idx:03d}", "text": t})
    elif args.stdin:
        text_in = sys.stdin.read()
        for idx, ln in enumerate(text_in.splitlines(), 1):
            ln = ln.strip()
            if ln and not ln.startswith("#"):
                raw_items.append({"id": f"line_{idx:03d}", "text": ln})
    elif args.input:
        content = args.input.read_text(encoding="utf-8").strip()
        if args.input.suffix.lower() == ".json":
            parsed = json.loads(content)
            if not isinstance(parsed, list):
                raise ValueError("JSON 輸入必須是陣列（字串陣列或物件陣列）。")
            for idx, obj in enumerate(parsed, 1):
                if isinstance(obj, str):
                    raw_items.append({"id": f"line_{idx:03d}", "text": obj})
                elif isinstance(obj, dict) and "text" in obj:
                    item = dict(obj)
                    item.setdefault("id", f"line_{idx:03d}")
                    raw_items.append(item)
                else:
                    raise ValueError(f"JSON 第 {idx} 筆格式無效，需為字串或含 text 欄位之物件。")
        else:
            idx = 0
            for ln in content.splitlines():
                ln = ln.strip()
                if not ln or ln.startswith("#"):
                    continue
                idx += 1
                raw_items.append({"id": f"line_{idx:03d}", "text": ln})
    else:
        raise ValueError("請提供 --input、--text 或 --stdin。")

    utterances: list[Utterance] = []
    for item in raw_items:
        v_raw = item.get("voice") or args.voice
        s_raw = item.get("style") if item.get("style") is not None else args.style
        l_raw = item.get("language") if item.get("language") is not None else args.language
        ms_raw = item.get("multi_speaker") or args.multi_speaker or ""

        if ms_raw:
            ms_resolved = resolve_multi_speaker(ms_raw, catalog)
            utterances.append(
                Utterance(
                    item_id=str(item["id"]),
                    text=str(item["text"]).strip(),
                    voice=ms_resolved,
                    style=s_raw or "",
                    language=l_raw or "",
                    multi_speaker=ms_resolved,
                )
            )
        else:
            v_id, style, lang = resolve_voice(v_raw, s_raw or "", l_raw or "", catalog)
            utterances.append(
                Utterance(
                    item_id=str(item["id"]),
                    text=str(item["text"]).strip(),
                    voice=v_id,
                    style=style,
                    language=lang,
                )
            )
    return utterances


def _wav_duration(path: Path) -> float:
    with wave.open(str(path), "rb") as w:
        return w.getnframes() / w.getframerate()


def _normalize_pcm(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            FFMPEG_BIN,
            "-v",
            "error",
            "-y",
            "-i",
            str(src),
            "-ac",
            "1",
            "-ar",
            "24000",
            "-c:a",
            "pcm_s16le",
            str(dst),
        ],
        check=True,
    )


def _cache_wav_path(cache_dir: Path, u: Utterance, model: str) -> Path:
    sig = f"{model}|{u.voice}|{u.language}|{u.style}|{u.multi_speaker}|{u.text}"
    digest = hashlib.sha1(sig.encode("utf-8")).hexdigest()[:16]
    return cache_dir / f"{digest}.wav"


def _parse_ts(ts: str) -> float:
    """解析 'MM:SS.s' 或 'HH:MM:SS.s' 為秒數。"""
    parts = ts.strip().split(":")
    if len(parts) == 2:
        return int(parts[0]) * 60 + float(parts[1])
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    return float(ts)


def _norm_compare(s: str) -> str:
    """正規化中英文文字以便比對相似度（保留英數與漢字，去除標點空白）。"""
    s = s.lower()
    # 英文常見數字唸法粗略正規化（如 1 -> one 交由 SequenceMatcher 容忍）
    return re.sub(r"[^\w\u4e00-\u9fff]+", "", s)


def _detect_silences(wav: Path, noise_db: str = "-40dB", min_dur: float = 0.18) -> list[tuple[float, float]]:
    res = subprocess.run(
        [
            FFMPEG_BIN,
            "-hide_banner",
            "-i",
            str(wav),
            "-af",
            f"silencedetect=noise={noise_db}:d={min_dur}",
            "-f",
            "null",
            "-",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    starts = [float(x) for x in re.findall(r"silence_start:\s*([\d.]+)", res.stderr)]
    ends = [float(x) for x in re.findall(r"silence_end:\s*([\d.]+)", res.stderr)]
    return list(zip(starts, ends))


def _edge_max_db(wav: Path, start: float, dur: float) -> float:
    res = subprocess.run(
        [
            FFMPEG_BIN,
            "-hide_banner",
            "-ss",
            f"{max(0.0, start):.3f}",
            "-t",
            f"{dur:.3f}",
            "-i",
            str(wav),
            "-af",
            "volumedetect",
            "-f",
            "null",
            "-",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    m = re.search(r"max_volume:\s*([-\d.]+)\s*dB", res.stderr)
    return float(m.group(1)) if m else -91.0


def _is_quota_error(err: str) -> bool:
    low = err.lower()
    return any(
        token in low
        for token in ("429", "resource_exhausted", "quota", "rate limit", "too many requests")
    )


def _is_daily_quota_error(err: str) -> bool:
    low = err.lower()
    return any(
        token in low
        for token in ("per day", "daily", "rpd", "requestsperday", "limit: 0")
    )


def _call_gemini_tts(
    text: str,
    out_wav: Path,
    model: str,
    *,
    voice: str,
    style: str,
    language: str,
    multi_speaker: str = "",
    api_key: str | None = None,
    label: str = "",
    retries: int = 5,
    pacing_sec: float = 1.5,
    fallback_model: str | None = None,
) -> str:
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    raw_tmp = out_wav.with_suffix(".raw.wav")

    def _build_cmd(model_name: str) -> list[str]:
        cmd = [GEMINI_API_BIN, "tts", text, "--model", model_name, "--out", str(raw_tmp)]
        if api_key:
            cmd += ["--api-key", api_key]
        if language:
            cmd += ["--language", language]
        if multi_speaker:
            cmd += ["--multi-speaker", multi_speaker]
        else:
            cmd += ["--voice", voice]
        if style:
            cmd += ["--style", style]
        return cmd

    candidates = [model]
    if fallback_model and fallback_model != model:
        candidates.append(fallback_model)

    for cand_idx, cur_model in enumerate(candidates):
        has_fallback = cand_idx + 1 < len(candidates)
        cmd = _build_cmd(cur_model)
        quota_hits = 0

        for attempt in range(1, retries + 1):
            tag = f"{label} [{cur_model}]" if cand_idx > 0 else label
            print(f"  [tts {attempt}/{retries}] {tag}", flush=True)
            res = subprocess.run(cmd, capture_output=True, text=True)
            if res.returncode == 0 and raw_tmp.exists() and raw_tmp.stat().st_size > 1000:
                # 轉成標準 24kHz mono PCM WAV，避免 Gemini WAV 檔頭相容問題
                _normalize_pcm(raw_tmp, out_wav)
                raw_tmp.unlink(missing_ok=True)
                if pacing_sec > 0:
                    time.sleep(pacing_sec)
                return cur_model

            err = (res.stderr or res.stdout).strip()
            print(f"    [warn] 失敗 (rc={res.returncode}): {err}", file=sys.stderr, flush=True)
            if "HTTP status: 404" in err or "not_found" in err:
                raise RuntimeError(
                    f"找不到音色 {voice}（HTTP 404）：自訂音色 ID 綁定建立它的專案金鑰，"
                    "請檢查 --env-file 或 --api-key，或執行 gemini-api voices list 確認。"
                )

            if _is_quota_error(err):
                quota_hits += 1
                m_wait = re.search(r"retry in\s+(\d+)\s*s", err, flags=re.I)
                short_rpm_wait = (
                    m_wait is not None
                    and int(m_wait.group(1)) <= 30
                    and not _is_daily_quota_error(err)
                )
                if has_fallback and (
                    _is_daily_quota_error(err) or quota_hits >= 2 or not short_rpm_wait
                ):
                    next_model = candidates[cand_idx + 1]
                    print(
                        f"    [fallback-model] {cur_model} 觸及配額上限 (429/RESOURCE_EXHAUSTED)，"
                        f"切換為 {next_model} 重試...",
                        flush=True,
                    )
                    break

            if attempt < retries:
                m_wait = re.search(r"retry in\s+(\d+)\s*s", err, flags=re.I)
                wait_sec = (int(m_wait.group(1)) + 2) if m_wait else (6.0 * attempt)
                print(f"    [wait] 等待 {wait_sec:.0f} 秒後重試...", flush=True)
                time.sleep(wait_sec)
        else:
            # 本模型重試耗盡：若有降級模型且遇到過配額錯誤才切換，否則直接中止
            if has_fallback and quota_hits > 0:
                next_model = candidates[cand_idx + 1]
                print(
                    f"    [fallback-model] {cur_model} 配額重試耗盡，切換為 {next_model}...",
                    flush=True,
                )
                continue
            break

    raise RuntimeError(f"無法合成語音：{label}")


def _call_gemini_transcribe(
    wav_path: Path,
    out_json: Path,
    *,
    api_key: str | None = None,
    retries: int = 3,
) -> list[dict]:
    cmd = [
        GEMINI_API_BIN,
        "transcribe",
        "-i",
        str(wav_path),
        "--model",
        DEFAULT_TRANSCRIBE_MODEL,
        "--format",
        "json",
        "--no-speakers",
        "--out",
        str(out_json),
    ]
    if api_key:
        cmd += ["--api-key", api_key]

    for attempt in range(1, retries + 1):
        print(f"  [asr {attempt}/{retries}] 對齊批次時間戳記 ({wav_path.name})", flush=True)
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode == 0 and out_json.exists():
            data = json.loads(out_json.read_text(encoding="utf-8"))
            segs = data.get("segments", [])
            if segs:
                return segs
        err = (res.stderr or res.stdout).strip()
        print(f"    [warn] transcribe 失敗 (rc={res.returncode}): {err}", file=sys.stderr, flush=True)
        if attempt < retries:
            time.sleep(4.0 * attempt)
    return []


def align_segments_dp(
    utterances: list[Utterance],
    segments: list[dict],
) -> list[tuple[int, int, float]] | None:
    """以動態規劃把 M 個轉錄 segments 最佳切分為 N 個連續區間 [s, e) 對應 N 句原文。

    回傳 [(seg_start, seg_end, similarity), ...]；若段數不足回傳 None。
    """
    n = len(utterances)
    m = len(segments)
    if m < n:
        return None

    want_norm = [_norm_compare(u.text) for u in utterances]
    seg_norm = [_norm_compare(s.get("content", "")) for s in segments]

    # 預先計算區間相似度矩陣 sim[i][a][b] = similarity(want[i], seg[a:b])
    neg_inf = -1e9
    dp = [[neg_inf] * (m + 1) for _ in range(n + 1)]
    parent = [[-1] * (m + 1) for _ in range(n + 1)]
    sim_cache: dict[tuple[int, int, int], float] = {}
    dp[0][0] = 0.0

    for i in range(1, n + 1):
        w_text = want_norm[i - 1]
        for j in range(i, m - (n - i) + 1):
            best_val = neg_inf
            best_k = -1
            for k in range(i - 1, j):
                if dp[i - 1][k] <= neg_inf / 2:
                    continue
                cand = "".join(seg_norm[k:j])
                ratio = difflib.SequenceMatcher(None, w_text, cand).ratio()
                sim_cache[(i - 1, k, j)] = ratio
                val = dp[i - 1][k] + ratio
                if val > best_val:
                    best_val = val
                    best_k = k
            dp[i][j] = best_val
            parent[i][j] = best_k

    if parent[n][m] == -1:
        return None

    spans: list[tuple[int, int, float]] = []
    cur = m
    for i in range(n, 0, -1):
        prev = parent[i][cur]
        spans.append((prev, cur, sim_cache[(i - 1, prev, cur)]))
        cur = prev
    spans.reverse()
    return spans


def _snap_boundary_to_silence(
    end_t: float,
    next_start_t: float,
    gaps: list[tuple[float, float]],
) -> tuple[float, float]:
    """在 [end_t, next_start_t] 附近找最深的靜音谷，回傳 (cut_end, next_cut_start)。"""
    lo = end_t - 0.65
    hi = next_start_t + 0.65
    target_mid = (end_t + next_start_t) / 2.0
    cands = [g for g in gaps if g[1] >= lo and g[0] <= hi]
    if cands:
        gap = max(cands, key=lambda g: (g[1] - g[0]) - 0.15 * abs((g[0] + g[1]) / 2.0 - target_mid))
        mid = (gap[0] + gap[1]) / 2.0
        if (gap[1] - gap[0]) > 0.35:
            cut_end = min(gap[0] + PAD_TAIL_SEC, gap[1] - 0.05)
            cut_next = max(gap[1] - PAD_LEAD_SEC, gap[0] + 0.05)
        else:
            cut_end = cut_next = mid
        return cut_end, cut_next
    return target_mid, target_mid


def split_batch_with_transcribe(
    whole_wav: Path,
    utterances: list[Utterance],
    targets: list[Path],
    segments: list[dict],
) -> tuple[list[ClipResult], list[Utterance]]:
    """依 transcribe 時間戳記對齊＋靜音谷吸附切分批次音檔，不合格句自動退回單句重算。"""
    aligned = align_segments_dp(utterances, segments)
    if not aligned:
        print("    [fallback] 轉錄段數不足以對應所有句子，整批改單句補算", flush=True)
        return [], list(utterances)

    gaps = _detect_silences(whole_wav, noise_db="-40dB", min_dur=0.18)
    total = _wav_duration(whole_wav)
    n = len(utterances)

    # 先從對齊後的相鄰句邊界吸附出 N-1 個精準靜音切點
    cut_ends: list[float] = [0.0] * n
    cut_starts: list[float] = [0.0] * n
    cut_starts[0] = 0.0
    cut_ends[n - 1] = total

    for i in range(n - 1):
        _, e_idx, _ = aligned[i]
        s_next_idx, _, _ = aligned[i + 1]
        t_end = _parse_ts(segments[e_idx - 1]["end_time"])
        t_next = _parse_ts(segments[s_next_idx]["start_time"])
        c_end, c_next = _snap_boundary_to_silence(t_end, t_next, gaps)
        cut_ends[i] = c_end
        cut_starts[i + 1] = c_next

    results: list[ClipResult] = []
    fallbacks: list[Utterance] = []

    for i, (u, target, (s_i, e_i, sim)) in enumerate(zip(utterances, targets, aligned)):
        a, b = cut_starts[i], cut_ends[i]
        seg_dur = b - a
        heard_preview = " ".join(s.get("content", "") for s in segments[s_i:e_i])

        if seg_dur < 0.35 or sim < MIN_SIMILARITY:
            print(
                f"    [fallback] {u.item_id} 內容相似度不足 (sim={sim:.2f}, dur={seg_dur:.2f}s, "
                f"heard={heard_preview!r})，改單句補算",
                flush=True,
            )
            fallbacks.append(u)
            continue

        target.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                FFMPEG_BIN,
                "-v",
                "error",
                "-y",
                "-i",
                str(whole_wav),
                "-ss",
                f"{a:.3f}",
                "-to",
                f"{b:.3f}",
                "-c:a",
                "pcm_s16le",
                str(target),
            ],
            check=True,
        )

        head_db = _edge_max_db(target, 0.0, EDGE_CHECK_SEC) if i > 0 else -91.0
        tail_db = _edge_max_db(target, max(0.0, seg_dur - EDGE_CHECK_SEC), EDGE_CHECK_SEC) if i < n - 1 else -91.0
        if head_db > EDGE_MAX_DB or tail_db > EDGE_MAX_DB:
            print(
                f"    [fallback] {u.item_id} 切口邊緣音量偏高 (head={head_db:.1f}dB, tail={tail_db:.1f}dB)，改單句補算",
                flush=True,
            )
            target.unlink(missing_ok=True)
            fallbacks.append(u)
            continue

        print(
            f"    [split ok] {u.item_id:10s} {seg_dur:5.2f}s | sim={sim:.2f} "
            f"| head={head_db:5.1f}dB tail={tail_db:5.1f}dB",
            flush=True,
        )
        results.append(
            ClipResult(
                item_id=u.item_id,
                text=u.text,
                voice=u.voice,
                wav_path=str(target),
                duration_sec=round(seg_dur, 3),
                method="transcribe-split",
                similarity=round(sim, 3),
                head_db=round(head_db, 1),
                tail_db=round(tail_db, 1),
            )
        )

    return results, fallbacks


def split_batch_silence_only(
    whole_wav: Path,
    utterances: list[Utterance],
    targets: list[Path],
) -> tuple[list[ClipResult], list[Utterance]]:
    """不呼叫 transcribe，僅依字元比例與靜音谷切分（較快，但無內容對齊保證）。"""
    gaps = _detect_silences(whole_wav, noise_db="-40dB", min_dur=0.25)
    total = _wav_duration(whole_wav)
    internal_gaps = [g for g in gaps if g[0] > 0.25 and g[1] < total - 0.15]
    n = len(utterances)
    weights = [max(1, len(_norm_compare(u.text))) for u in utterances]

    spans: list[tuple[float, float]] = []
    start = 0.0
    for k in range(n - 1):
        expect = start + (total - start) * weights[k] / sum(weights[k:])
        near = [g for g in internal_gaps if g[0] > start + 0.35 and abs((g[0] + g[1]) / 2.0 - expect) <= 3.0]
        if not near:
            print("    [fallback] 找不到足夠靜音谷，整批改單句補算", flush=True)
            return [], list(utterances)
        gap = max(near, key=lambda g: (g[1] - g[0]) - 0.18 * abs((g[0] + g[1]) / 2.0 - expect))
        mid = (gap[0] + gap[1]) / 2.0
        end_pos = min(gap[0] + PAD_TAIL_SEC, gap[1] - 0.05) if (gap[1] - gap[0]) > 0.35 else mid
        next_start = max(gap[1] - PAD_LEAD_SEC, gap[0] + 0.05) if (gap[1] - gap[0]) > 0.35 else mid
        spans.append((start, end_pos))
        start = next_start
    spans.append((start, total))

    results: list[ClipResult] = []
    fallbacks: list[Utterance] = []
    for i, (u, target, (a, b)) in enumerate(zip(utterances, targets, spans)):
        seg_dur = b - a
        if seg_dur < 0.35:
            fallbacks.append(u)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                FFMPEG_BIN, "-v", "error", "-y", "-i", str(whole_wav),
                "-ss", f"{a:.3f}", "-to", f"{b:.3f}", "-c:a", "pcm_s16le", str(target),
            ],
            check=True,
        )
        head_db = _edge_max_db(target, 0.0, EDGE_CHECK_SEC) if i > 0 else -91.0
        tail_db = _edge_max_db(target, max(0.0, seg_dur - EDGE_CHECK_SEC), EDGE_CHECK_SEC) if i < n - 1 else -91.0
        if head_db > EDGE_MAX_DB or tail_db > EDGE_MAX_DB:
            target.unlink(missing_ok=True)
            fallbacks.append(u)
            continue
        results.append(
            ClipResult(
                item_id=u.item_id,
                text=u.text,
                voice=u.voice,
                wav_path=str(target),
                duration_sec=round(seg_dur, 3),
                method="silence-split",
                head_db=round(head_db, 1),
                tail_db=round(tail_db, 1),
            )
        )
    return results, fallbacks


def concat_to_mp3(results: list[ClipResult], out_mp3: Path, gap_sec: float) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_p = Path(tmp)
        sil = tmp_p / "gap.wav"
        if gap_sec > 0:
            subprocess.run(
                [
                    FFMPEG_BIN, "-v", "error", "-y", "-f", "lavfi",
                    "-i", "anullsrc=r=24000:cl=mono", "-t", f"{gap_sec:.3f}",
                    "-c:a", "pcm_s16le", str(sil),
                ],
                check=True,
            )
        lines: list[str] = []
        for idx, r in enumerate(results):
            lines.append(f"file '{Path(r.wav_path).resolve()}'")
            if gap_sec > 0 and idx < len(results) - 1:
                lines.append(f"file '{sil.resolve()}'")
        lst = tmp_p / "concat.txt"
        lst.write_text("\n".join(lines) + "\n", encoding="utf-8")
        out_mp3.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                FFMPEG_BIN, "-v", "error", "-y", "-f", "concat", "-safe", "0",
                "-i", str(lst), "-c:a", "libmp3lame", "-b:a", "128k",
                "-ar", "24000", "-ac", "1", str(out_mp3),
            ],
            check=True,
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Gemini 3.8 Flash TTS 批次合併與時間戳記精準切音 CLI")
    parser.add_argument("--input", type=Path, help="輸入檔（.txt 每行一句，或 .json 陣列）")
    parser.add_argument("--text", action="append", help="直接傳入句子（可重複多次）")
    parser.add_argument("--stdin", action="store_true", help="從標準輸入逐行讀取")
    parser.add_argument("--out-dir", type=Path, default=Path("./tts_out"), help="輸出單句 WAV 與 manifest.json 目錄")
    parser.add_argument("--cache-dir", type=Path, default=None, help="快取目錄（預設 <out-dir>/.cache）")
    parser.add_argument("--voice", default="Zephyr", help="預設音色、自訂 voice_<id> 或別名（如 example-custom）")
    parser.add_argument("--style", default="", help="覆蓋風格提示詞")
    parser.add_argument("--language", default="", help="BCP-47 語言提示（如 zh-TW、en-US）")
    parser.add_argument("--multi-speaker", default="", help="雙人對話對應，如 Alice=Kore,Bob=Puck")
    parser.add_argument("--voices-file", type=Path, default=DEFAULT_VOICES_FILE, help="音色別名表 JSON 路徑")
    parser.add_argument("--list-voices", action="store_true", help="列出已登錄的預設與自訂音色別名")
    parser.add_argument("--model", default=DEFAULT_MODEL, help=f"TTS 模型（預設 {DEFAULT_MODEL}，輕量省費可選 {DEFAULT_FALLBACK_MODEL}）")
    parser.add_argument(
        "--fallback-model",
        nargs="?",
        const=DEFAULT_FALLBACK_MODEL,
        default=None,
        help=f"遇 429/RESOURCE_EXHAUSTED 配額上限時自動降級之模型（單獨傳入旗標時預設 {DEFAULT_FALLBACK_MODEL}）",
    )
    parser.add_argument("--batch-size", type=int, default=6, help="每批最多合併幾句（建議 4–8，預設 6）")
    parser.add_argument("--no-batch", action="store_true", help="關閉批次合併，全部單句合成")
    parser.add_argument(
        "--verify",
        choices=["transcribe", "silence"],
        default="transcribe",
        help="批次切音驗證模式：transcribe（時間戳記對齊，最準）或 silence（純靜音谷）",
    )
    parser.add_argument("--api-key", default=None, help="指定 GEMINI_API_KEY（覆蓋預設設定檔）")
    parser.add_argument("--env-file", type=Path, default=None, help="從指定 .env 讀取 GEMINI_API_KEY（跨專案自訂音色用）")
    parser.add_argument("--concat", type=Path, default=None, help="額外將所有單句依序合併成指定 MP3")
    parser.add_argument("--gap", type=float, default=0.5, help="搭配 --concat 時每句間插入幾秒靜音")
    parser.add_argument("--dry-run", action="store_true", help="僅預覽分批規劃與預估 API 呼叫次數，不送出請求")
    args = parser.parse_args()

    catalog = load_voices_catalog(args.voices_file)
    if args.list_voices:
        print(f"音色表來源：{args.voices_file}")
        for alias, info in catalog.items():
            print(f"  [{info['category']:8s}] {alias:16s} -> {info['voice']:20s} ({info.get('language','')}) | {info.get('note','')}")
        return

    utterances = load_utterances(args, catalog)
    out_dir = args.out_dir.resolve()
    cache_dir = args.cache_dir.resolve() if args.cache_dir else out_dir / ".cache"
    batch_size = max(2, min(8, args.batch_size))
    active_model = args.model
    fallback_model = args.fallback_model if args.fallback_model and args.fallback_model != args.model else None

    # 計算快取命中與分批規劃
    missing: list[Utterance] = []
    cached_map: dict[str, Path] = {}
    for u in utterances:
        cpath = _cache_wav_path(cache_dir, u, args.model)
        if cpath.exists() and cpath.stat().st_size > 1000:
            cached_map[u.item_id] = cpath
        else:
            missing.append(u)

    # 按 (voice, style, language) 分組（multi_speaker 保持單次呼叫）
    groups: dict[tuple[str, str, str], list[Utterance]] = {}
    singles_planned: list[Utterance] = []
    for u in missing:
        if args.no_batch or u.multi_speaker:
            singles_planned.append(u)
        else:
            groups.setdefault((u.voice, u.style, u.language), []).append(u)

    planned_batches: list[list[Utterance]] = []
    for grp_items in groups.values():
        if len(grp_items) == 1:
            singles_planned.extend(grp_items)
            continue
        n_batches = -(-len(grp_items) // batch_size)
        even_sz = -(-len(grp_items) // n_batches)
        for i in range(0, len(grp_items), even_sz):
            chunk = grp_items[i : i + even_sz]
            if len(chunk) >= 2:
                planned_batches.append(chunk)
            else:
                singles_planned.extend(chunk)

    est_tts = len(planned_batches) + len(singles_planned)
    est_asr = len(planned_batches) if args.verify == "transcribe" else 0
    fb_note = f"｜配額降級：{fallback_model}" if fallback_model else ""
    print(
        f"共 {len(utterances)} 句｜模型：{args.model}{fb_note}｜命中快取 {len(cached_map)} 句｜"
        f"預計批次 {len(planned_batches)} 批 + 單句 {len(singles_planned)} 句"
        f"（共約 {est_tts} 次 TTS + {est_asr} 次 Transcribe）"
    )
    if args.dry_run:
        for b_idx, batch in enumerate(planned_batches, 1):
            print(f"  [Batch {b_idx}] voice={batch[0].voice} ({len(batch)} 句): {[u.item_id for u in batch]}")
        for u in singles_planned:
            print(f"  [Single ] voice={u.voice} id={u.item_id}: {u.text[:40]}")
        return

    api_key = load_api_key(args.api_key, args.env_file)
    out_dir.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)

    result_by_id: dict[str, ClipResult] = {}
    for u in utterances:
        if u.item_id in cached_map:
            dst = out_dir / f"{u.item_id}.wav"
            shutil.copy2(cached_map[u.item_id], dst)
            result_by_id[u.item_id] = ClipResult(
                item_id=u.item_id,
                text=u.text,
                voice=u.voice,
                wav_path=str(dst),
                duration_sec=round(_wav_duration(dst), 3),
                method="cache",
                model=args.model,
            )

    tts_calls = 0
    asr_calls = 0
    fallbacks: list[Utterance] = []

    for b_idx, batch in enumerate(planned_batches, 1):
        v, style, lang = batch[0].voice, batch[0].style, batch[0].language
        batch_text = BATCH_SEPARATOR.join(u.text for u in batch)
        batch_style = f"{style} {BATCH_PAUSE_INSTRUCTION}".strip()

        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            whole_wav = tmp_p / f"batch_{b_idx}.wav"
            pacing = 6.5 if tts_calls >= 8 else 1.5
            used_model = _call_gemini_tts(
                batch_text,
                whole_wav,
                active_model,
                voice=v,
                style=batch_style,
                language=lang,
                api_key=api_key,
                label=f"Batch {b_idx} ({v}, {len(batch)} 句)",
                pacing_sec=pacing,
                fallback_model=fallback_model if active_model != fallback_model else None,
            )
            tts_calls += 1
            if used_model != active_model:
                active_model = used_model
                print(f"  [fallback-model] 後續批次與單句將維持使用 {active_model}", flush=True)

            # 依實際成功之模型寫入對應快取槽，避免降級音檔污染主模型快取
            targets = [_cache_wav_path(cache_dir, u, used_model) for u in batch]

            if args.verify == "transcribe":
                segs = _call_gemini_transcribe(whole_wav, tmp_p / f"batch_{b_idx}.json", api_key=api_key)
                asr_calls += 1
                if segs:
                    ok_res, fb = split_batch_with_transcribe(whole_wav, batch, targets, segs)
                else:
                    print("    [warn] transcribe 未回傳分段，降級為純靜音切分", flush=True)
                    ok_res, fb = split_batch_silence_only(whole_wav, batch, targets)
            else:
                ok_res, fb = split_batch_silence_only(whole_wav, batch, targets)

            for r in ok_res:
                dst = out_dir / f"{r.item_id}.wav"
                shutil.copy2(r.wav_path, dst)
                r.wav_path = str(dst)
                r.model = used_model
                result_by_id[r.item_id] = r
            fallbacks.extend(fb)

    # 執行原生單句 + 退回單句補算
    for u, is_fb in [(x, False) for x in singles_planned] + [(x, True) for x in fallbacks]:
        dst = out_dir / f"{u.item_id}.wav"
        # 若已降級切換模型且降級模型快取已有此句，直接復用
        if active_model != args.model:
            alt_cache = _cache_wav_path(cache_dir, u, active_model)
            if alt_cache.exists() and alt_cache.stat().st_size > 1000:
                shutil.copy2(alt_cache, dst)
                result_by_id[u.item_id] = ClipResult(
                    item_id=u.item_id,
                    text=u.text,
                    voice=u.voice,
                    wav_path=str(dst),
                    duration_sec=round(_wav_duration(dst), 3),
                    method="cache",
                    model=active_model,
                )
                continue

        pacing = 6.5 if tts_calls >= 8 else 1.5
        with tempfile.TemporaryDirectory() as tmp:
            tmp_wav = Path(tmp) / f"{u.item_id}.wav"
            used_model = _call_gemini_tts(
                u.text,
                tmp_wav,
                active_model,
                voice=u.voice,
                style=u.style,
                language=u.language,
                multi_speaker=u.multi_speaker,
                api_key=api_key,
                label=f"{'Fallback' if is_fb else 'Single'} {u.item_id} ({u.voice})",
                pacing_sec=pacing,
                fallback_model=fallback_model if active_model != fallback_model else None,
            )
            tts_calls += 1
            if used_model != active_model:
                active_model = used_model
                print(f"  [fallback-model] 後續單句將維持使用 {active_model}", flush=True)
            cpath = _cache_wav_path(cache_dir, u, used_model)
            cpath.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(tmp_wav, cpath)
            shutil.copy2(cpath, dst)

        method = "multi-speaker" if u.multi_speaker else ("single-fallback" if is_fb else "single")
        result_by_id[u.item_id] = ClipResult(
            item_id=u.item_id,
            text=u.text,
            voice=u.voice,
            wav_path=str(dst),
            duration_sec=round(_wav_duration(dst), 3),
            method=method,
            model=used_model,
        )

    ordered_results = [result_by_id[u.item_id] for u in utterances]
    models_used = sorted({r.model for r in ordered_results if r.model})
    manifest = {
        "model": args.model,
        "fallback_model": fallback_model,
        "models_used": models_used,
        "verify": args.verify,
        "tts_calls": tts_calls,
        "asr_calls": asr_calls,
        "clips": [asdict(r) for r in ordered_results],
    }
    manifest_path = out_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"完成！輸出 {len(ordered_results)} 個音檔至 {out_dir}（TTS={tts_calls} 次，Transcribe={asr_calls} 次）")
    print(f"Manifest：{manifest_path}")

    if args.concat:
        concat_to_mp3(ordered_results, args.concat.resolve(), args.gap)
        print(f"已合併輸出 MP3：{args.concat.resolve()}")


if __name__ == "__main__":
    main()
