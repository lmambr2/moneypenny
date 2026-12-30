#!/usr/bin/env bash
# One-command Linux / AMD RDNA 4 (R9700, gfx1201) patch + validation + benchmark runner.
#
# Usage:
#   ./bench/personaplex_r9700/run_r9700_suite.sh [options]
#
# Options:
#   --personaplex-dir <dir>  Checkout path (default: ${PERSONAPLEX_DIR:-$HOME/personaplex-rocm})
#   --gpu <id>               HIP_VISIBLE_DEVICES index (default: 0)
#   --random                 Use random weights (skip gated Hugging Face download)
#   --quick                  Short smoke run (warm-kv 64, 50 frames, no 30s paced soak)
#   --no-cuda-graph          Disable CUDA/HIP graph capture (sets NO_CUDA_GRAPH=1)
#   --out <dir>              Output directory (default: ./bench-out/r9700-<timestamp>)
#   --voice-prompt <path>    Optional voice prompt .pt/.wav for A/B audio output
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PERSONAPLEX_DIR="${PERSONAPLEX_DIR:-$HOME/personaplex-rocm}"
GPU_ID=0
USE_RANDOM=0
QUICK=0
NO_GRAPHS=0
OUT_DIR=""
VOICE_PROMPT=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --personaplex-dir) PERSONAPLEX_DIR="$2"; shift 2 ;;
    --gpu) GPU_ID="$2"; shift 2 ;;
    --random) USE_RANDOM=1; shift ;;
    --quick) QUICK=1; shift ;;
    --no-cuda-graph) NO_GRAPHS=1; shift ;;
    --out) OUT_DIR="$2"; shift 2 ;;
    --voice-prompt) VOICE_PROMPT="$2"; shift 2 ;;
    -h|--help) sed -n '2,14p' "${BASH_SOURCE[0]}"; exit 0 ;;
    *) echo "run_r9700_suite: unknown option: $1" >&2; exit 1 ;;
  esac
done

if [[ -z "$OUT_DIR" ]]; then
  OUT_DIR="$PWD/bench-out/r9700-$(date +%Y%m%d-%H%M%S)"
fi
mkdir -p "$OUT_DIR"

if [[ ! -d "$PERSONAPLEX_DIR/.git" ]]; then
  echo "==> Cloning HrMarcussen/personaplex-rocm into $PERSONAPLEX_DIR"
  git clone --depth=1 https://github.com/HrMarcussen/personaplex-rocm.git "$PERSONAPLEX_DIR"
fi

echo "==> Applying RDNA 4 / R9700 patch"
python3 "$SCRIPT_DIR/apply_r9700_patch.py" --target "$PERSONAPLEX_DIR"
python3 "$SCRIPT_DIR/apply_r9700_patch.py" --target "$PERSONAPLEX_DIR" --check

echo "==> Inspecting amdgpu DPM power profile"
for lvl_file in /sys/class/drm/card*/device/power_dpm_force_performance_level; do
  [[ -r "$lvl_file" ]] || continue
  card_dir="$(dirname "$lvl_file")"
  vendor="$(cat "$card_dir/vendor" 2>/dev/null || true)"
  [[ "$vendor" == "0x1002" ]] || continue
  lvl="$(cat "$lvl_file" 2>/dev/null || echo unknown)"
  echo "    $card_dir: power_dpm_force_performance_level=$lvl"
  if [[ "$lvl" == "auto" ]]; then
    echo "    TIP: To prevent inter-frame MCLK/FCLK sleep jitter during live 80 ms ticks, pin DPM:"
    echo "         echo high | sudo tee $lvl_file"
    echo "         (or use pp_power_profile_mode COMPUTE; avoid letting SCLK boost past 3.2 GHz)"
  fi
done

export HIP_VISIBLE_DEVICES="$GPU_ID"
export NO_TORCH_COMPILE=1
if [[ "$NO_GRAPHS" -eq 1 ]]; then
  export NO_CUDA_GRAPH=1
else
  unset NO_CUDA_GRAPH
fi
export PYTHONPATH="$PERSONAPLEX_DIR/moshi${PYTHONPATH:+:$PYTHONPATH}"

PY_BIN="${PYTHON_BIN:-python3}"
if [[ -x "$PERSONAPLEX_DIR/.venv/bin/python" && -z "${PYTHON_BIN:-}" ]]; then
  PY_BIN="$PERSONAPLEX_DIR/.venv/bin/python"
fi

echo "==> Running kernel correctness tests (GPU $GPU_ID, python=$PY_BIN)"
for t in rocm/test_fast_gemv.py rocm/test_fused.py rocm/test_int8.py; do
  if [[ -f "$PERSONAPLEX_DIR/$t" ]]; then
    "$PY_BIN" "$PERSONAPLEX_DIR/$t"
  fi
done

echo "==> Running FP8 E4M3 & dep_q=8 sanity check"
"$PY_BIN" - << 'PY'
import torch
import torch.nn.functional as F
from moshi import kernels
from moshi.models import loaders

assert kernels.available(), "Custom HIP kernels are unavailable"
# FP8 E4M3 GEMV check on representative Moshi shape (N=4096, K=4096)
torch.manual_seed(0)
w = torch.randn(4096, 4096, device="cuda", dtype=torch.bfloat16)
x = torch.randn(1, 4096, device="cuda", dtype=torch.bfloat16)
q, scale = kernels.quantize_tensor_fp8(w)
p = torch.nn.Parameter(torch.empty(0, device="cuda", dtype=torch.bfloat16), requires_grad=False)
kernels.register_fp8(p, q, scale)
y = kernels.fast_linear(x, p)
ref = F.linear(x.float(), q.view(torch.float8_e4m3fn).float() * scale[:, None])
rel_err = (y.float() - ref).abs().max().item() / max(1.0, ref.abs().max().item())
print(f"FP8 E4M3 GEMV 4096x4096 rel_max_err={rel_err:.5f}")
assert rel_err < 2e-2, f"FP8 GEMV error too high: {rel_err}"

# dep_q=8 random model instantiation check
lm = loaders.get_moshi_lm(None, device="cuda", dep_q=8)
assert lm.dep_q == 8 and len(lm.depformer_in) == 8 and len(lm.linears) == 8
assert len(lm.depformer_emb) == 7
print("dep_q=8 LMModel build OK")
PY

BENCH_ARGS=(
  --personaplex-dir "$PERSONAPLEX_DIR"
  --mode matrix
  --ab-wav "$OUT_DIR/wavs"
  --json "$OUT_DIR/results.json"
)
if [[ "$USE_RANDOM" -eq 1 ]]; then
  BENCH_ARGS+=(--random)
fi
if [[ "$NO_GRAPHS" -eq 1 ]]; then
  BENCH_ARGS+=(--no-cuda-graph)
fi
if [[ "$QUICK" -eq 1 ]]; then
  BENCH_ARGS+=(--warm-kv 64 --frames 50 --ab-frames 25)
else
  BENCH_ARGS+=(--warm-kv 3000 --frames 200 --paced-seconds 30 --ab-frames 175)
fi
if [[ -n "$VOICE_PROMPT" ]]; then
  BENCH_ARGS+=(--voice-prompt "$VOICE_PROMPT")
fi

echo "==> Running benchmark matrix -> $OUT_DIR/results.json"
"$PY_BIN" "$SCRIPT_DIR/bench_r9700.py" "${BENCH_ARGS[@]}"
echo "==> Done. Results: $OUT_DIR/results.json  WAVs: $OUT_DIR/wavs/"
