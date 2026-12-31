"""Unit & compiler verification tests for the Linux / RDNA 4 (R9700) PersonaPlex patch suite."""

from __future__ import annotations

import ast
import ctypes
import json
import math
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
BENCH_DIR = REPO_ROOT / "bench" / "personaplex_r9700"
GEMV_HIP = BENCH_DIR / "kernels" / "gemv_r9700.hip"
FUSED_HIP = BENCH_DIR / "kernels" / "fused_r9700.hip"
PATCHER = BENCH_DIR / "apply_r9700_patch.py"
BENCH_SCRIPT = BENCH_DIR / "bench_r9700.py"

EXPECTED_KERNELS = (
    "gemv_bf16_r1",
    "gemv_bf16_r2",
    "gemv_bf16_r4",
    "gemv_bf16_sk2",
    "gemv_bf16_sk4",
    "gemv_i8_r1",
    "gemv_i8_r2",
    "gemv_i8_r4",
    "gemv_i8_sk2",
    "gemv_i8_sk4",
    "gemv_fp8_r1",
    "gemv_fp8_r2",
    "gemv_fp8_r4",
    "gemv_fp8_sk2",
    "gemv_fp8_sk4",
)

EXPECTED_FUSED_KERNELS = (
    "rope_kv_write",
    "attn_decode_d128",
    "attn_decode_d64",
    "attn_combine",
    "rmsnorm_bf16",
)


def _has_hip_device_compiler() -> bool:
    return shutil.which("clang") is not None and (
        shutil.which("ld.lld") is not None or shutil.which("lld") is not None
    )


def _load_patcher_module() -> Any:
    import importlib.util

    spec = importlib.util.spec_from_file_location("apply_r9700_patch", PATCHER)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["apply_r9700_patch"] = mod
    spec.loader.exec_module(mod)
    return mod


def _build_synthetic_personaplex_repo(root: Path) -> None:
    """Create minimal 6-file fixture matching HrMarcussen/personaplex-rocm commit 0ebc9751."""
    (root / "moshi/moshi/kernels").mkdir(parents=True)
    (root / "moshi/moshi/models").mkdir(parents=True)

    (root / "moshi/moshi/_platform_env.py").write_text(
        '''def is_rocm_build() -> bool:
    return True

def configure() -> None:
    if "NO_TORCH_COMPILE" not in os.environ and importlib.util.find_spec("triton") is None:
        os.environ["NO_TORCH_COMPILE"] = "1"
''',
        encoding="utf-8",
    )

    (root / "moshi/moshi/kernels/gemv.hip").write_text("// upstream gemv\n", encoding="utf-8")
    (root / "moshi/moshi/kernels/fused.hip").write_text("// upstream fused\n", encoding="utf-8")

    (root / "moshi/moshi/kernels/__init__.py").write_text(
        '''_SOURCES = {
    "gemv": ["gemv_bf16_r1", "gemv_bf16_r2", "gemv_bf16_r4", "gemv_bf16_sk2", "gemv_bf16_sk4",
             "gemv_i8_r1", "gemv_i8_r2", "gemv_i8_sk2", "gemv_i8_sk4"],
    "fused": ["rope_kv_write", "attn_decode_d128", "attn_decode_d64", "attn_combine", "rmsnorm_bf16"],
}
_I8_VARIANTS = {"gemv_i8_r1": 8, "gemv_i8_r2": 16, "gemv_i8_sk2": 2, "gemv_i8_sk4": 4}
# id(Parameter) -> (int8 weight [N, K], fp32 scale [N], the Parameter itself)
_QUANT: dict[int, tuple[torch.Tensor, torch.Tensor, torch.nn.Parameter]] = {}

def _find_clang():
    roots.append(Path("/opt/rocm"))
    for root in roots:
        for name in ("clang.exe", "clang"):
            cand = root / "lib" / "llvm" / "bin" / name
            if cand.exists():
                return str(cand)
    return shutil.which("amdclang") or None

def _compile(stem: str) -> bytes:
    src_path = _DIR / f"{stem}.hip"
    src = src_path.read_bytes()
    key = hashlib.sha256(src + ",".join(_ARCHS).encode()).hexdigest()[:16]
    out = cache_dir() / f"{stem}-{key}.hsaco"
    if out.exists():
        return out.read_bytes()
    clang = _find_clang()
    if clang is None:
        raise RuntimeError("ROCm clang not found (install the ROCm SDK wheels or set ROCM_PATH)")
    # Device-only, header-free: no HIP runtime headers, no device libs, no host compiler.
    tmp = out.with_suffix(".tmp")
    cmd = [clang, "-x", "hip", "--cuda-device-only", "-nogpuinc", "-nogpulib",
           "-std=c++17", "-O3", "-o", str(tmp), str(src_path)]
    cmd += [f"--offload-arch={a}" for a in _ARCHS]

class _Kernels:
    def __init__(self):
        self.choice: dict[tuple[int, int, int], str] = {}
        self._tune_file = cache_dir() / "fast_gemv_tuning.json"

    def pick_i8(self, q, scale):
        logger.info("int8 gemv %dx%d -> %s (%.1f us)", N, K, best, best_t * 1e6)
        self.choice[key] = best
        self._save()
        return best

def fast_linear(x: torch.Tensor, w: torch.Tensor, b: torch.Tensor | None = None) -> torch.Tensor:
    if _QUANT:
        qe = _QUANT.get(id(w))
        if qe is not None:
            return _int8_linear(x, qe[0], qe[1], b)
    return None

def attention_step(projected: torch.Tensor, cache: torch.Tensor, end_offset: torch.Tensor,
                   offset: torch.Tensor, rope_freqs: torch.Tensor | None,
                   context: int | None) -> torch.Tensor:
    """One streaming token through RoPE + ring KV cache + causal attention.

    projected: [1, 1, 3*H*D] (q, k, v), cache: [2, 1, H, C, D], end_offset and
    offset: int64 [1] device tensors. Mutates the cache and bumps end_offset.
    Returns [1, 1, H*D].
    """
    k = _get()
    assert k is not None
    _, _, H, C, D = cache.shape
    proj = projected.contiguous()
    q_rot = torch.empty(H * D, device=proj.device, dtype=proj.dtype)
    k.launch("rope_kv_write", (1, 1), 256, [
        _P(proj.data_ptr()), _P(rope_freqs.data_ptr() if rope_freqs is not None else 0),
        _P(offset.data_ptr()), _P(end_offset.data_ptr()), _P(cache.data_ptr()), _P(q_rot.data_ptr()),
        ctypes.c_int(H), ctypes.c_int(D), ctypes.c_int(C)])
    # Split the cache so that ~H*S blocks fill the GPU; chunk must be <= 256.
    S = max(1, math.ceil(C / 192)) if C > 256 else 1
    chunk = math.ceil(C / S)
    assert chunk <= 256
    out = torch.empty(1, 1, H * D, device=proj.device, dtype=proj.dtype)
    if S > 1:
        part_o = torch.empty(H * S * D, device=proj.device, dtype=torch.float32)
        part_ml = torch.empty(H * S * 2, device=proj.device, dtype=torch.float32)
    else:
        part_o = part_ml = out  # unused by the kernel when S == 1
    name = "attn_decode_d128" if D == 128 else "attn_decode_d64"
    k.launch(name, (H, S), 256, [
        _P(q_rot.data_ptr()), _P(cache.data_ptr()), _P(end_offset.data_ptr()), _P(offset.data_ptr()),
        _P(part_o.data_ptr()), _P(part_ml.data_ptr()), _P(out.data_ptr()),
        ctypes.c_int(H), ctypes.c_int(C), ctypes.c_int(S), ctypes.c_int(chunk),
        ctypes.c_int(-1 if context is None else int(context)), ctypes.c_float(1.0 / math.sqrt(D))])
    return out
''',
        encoding="utf-8",
    )

    (root / "moshi/moshi/models/loaders.py").write_text(
        '''def get_moshi_lm(
    filename: str | Path | None,
    copy_missing_weights: bool = True,
    device: torch.device | str = "cpu",
    dtype: torch.dtype = torch.bfloat16,
    delays=None,
    cpu_offload: bool = False,
) -> LMModel:
    # Copy to avoid mutating a shared/global dict
    lm_kwargs = dict(_lm_kwargs)
    lm_kwargs["dep_q"] = 16
    if True:
        if False:
            state_dict = None
        elif _int8_requested():
            # Keep weights on CPU and quantize them one by one while moving them
            # to the GPU, so the bf16 copy of the big matrices never sits in VRAM.
            state_dict = load_file(filename, device="cpu")
    # Patch 1: expand depformer self_attn weights if needed
    model_sd = model.state_dict()
    for name, tensor in list(state_dict.items()):
        if "depformer" in name and "self_attn" in name and name in model_sd:
            if tensor.shape != model_sd[name].shape:
                print("Expanding %s", name)
                missing = (
                    tensor
                    if copy_missing_weights
                    else model_sd[name][tensor.shape[0] :]
                )
                state_dict[name] = torch.concat([tensor, missing], dim=0)

    # Patch 2: fill missing keys by copying 0..7 -> 8..15 for certain groups
    if copy_missing_weights:
        pass

    quantized = {}
    use_int8 = _int8_requested() and dev.type == "cuda" and _kernels_available()
    for key in list(state_dict):
        if use_int8 and _is_int8_key(key):
            from .. import kernels

            w = state_dict.pop(key).to(device=dev, dtype=dtype)
            quantized[key] = kernels.quantize_tensor_int8(w)
            del w
        else:
            state_dict[key] = state_dict[key].to(device=dev, dtype=dtype)

    model.load_state_dict(state_dict, strict=False, assign=True)
    if quantized:
        from .. import kernels

        saved = 0
        for key, (q, scale) in quantized.items():
            mod_name, _, attr = key.rpartition(".")
            mod = model.get_submodule(mod_name)
            placeholder = torch.nn.Parameter(torch.empty(0, device=dev, dtype=dtype), requires_grad=False)
            setattr(mod, attr, placeholder)
            kernels.register_int8(placeholder, q, scale)
            saved += q.numel() * (torch.finfo(dtype).bits // 8) - q.numel() - scale.numel() * 4
        logger.info(f"int8 weight-only quantization (on load): saved {saved / 2**30:.1f} GiB of VRAM")

def _int8_requested() -> bool:
    import os

    return os.environ.get("PERSONAPLEX_INT8", "0").lower() not in ("0", "", "false", "no", "off")

def _maybe_quantize(model: LMModel) -> None:
    """Optional int8 weight-only quantization (PERSONAPLEX_INT8=1, AMD kernels)."""
    if not _int8_requested():
        return
    from .. import kernels

    if not kernels.available():
        logger.warning("PERSONAPLEX_INT8 requested but custom kernels are unavailable; keeping bf16")
        return
    saved = kernels.quantize_lm_int8_(model)
    logger.info(f"int8 weight-only quantization: saved {saved / 2**30:.1f} GiB of VRAM")

def _get_moshi_lm_with_offload():
    # Apply weight patches (same as non-offload path)
    model_sd = model.state_dict()
    for name, tensor in list(state_dict.items()):
        if "depformer" in name and "self_attn" in name and name in model_sd:
            if tensor.shape != model_sd[name].shape:
                logger.info(f"Expanding {name}")
                missing = (
                    tensor
                    if copy_missing_weights
                    else model_sd[name][tensor.shape[0]:]
                )
                state_dict[name] = torch.concat([tensor, missing], dim=0)

    if copy_missing_weights:
        pass
''',
        encoding="utf-8",
    )

    (root / "moshi/moshi/models/lm.py").write_text(
        '''class _LMGenState:
    def reset(self):
        self.offset = 0
        self.provided[:] = False

class LMGen:
    def __init__(self):
        self.voice_prompt_embeddings: Optional[torch.Tensor] = None
        #self.voice_prompt_mimi_streaming_state: Optional[StreamingStateDict] = None

    async def step_system_prompts_async(self, mimi, is_alive: Optional[Callable]=None):
        await self._step_voice_prompt_async(mimi, is_alive)
        await self._step_audio_silence_async(is_alive)
        await self._step_text_prompt_async(is_alive)
        await self._step_audio_silence_async(is_alive)

    def step_system_prompts(self, mimi):
        self._step_voice_prompt(mimi)
        self._step_audio_silence()
        self._step_text_prompt()
        self._step_audio_silence()

    def depformer_step(self):
        with lm_model.depformer.streaming(B):
            for cb_index in range(lm_model.dep_q):
                pass
        assert len(depformer_tokens) == lm_model.dep_q, (
            len(depformer_tokens),
            lm_model.dep_q,
        )
        tokens = torch.stack(depformer_tokens, dim=1)
        assert tokens.shape == (B, lm_model.dep_q), tokens.shape
        if self.return_logits:
            all_logits = torch.stack(depformer_logits, dim=1)
            assert all_logits.shape == (B, lm_model.dep_q, lm_model.card), all_logits.shape
            return tokens, all_logits
''',
        encoding="utf-8",
    )


def test_gemv_r9700_compiles_and_has_zero_spills_on_gfx1201(tmp_path: Path) -> None:
    if not _has_hip_device_compiler():
        pytest.skip("clang/lld not installed")

    hsaco = tmp_path / "gemv_r9700.hsaco"
    res = subprocess.run(
        [
            "clang",
            "-x",
            "hip",
            "--cuda-device-only",
            "-nogpuinc",
            "-nogpulib",
            "-std=c++17",
            "-O3",
            "-Wall",
            "-Wextra",
            "--offload-arch=gfx1201",
            "--offload-arch=gfx1100",
            "-o",
            str(hsaco),
            str(GEMV_HIP),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"clang failed:\n{res.stderr}"
    assert res.stderr.strip() == "", f"Unexpected compiler warnings:\n{res.stderr}"
    assert hsaco.stat().st_size > 10_000

    asm_path = tmp_path / "gemv_r9700.s"
    res_s = subprocess.run(
        [
            "clang",
            "-x",
            "hip",
            "--cuda-device-only",
            "-nogpuinc",
            "-nogpulib",
            "-std=c++17",
            "-O3",
            "--offload-arch=gfx1201",
            "-S",
            "-o",
            str(asm_path),
            str(GEMV_HIP),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_s.returncode == 0, res_s.stderr
    asm = asm_path.read_text(encoding="utf-8")

    assert "v_dot2_f32_bf16" in asm
    assert "v_cvt_pk_f32_fp8" in asm

    blocks = re.split(r"\.amdhsa_kernel\s+", asm)[1:]
    found_kernels: dict[str, tuple[int, int]] = {}
    for blk in blocks:
        name = blk.splitlines()[0].strip()
        m_vgpr = re.search(r"\.amdhsa_next_free_vgpr\s+(\d+)", blk)
        m_spill = re.search(r"\.amdhsa_private_segment_fixed_size\s+(\d+)", blk)
        assert m_vgpr and m_spill, f"Missing descriptor fields for {name}"
        found_kernels[name] = (int(m_vgpr.group(1)), int(m_spill.group(1)))

    for kname in EXPECTED_KERNELS:
        assert kname in found_kernels, f"Missing kernel symbol {kname}"
        vgprs, spill_bytes = found_kernels[kname]
        assert spill_bytes == 0, f"{kname} spilled {spill_bytes} bytes"
        assert vgprs <= 64, f"{kname} exceeded 64 VGPR budget ({vgprs})"


def test_fp8_e4m3fn_software_decoder_all_256_codes(tmp_path: Path) -> None:
    if shutil.which("clang") is None:
        pytest.skip("clang not installed")

    src = GEMV_HIP.read_text(encoding="utf-8")
    m = re.search(r"DEVICE float decode_fp8_e4m3fn_sw\(u32 b\)\s*\{.*?\n\}", src, re.S)
    assert m is not None
    c_fn = m.group(0).replace("DEVICE ", "").replace("as_f(bits)", "as_f_host(bits)")
    harness = f"""
#include <stdint.h>
#include <string.h>
typedef uint32_t u32;
static float as_f_host(u32 u) {{ float f; memcpy(&f, &u, 4); return f; }}
{c_fn}
"""
    c_file = tmp_path / "e4m3.c"
    so_file = tmp_path / "e4m3.so"
    c_file.write_text(harness, encoding="utf-8")
    res = subprocess.run(["clang", "-shared", "-fPIC", "-O2", "-o", str(so_file), str(c_file)], capture_output=True)
    assert res.returncode == 0, res.stderr.decode()

    lib = ctypes.CDLL(str(so_file))
    lib.decode_fp8_e4m3fn_sw.argtypes = [ctypes.c_uint32]
    lib.decode_fp8_e4m3fn_sw.restype = ctypes.c_float

    for code in range(256):
        got = lib.decode_fp8_e4m3fn_sw(code)
        sign = -1.0 if (code & 0x80) else 1.0
        exp = (code >> 3) & 0xF
        mant = code & 0x7
        if exp == 0:
            expected = sign * (mant * (2.0**-9))
        elif exp == 15 and mant == 7:
            assert math.isnan(got), f"code 0x{code:02x} should be NaN, got {got}"
            continue
        else:
            expected = sign * (1.0 + mant / 8.0) * (2.0 ** (exp - 7))
        assert got == expected, f"code 0x{code:02x}: got {got}, expected {expected}"
    assert lib.decode_fp8_e4m3fn_sw(0x7E) == 448.0
    assert lib.decode_fp8_e4m3fn_sw(0xFE) == -448.0


def test_fused_r9700_compiles_and_has_zero_spills_on_gfx1201(tmp_path: Path) -> None:
    if not _has_hip_device_compiler():
        pytest.skip("clang/lld not installed")

    hsaco = tmp_path / "fused_r9700.hsaco"
    res = subprocess.run(
        [
            "clang",
            "-x",
            "hip",
            "--cuda-device-only",
            "-nogpuinc",
            "-nogpulib",
            "-std=c++17",
            "-O3",
            "-Wall",
            "-Wextra",
            "--offload-arch=gfx1201",
            "--offload-arch=gfx1100",
            "-o",
            str(hsaco),
            str(FUSED_HIP),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"clang failed:\n{res.stderr}"
    assert res.stderr.strip() == "", f"Unexpected compiler warnings:\n{res.stderr}"
    assert hsaco.stat().st_size > 5_000

    asm_path = tmp_path / "fused_r9700.s"
    res_s = subprocess.run(
        [
            "clang",
            "-x",
            "hip",
            "--cuda-device-only",
            "-nogpuinc",
            "-nogpulib",
            "-std=c++17",
            "-O3",
            "--offload-arch=gfx1201",
            "-S",
            "-o",
            str(asm_path),
            str(FUSED_HIP),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_s.returncode == 0, res_s.stderr
    asm = asm_path.read_text(encoding="utf-8")

    blocks = re.split(r"\.amdhsa_kernel\s+", asm)[1:]
    found_kernels: dict[str, tuple[int, int]] = {}
    for blk in blocks:
        name = blk.splitlines()[0].strip()
        m_vgpr = re.search(r"\.amdhsa_next_free_vgpr\s+(\d+)", blk)
        m_spill = re.search(r"\.amdhsa_private_segment_fixed_size\s+(\d+)", blk)
        assert m_vgpr and m_spill, f"Missing descriptor fields for {name}"
        found_kernels[name] = (int(m_vgpr.group(1)), int(m_spill.group(1)))

    for kname in EXPECTED_FUSED_KERNELS:
        assert kname in found_kernels, f"Missing fused kernel symbol {kname}"
        vgprs, spill_bytes = found_kernels[kname]
        assert spill_bytes == 0, f"{kname} spilled {spill_bytes} bytes"
        assert vgprs <= 64, f"{kname} exceeded 64 VGPR budget ({vgprs})"


def test_fused_kv_pin_ring_wrap_and_causal_mask_10k_steps(tmp_path: Path) -> None:
    if shutil.which("clang") is None:
        pytest.skip("clang not installed")

    src = FUSED_HIP.read_text(encoding="utf-8")
    m_slot = re.search(
        r"const int raw_pin = pin_ptr \? \*pin_ptr : 0;.*?\(C - p_eff\)\);",
        src,
        re.S,
    )
    m_mask = re.search(
        r"const i64 idx = \(i64\)j;.*?const bool valid = .*?;",
        src,
        re.S,
    )
    assert m_slot is not None and m_mask is not None

    harness = f"""
#include <stdbool.h>
#include <stdint.h>
typedef long long i64;

int compute_slot(i64 end_old, int C, const int* pin_ptr) {{
    {m_slot.group(0)}
    return slot;
}}

int eval_mask(int j, i64 end_new, i64 pos_q, int C, int context, const int* pin_ptr, i64* out_pk) {{
    const i64 end_index = end_new % (i64)C;
    const int raw_pin = pin_ptr ? *pin_ptr : 0;
    const int p_eff = (raw_pin > 0 && raw_pin < C) ? raw_pin : 0;
    {m_mask.group(0)}
    *out_pk = pk;
    return valid ? 1 : 0;
}}
"""
    c_file = tmp_path / "kv_pin.c"
    so_file = tmp_path / "kv_pin.so"
    c_file.write_text(harness, encoding="utf-8")
    res = subprocess.run(["clang", "-shared", "-fPIC", "-O2", "-o", str(so_file), str(c_file)], capture_output=True)
    assert res.returncode == 0, res.stderr.decode()

    lib = ctypes.CDLL(str(so_file))
    lib.compute_slot.argtypes = [ctypes.c_longlong, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
    lib.compute_slot.restype = ctypes.c_int
    lib.eval_mask.argtypes = [
        ctypes.c_int,
        ctypes.c_longlong,
        ctypes.c_longlong,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_longlong),
    ]
    lib.eval_mask.restype = ctypes.c_int

    def _run_sim(cap: int, pin_val: int, steps: int) -> None:
        pin_c = ctypes.c_int(pin_val)
        pin_ptr = ctypes.byref(pin_c)
        written = [-1] * cap
        pk_out = ctypes.c_longlong(0)
        for pos_q in range(steps):
            slot = lib.compute_slot(pos_q, cap, pin_ptr)
            assert 0 <= slot < cap
            if pin_val > 0 and pos_q >= pin_val:
                assert slot >= pin_val, f"Pinned slot overwritten at pos_q={pos_q}: slot={slot}"
            written[slot] = pos_q
            end_new = pos_q + 1
            for j in range(cap):
                valid = lib.eval_mask(j, end_new, pos_q, cap, cap, pin_ptr, ctypes.byref(pk_out))
                pk = pk_out.value
                wp = written[j]
                if wp < 0:
                    assert valid == 0, f"Unwritten slot j={j} valid at pos_q={pos_q} (pin={pin_val})"
                    continue
                if pin_val > 0 and pos_q < pin_val and j > pos_q:
                    assert valid == 0, f"Non-causal future pinned slot j={j} at pos_q={pos_q}"
                    continue
                if pin_val == 0 and end_new >= cap and j == (end_new % cap):
                    # Upstream RingKVCache.complete uses `delta <= 0`, masking the wrap slot (cap - 1 active keys).
                    assert pk == end_new and valid == 0
                    continue
                assert pk == wp, f"pos_q={pos_q} j={j} pin={pin_val}: pk={pk} != written={wp}"
                if pin_val > 0 and j < pin_val:
                    assert valid == 1, f"Pinned slot j={j} masked at pos_q={pos_q}"
                else:
                    expected_valid = 1 if (0 <= (pos_q - wp) < cap) else 0
                    assert valid == expected_valid, (
                        f"pos_q={pos_q} j={j} wp={wp} pin={pin_val}: valid={valid} != {expected_valid}"
                    )

    _run_sim(cap=300, pin_val=32, steps=10_000)
    _run_sim(cap=300, pin_val=0, steps=1_000)


def test_patcher_apply_idempotent_check_and_revert(tmp_path: Path) -> None:
    target = tmp_path / "personaplex-rocm"
    _build_synthetic_personaplex_repo(target)
    mod = _load_patcher_module()

    orig_loaders = (target / "moshi/moshi/models/loaders.py").read_text(encoding="utf-8")
    assert mod.check_patch(target) is False
    assert mod.apply_patch(target) == 6
    assert mod.check_patch(target) is True
    # Re-applying is a clean no-op
    assert mod.apply_patch(target) == 0

    patched_platform_env = (target / "moshi/moshi/_platform_env.py").read_text(encoding="utf-8")
    assert 'is_rocm_build() or importlib.util.find_spec("triton") is None' in patched_platform_env
    patched_kernels_init = (target / "moshi/moshi/kernels/__init__.py").read_text(encoding="utf-8")
    assert "_get_kv_pin_tensor" in patched_kernels_init
    assert "_KV_PIN_TENSORS" in patched_kernels_init
    patched_lm = (target / "moshi/moshi/models/lm.py").read_text(encoding="utf-8")
    assert "set_kv_pin(0)" in patched_lm
    assert "self._record_kv_pin()" in patched_lm

    # Incremental V1 -> V2 upgrade: simulate V1 markers on already-patched files with .r9700.orig backups.
    for rel in mod.TARGET_RELPATHS:
        fp = target / rel
        if rel.endswith("fused.hip"):
            continue
        fp.write_text(fp.read_text(encoding="utf-8").replace(mod.PATCH_MARKER, "MONEYPENNY_R9700_PATCH_V1"), "utf-8")
    assert mod.check_patch(target) is False
    assert mod.apply_patch(target) == 5
    assert mod.check_patch(target) is True

    # Incremental single-file repair: revert only _platform_env.py.
    platform_env_file = target / "moshi/moshi/_platform_env.py"
    platform_env_bak = platform_env_file.with_name(platform_env_file.name + mod.BACKUP_SUFFIX)
    platform_env_file.write_text(platform_env_bak.read_text(encoding="utf-8"), encoding="utf-8")
    assert mod.check_patch(target) is False
    assert mod.apply_patch(target) == 1
    assert mod.check_patch(target) is True

    patched_loaders = (target / "moshi/moshi/models/loaders.py").read_text(encoding="utf-8")
    assert "PERSONAPLEX_FP8" in patched_loaders
    assert "slice_depformer_state_dict_for_dep_q" in patched_loaders

    # Extract and exercise slice_depformer_state_dict_for_dep_q directly from patched code
    import importlib.util

    tree = ast.parse(patched_loaders)
    fn_node = next(
        n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "slice_depformer_state_dict_for_dep_q"
    )
    fn_src = ast.get_source_segment(patched_loaders, fn_node)
    assert fn_src is not None
    slicer_file = tmp_path / "slicer_mod.py"
    slicer_file.write_text(fn_src + "\n", encoding="utf-8")
    spec = importlib.util.spec_from_file_location("slicer_mod", slicer_file)
    assert spec is not None and spec.loader is not None
    slicer_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(slicer_mod)
    slicer = slicer_mod.slice_depformer_state_dict_for_dep_q

    class _StubTensor:
        def __init__(self, arr: np.ndarray) -> None:
            self._arr = arr

        @property
        def shape(self) -> tuple[int, ...]:
            return self._arr.shape

        def __getitem__(self, item: Any) -> _StubTensor:
            return _StubTensor(self._arr[item])

        def contiguous(self) -> _StubTensor:
            return _StubTensor(np.ascontiguousarray(self._arr))

    state_dict = {
        "depformer.layers.0.gating.0.linear_in.weight": _StubTensor(np.zeros((16, 4))),
        "depformer.layers.0.gating.7.linear_in.weight": _StubTensor(np.zeros((16, 4))),
        "depformer.layers.0.gating.8.linear_in.weight": _StubTensor(np.zeros((16, 4))),
        "depformer.layers.0.gating.15.linear_in.weight": _StubTensor(np.zeros((16, 4))),
        "depformer_emb.6.weight": _StubTensor(np.zeros((16, 4))),
        "depformer_emb.7.weight": _StubTensor(np.zeros((16, 4))),
        "depformer_emb.8.weight": _StubTensor(np.zeros((16, 4))),
        "linears.7.weight": _StubTensor(np.zeros((16, 4))),
        "linears.8.weight": _StubTensor(np.zeros((16, 4))),
        "depformer_in.18.weight": _StubTensor(np.zeros((16, 4))),  # unrelated index must NOT be pruned
        "depformer.layers.0.self_attn.in_proj_weight": _StubTensor(np.arange(48, dtype=np.float32).reshape(16, 3)),
        "transformer.layers.0.self_attn.in_proj_weight": _StubTensor(np.zeros((12, 4))),
    }
    model_sd = {"depformer.layers.0.self_attn.in_proj_weight": _StubTensor(np.zeros((8, 3)))}
    changed = slicer(state_dict, model_sd, 8)
    assert changed == 6
    assert "depformer.layers.0.gating.7.linear_in.weight" in state_dict
    assert "depformer.layers.0.gating.8.linear_in.weight" not in state_dict
    assert "depformer.layers.0.gating.15.linear_in.weight" not in state_dict
    assert "depformer_emb.6.weight" in state_dict
    assert "depformer_emb.7.weight" not in state_dict
    assert "depformer_emb.8.weight" not in state_dict
    assert "linears.7.weight" in state_dict
    assert "linears.8.weight" not in state_dict
    assert "depformer_in.18.weight" in state_dict
    assert state_dict["depformer.layers.0.self_attn.in_proj_weight"].shape == (8, 3)

    # Revert restores exact original file contents
    assert mod.revert_patch(target) == 6
    assert mod.check_patch(target) is False
    assert (target / "moshi/moshi/models/loaders.py").read_text(encoding="utf-8") == orig_loaders


def _load_bench_module() -> Any:
    import importlib.util

    spec = importlib.util.spec_from_file_location("bench_r9700", BENCH_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["bench_r9700"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_resolve_active_amdgpu_sysfs_dir_and_hwmon_sampling(tmp_path: Path) -> None:
    bench = _load_bench_module()

    card0_dev = tmp_path / "0000:c5:00.0"
    (card0_dev / "hwmon" / "hwmon1").mkdir(parents=True)
    (card0_dev / "mem_info_vram_total").write_text(str(512 * 1024**2), encoding="utf-8")
    (card0_dev / "uevent").write_text("PCI_SLOT_NAME=0000:c5:00.0\n", encoding="utf-8")
    (card0_dev / "hwmon" / "hwmon1" / "power1_average").write_text("13500000\n", encoding="utf-8")

    card1_dev = tmp_path / "0000:03:00.0"
    (card1_dev / "hwmon" / "hwmon2").mkdir(parents=True)
    (card1_dev / "mem_info_vram_total").write_text(str(32 * 1024**3), encoding="utf-8")
    (card1_dev / "uevent").write_text("PCI_SLOT_NAME=0000:03:00.0\n", encoding="utf-8")
    (card1_dev / "power_dpm_force_performance_level").write_text("auto\n", encoding="utf-8")
    (card1_dev / "gpu_busy_percent").write_text("94\n", encoding="utf-8")
    (card1_dev / "hwmon" / "hwmon2" / "power1_input").write_text("218000000\n", encoding="utf-8")
    (card1_dev / "hwmon" / "hwmon2" / "freq1_input").write_text("2450000000\n", encoding="utf-8")
    (card1_dev / "hwmon" / "hwmon2" / "freq2_input").write_text("1250000000\n", encoding="utf-8")

    cards = [str(card0_dev), str(card1_dev)]
    assert bench.resolve_active_amdgpu_sysfs_dir(cards, pci_bus_id="0000:03:00.0") == str(card1_dev)
    assert bench.resolve_active_amdgpu_sysfs_dir(cards, pci_bus_id="") == str(card1_dev)

    sample = bench.sample_amdgpu_clocks(str(card1_dev))
    assert sample["power_w"] == "218.0"
    assert sample["sclk_mhz"] == "2450"
    assert sample["mclk_mhz"] == "1250"
    assert sample["gpu_busy_percent"] == "94"
    assert sample["power_dpm_force_performance_level"] == "auto"


def test_compute_ab_summary_pairwise_and_greedy_identity(tmp_path: Path) -> None:
    bench = _load_bench_module()

    ref_txt = np.array([3, 10, 42, 3, 7], dtype=np.int32)
    ref_aud = np.arange(40, dtype=np.int32).reshape(5, 8)
    ref_wav = np.linspace(-0.25, 0.25, 160, dtype=np.float32)

    int8_aud = ref_aud.copy()
    int8_aud[2, 3] = 999
    fp8_aud = ref_aud.copy()
    fp8_aud[2, 3] = 999
    fp8_aud[4, 1] = 888

    np.savez(
        tmp_path / "bf16_dep16.npz",
        text_tokens=ref_txt,
        audio_tokens=ref_aud,
        wav=ref_wav,
        transcript=np.asarray("Standing by, Commander."),
    )
    np.savez(
        tmp_path / "bf16_dep8.npz",
        text_tokens=ref_txt,
        audio_tokens=ref_aud,
        wav=ref_wav,
        transcript=np.asarray("Standing by, Commander."),
    )
    np.savez(
        tmp_path / "int8_dep8.npz",
        text_tokens=ref_txt,
        audio_tokens=int8_aud,
        wav=ref_wav + 0.001,
        transcript=np.asarray("Standing by, Commander."),
    )
    np.savez(
        tmp_path / "fp8_dep8.npz",
        text_tokens=ref_txt,
        audio_tokens=fp8_aud,
        wav=ref_wav + 0.002,
        transcript=np.asarray("Standing by, Commander."),
    )

    summary = bench._compute_ab_summary(tmp_path, ["bf16_dep16", "bf16_dep8", "int8_dep8", "fp8_dep8"])
    assert summary["reference"] == "bf16_dep16"
    assert summary["comparisons"]["bf16_dep8"]["audio_exact_match"] is True
    assert summary["comparisons"]["bf16_dep8"]["waveform_identical"] is True
    assert "bf16_dep8_vs_bf16_dep16" in summary["pairwise"]
    assert "int8_dep8_vs_bf16_dep8" in summary["pairwise"]
    assert "fp8_dep8_vs_bf16_dep8" in summary["pairwise"]
    assert "fp8_dep8_vs_int8_dep8" in summary["pairwise"]
    assert summary["pairwise"]["fp8_dep8_vs_int8_dep8"]["audio_codebook_agreement_pct"] == pytest.approx(97.5)
    assert summary["clips"]["bf16_dep16"]["transcript"] == "Standing by, Commander."
    assert summary["clips"]["bf16_dep16"]["rms_dbfs"] > -30.0
    assert summary["clips"]["bf16_dep16"]["non_pad_text_tokens"] == 3


def test_resolve_default_voice_prompt_extracts_to_writable_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io
    import tarfile
    import types

    bench = _load_bench_module()
    ro_hub = tmp_path / "ro_hub"
    ro_hub.mkdir()
    tgz_path = ro_hub / "voices.tgz"
    with tarfile.open(tgz_path, "w:gz") as tar:
        payload = b"stub-natf2"
        info = tarfile.TarInfo("voices/NATF2.pt")
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))

    rw_cache = tmp_path / "rw_cache"
    monkeypatch.setenv("PERSONAPLEX_CACHE", str(rw_cache))

    fake_hf = types.ModuleType("huggingface_hub")
    fake_hf.hf_hub_download = lambda repo, filename: str(tgz_path)  # type: ignore[attr-defined]
    fake_loaders = types.ModuleType("moshi.models.loaders")
    fake_loaders.DEFAULT_REPO = "nvidia/personaplex-7b-v1"  # type: ignore[attr-defined]
    fake_models = types.ModuleType("moshi.models")
    fake_models.loaders = fake_loaders  # type: ignore[attr-defined]
    fake_moshi = types.ModuleType("moshi")
    fake_moshi.models = fake_models  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "huggingface_hub", fake_hf)
    monkeypatch.setitem(sys.modules, "moshi", fake_moshi)
    monkeypatch.setitem(sys.modules, "moshi.models", fake_models)
    monkeypatch.setitem(sys.modules, "moshi.models.loaders", fake_loaders)

    resolved = bench._resolve_default_voice_prompt("", random_weights=False)
    expected = rw_cache / "voices_pkg" / "voices" / "NATF2.pt"
    assert resolved == str(expected)
    assert expected.read_bytes() == b"stub-natf2"
    assert not (ro_hub / "voices").exists()


def test_bench_dry_run_plan_budgets() -> None:
    res = subprocess.run(
        [sys.executable, str(BENCH_SCRIPT), "--mode", "matrix", "--dry-run-plan"],
        capture_output=True,
        text=True,
        check=True,
    )
    data = json.loads(res.stdout)
    assert data["dry_run"] is True
    assert data["warm_kv"] == 3000
    modes = {row["mode"]: row for row in data["modes"]}
    assert set(modes) == {"bf16_dep16", "bf16_dep8", "int8_dep16", "int8_dep8", "fp8_dep16", "fp8_dep8"}
    assert modes["int8_dep8"]["estimated_temporal_gb"] == pytest.approx(6.708, abs=0.002)
    assert modes["fp8_dep8"]["estimated_kv_gb"] == pytest.approx(1.573, abs=0.002)
    dep_saving = modes["bf16_dep16"]["estimated_depformer_gb"] - modes["bf16_dep8"]["estimated_depformer_gb"]
    assert dep_saving == pytest.approx(1.334, abs=0.01)
