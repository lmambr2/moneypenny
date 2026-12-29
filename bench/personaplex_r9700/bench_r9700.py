#!/usr/bin/env python3
"""Linux / AMD RDNA 4 (R9700, gfx1201) benchmark & A/B audio harness for PersonaPlex-7B.

Measures the full streaming pipeline (Mimi encode -> LM main -> depformer -> Mimi decode)
across BF16, INT8, and native RDNA 4 FP8 E4M3 with dep_q=16 vs dep_q=8, optional
3000-frame full-KV-cache warmup, wall-clock 80 ms paced live-clock jitter soak, and
deterministic seeded A/B WAV + token agreement comparison.

Examples:
  python3 bench/personaplex_r9700/bench_r9700.py --mode matrix --dry-run-plan
  python3 bench/personaplex_r9700/bench_r9700.py --personaplex-dir ~/personaplex-rocm \
      --mode matrix --warm-kv 3000 --paced-seconds 30 --ab-wav ./out/wavs --json ./out/results.json
"""

from __future__ import annotations

import argparse
import glob
import json
import math
import os
import subprocess
import sys
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Exact parameter counts matching nvidia/personaplex-7b-v1 (Moshi 7B, dim=4096, 32 layers)
TEMPORAL_QUANT_PARAMS = 32 * (3 * 4096 * 4096 + 4096 * 4096 + 3 * 11264 * 4096) + 32000 * 4096
DEPFORMER_STEP_BF16_BYTES = 83_360_000 * 2  # ~166.7 MB per depformer codebook step (BF16)
TEMPORAL_KV_BYTES_PER_POS = 32 * 2 * 32 * 128 * 2  # 32 layers * KV * 32 heads * 128 d * BF16
MAX_KV_CONTEXT = 3000
FRAME_BUDGET_MS = 80.0
FRAME_BUDGET_S = 0.080
SAMPLE_RATE = 24000
R9700_PEAK_GBPS = 640.0

DEFAULT_PROMPT = (
    "You are Colonel Moneypenny, a sharp, composed, disciplined British military "
    "operations officer and radio DJ serving an org on TeamSpeak. Be concise, direct, "
    "and accurate."
)


@dataclass(frozen=True, slots=True)
class ModeSpec:
    name: str
    quant: str  # "bf16" | "int8" | "fp8"
    dep_q: int  # 8 | 16
    mimi_fp16: bool = False

    def env_overrides(self) -> dict[str, str]:
        return {
            "PERSONAPLEX_DEP_Q": str(self.dep_q),
            "PERSONAPLEX_INT8": "1" if self.quant == "int8" else "0",
            "PERSONAPLEX_FP8": "1" if self.quant == "fp8" else "0",
            "PERSONAPLEX_MIMI_FP16": "1" if self.mimi_fp16 else "0",
        }


MODES: dict[str, ModeSpec] = {
    "bf16_dep16": ModeSpec("bf16_dep16", "bf16", 16),
    "bf16_dep8": ModeSpec("bf16_dep8", "bf16", 8),
    "int8_dep16": ModeSpec("int8_dep16", "int8", 16),
    "int8_dep8": ModeSpec("int8_dep8", "int8", 8),
    "fp8_dep16": ModeSpec("fp8_dep16", "fp8", 16),
    "fp8_dep8": ModeSpec("fp8_dep8", "fp8", 8),
}
MATRIX_ORDER = ("bf16_dep16", "bf16_dep8", "int8_dep16", "int8_dep8", "fp8_dep16", "fp8_dep8")
AB_WAV_MODES = ("bf16_dep16", "bf16_dep8", "int8_dep8", "fp8_dep8")


def estimate_lm_bytes_per_frame(quant: str, dep_q: int, kv_pos: int) -> dict[str, int]:
    """Estimate exact decimal bytes streamed through HBM/GDDR6 per 80 ms LM step."""
    bytes_per_param = 2 if quant == "bf16" else 1
    temporal_bytes = TEMPORAL_QUANT_PARAMS * bytes_per_param
    # Per-row fp32 scales add negligible overhead (~1 MB across temporal layers).
    depformer_bytes = int(dep_q) * DEPFORMER_STEP_BF16_BYTES
    kv_bytes = min(max(int(kv_pos), 0), MAX_KV_CONTEXT) * TEMPORAL_KV_BYTES_PER_POS
    total = temporal_bytes + depformer_bytes + kv_bytes
    return {
        "temporal_bytes": temporal_bytes,
        "depformer_bytes": depformer_bytes,
        "kv_bytes": kv_bytes,
        "total_bytes": total,
    }


def _find_amdgpu_sysfs_cards() -> list[str]:
    cards: list[str] = []
    for path in sorted(glob.glob("/sys/class/drm/card[0-9]*/device/vendor")):
        try:
            if Path(path).read_text(encoding="utf-8").strip().lower() == "0x1002":
                cards.append(str(Path(path).parent))
        except OSError:
            continue
    return cards


def _parse_active_dpm_clock(raw: str) -> str:
    for line in raw.splitlines():
        if "*" in line:
            return line.strip()
    return raw.strip().splitlines()[0] if raw.strip() else ""


def sample_amdgpu_clocks(card_dir: str | None) -> dict[str, str]:
    if not card_dir:
        return {}
    base = Path(card_dir)
    out: dict[str, str] = {}
    for fname in ("power_dpm_force_performance_level", "pp_dpm_sclk", "pp_dpm_mclk"):
        fp = base / fname
        try:
            raw = fp.read_text(encoding="utf-8")
            out[fname] = _parse_active_dpm_clock(raw) if fname.startswith("pp_dpm_") else raw.strip()
        except OSError:
            continue
    for hwmon_pwr in sorted(base.glob("hwmon/hwmon*/power1_average")):
        try:
            uw = int(hwmon_pwr.read_text(encoding="utf-8").strip())
            out["power_w"] = f"{uw / 1_000_000:.1f}"
            break
        except (OSError, ValueError):
            continue
    return out


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, max(0, int(len(sorted_vals) * pct)))
    return sorted_vals[idx]


def _summarize_ms(samples_ms: list[float]) -> dict[str, float]:
    if not samples_ms:
        return {"mean": 0.0, "p50": 0.0, "p95": 0.0, "p99": 0.0, "max": 0.0}
    xs = sorted(samples_ms)
    return {
        "mean": round(sum(xs) / len(xs), 3),
        "p50": round(_percentile(xs, 0.50), 3),
        "p95": round(_percentile(xs, 0.95), 3),
        "p99": round(_percentile(xs, 0.99), 3),
        "max": round(xs[-1], 3),
    }


def _write_wav_s16le(path: Path, pcm_f32: Any, sample_rate: int = SAMPLE_RATE) -> None:
    import numpy as np

    clipped = np.clip(np.asarray(pcm_f32, dtype=np.float32), -1.0, 1.0)
    s16 = (clipped * 32767.0).astype("<i2")
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(s16.tobytes())


def _build_dry_run_plan(args: argparse.Namespace) -> dict[str, Any]:
    modes = list(MATRIX_ORDER) if args.mode == "matrix" else [args.mode]
    warm_kv = args.warm_kv if args.warm_kv is not None else (MAX_KV_CONTEXT if args.mode == "matrix" else 0)
    if args.full_ctx:
        warm_kv = MAX_KV_CONTEXT
    rows: list[dict[str, Any]] = []
    for name in modes:
        spec = MODES[name]
        est = estimate_lm_bytes_per_frame(spec.quant, spec.dep_q, warm_kv)
        floor_ms = (est["total_bytes"] / 1e9) / R9700_PEAK_GBPS * 1000.0
        rows.append(
            {
                "mode": spec.name,
                "quant": spec.quant,
                "dep_q": spec.dep_q,
                "mimi_fp16": bool(args.mimi_fp16),
                "warm_kv": warm_kv,
                "estimated_lm_gb_per_frame": round(est["total_bytes"] / 1e9, 3),
                "estimated_temporal_gb": round(est["temporal_bytes"] / 1e9, 3),
                "estimated_depformer_gb": round(est["depformer_bytes"] / 1e9, 3),
                "estimated_kv_gb": round(est["kv_bytes"] / 1e9, 3),
                "theoretical_640gbps_lm_floor_ms": round(floor_ms, 2),
                "env": spec.env_overrides(),
            }
        )
    return {
        "dry_run": True,
        "random_weights": bool(args.random),
        "frames": int(args.frames),
        "warm_kv": warm_kv,
        "paced_seconds": float(args.paced_seconds),
        "ab_wav": str(args.ab_wav) if args.ab_wav else None,
        "amdgpu_sysfs_cards": _find_amdgpu_sysfs_cards(),
        "modes": rows,
    }


def _import_personaplex(personaplex_dir: Path | None) -> None:
    if personaplex_dir is not None:
        moshi_root = personaplex_dir / "moshi"
        if not moshi_root.is_dir():
            raise FileNotFoundError(f"Expected moshi package directory at {moshi_root}")
        sys.path.insert(0, str(moshi_root))


def _load_models(random_weights: bool, mimi_fp16: bool, device: Any) -> tuple[Any, Any, str | None]:
    import torch
    from moshi.models import loaders

    if random_weights:
        orig = loaders.load_model
        loaders.load_model = lambda *a, **k: None
        try:
            mimi = loaders.get_mimi("random.safetensors", device)
        finally:
            loaders.load_model = orig
        lm = loaders.get_moshi_lm(None, device=device)
        tok_path = None
    else:
        from huggingface_hub import hf_hub_download

        mimi_w = hf_hub_download(loaders.DEFAULT_REPO, loaders.MIMI_NAME)
        lm_w = hf_hub_download(loaders.DEFAULT_REPO, loaders.MOSHI_NAME)
        tok_path = hf_hub_download(loaders.DEFAULT_REPO, loaders.TEXT_TOKENIZER_NAME)
        mimi = loaders.get_mimi(mimi_w, device)
        lm = loaders.get_moshi_lm(lm_w, device=device)
    if mimi_fp16:
        mimi = mimi.to(dtype=torch.float16)
    lm.eval()
    mimi.eval()
    return mimi, lm, tok_path


def _wrap_graph_timer(obj: Any, bucket: list[float]) -> Any:
    import torch

    orig = obj.__call__

    class _Timed:
        def __call__(self, *a: Any, **kw: Any) -> Any:
            torch.cuda.synchronize()
            t0 = time.perf_counter()
            res = orig(*a, **kw)
            torch.cuda.synchronize()
            bucket.append((time.perf_counter() - t0) * 1000.0)
            return res

    return _Timed()


def _run_single_worker(args: argparse.Namespace) -> dict[str, Any]:
    spec = MODES[args.mode]
    for k, v in spec.env_overrides().items():
        os.environ[k] = v
    if args.mimi_fp16:
        os.environ["PERSONAPLEX_MIMI_FP16"] = "1"
    if args.no_torch_compile:
        os.environ["NO_TORCH_COMPILE"] = "1"

    _import_personaplex(args.personaplex_dir)

    import numpy as np
    import torch
    from moshi.models.lm import LMGen

    device = torch.device("cuda")
    warm_kv = args.warm_kv if args.warm_kv is not None else 0
    if args.full_ctx:
        warm_kv = MAX_KV_CONTEXT

    t_load = time.perf_counter()
    mimi, lm, tok_path = _load_models(args.random, bool(args.mimi_fp16), device)
    load_sec = time.perf_counter() - t_load

    frame = int(mimi.sample_rate / mimi.frame_rate)
    mimi_dtype = torch.float16 if args.mimi_fp16 else torch.float32
    gen = LMGen(
        lm,
        device=device,
        sample_rate=mimi.sample_rate,
        frame_rate=mimi.frame_rate,
        audio_silence_frame_cnt=int(0.5 * mimi.frame_rate),
    )
    mimi.streaming_forever(1)
    gen.streaming_forever(1)

    cards = _find_amdgpu_sysfs_cards()
    gpu_idx = int(os.environ.get("HIP_VISIBLE_DEVICES", "0").split(",")[0] or 0)
    card_dir = cards[gpu_idx] if gpu_idx < len(cards) else (cards[0] if cards else None)

    torch.cuda.reset_peak_memory_stats()

    # Warmup / graph capture + optional ring KV cache fill
    warmup_iters = max(12, warm_kv + 2)
    with torch.no_grad():
        for i in range(warmup_iters):
            chunk = torch.randn(1, 1, frame, device=device, dtype=mimi_dtype) * 0.05
            codes = mimi.encode(chunk)
            if i < 12 or i % 16 == 0:
                tokens = gen.step(codes[:, :, 0:1])
                if tokens is not None and i < 12:
                    _ = mimi.decode(tokens[:, 1:9]).cpu()
            else:
                gen.step(codes[:, :, 0:1])
    torch.cuda.synchronize()

    kv_pos_after_warm = int(getattr(gen._streaming_state, "offset", warm_kv))
    st = gen._streaming_state
    main_ms: list[float] = []
    depth_ms: list[float] = []
    orig_main, orig_depth = st.graphed_main, st.graphed_depth
    st.graphed_main = _wrap_graph_timer(orig_main, main_ms)
    st.graphed_depth = _wrap_graph_timer(orig_depth, depth_ms)

    enc_ms: list[float] = []
    lm_ms: list[float] = []
    dec_ms: list[float] = []
    frame_ms: list[float] = []

    with torch.no_grad():
        for _ in range(args.frames):
            chunk = torch.randn(1, 1, frame, device=device, dtype=mimi_dtype) * 0.05
            torch.cuda.synchronize()
            t0 = time.perf_counter()
            codes = mimi.encode(chunk)
            torch.cuda.synchronize()
            t1 = time.perf_counter()
            tokens = gen.step(codes[:, :, 0:1])
            torch.cuda.synchronize()
            t2 = time.perf_counter()
            if tokens is not None:
                pcm = mimi.decode(tokens[:, 1:9])
                _ = pcm.cpu()
            torch.cuda.synchronize()
            t3 = time.perf_counter()
            enc_ms.append((t1 - t0) * 1000.0)
            lm_ms.append((t2 - t1) * 1000.0)
            dec_ms.append((t3 - t2) * 1000.0)
            frame_ms.append((t3 - t0) * 1000.0)

    # Restore unwrapped graphs for optional wall-clock paced soak
    st.graphed_main, st.graphed_depth = orig_main, orig_depth

    lm_est = estimate_lm_bytes_per_frame(spec.quant, int(lm.dep_q), kv_pos_after_warm)
    mean_lm_s = (sum(lm_ms) / len(lm_ms)) / 1000.0 if lm_ms else 1.0
    mean_frame_ms = sum(frame_ms) / len(frame_ms) if frame_ms else 0.0
    effective_lm_gbps = (lm_est["total_bytes"] / 1e9) / max(mean_lm_s, 1e-9)

    paced_summary: dict[str, Any] | None = None
    if args.paced_seconds > 0:
        paced_frames = max(1, int(args.paced_seconds / FRAME_BUDGET_S))
        paced_ms: list[float] = []
        clock_active: list[dict[str, str]] = []
        clock_sleep: list[dict[str, str]] = []
        t_start = time.perf_counter()
        misses = 0
        with torch.no_grad():
            for i in range(paced_frames):
                chunk = torch.randn(1, 1, frame, device=device, dtype=mimi_dtype) * 0.05
                f0 = time.perf_counter()
                codes = mimi.encode(chunk)
                tokens = gen.step(codes[:, :, 0:1])
                if tokens is not None:
                    _ = mimi.decode(tokens[:, 1:9]).cpu()
                torch.cuda.synchronize()
                elapsed_ms = (time.perf_counter() - f0) * 1000.0
                paced_ms.append(elapsed_ms)
                if elapsed_ms > FRAME_BUDGET_MS:
                    misses += 1
                if i % 25 == 0:
                    clock_active.append(sample_amdgpu_clocks(card_dir))
                deadline = t_start + (i + 1) * FRAME_BUDGET_S
                rem = deadline - time.perf_counter()
                if rem > 0.002:
                    time.sleep(rem * 0.5)
                    if i % 25 == 0:
                        clock_sleep.append(sample_amdgpu_clocks(card_dir))
                    rem2 = deadline - time.perf_counter()
                    if rem2 > 0:
                        time.sleep(rem2)
        total_drift_ms = ((time.perf_counter() - t_start) - paced_frames * FRAME_BUDGET_S) * 1000.0
        paced_summary = {
            "frames": paced_frames,
            "frame_ms": _summarize_ms(paced_ms),
            "misses_80ms": misses,
            "drift_ms": round(total_drift_ms, 2),
            "clocks_active_sample": clock_active[-1] if clock_active else {},
            "clocks_sleep_sample": clock_sleep[-1] if clock_sleep else {},
        }

    result: dict[str, Any] = {
        "mode": spec.name,
        "quant": spec.quant,
        "dep_q": int(lm.dep_q),
        "mimi_fp16": bool(args.mimi_fp16),
        "random_weights": bool(args.random),
        "torch": torch.__version__,
        "hip": getattr(torch.version, "hip", None),
        "device": torch.cuda.get_device_name(0),
        "load_sec": round(load_sec, 2),
        "kv_pos": kv_pos_after_warm,
        "enc_ms": _summarize_ms(enc_ms),
        "lm_main_ms": _summarize_ms(main_ms),
        "lm_depth_ms": _summarize_ms(depth_ms),
        "lm_total_ms": _summarize_ms(lm_ms),
        "dec_ms": _summarize_ms(dec_ms),
        "frame_ms": _summarize_ms(frame_ms),
        "misses_80ms": sum(1 for v in frame_ms if v > FRAME_BUDGET_MS),
        "rtf": round(FRAME_BUDGET_MS / mean_frame_ms, 3) if mean_frame_ms > 0 else 0.0,
        "estimated_lm_gb_per_frame": round(lm_est["total_bytes"] / 1e9, 3),
        "effective_lm_gbps": round(effective_lm_gbps, 1),
        "peak_vram_gib": round(torch.cuda.max_memory_allocated() / (1024**3), 2),
        "paced_soak": paced_summary,
    }

    if args.ab_worker_out:
        out_dir = Path(args.ab_worker_out)
        out_dir.mkdir(parents=True, exist_ok=True)
        ab_frames = int(args.ab_frames)
        torch.manual_seed(int(args.seed))
        gen.use_sampling = False
        if tok_path is not None:
            import sentencepiece

            sp = sentencepiece.SentencePieceProcessor(tok_path)
            gen.text_prompt_tokens = sp.encode(f"<system> {args.prompt} <system>")
            voice_path = args.voice_prompt
            if voice_path and Path(voice_path).is_file():
                if voice_path.endswith(".pt"):
                    gen.load_voice_prompt_embeddings(voice_path)
                else:
                    gen.load_voice_prompt(voice_path)
                gen.step_system_prompts(mimi)

        stim_gen = torch.Generator(device="cpu").manual_seed(int(args.seed))
        text_toks: list[int] = []
        audio_toks: list[list[int]] = []
        wav_chunks: list[Any] = []
        with torch.no_grad():
            for _ in range(ab_frames):
                cpu_chunk = torch.randn(1, 1, frame, generator=stim_gen) * 0.03
                chunk = cpu_chunk.to(device=device, dtype=mimi_dtype)
                codes = mimi.encode(chunk)
                tokens = gen.step(codes[:, :, 0:1])
                if tokens is None:
                    continue
                text_toks.append(int(tokens[0, 0, 0].item()))
                audio_toks.append([int(x) for x in tokens[0, 1:9, 0].tolist()])
                pcm = mimi.decode(tokens[:, 1:9]).float().cpu().numpy()[0, 0]
                wav_chunks.append(pcm)
        wav = np.concatenate(wav_chunks) if wav_chunks else np.zeros(0, dtype=np.float32)
        wav_path = out_dir / f"{spec.name}.wav"
        tok_file = out_dir / f"{spec.name}.npz"
        _write_wav_s16le(wav_path, wav)
        np.savez(
            tok_file,
            text_tokens=np.asarray(text_toks, dtype=np.int32),
            audio_tokens=np.asarray(audio_toks, dtype=np.int32),
            wav=wav.astype(np.float32),
        )
        result["ab_wav_path"] = str(wav_path)
        result["ab_tokens_path"] = str(tok_file)

    return result


def _compute_ab_summary(ab_dir: Path, modes: list[str]) -> dict[str, Any]:
    import numpy as np

    ref_name = "bf16_dep16"
    ref_npz = ab_dir / f"{ref_name}.npz"
    if not ref_npz.is_file():
        return {"error": f"Missing reference {ref_npz}"}
    ref = np.load(ref_npz)
    ref_txt = ref["text_tokens"]
    ref_aud = ref["audio_tokens"]
    ref_wav = ref["wav"]

    comparisons: dict[str, Any] = {}
    for name in modes:
        npz_path = ab_dir / f"{name}.npz"
        if not npz_path.is_file():
            continue
        cur = np.load(npz_path)
        n_txt = min(len(ref_txt), len(cur["text_tokens"]))
        n_aud = min(len(ref_aud), len(cur["audio_tokens"]))
        n_wav = min(len(ref_wav), len(cur["wav"]))
        txt_match = float(np.mean(ref_txt[:n_txt] == cur["text_tokens"][:n_txt]) * 100.0) if n_txt else 0.0
        aud_match = float(np.mean(ref_aud[:n_aud] == cur["audio_tokens"][:n_aud]) * 100.0) if n_aud else 0.0
        diff = ref_wav[:n_wav].astype(np.float64) - cur["wav"][:n_wav].astype(np.float64)
        sig_pow = float(np.mean(ref_wav[:n_wav].astype(np.float64) ** 2)) if n_wav else 0.0
        noise_pow = float(np.mean(diff**2)) if n_wav else 0.0
        if noise_pow == 0.0:
            snr_db = float("inf")
        elif sig_pow == 0.0:
            snr_db = 0.0
        else:
            snr_db = 10.0 * math.log10(sig_pow / noise_pow)
        comparisons[name] = {
            "text_token_agreement_pct": round(txt_match, 3),
            "audio_codebook_agreement_pct": round(aud_match, 3),
            "text_exact_match": bool(n_txt > 0 and txt_match == 100.0),
            "audio_exact_match": bool(n_aud > 0 and aud_match == 100.0),
            "pcm_max_abs_diff": round(float(np.max(np.abs(diff))) if n_wav else 0.0, 6),
            "waveform_snr_db": None if math.isinf(snr_db) else round(snr_db, 2),
            "waveform_identical": noise_pow == 0.0,
        }
    summary = {"reference": ref_name, "comparisons": comparisons}
    (ab_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary


def _run_matrix(args: argparse.Namespace) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    ab_dir = Path(args.ab_wav).expanduser().resolve() if args.ab_wav else None
    for name in MATRIX_ORDER:
        cmd = [
            sys.executable,
            str(Path(__file__).resolve()),
            "--worker",
            "--mode",
            name,
            "--frames",
            str(args.frames),
            "--seed",
            str(args.seed),
            "--ab-frames",
            str(args.ab_frames),
            "--prompt",
            args.prompt,
        ]
        if args.personaplex_dir:
            cmd += ["--personaplex-dir", str(args.personaplex_dir)]
        if args.random:
            cmd.append("--random")
        if args.warm_kv is not None:
            cmd += ["--warm-kv", str(args.warm_kv)]
        if args.full_ctx:
            cmd.append("--full-ctx")
        if args.mimi_fp16:
            cmd.append("--mimi-fp16")
        if args.no_torch_compile:
            cmd.append("--no-torch-compile")
        if args.paced_seconds > 0:
            cmd += ["--paced-seconds", str(args.paced_seconds)]
        if args.voice_prompt:
            cmd += ["--voice-prompt", str(args.voice_prompt)]
        if ab_dir and name in AB_WAV_MODES:
            cmd += ["--ab-worker-out", str(ab_dir)]
        print(f"=== Running mode: {name} ===", flush=True)
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            print(proc.stderr, file=sys.stderr)
            raise RuntimeError(f"Worker failed for mode {name} (exit {proc.returncode})")
        last_line = [ln for ln in proc.stdout.splitlines() if ln.strip()][-1]
        row = json.loads(last_line)
        rows.append(row)
        print(
            f"  frame={row['frame_ms']['mean']:.2f}ms (p95={row['frame_ms']['p95']:.2f}) "
            f"lm={row['lm_total_ms']['mean']:.2f}ms (main={row['lm_main_ms']['mean']:.2f}, "
            f"depth={row['lm_depth_ms']['mean']:.2f}) gbps={row['effective_lm_gbps']:.1f} "
            f"vram={row['peak_vram_gib']:.2f}GiB rtf={row['rtf']:.2f}x",
            flush=True,
        )

    out: dict[str, Any] = {"rows": rows}
    if ab_dir:
        out["ab_summary"] = _compute_ab_summary(ab_dir, list(AB_WAV_MODES))
    return out


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="RDNA 4 / R9700 PersonaPlex-7B benchmark and A/B audio suite")
    ap.add_argument("--personaplex-dir", type=Path, default=None, help="Path to patched personaplex-rocm checkout")
    ap.add_argument(
        "--mode",
        choices=(*MATRIX_ORDER, "matrix"),
        default="matrix",
        help="Single mode or full 6-row matrix",
    )
    ap.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--random", action="store_true", help="Use random weights instead of Hugging Face weights")
    ap.add_argument("--warm-kv", type=int, default=None, help="Pre-warm ring KV cache with N frames before timing")
    ap.add_argument("--full-ctx", action="store_true", help="Shortcut for --warm-kv 3000")
    ap.add_argument("--frames", type=int, default=200, help="Measured frames per mode")
    ap.add_argument("--paced-seconds", type=float, default=0.0, help="Wall-clock 80 ms paced live soak duration")
    ap.add_argument("--mimi-fp16", action="store_true", help="Cast Mimi codec from FP32 to FP16")
    ap.add_argument("--no-torch-compile", action="store_true", help="Disable torch.compile (NO_TORCH_COMPILE=1)")
    ap.add_argument("--ab-wav", type=Path, default=None, help="Output directory for seeded A/B WAV comparisons")
    ap.add_argument("--ab-worker-out", type=str, default="", help=argparse.SUPPRESS)
    ap.add_argument("--ab-frames", type=int, default=125, help="Frames to synthesize for A/B audio (125 = 10 s)")
    ap.add_argument("--seed", type=int, default=42424, help="Deterministic seed for A/B comparison")
    ap.add_argument("--prompt", type=str, default=DEFAULT_PROMPT, help="System persona prompt for A/B WAV run")
    ap.add_argument("--voice-prompt", type=str, default="", help="Optional path to voice prompt .pt/.wav file")
    ap.add_argument("--json", type=Path, default=None, help="Write full JSON report to this path")
    ap.add_argument("--dry-run-plan", action="store_true", help="Print resolved matrix & byte budgets without GPU")
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.dry_run_plan:
        payload = _build_dry_run_plan(args)
        txt = json.dumps(payload, indent=2)
        if args.json:
            args.json.parent.mkdir(parents=True, exist_ok=True)
            args.json.write_text(txt + "\n", encoding="utf-8")
        print(txt)
        return 0

    if args.worker:
        result = _run_single_worker(args)
        print(json.dumps(result))
        return 0

    if args.mode == "matrix":
        payload = _run_matrix(args)
    else:
        if args.ab_wav and args.mode in AB_WAV_MODES:
            args.ab_worker_out = str(Path(args.ab_wav).expanduser().resolve())
        payload = _run_single_worker(args)

    txt = json.dumps(payload, indent=2)
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(txt + "\n", encoding="utf-8")
    else:
        print(txt)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
