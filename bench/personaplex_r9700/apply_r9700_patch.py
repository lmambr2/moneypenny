#!/usr/bin/env python3
"""Idempotent Linux / AMD RDNA 4 (R9700, gfx1201) patcher for HrMarcussen/personaplex-rocm.

Applies six targeted upgrades (verified against upstream commit 0ebc9751):
  1. moshi/moshi/_platform_env.py      -> defaults NO_TORCH_COMPILE=1 on ROCm so
     Linux Triton does not bypass custom ctypes HIP GEMV/attention/norm kernels
  2. moshi/moshi/kernels/gemv.hip      -> kernels/gemv_r9700.hip
     (BF16 v_dot2_f32_bf16, 2x-unrolled INT8 + r4, native RDNA4 FP8 E4M3 v_cvt_pk_f32_fp8,
      all 15 kernels <=62 VGPRs with zero register spills on gfx1201)
  3. moshi/moshi/kernels/fused.hip     -> kernels/fused_r9700.hip
     (device-pointer KV prefix pinning compatible with HIP graph capture, exact
      wrapped-ring position reconstruction, causal early-step masking)
  4. moshi/moshi/kernels/__init__.py   -> registers gemv_i8_r4 + gemv_fp8_*,
     adds single-arch gfx1201 compilation, arch-scoped tuning cache, Linux /opt/rocm*
     clang discovery, FP8 quantization helpers, and device KV-pin tensor helpers
  5. moshi/moshi/models/loaders.py     -> adds PERSONAPLEX_FP8=1 streaming load quantization
     and PERSONAPLEX_DEP_Q=8 checkpoint pruning (drops unused duplicated depformer 8..15)
  6. moshi/moshi/models/lm.py          -> adds PERSONAPLEX_DEP_Q_EXIT early-exit support in
     LMGen.depformer_step and KV-prefix pin record/reset hooks

Usage:
  python3 bench/personaplex_r9700/apply_r9700_patch.py --target ~/personaplex-rocm
  python3 bench/personaplex_r9700/apply_r9700_patch.py --target ~/personaplex-rocm --check
  python3 bench/personaplex_r9700/apply_r9700_patch.py --target ~/personaplex-rocm --revert
"""

from __future__ import annotations

import argparse
import shutil
from pathlib import Path

PATCH_MARKER = "MONEYPENNY_R9700_PATCH_V2"
BACKUP_SUFFIX = ".r9700.orig"
HERE = Path(__file__).resolve().parent
GEMV_R9700_SRC = HERE / "kernels" / "gemv_r9700.hip"
FUSED_R9700_SRC = HERE / "kernels" / "fused_r9700.hip"

TARGET_RELPATHS = (
    "moshi/moshi/_platform_env.py",
    "moshi/moshi/kernels/gemv.hip",
    "moshi/moshi/kernels/fused.hip",
    "moshi/moshi/kernels/__init__.py",
    "moshi/moshi/models/loaders.py",
    "moshi/moshi/models/lm.py",
)


def _read_clean_base(dst: Path) -> str:
    bak = dst.with_name(dst.name + BACKUP_SUFFIX)
    if bak.is_file():
        return bak.read_text(encoding="utf-8")
    return dst.read_text(encoding="utf-8")


def _replace_once(text: str, old: str, new: str, *, label: str) -> str:
    count = text.count(old)
    if count != 1:
        raise RuntimeError(f"Expected exactly 1 match for hunk {label!r}, found {count}")
    return text.replace(old, new, 1)


def _patch_platform_env(src: str) -> str:
    src = f"# {PATCH_MARKER}\n" + src
    return _replace_once(
        src,
        '    if "NO_TORCH_COMPILE" not in os.environ and importlib.util.find_spec("triton") is None:\n'
        '        os.environ["NO_TORCH_COMPILE"] = "1"',
        '    # Custom ctypes HIP GEMV/attention/norm kernels check `not _tracing()` and\n'
        '    # are bypassed if `@torch_compile_lazy` triggers TorchInductor when Triton\n'
        '    # is installed on Linux ROCm. Default NO_TORCH_COMPILE=1 on ROCm unless the\n'
        '    # caller explicitly sets NO_TORCH_COMPILE="" in the environment.\n'
        '    if "NO_TORCH_COMPILE" not in os.environ and (\n'
        '        is_rocm_build() or importlib.util.find_spec("triton") is None\n'
        '    ):\n'
        '        os.environ["NO_TORCH_COMPILE"] = "1"',
        label="platform_env.rocm_no_torch_compile",
    )


def _patch_kernels_init(src: str) -> str:
    src = f"# {PATCH_MARKER}\n" + src

    src = _replace_once(
        src,
        '_SOURCES = {\n'
        '    "gemv": ["gemv_bf16_r1", "gemv_bf16_r2", "gemv_bf16_r4", "gemv_bf16_sk2", "gemv_bf16_sk4",\n'
        '             "gemv_i8_r1", "gemv_i8_r2", "gemv_i8_sk2", "gemv_i8_sk4"],\n'
        '    "fused": ["rope_kv_write", "attn_decode_d128", "attn_decode_d64", "attn_combine", "rmsnorm_bf16"],\n'
        '}',
        '_SOURCES = {\n'
        '    "gemv": ["gemv_bf16_r1", "gemv_bf16_r2", "gemv_bf16_r4", "gemv_bf16_sk2", "gemv_bf16_sk4",\n'
        '             "gemv_i8_r1", "gemv_i8_r2", "gemv_i8_r4", "gemv_i8_sk2", "gemv_i8_sk4",\n'
        '             "gemv_fp8_r1", "gemv_fp8_r2", "gemv_fp8_r4", "gemv_fp8_sk2", "gemv_fp8_sk4"],\n'
        '    "fused": ["rope_kv_write", "attn_decode_d128", "attn_decode_d64", "attn_combine", "rmsnorm_bf16"],\n'
        '}',
        label="kernels._SOURCES",
    )

    src = _replace_once(
        src,
        '_I8_VARIANTS = {"gemv_i8_r1": 8, "gemv_i8_r2": 16, "gemv_i8_sk2": 2, "gemv_i8_sk4": 4}\n'
        '# id(Parameter) -> (int8 weight [N, K], fp32 scale [N], the Parameter itself)\n'
        '_QUANT: dict[int, tuple[torch.Tensor, torch.Tensor, torch.nn.Parameter]] = {}',
        '_I8_VARIANTS = {"gemv_i8_r1": 8, "gemv_i8_r2": 16, "gemv_i8_r4": 32, "gemv_i8_sk2": 2, "gemv_i8_sk4": 4}\n'
        '_FP8_VARIANTS = {"gemv_fp8_r1": 8, "gemv_fp8_r2": 16, "gemv_fp8_r4": 32, "gemv_fp8_sk2": 2, "gemv_fp8_sk4": 4}\n'
        '# id(Parameter) -> (int8 weight [N, K], fp32 scale [N], the Parameter itself)\n'
        '_QUANT: dict[int, tuple[torch.Tensor, torch.Tensor, torch.nn.Parameter]] = {}\n'
        '# id(Parameter) -> (fp8_e4m3fn bytes as uint8 [N, K], fp32 scale [N], the Parameter itself)\n'
        '_QUANT_FP8: dict[int, tuple[torch.Tensor, torch.Tensor, torch.nn.Parameter]] = {}',
        label="kernels._I8_VARIANTS+_QUANT_FP8",
    )

    src = _replace_once(
        src,
        '    roots.append(Path("/opt/rocm"))\n'
        '    for root in roots:\n'
        '        for name in ("clang.exe", "clang"):\n'
        '            cand = root / "lib" / "llvm" / "bin" / name\n'
        '            if cand.exists():\n'
        '                return str(cand)\n'
        '    return shutil.which("amdclang") or None',
        '    roots.append(Path("/opt/rocm"))\n'
        '    if os.name != "nt":\n'
        '        roots.extend(sorted(Path("/opt").glob("rocm*"), reverse=True))\n'
        '    for root in roots:\n'
        '        for name in ("clang.exe", "clang"):\n'
        '            cand = root / "lib" / "llvm" / "bin" / name\n'
        '            if cand.exists():\n'
        '                return str(cand)\n'
        '    return shutil.which("amdclang") or shutil.which("clang") or None',
        label="kernels._find_clang",
    )

    src = _replace_once(
        src,
        'def _compile(stem: str) -> bytes:\n'
        '    src_path = _DIR / f"{stem}.hip"\n'
        '    src = src_path.read_bytes()\n'
        '    key = hashlib.sha256(src + ",".join(_ARCHS).encode()).hexdigest()[:16]\n'
        '    out = cache_dir() / f"{stem}-{key}.hsaco"\n'
        '    if out.exists():\n'
        '        return out.read_bytes()\n'
        '    clang = _find_clang()\n'
        '    if clang is None:\n'
        '        raise RuntimeError("ROCm clang not found (install the ROCm SDK wheels or set ROCM_PATH)")\n'
        '    # Device-only, header-free: no HIP runtime headers, no device libs, no host compiler.\n'
        '    tmp = out.with_suffix(".tmp")\n'
        '    cmd = [clang, "-x", "hip", "--cuda-device-only", "-nogpuinc", "-nogpulib",\n'
        '           "-std=c++17", "-O3", "-o", str(tmp), str(src_path)]\n'
        '    cmd += [f"--offload-arch={a}" for a in _ARCHS]',
        'def _active_arch_name() -> str:\n'
        '    try:\n'
        '        if torch.cuda.is_available():\n'
        '            gcn = getattr(torch.cuda.get_device_properties(0), "gcnArchName", "") or ""\n'
        '            return gcn.split(":", 1)[0].strip()\n'
        '    except Exception:  # noqa: BLE001\n'
        '        pass\n'
        '    return ""\n'
        '\n'
        '\n'
        'def _active_archs() -> list[str]:\n'
        '    if os.environ.get("PERSONAPLEX_ALL_ARCHS", "0").lower() not in ("0", "", "false", "no", "off"):\n'
        '        return list(_ARCHS)\n'
        '    gcn = _active_arch_name()\n'
        '    if gcn in _ARCHS:\n'
        '        return [gcn]\n'
        '    return list(_ARCHS)\n'
        '\n'
        '\n'
        'def _compile(stem: str) -> bytes:\n'
        '    src_path = _DIR / f"{stem}.hip"\n'
        '    src = src_path.read_bytes()\n'
        '    archs = _active_archs()\n'
        '    key = hashlib.sha256(src + ",".join(archs).encode()).hexdigest()[:16]\n'
        '    out = cache_dir() / f"{stem}-{key}.hsaco"\n'
        '    if out.exists():\n'
        '        return out.read_bytes()\n'
        '    clang = _find_clang()\n'
        '    if clang is None:\n'
        '        raise RuntimeError("ROCm clang not found (install the ROCm SDK wheels or set ROCM_PATH)")\n'
        '    # Device-only, header-free: no HIP runtime headers, no device libs, no host compiler.\n'
        '    tmp = out.with_suffix(".tmp")\n'
        '    cmd = [clang, "-x", "hip", "--cuda-device-only", "-nogpuinc", "-nogpulib",\n'
        '           "-std=c++17", "-O3", "-o", str(tmp), str(src_path)]\n'
        '    cmd += [f"--offload-arch={a}" for a in archs]',
        label="kernels._compile_single_arch",
    )

    src = _replace_once(
        src,
        '        self.choice: dict[tuple[int, int, int], str] = {}\n'
        '        self._tune_file = cache_dir() / "fast_gemv_tuning.json"',
        '        self.choice: dict[tuple[int, ...], str] = {}\n'
        '        arch_tag = _active_arch_name() or "default"\n'
        '        self._tune_file = cache_dir() / f"fast_gemv_tuning_{arch_tag}.json"',
        label="kernels.tune_file_arch",
    )

    src = _replace_once(
        src,
        '        logger.info("int8 gemv %dx%d -> %s (%.1f us)", N, K, best, best_t * 1e6)\n'
        '        self.choice[key] = best\n'
        '        self._save()\n'
        '        return best',
        '        logger.info("int8 gemv %dx%d -> %s (%.1f us)", N, K, best, best_t * 1e6)\n'
        '        self.choice[key] = best\n'
        '        self._save()\n'
        '        return best\n'
        '\n'
        '    def gemv_fp8(self, name: str, q: torch.Tensor, scale: torch.Tensor, x: torch.Tensor, y: torch.Tensor) -> None:\n'
        '        N, K = q.shape\n'
        '        grid = (N + _FP8_VARIANTS[name] - 1) // _FP8_VARIANTS[name]\n'
        '        self.launch(name, (grid, 1), 256, [_P(q.data_ptr()), _P(scale.data_ptr()), _P(x.data_ptr()),\n'
        '                                           _P(y.data_ptr()), ctypes.c_int(N), ctypes.c_int(K // 16)])\n'
        '\n'
        '    def pick_fp8(self, q: torch.Tensor, scale: torch.Tensor) -> str:\n'
        '        N, K = q.shape\n'
        '        key = (N, K, q.device.index or 0, 88)\n'
        '        name = self.choice.get(key)\n'
        '        if name is not None and (name == "dequant" or name in self.funcs):\n'
        '            return name\n'
        '        if torch.cuda.is_current_stream_capturing():\n'
        '            return "dequant"  # never benchmark inside graph capture\n'
        '        x = torch.randn(1, K, device=q.device, dtype=torch.bfloat16)\n'
        '        y = torch.empty(1, N, device=q.device, dtype=torch.bfloat16)\n'
        '        ref = F.linear(x.float(), q.view(torch.float8_e4m3fn).float() * scale[:, None])\n'
        '        best, best_t = "dequant", float("inf")\n'
        '        for cand in _FP8_VARIANTS:\n'
        '            self.gemv_fp8(cand, q, scale, x, y)\n'
        '            err = (y.float() - ref).abs().max().item()\n'
        '            if err > 2e-2 * max(1.0, ref.abs().max().item()):\n'
        '                logger.warning("fp8 gemv %s wrong for %sx%s (err %.3g), skipping", cand, N, K, err)\n'
        '                continue\n'
        '            dt = _time_in_graph(lambda c=cand: self.gemv_fp8(c, q, scale, x, y))\n'
        '            if dt < best_t:\n'
        '                best, best_t = cand, dt\n'
        '        logger.info("fp8 gemv %dx%d -> %s (%.1f us)", N, K, best, best_t * 1e6)\n'
        '        self.choice[key] = best\n'
        '        self._save()\n'
        '        return best',
        label="kernels.gemv_fp8+pick_fp8",
    )

    src = _replace_once(
        src,
        'def fast_linear(x: torch.Tensor, w: torch.Tensor, b: torch.Tensor | None = None) -> torch.Tensor:\n'
        '    if _QUANT:\n'
        '        qe = _QUANT.get(id(w))\n'
        '        if qe is not None:\n'
        '            return _int8_linear(x, qe[0], qe[1], b)',
        'def fast_linear(x: torch.Tensor, w: torch.Tensor, b: torch.Tensor | None = None) -> torch.Tensor:\n'
        '    if _QUANT_FP8:\n'
        '        qe8 = _QUANT_FP8.get(id(w))\n'
        '        if qe8 is not None:\n'
        '            return _fp8_linear(x, qe8[0], qe8[1], b)\n'
        '    if _QUANT:\n'
        '        qe = _QUANT.get(id(w))\n'
        '        if qe is not None:\n'
        '            return _int8_linear(x, qe[0], qe[1], b)',
        label="kernels.fast_linear_fp8_route",
    )

    fp8_helpers = '''

# ------------------------------------------------------------- fp8 e4m3 weights
def _fp8_linear(x: torch.Tensor, q: torch.Tensor, scale: torch.Tensor,
                b: torch.Tensor | None) -> torch.Tensor:
    N, K = q.shape
    k = _get()
    if (k is not None and b is None and x.dtype == torch.bfloat16 and x.numel() == K
            and K % 16 == 0 and not _tracing()):
        xc = x.contiguous()
        y = torch.empty(x.shape[:-1] + (N,), device=x.device, dtype=x.dtype)
        name = k.pick_fp8(q, scale)
        if name != "dequant" and xc.data_ptr() % 16 == 0:
            k.gemv_fp8(name, q, scale, xc, y)
            return y
    w = (q.view(torch.float8_e4m3fn).to(torch.float32) * scale[:, None]).to(x.dtype)
    return F.linear(x, w, b)


@torch.no_grad()
def quantize_tensor_fp8(w: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
    """Per-row absmax OCP float8_e4m3fn quantization: w ~= q * scale[:, None]."""
    scale = (w.abs().amax(dim=1).float() / 448.0).clamp_min(1e-12)
    q = torch.empty(w.shape, device=w.device, dtype=torch.uint8)
    for i in range(0, w.shape[0], 4096):
        chunk = (w[i:i + 4096].float() / scale[i:i + 4096, None]).clamp_(-448.0, 448.0)
        q[i:i + 4096] = chunk.to(torch.float8_e4m3fn).view(torch.uint8)
    return q.contiguous(), scale


def register_fp8(p: torch.nn.Parameter, q: torch.Tensor, scale: torch.Tensor) -> None:
    """Make `fast_linear(x, p)` use the fp8 e4m3 weight `q` with per-row `scale`."""
    _QUANT_FP8[id(p)] = (q, scale, p)


@torch.no_grad()
def quantize_fp8_(params: list[torch.nn.Parameter]) -> int:
    """Replace 2D bf16 weights by fp8_e4m3fn (uint8) + per-row fp32 scale."""
    saved = 0
    for p in params:
        w = p.data
        if w.dim() != 2 or w.shape[1] % 16 != 0 or id(p) in _QUANT_FP8:
            continue
        q, scale = quantize_tensor_fp8(w)
        register_fp8(p, q, scale)
        saved += w.numel() * w.element_size() - q.numel() - scale.numel() * 4
        p.data = torch.empty(0, device=w.device, dtype=w.dtype)
    if saved:
        torch.cuda.empty_cache()
    return saved


def quantize_lm_fp8_(lm: torch.nn.Module) -> int:
    """FP8 E4M3 weight-only quantization of the 7B temporal transformer + text head."""
    params: list[torch.nn.Parameter] = []
    for layer in lm.transformer.layers:
        attn = layer.self_attn
        if not attn.weights_per_step:
            params += [attn.in_proj_weight, attn.out_proj.weight]
        gating = getattr(layer, "gating", None)
        if gating is not None and hasattr(gating, "linear_in"):
            params += [gating.linear_in.weight, gating.linear_out.weight]
    params.append(lm.text_linear.weight)
    return quantize_fp8_(params)
'''
    src = _replace_once(
        src,
        'def attention_step(projected: torch.Tensor, cache: torch.Tensor, end_offset: torch.Tensor,\n'
        '                   offset: torch.Tensor, rope_freqs: torch.Tensor | None,\n'
        '                   context: int | None) -> torch.Tensor:\n'
        '    """One streaming token through RoPE + ring KV cache + causal attention.\n'
        '\n'
        '    projected: [1, 1, 3*H*D] (q, k, v), cache: [2, 1, H, C, D], end_offset and\n'
        '    offset: int64 [1] device tensors. Mutates the cache and bumps end_offset.\n'
        '    Returns [1, 1, H*D].\n'
        '    """\n'
        '    k = _get()\n'
        '    assert k is not None\n'
        '    _, _, H, C, D = cache.shape\n'
        '    proj = projected.contiguous()\n'
        '    q_rot = torch.empty(H * D, device=proj.device, dtype=proj.dtype)\n'
        '    k.launch("rope_kv_write", (1, 1), 256, [\n'
        '        _P(proj.data_ptr()), _P(rope_freqs.data_ptr() if rope_freqs is not None else 0),\n'
        '        _P(offset.data_ptr()), _P(end_offset.data_ptr()), _P(cache.data_ptr()), _P(q_rot.data_ptr()),\n'
        '        ctypes.c_int(H), ctypes.c_int(D), ctypes.c_int(C)])\n'
        '    # Split the cache so that ~H*S blocks fill the GPU; chunk must be <= 256.\n'
        '    S = max(1, math.ceil(C / 192)) if C > 256 else 1\n'
        '    chunk = math.ceil(C / S)\n'
        '    assert chunk <= 256\n'
        '    out = torch.empty(1, 1, H * D, device=proj.device, dtype=proj.dtype)\n'
        '    if S > 1:\n'
        '        part_o = torch.empty(H * S * D, device=proj.device, dtype=torch.float32)\n'
        '        part_ml = torch.empty(H * S * 2, device=proj.device, dtype=torch.float32)\n'
        '    else:\n'
        '        part_o = part_ml = out  # unused by the kernel when S == 1\n'
        '    name = "attn_decode_d128" if D == 128 else "attn_decode_d64"\n'
        '    k.launch(name, (H, S), 256, [\n'
        '        _P(q_rot.data_ptr()), _P(cache.data_ptr()), _P(end_offset.data_ptr()), _P(offset.data_ptr()),\n'
        '        _P(part_o.data_ptr()), _P(part_ml.data_ptr()), _P(out.data_ptr()),\n'
        '        ctypes.c_int(H), ctypes.c_int(C), ctypes.c_int(S), ctypes.c_int(chunk),\n'
        '        ctypes.c_int(-1 if context is None else int(context)), ctypes.c_float(1.0 / math.sqrt(D))])',
        '_KV_PIN = 0\n'
        '_KV_PIN_TENSORS: dict[int, torch.Tensor] = {}\n'
        '\n'
        '\n'
        'def _get_kv_pin_tensor(device: torch.device) -> torch.Tensor:\n'
        '    idx = device.index if device.index is not None else 0\n'
        '    t = _KV_PIN_TENSORS.get(idx)\n'
        '    if t is None or t.device != device:\n'
        '        t = torch.tensor([_KV_PIN], dtype=torch.int32, device=device)\n'
        '        _KV_PIN_TENSORS[idx] = t\n'
        '    return t\n'
        '\n'
        '\n'
        'def set_kv_pin(frames: int) -> None:\n'
        '    """Pin the first `frames` KV slots via a stable device scalar; zero disables."""\n'
        '    global _KV_PIN\n'
        '    _KV_PIN = max(0, int(frames))\n'
        '    for t in _KV_PIN_TENSORS.values():\n'
        '        t.fill_(_KV_PIN)\n'
        '\n'
        '\n'
        'def kv_pin() -> int:\n'
        '    return _KV_PIN\n'
        '\n'
        '\n'
        'def attention_step(projected: torch.Tensor, cache: torch.Tensor, end_offset: torch.Tensor,\n'
        '                   offset: torch.Tensor, rope_freqs: torch.Tensor | None,\n'
        '                   context: int | None, pin_prefix: int | None = None) -> torch.Tensor:\n'
        '    """One streaming token through RoPE + ring KV cache + causal attention.\n'
        '\n'
        '    projected: [1, 1, 3*H*D] (q, k, v), cache: [2, 1, H, C, D], end_offset and\n'
        '    offset: int64 [1] device tensors. Mutates the cache and bumps end_offset.\n'
        '    Returns [1, 1, H*D].\n'
        '    """\n'
        '    k = _get()\n'
        '    assert k is not None\n'
        '    _, _, H, C, D = cache.shape\n'
        '    proj = projected.contiguous()\n'
        '    q_rot = torch.empty(H * D, device=proj.device, dtype=proj.dtype)\n'
        '    if C > 256:\n'
        '        pin_t = _get_kv_pin_tensor(proj.device)\n'
        '        if pin_prefix is not None and not torch.cuda.is_current_stream_capturing():\n'
        '            pin_t = torch.tensor([max(0, int(pin_prefix))], dtype=torch.int32, device=proj.device)\n'
        '        pin_ptr = pin_t.data_ptr()\n'
        '    else:\n'
        '        pin_ptr = 0\n'
        '    k.launch("rope_kv_write", (1, 1), 256, [\n'
        '        _P(proj.data_ptr()), _P(rope_freqs.data_ptr() if rope_freqs is not None else 0),\n'
        '        _P(offset.data_ptr()), _P(end_offset.data_ptr()), _P(cache.data_ptr()), _P(q_rot.data_ptr()),\n'
        '        ctypes.c_int(H), ctypes.c_int(D), ctypes.c_int(C), _P(pin_ptr)])\n'
        '    # Split the cache so that ~H*S blocks fill the GPU; chunk must be <= 256.\n'
        '    S = max(1, math.ceil(C / 192)) if C > 256 else 1\n'
        '    chunk = math.ceil(C / S)\n'
        '    assert chunk <= 256\n'
        '    out = torch.empty(1, 1, H * D, device=proj.device, dtype=proj.dtype)\n'
        '    if S > 1:\n'
        '        part_o = torch.empty(H * S * D, device=proj.device, dtype=torch.float32)\n'
        '        part_ml = torch.empty(H * S * 2, device=proj.device, dtype=torch.float32)\n'
        '    else:\n'
        '        part_o = part_ml = out  # unused by the kernel when S == 1\n'
        '    name = "attn_decode_d128" if D == 128 else "attn_decode_d64"\n'
        '    k.launch(name, (H, S), 256, [\n'
        '        _P(q_rot.data_ptr()), _P(cache.data_ptr()), _P(end_offset.data_ptr()), _P(offset.data_ptr()),\n'
        '        _P(part_o.data_ptr()), _P(part_ml.data_ptr()), _P(out.data_ptr()),\n'
        '        ctypes.c_int(H), ctypes.c_int(C), ctypes.c_int(S), ctypes.c_int(chunk),\n'
        '        ctypes.c_int(-1 if context is None else int(context)), ctypes.c_float(1.0 / math.sqrt(D)),\n'
        '        _P(pin_ptr)])',
        label="kernels.attention_step_kv_pin",
    )

    return src + fp8_helpers


def _patch_loaders(src: str) -> str:
    src = f"# {PATCH_MARKER}\n" + src

    src = _replace_once(
        src,
        'def get_moshi_lm(\n'
        '    filename: str | Path | None,\n'
        '    copy_missing_weights: bool = True,\n'
        '    device: torch.device | str = "cpu",\n'
        '    dtype: torch.dtype = torch.bfloat16,\n'
        '    delays=None,\n'
        '    cpu_offload: bool = False,\n'
        ') -> LMModel:',
        'def get_moshi_lm(\n'
        '    filename: str | Path | None,\n'
        '    copy_missing_weights: bool = True,\n'
        '    device: torch.device | str = "cpu",\n'
        '    dtype: torch.dtype = torch.bfloat16,\n'
        '    delays=None,\n'
        '    cpu_offload: bool = False,\n'
        '    dep_q: int | None = None,\n'
        ') -> LMModel:',
        label="loaders.get_moshi_lm_sig",
    )

    src = _replace_once(
        src,
        '    # Copy to avoid mutating a shared/global dict\n'
        '    lm_kwargs = dict(_lm_kwargs)\n'
        '    lm_kwargs["dep_q"] = 16',
        '    # Copy to avoid mutating a shared/global dict\n'
        '    if _fp8_requested() and _int8_requested():\n'
        '        raise ValueError("Set either PERSONAPLEX_FP8=1 or PERSONAPLEX_INT8=1, not both.")\n'
        '    lm_kwargs = dict(_lm_kwargs)\n'
        '    lm_kwargs["dep_q"] = _resolved_dep_q(dep_q)',
        label="loaders.dep_q_init",
    )

    src = _replace_once(
        src,
        '        elif _int8_requested():\n'
        '            # Keep weights on CPU and quantize them one by one while moving them\n'
        '            # to the GPU, so the bf16 copy of the big matrices never sits in VRAM.\n'
        '            state_dict = load_file(filename, device="cpu")',
        '        elif _int8_requested() or _fp8_requested() or lm_kwargs["dep_q"] < 16:\n'
        '            # Keep weights on CPU so quantized matrices never peak in BF16 VRAM\n'
        '            # and pruned depformer 8..15 tensors are never copied to the GPU.\n'
        '            state_dict = load_file(filename, device="cpu")',
        label="loaders.cpu_stage_load",
    )

    src = _replace_once(
        src,
        '    # Patch 1: expand depformer self_attn weights if needed\n'
        '    model_sd = model.state_dict()\n'
        '    for name, tensor in list(state_dict.items()):\n'
        '        if "depformer" in name and "self_attn" in name and name in model_sd:\n'
        '            if tensor.shape != model_sd[name].shape:\n'
        '                print("Expanding %s", name)\n'
        '                missing = (\n'
        '                    tensor\n'
        '                    if copy_missing_weights\n'
        '                    else model_sd[name][tensor.shape[0] :]\n'
        '                )\n'
        '                state_dict[name] = torch.concat([tensor, missing], dim=0)\n'
        '\n'
        '    # Patch 2: fill missing keys by copying 0..7 -> 8..15 for certain groups\n'
        '    if copy_missing_weights:',
        '    model_sd = model.state_dict()\n'
        '    if lm_kwargs["dep_q"] < 16:\n'
        '        pruned = slice_depformer_state_dict_for_dep_q(state_dict, model_sd, lm_kwargs["dep_q"])\n'
        '        logger.info("dep_q=%d: pruned/sliced %d unused depformer tensors", lm_kwargs["dep_q"], pruned)\n'
        '\n'
        '    # Patch 1: expand depformer self_attn weights if needed\n'
        '    for name, tensor in list(state_dict.items()):\n'
        '        if "depformer" in name and "self_attn" in name and name in model_sd:\n'
        '            if tensor.shape[0] < model_sd[name].shape[0]:\n'
        '                print("Expanding %s", name)\n'
        '                missing = (\n'
        '                    tensor\n'
        '                    if copy_missing_weights\n'
        '                    else model_sd[name][tensor.shape[0] :]\n'
        '                )\n'
        '                state_dict[name] = torch.concat([tensor, missing], dim=0)\n'
        '\n'
        '    # Patch 2: fill missing keys by copying 0..7 -> 8..15 for certain groups\n'
        '    if copy_missing_weights and lm_kwargs["dep_q"] > 8:',
        label="loaders.dep_q_prune_and_skip_patch2",
    )

    src = _replace_once(
        src,
        '    quantized = {}\n'
        '    use_int8 = _int8_requested() and dev.type == "cuda" and _kernels_available()\n'
        '    for key in list(state_dict):\n'
        '        if use_int8 and _is_int8_key(key):\n'
        '            from .. import kernels\n'
        '\n'
        '            w = state_dict.pop(key).to(device=dev, dtype=dtype)\n'
        '            quantized[key] = kernels.quantize_tensor_int8(w)\n'
        '            del w\n'
        '        else:\n'
        '            state_dict[key] = state_dict[key].to(device=dev, dtype=dtype)\n'
        '\n'
        '    model.load_state_dict(state_dict, strict=False, assign=True)\n'
        '    if quantized:\n'
        '        from .. import kernels\n'
        '\n'
        '        saved = 0\n'
        '        for key, (q, scale) in quantized.items():\n'
        '            mod_name, _, attr = key.rpartition(".")\n'
        '            mod = model.get_submodule(mod_name)\n'
        '            placeholder = torch.nn.Parameter(torch.empty(0, device=dev, dtype=dtype), requires_grad=False)\n'
        '            setattr(mod, attr, placeholder)\n'
        '            kernels.register_int8(placeholder, q, scale)\n'
        '            saved += q.numel() * (torch.finfo(dtype).bits // 8) - q.numel() - scale.numel() * 4\n'
        '        logger.info(f"int8 weight-only quantization (on load): saved {saved / 2**30:.1f} GiB of VRAM")',
        '    quantized = {}\n'
        '    use_fp8 = _fp8_requested() and dev.type == "cuda" and _kernels_available()\n'
        '    use_int8 = (not use_fp8) and _int8_requested() and dev.type == "cuda" and _kernels_available()\n'
        '    quant_mode = "fp8" if use_fp8 else ("int8" if use_int8 else "")\n'
        '    for key in list(state_dict):\n'
        '        if quant_mode and _is_int8_key(key):\n'
        '            from .. import kernels\n'
        '\n'
        '            w = state_dict.pop(key).to(device=dev, dtype=dtype)\n'
        '            quantized[key] = (\n'
        '                kernels.quantize_tensor_fp8(w) if quant_mode == "fp8" else kernels.quantize_tensor_int8(w)\n'
        '            )\n'
        '            del w\n'
        '        else:\n'
        '            state_dict[key] = state_dict[key].to(device=dev, dtype=dtype)\n'
        '\n'
        '    model.load_state_dict(state_dict, strict=False, assign=True)\n'
        '    if quantized:\n'
        '        from .. import kernels\n'
        '\n'
        '        saved = 0\n'
        '        for key, (q, scale) in quantized.items():\n'
        '            mod_name, _, attr = key.rpartition(".")\n'
        '            mod = model.get_submodule(mod_name)\n'
        '            placeholder = torch.nn.Parameter(torch.empty(0, device=dev, dtype=dtype), requires_grad=False)\n'
        '            setattr(mod, attr, placeholder)\n'
        '            if quant_mode == "fp8":\n'
        '                kernels.register_fp8(placeholder, q, scale)\n'
        '            else:\n'
        '                kernels.register_int8(placeholder, q, scale)\n'
        '            saved += q.numel() * (torch.finfo(dtype).bits // 8) - q.numel() - scale.numel() * 4\n'
        '        logger.info(f"{quant_mode} weight-only quantization (on load): saved {saved / 2**30:.1f} GiB of VRAM")',
        label="loaders.on_load_fp8_int8",
    )

    src = _replace_once(
        src,
        'def _int8_requested() -> bool:\n'
        '    import os\n'
        '\n'
        '    return os.environ.get("PERSONAPLEX_INT8", "0").lower() not in ("0", "", "false", "no", "off")',
        'def _int8_requested() -> bool:\n'
        '    import os\n'
        '\n'
        '    return os.environ.get("PERSONAPLEX_INT8", "0").lower() not in ("0", "", "false", "no", "off")\n'
        '\n'
        '\n'
        'def _fp8_requested() -> bool:\n'
        '    import os\n'
        '\n'
        '    return os.environ.get("PERSONAPLEX_FP8", "0").lower() not in ("0", "", "false", "no", "off")\n'
        '\n'
        '\n'
        'def _resolved_dep_q(dep_q: int | None = None) -> int:\n'
        '    import os\n'
        '\n'
        '    if dep_q is not None:\n'
        '        val = int(dep_q)\n'
        '    else:\n'
        '        raw = os.environ.get("PERSONAPLEX_DEP_Q", "").strip()\n'
        '        if raw:\n'
        '            val = int(raw)\n'
        '        elif os.environ.get("PERSONAPLEX_R9700_DEFAULTS", "0").lower() not in ("0", "", "false", "no", "off"):\n'
        '            val = 8\n'
        '        else:\n'
        '            val = 16\n'
        '    if val not in (8, 16):\n'
        '        raise ValueError(f"Unsupported dep_q={val}; expected 8 or 16")\n'
        '    return val\n'
        '\n'
        '\n'
        'def slice_depformer_state_dict_for_dep_q(state_dict: dict, model_sd: dict, dep_q: int) -> int:\n'
        '    """Drop unused depformer codebook modules >= dep_q and slice self_attn packed weights."""\n'
        '    if dep_q >= 16:\n'
        '        return 0\n'
        '    to_prune = ("gating", "linears", "depformer_in", "depformer_emb")\n'
        '    changed = 0\n'
        '    for key in list(state_dict.keys()):\n'
        '        drop = False\n'
        '        for grp in to_prune:\n'
        '            start_idx = (dep_q - 1) if grp == "depformer_emb" else dep_q\n'
        '            for idx in range(start_idx, 16):\n'
        '                if key.startswith(f"{grp}.{idx}.") or f".{grp}.{idx}." in key:\n'
        '                    drop = True\n'
        '                    break\n'
        '            if drop:\n'
        '                break\n'
        '        if drop:\n'
        '            del state_dict[key]\n'
        '            changed += 1\n'
        '            continue\n'
        '        if "depformer" in key and "self_attn" in key and key in model_sd:\n'
        '            target_rows = model_sd[key].shape[0]\n'
        '            tensor = state_dict[key]\n'
        '            if tensor.shape[0] > target_rows:\n'
        '                state_dict[key] = tensor[:target_rows].contiguous()\n'
        '                changed += 1\n'
        '    return changed',
        label="loaders.helpers_fp8_dep_q",
    )

    src = _replace_once(
        src,
        'def _maybe_quantize(model: LMModel) -> None:\n'
        '    """Optional int8 weight-only quantization (PERSONAPLEX_INT8=1, AMD kernels)."""\n'
        '    if not _int8_requested():\n'
        '        return\n'
        '    from .. import kernels\n'
        '\n'
        '    if not kernels.available():\n'
        '        logger.warning("PERSONAPLEX_INT8 requested but custom kernels are unavailable; keeping bf16")\n'
        '        return\n'
        '    saved = kernels.quantize_lm_int8_(model)\n'
        '    logger.info(f"int8 weight-only quantization: saved {saved / 2**30:.1f} GiB of VRAM")',
        'def _maybe_quantize(model: LMModel) -> None:\n'
        '    """Optional fp8/int8 weight-only quantization (PERSONAPLEX_FP8=1 / PERSONAPLEX_INT8=1)."""\n'
        '    if _fp8_requested() and _int8_requested():\n'
        '        raise ValueError("Set either PERSONAPLEX_FP8=1 or PERSONAPLEX_INT8=1, not both.")\n'
        '    if _fp8_requested():\n'
        '        from .. import kernels\n'
        '\n'
        '        if not kernels.available():\n'
        '            logger.warning("PERSONAPLEX_FP8 requested but custom kernels are unavailable; keeping bf16")\n'
        '            return\n'
        '        saved = kernels.quantize_lm_fp8_(model)\n'
        '        logger.info(f"fp8 weight-only quantization: saved {saved / 2**30:.1f} GiB of VRAM")\n'
        '        return\n'
        '    if not _int8_requested():\n'
        '        return\n'
        '    from .. import kernels\n'
        '\n'
        '    if not kernels.available():\n'
        '        logger.warning("PERSONAPLEX_INT8 requested but custom kernels are unavailable; keeping bf16")\n'
        '        return\n'
        '    saved = kernels.quantize_lm_int8_(model)\n'
        '    logger.info(f"int8 weight-only quantization: saved {saved / 2**30:.1f} GiB of VRAM")',
        label="loaders._maybe_quantize_fp8",
    )

    src = _replace_once(
        src,
        '    # Apply weight patches (same as non-offload path)\n'
        '    model_sd = model.state_dict()\n'
        '    for name, tensor in list(state_dict.items()):\n'
        '        if "depformer" in name and "self_attn" in name and name in model_sd:\n'
        '            if tensor.shape != model_sd[name].shape:\n'
        '                logger.info(f"Expanding {name}")\n'
        '                missing = (\n'
        '                    tensor\n'
        '                    if copy_missing_weights\n'
        '                    else model_sd[name][tensor.shape[0]:]\n'
        '                )\n'
        '                state_dict[name] = torch.concat([tensor, missing], dim=0)\n'
        '\n'
        '    if copy_missing_weights:',
        '    # Apply weight patches (same as non-offload path)\n'
        '    model_sd = model.state_dict()\n'
        '    if lm_kwargs["dep_q"] < 16:\n'
        '        slice_depformer_state_dict_for_dep_q(state_dict, model_sd, lm_kwargs["dep_q"])\n'
        '    for name, tensor in list(state_dict.items()):\n'
        '        if "depformer" in name and "self_attn" in name and name in model_sd:\n'
        '            if tensor.shape[0] < model_sd[name].shape[0]:\n'
        '                logger.info(f"Expanding {name}")\n'
        '                missing = (\n'
        '                    tensor\n'
        '                    if copy_missing_weights\n'
        '                    else model_sd[name][tensor.shape[0]:]\n'
        '                )\n'
        '                state_dict[name] = torch.concat([tensor, missing], dim=0)\n'
        '\n'
        '    if copy_missing_weights and lm_kwargs["dep_q"] > 8:',
        label="loaders.offload_dep_q_prune",
    )

    return src


def _patch_lm(src: str) -> str:
    src = f"# {PATCH_MARKER}\n" + src

    src = _replace_once(
        src,
        '    def reset(self):\n'
        '        self.offset = 0\n'
        '        self.provided[:] = False',
        '    def reset(self):\n'
        '        self.offset = 0\n'
        '        self.provided[:] = False\n'
        '        from ..kernels import set_kv_pin\n'
        '        set_kv_pin(0)',
        label="lm.state_reset_kv_pin",
    )

    src = _replace_once(
        src,
        '        self.voice_prompt_embeddings: Optional[torch.Tensor] = None\n'
        '        #self.voice_prompt_mimi_streaming_state: Optional[StreamingStateDict] = None',
        '        self.voice_prompt_embeddings: Optional[torch.Tensor] = None\n'
        '        import os as _os\n'
        '        _dep_exit = _os.environ.get("PERSONAPLEX_DEP_Q_EXIT", "").strip()\n'
        '        self.dep_q_exit: Optional[int] = int(_dep_exit) if _dep_exit else None\n'
        '        #self.voice_prompt_mimi_streaming_state: Optional[StreamingStateDict] = None',
        label="lm.dep_q_exit_init",
    )

    src = _replace_once(
        src,
        '    async def step_system_prompts_async(self, mimi, is_alive: Optional[Callable]=None):\n'
        '        await self._step_voice_prompt_async(mimi, is_alive)\n'
        '        await self._step_audio_silence_async(is_alive)\n'
        '        await self._step_text_prompt_async(is_alive)\n'
        '        await self._step_audio_silence_async(is_alive)\n'
        '\n'
        '    def step_system_prompts(self, mimi):\n'
        '        self._step_voice_prompt(mimi)\n'
        '        self._step_audio_silence()\n'
        '        self._step_text_prompt()\n'
        '        self._step_audio_silence()',
        '    async def step_system_prompts_async(self, mimi, is_alive: Optional[Callable]=None):\n'
        '        await self._step_voice_prompt_async(mimi, is_alive)\n'
        '        await self._step_audio_silence_async(is_alive)\n'
        '        await self._step_text_prompt_async(is_alive)\n'
        '        await self._step_audio_silence_async(is_alive)\n'
        '        self._record_kv_pin()\n'
        '\n'
        '    def step_system_prompts(self, mimi):\n'
        '        self._step_voice_prompt(mimi)\n'
        '        self._step_audio_silence()\n'
        '        self._step_text_prompt()\n'
        '        self._step_audio_silence()\n'
        '        self._record_kv_pin()\n'
        '\n'
        '    def _record_kv_pin(self) -> None:\n'
        '        """Pin system + voice prompt KV slots across ring wraparound."""\n'
        '        from ..kernels import set_kv_pin\n'
        '        pin = 0\n'
        '        for module in self.lm_model.modules():\n'
        '            state = getattr(module, "_streaming_state", None)\n'
        '            offset = getattr(state, "offset_cpu", None)\n'
        '            if isinstance(offset, int) and offset > 0:\n'
        '                pin = offset\n'
        '                break\n'
        '        set_kv_pin(pin)',
        label="lm.step_system_prompts_kv_pin",
    )

    src = _replace_once(
        src,
        '        with lm_model.depformer.streaming(B):\n'
        '            for cb_index in range(lm_model.dep_q):\n',
        '        active_q = min(lm_model.dep_q, self.dep_q_exit) if self.dep_q_exit else lm_model.dep_q\n'
        '        with lm_model.depformer.streaming(B):\n'
        '            for cb_index in range(active_q):\n',
        label="lm.dep_q_exit_loop",
    )

    src = _replace_once(
        src,
        '        assert len(depformer_tokens) == lm_model.dep_q, (\n'
        '            len(depformer_tokens),\n'
        '            lm_model.dep_q,\n'
        '        )\n'
        '        tokens = torch.stack(depformer_tokens, dim=1)\n'
        '        assert tokens.shape == (B, lm_model.dep_q), tokens.shape\n'
        '        if self.return_logits:\n'
        '            all_logits = torch.stack(depformer_logits, dim=1)\n'
        '            assert all_logits.shape == (B, lm_model.dep_q, lm_model.card), all_logits.shape\n'
        '            return tokens, all_logits',
        '        if active_q < lm_model.dep_q:\n'
        '            pad_tok = torch.zeros_like(depformer_tokens[0])\n'
        '            for _ in range(lm_model.dep_q - active_q):\n'
        '                depformer_tokens.append(pad_tok)\n'
        '            if self.return_logits:\n'
        '                pad_logits = torch.zeros_like(depformer_logits[0])\n'
        '                for _ in range(lm_model.dep_q - active_q):\n'
        '                    depformer_logits.append(pad_logits)\n'
        '        assert len(depformer_tokens) == lm_model.dep_q, (\n'
        '            len(depformer_tokens),\n'
        '            lm_model.dep_q,\n'
        '        )\n'
        '        tokens = torch.stack(depformer_tokens, dim=1)\n'
        '        assert tokens.shape == (B, lm_model.dep_q), tokens.shape\n'
        '        if self.return_logits:\n'
        '            all_logits = torch.stack(depformer_logits, dim=1)\n'
        '            assert all_logits.shape == (B, lm_model.dep_q, lm_model.card), all_logits.shape\n'
        '            return tokens, all_logits',
        label="lm.dep_q_exit_pad",
    )

    return src


def _is_patched(path: Path) -> bool:
    return path.is_file() and PATCH_MARKER in path.read_text(encoding="utf-8")


def check_patch(target: Path) -> bool:
    ok = True
    for rel in TARGET_RELPATHS:
        fp = target / rel
        if _is_patched(fp):
            print(f"OK (patched): {rel}")
        else:
            print(f"MISSING/UNPATCHED: {rel}")
            ok = False
    return ok


def revert_patch(target: Path) -> int:
    reverted = 0
    for rel in TARGET_RELPATHS:
        fp = target / rel
        bak = fp.with_name(fp.name + BACKUP_SUFFIX)
        if bak.is_file():
            shutil.move(str(bak), str(fp))
            print(f"Reverted: {rel}")
            reverted += 1
        else:
            print(f"Skip (no backup): {rel}")
    return reverted


def apply_patch(target: Path) -> int:
    if not GEMV_R9700_SRC.is_file():
        raise FileNotFoundError(f"Missing kernel source: {GEMV_R9700_SRC}")
    if not FUSED_R9700_SRC.is_file():
        raise FileNotFoundError(f"Missing kernel source: {FUSED_R9700_SRC}")

    for rel in TARGET_RELPATHS:
        fp = target / rel
        if not fp.is_file():
            raise FileNotFoundError(f"Target file not found in personaplex-rocm checkout: {fp}")

    if all(_is_patched(target / rel) for rel in TARGET_RELPATHS):
        print("Already patched (idempotent no-op).")
        return 0

    # Prepare all transformed contents before writing anything so failures leave target clean.
    # _read_clean_base reads .r9700.orig when upgrading V1 -> V2 in-place.
    platform_env_dst = target / "moshi/moshi/_platform_env.py"
    gemv_dst = target / "moshi/moshi/kernels/gemv.hip"
    fused_dst = target / "moshi/moshi/kernels/fused.hip"
    kernels_init_dst = target / "moshi/moshi/kernels/__init__.py"
    loaders_dst = target / "moshi/moshi/models/loaders.py"
    lm_dst = target / "moshi/moshi/models/lm.py"

    staged: list[tuple[Path, str]] = []
    if not _is_patched(platform_env_dst):
        staged.append((platform_env_dst, _patch_platform_env(_read_clean_base(platform_env_dst))))
    if not _is_patched(gemv_dst):
        staged.append((gemv_dst, GEMV_R9700_SRC.read_text(encoding="utf-8")))
    if not _is_patched(fused_dst):
        staged.append((fused_dst, FUSED_R9700_SRC.read_text(encoding="utf-8")))
    if not _is_patched(kernels_init_dst):
        staged.append((kernels_init_dst, _patch_kernels_init(_read_clean_base(kernels_init_dst))))
    if not _is_patched(loaders_dst):
        staged.append((loaders_dst, _patch_loaders(_read_clean_base(loaders_dst))))
    if not _is_patched(lm_dst):
        staged.append((lm_dst, _patch_lm(_read_clean_base(lm_dst))))

    for dst, content in staged:
        bak = dst.with_name(dst.name + BACKUP_SUFFIX)
        if not bak.exists():
            shutil.copy2(dst, bak)
        dst.write_text(content, encoding="utf-8")
        print(f"Patched: {dst.relative_to(target)}")
    return len(staged)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Apply Linux / RDNA 4 R9700 patch to HrMarcussen/personaplex-rocm")
    ap.add_argument("--target", required=True, type=Path, help="Path to HrMarcussen/personaplex-rocm checkout")
    ap.add_argument("--check", action="store_true", help="Verify whether all 6 target files are patched")
    ap.add_argument("--revert", action="store_true", help="Restore .r9700.orig backups")
    args = ap.parse_args(argv)

    target = args.target.expanduser().resolve()
    if args.check and args.revert:
        ap.error("Choose either --check or --revert, not both.")
    if args.check:
        return 0 if check_patch(target) else 1
    if args.revert:
        revert_patch(target)
        return 0
    apply_patch(target)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
