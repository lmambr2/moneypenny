# PersonaPlex-7B Linux / AMD RDNA 4 (R9700, `gfx1201`) Patch & Benchmark Suite

This directory packages a drop-in, idempotent patch for [`HrMarcussen/personaplex-rocm`](https://github.com/HrMarcussen/personaplex-rocm) (verified at commit `0ebc975191352f02b26d151f4d478350dcf42ef5`) plus an isolated-subprocess benchmark and seeded A/B audio harness tailored for **AMD Radeon AI PRO R9700 (`gfx1201`, 32 GB GDDR6, 640 GB/s)** on Linux ROCm 7.2+.

See [`docs/personaplex-duplex-plan.md`](../../docs/personaplex-duplex-plan.md) for the companion Moneypenny v2 integration plan.

## What the Patch Upgrades

| File in `personaplex-rocm` | Upgrade |
|---|---|
| `moshi/moshi/_platform_env.py` | Defaults `NO_TORCH_COMPILE=1` on ROCm even when Linux Triton is installed, preventing `@torch_compile_lazy` from bypassing custom ctypes HIP GEMV/attention/norm kernels (`not _tracing()`). |
| `moshi/moshi/kernels/gemv.hip` | Hardware BF16 `v_dot2_f32_bf16`, `2x`-unrolled INT8 + `gemv_i8_r4`, and **RDNA 4 native `W8A16` FP8 (OCP E4M3fn)** via `v_cvt_pk_f32_fp8` (with software IEEE fallback for `gfx11xx`). All 15 kernels compile to `<= 62` VGPRs with **zero spills** (`private_segment_fixed_size = 0`) on `gfx1201`. |
| `moshi/moshi/kernels/fused.hip` | Device-pointer KV prefix pinning (`const int* pin_ptr`) compatible with HIP graph capture, exact wrapped-ring position reconstruction over `R = C - pin_prefix`, and causal early-step masking (`pos_q < pin_prefix`). |
| `moshi/moshi/kernels/__init__.py` | Registers `gemv_i8_r4` and `gemv_fp8_*`, adds single-arch `gfx1201` compilation (faster startup), arch-scoped tuning cache (`fast_gemv_tuning_<arch>.json`), Linux `/opt/rocm*` clang discovery, FP8 quantization helpers, and device-side `_KV_PIN_TENSORS` helpers. |
| `moshi/moshi/models/loaders.py` | Adds `PERSONAPLEX_FP8=1` streaming CPU->GPU weight quantization and **`PERSONAPLEX_DEP_Q=8`** depformer pruning (drops dead duplicated codebooks `8..15` and `depformer_emb.7`, cutting ~1.33 GiB VRAM and ~6 ms/frame). |
| `moshi/moshi/models/lm.py` | Adds `PERSONAPLEX_DEP_Q_EXIT=8` early exit in `LMGen.depformer_step` with shape-preserving zero padding, plus `_record_kv_pin()` and `set_kv_pin(0)` reset hooks. |

A/B WAV runs in `bench_r9700.py` tear down the latency state and run eager and greedy (`NO_CUDA_GRAPH=1`, `use_sampling=False`) after the graphed timing/soak pass to avoid ROCm 7.2 `gfx1201` second-graph-capture aborts, auto-load `NATF2.pt` (extracting `voices.tgz` into writable `~/.cache/personaplex-rocm` when the Hugging Face hub cache is read-only) and `assets/test/input_assistant.wav` when present, and emit `clips` (RMS dBFS + transcripts) and `pairwise` (`bf16_dep8_vs_bf16_dep16`, `int8_dep8_vs_bf16_dep8`, `fp8_dep8_vs_bf16_dep8`, `fp8_dep8_vs_int8_dep8`) in `wavs/summary.json`.

## Prerequisites on `bigboi` (Linux ROCm 7.2)

- Python 3.12 virtualenv with ROCm PyTorch (`torch >= 2.9` with `+rocm7.2`), `safetensors`, `numpy`, `sentencepiece`, and `huggingface_hub`.
- Accepted license for [`nvidia/personaplex-7b-v1`](https://huggingface.co/nvidia/personaplex-7b-v1) and `HF_TOKEN` configured (or pass `--random` to benchmark without weights).

## One-Command Run

```bash
# Full matrix (bf16/int8/fp8 x dep_q=16/8), 3000-frame full KV warmup,
# 30 s wall-clock 80 ms paced soak, and seeded A/B WAV output:
./bench/personaplex_r9700/run_r9700_suite.sh --gpu 0 --out ./bench-out/r9700

# Quick random-weight smoke test:
./bench/personaplex_r9700/run_r9700_suite.sh --gpu 0 --random --quick

# Dry-run plan (CPU-only, prints matrix & theoretical byte budgets):
python3 bench/personaplex_r9700/bench_r9700.py --mode matrix --dry-run-plan
```

## Patcher Controls

```bash
python3 bench/personaplex_r9700/apply_r9700_patch.py --target ~/personaplex-rocm
python3 bench/personaplex_r9700/apply_r9700_patch.py --target ~/personaplex-rocm --check
python3 bench/personaplex_r9700/apply_r9700_patch.py --target ~/personaplex-rocm --revert
```

## Environment Switches

- `PERSONAPLEX_DEP_Q=8` (verified recommended default) or `16` (stock parity).
- `PERSONAPLEX_DEP_Q_EXIT=8` — early-exit inside `LMGen.depformer_step` without changing model weights.
- `PERSONAPLEX_INT8=1` — 2x-unrolled per-row symmetric INT8 (**verified R9700 default**: `30.54 ms` mean / `30.98 ms` p95 @ `kv_pos=3002`, `10.15 GiB`, `67-124 W` under 240 W cap).
- `PERSONAPLEX_FP8=1` — opt-in RDNA 4 native `W8A16` OCP E4M3fn (mutually exclusive with `PERSONAPLEX_INT8=1`; same speed as INT8, weaker midrange fidelity).
- `NO_TORCH_COMPILE=1` — defaulted on ROCm by the `_platform_env.py` patch so Linux Triton never bypasses custom HIP GEMV kernels.
- `PERSONAPLEX_MIMI_FP16=1` (via `--mimi-fp16` in `bench_r9700.py`) — run Mimi codec in FP16.
- `PERSONAPLEX_ALL_ARCHS=1` — compile all RDNA 3/4 targets instead of only the active GPU arch.

## Linux `amdgpu` Clock Pinning Note

When PersonaPlex finishes each 80 ms frame in ~28-40 ms, the GPU rests idle for 40-52 ms every tick. Under default `power_dpm_force_performance_level=auto`, MCLK/FCLK can downclock between frames and introduce 5-15 ms p99 jitter. Conversely, letting R9700 boost SCLK past ~3.3 GHz at 300 W can regress memory-bound single-stream decode. Check clocks reported in `results.json` (`paced_soak.clocks_active_sample` vs `clocks_sleep_sample`), and pin to `high` or the `COMPUTE` power profile if you observe live jitter.

## Verification Scope

In CI / CPU-only environments, `gemv_r9700.hip` is compiled to `gfx1201` and `gfx1100` `.hsaco` binaries with `clang -Wall -Wextra`, ISA-inspected (`v_dot2_f32_bf16`, `v_cvt_pk_f32_fp8`, `<= 62` VGPRs, zero register spills), and the patcher + byte-budget math + OCP E4M3 software decoder are unit-tested. Live GPU timing and listening A/B comparisons must be run on `bigboi`.
