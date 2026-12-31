// SPDX-FileCopyrightText: Copyright (c) 2026 HrMarcussen
// SPDX-License-Identifier: MIT
// MONEYPENNY_R9700_PATCH_V2
// Drop-in Linux / RDNA 4 (gfx1201) batch-1 GEMV kernels for PersonaPlex/Moshi.
//
// Upgrades over upstream HrMarcussen/personaplex-rocm gemv.hip:
//   1. BF16 dot8 uses RDNA3/RDNA4 hardware v_dot2_f32_bf16 (__builtin_amdgcn_fdot2_f32_bf16).
//   2. INT8 weight-only GEMV adds 2x K-loop unrolling (two 128-bit non-temporal loads
//      in flight per wave) plus gemv_i8_r4 (4 rows/wave, 32 rows/block).
//   3. RDNA4-native W8A16 FP8 (OCP E4M3fn) weight-only GEMV using hardware
//      v_cvt_pk_f32_fp8 (__builtin_amdgcn_cvt_pk_f32_fp8) on gfx1200/gfx1201
//      with an IEEE software fallback for gfx11xx multi-arch builds.
//
// Deliberately header-free (compiled with -nogpuinc -nogpulib): no HIP host headers,
// loaded with hipModuleLoadData and launched via hipModuleLaunchKernel so HIP graph
// capture records every kernel launch directly.

#define KERNEL extern "C" __attribute__((global)) __attribute__((amdgpu_flat_work_group_size(256, 256)))
#define KERNEL_OCC __attribute__((amdgpu_waves_per_eu(16, 16)))
#define DEVICE static __attribute__((device)) inline __attribute__((always_inline))
#define SHARED __attribute__((shared))

typedef unsigned int u32;
typedef unsigned short u16;
typedef unsigned long long u64;
typedef u32 u32x4 __attribute__((ext_vector_type(4)));
typedef short s16x2 __attribute__((ext_vector_type(2)));
typedef float f32x2 __attribute__((ext_vector_type(2)));

#define WARP 32
#define BLOCK 256
#define WAVES (BLOCK / WARP)

DEVICE u32 tid() { return __builtin_amdgcn_workitem_id_x(); }
DEVICE u32 bid() { return __builtin_amdgcn_workgroup_id_x(); }

DEVICE float as_f(u32 u) { return __builtin_bit_cast(float, u); }
DEVICE u32 as_u(float f) { return __builtin_bit_cast(u32, f); }
DEVICE float lo_bf16(u32 u) { return as_f(u << 16); }
DEVICE float hi_bf16(u32 u) { return as_f(u & 0xffff0000u); }

DEVICE u16 f32_to_bf16(float f) {
    u32 u = as_u(f);
    if ((u & 0x7fffffffu) > 0x7f800000u) return (u16)((u >> 16) | 0x40);  // NaN
    u += 0x7fffu + ((u >> 16) & 1u);                                      // RNE
    return (u16)(u >> 16);
}

DEVICE float dot8(u32x4 w, u32x4 x, float acc) {
    // Hardware v_dot2_f32_bf16 on RDNA3/RDNA4 (fp32 accumulator, 2 bf16 MACs/inst).
    acc = __builtin_amdgcn_fdot2_f32_bf16(__builtin_bit_cast(s16x2, w.x), __builtin_bit_cast(s16x2, x.x), acc, false);
    acc = __builtin_amdgcn_fdot2_f32_bf16(__builtin_bit_cast(s16x2, w.y), __builtin_bit_cast(s16x2, x.y), acc, false);
    acc = __builtin_amdgcn_fdot2_f32_bf16(__builtin_bit_cast(s16x2, w.z), __builtin_bit_cast(s16x2, x.z), acc, false);
    acc = __builtin_amdgcn_fdot2_f32_bf16(__builtin_bit_cast(s16x2, w.w), __builtin_bit_cast(s16x2, x.w), acc, false);
    return acc;
}

DEVICE u32x4 ld_nt(const u32x4* p) { return __builtin_nontemporal_load(p); }

// Butterfly reduction across a wave32 via ds_bpermute (lane index * 4 bytes).
DEVICE float warp_sum(float v) {
    const int lane = (int)(tid() & (WARP - 1));
#pragma unroll
    for (int off = WARP / 2; off > 0; off >>= 1) {
        const int src = (lane ^ off) << 2;
        v += as_f((u32)__builtin_amdgcn_ds_bpermute(src, (int)as_u(v)));
    }
    return v;
}

// One wave32 computes ROWS consecutive output rows; 8 waves per block.
// K8 = K / 8 (number of 16-byte chunks per row).
template <int ROWS>
DEVICE void gemv_impl(const u32x4* __restrict__ W, const u32x4* __restrict__ x,
                      u16* __restrict__ y, int N, int K8) {
    const int lane = (int)(tid() & (WARP - 1));
    const int warp = (int)(tid() / WARP);
    const int row0 = ((int)bid() * WAVES + warp) * ROWS;
    if (row0 >= N) return;

    float acc[ROWS];
    const u32x4* wp[ROWS];
#pragma unroll
    for (int r = 0; r < ROWS; ++r) {
        acc[r] = 0.f;
        const int row = (row0 + r < N) ? row0 + r : N - 1;  // clamp: computed, never stored
        wp[r] = W + (u64)row * (u64)K8;
    }

    int k = lane;
    for (; k + WARP < K8; k += 2 * WARP) {  // 2x unroll keeps more loads in flight
        const u32x4 xa = x[k];
        const u32x4 xb = x[k + WARP];
        u32x4 wa[ROWS], wb[ROWS];
#pragma unroll
        for (int r = 0; r < ROWS; ++r) {
            wa[r] = ld_nt(wp[r] + k);
            wb[r] = ld_nt(wp[r] + k + WARP);
        }
#pragma unroll
        for (int r = 0; r < ROWS; ++r) {
            acc[r] = dot8(wa[r], xa, acc[r]);
            acc[r] = dot8(wb[r], xb, acc[r]);
        }
    }
    for (; k < K8; k += WARP) {
        const u32x4 xa = x[k];
#pragma unroll
        for (int r = 0; r < ROWS; ++r) acc[r] = dot8(ld_nt(wp[r] + k), xa, acc[r]);
    }

#pragma unroll
    for (int r = 0; r < ROWS; ++r) acc[r] = warp_sum(acc[r]);

    if (lane < ROWS && row0 + lane < N) {
        float v = acc[0];
#pragma unroll
        for (int r = 1; r < ROWS; ++r) v = (lane == r) ? acc[r] : v;
        y[row0 + lane] = f32_to_bf16(v);
    }
}

// Split-K variant for short-and-wide matrices (small N, large K): each block
// owns ROWS rows and all 8 waves split K, then reduce through LDS.
template <int ROWS>
DEVICE void gemv_splitk_impl(const u32x4* __restrict__ W, const u32x4* __restrict__ x,
                             u16* __restrict__ y, int N, int K8, float (*partial)[ROWS]) {
    const int t = (int)tid();
    const int lane = t & (WARP - 1);
    const int warp = t / WARP;
    const int row0 = (int)bid() * ROWS;  // uniform per block: no early exit before barrier issue

    float acc[ROWS];
    const u32x4* wp[ROWS];
#pragma unroll
    for (int r = 0; r < ROWS; ++r) {
        acc[r] = 0.f;
        const int row = (row0 + r < N) ? row0 + r : N - 1;
        wp[r] = W + (u64)row * (u64)K8;
    }
    for (int k = t; k < K8; k += BLOCK) {
        const u32x4 xa = x[k];
#pragma unroll
        for (int r = 0; r < ROWS; ++r) acc[r] = dot8(ld_nt(wp[r] + k), xa, acc[r]);
    }
#pragma unroll
    for (int r = 0; r < ROWS; ++r) {
        const float s = warp_sum(acc[r]);
        if (lane == 0) partial[warp][r] = s;
    }
    __builtin_amdgcn_fence(__ATOMIC_RELEASE, "workgroup");
    __builtin_amdgcn_s_barrier();
    __builtin_amdgcn_fence(__ATOMIC_ACQUIRE, "workgroup");
    if (t < ROWS && row0 + t < N) {
        float v = 0.f;
#pragma unroll
        for (int w = 0; w < WAVES; ++w) v += partial[w][t];
        y[row0 + t] = f32_to_bf16(v);
    }
}

#define ARGS const u32x4* __restrict__ W, const u32x4* __restrict__ x, u16* __restrict__ y, int N, int K8

KERNEL void gemv_bf16_r1(ARGS) { gemv_impl<1>(W, x, y, N, K8); }
KERNEL void gemv_bf16_r2(ARGS) { gemv_impl<2>(W, x, y, N, K8); }
KERNEL void gemv_bf16_r4(ARGS) { gemv_impl<4>(W, x, y, N, K8); }

KERNEL void gemv_bf16_sk2(ARGS) {
    SHARED float partial[WAVES][2];
    gemv_splitk_impl<2>(W, x, y, N, K8, partial);
}
KERNEL void gemv_bf16_sk4(ARGS) {
    SHARED float partial[WAVES][4];
    gemv_splitk_impl<4>(W, x, y, N, K8, partial);
}

// ---------------------------------------------------------------------------
// int8 weight-only GEMV: y[n] = scale[n] * sum_k Wq[n, k] * x[k]
//   Wq: int8 [N, K] row-major, per-row symmetric scale (fp32), x: bf16 [K].
// Halves the bytes streamed per token vs bf16. K16 = K / 16.
// Upgraded with 2x K-loop unrolling and r4 variant for gfx1201 bandwidth saturation.

DEVICE float dot16_i8_word(u32 wi_u, u32 x0, u32 x1, float acc) {
    const int wi = (int)wi_u;
    const float w0 = (float)((wi << 24) >> 24);
    const float w1 = (float)((wi << 16) >> 24);
    const float w2 = (float)((wi << 8) >> 24);
    const float w3 = (float)(wi >> 24);
    acc = __builtin_fmaf(w0, lo_bf16(x0), acc);
    acc = __builtin_fmaf(w1, hi_bf16(x0), acc);
    acc = __builtin_fmaf(w2, lo_bf16(x1), acc);
    acc = __builtin_fmaf(w3, hi_bf16(x1), acc);
    return acc;
}

DEVICE float dot16_i8(u32x4 w, u32x4 xa, u32x4 xb, float acc) {
    acc = dot16_i8_word(w.x, xa.x, xa.y, acc);
    acc = dot16_i8_word(w.y, xa.z, xa.w, acc);
    acc = dot16_i8_word(w.z, xb.x, xb.y, acc);
    acc = dot16_i8_word(w.w, xb.z, xb.w, acc);
    return acc;
}

template <int ROWS>
DEVICE void gemv_i8_impl(const u32x4* __restrict__ W, const float* __restrict__ scale,
                         const u32x4* __restrict__ x, u16* __restrict__ y, int N, int K16) {
    const int lane = (int)(tid() & (WARP - 1));
    const int warp = (int)(tid() / WARP);
    const int row0 = ((int)bid() * WAVES + warp) * ROWS;
    if (row0 >= N) return;
    float acc[ROWS];
    const u32x4* wp[ROWS];
#pragma unroll
    for (int r = 0; r < ROWS; ++r) {
        acc[r] = 0.f;
        const int row = (row0 + r < N) ? row0 + r : N - 1;
        wp[r] = W + (u64)row * (u64)K16;
    }
    int k = lane;
    if constexpr (ROWS <= 2) {
        for (; k + WARP < K16; k += 2 * WARP) {  // 2x unroll keeps 2-4 128-bit weight loads in flight
            u32x4 wa[ROWS], wb[ROWS];
#pragma unroll
            for (int r = 0; r < ROWS; ++r) {
                wa[r] = ld_nt(wp[r] + k);
                wb[r] = ld_nt(wp[r] + k + WARP);
            }
            {
                const u32x4 xa0 = x[2 * k];
                const u32x4 xa1 = x[2 * k + 1];
#pragma unroll
                for (int r = 0; r < ROWS; ++r) acc[r] = dot16_i8(wa[r], xa0, xa1, acc[r]);
            }
            {
                const u32x4 xb0 = x[2 * (k + WARP)];
                const u32x4 xb1 = x[2 * (k + WARP) + 1];
#pragma unroll
                for (int r = 0; r < ROWS; ++r) acc[r] = dot16_i8(wb[r], xb0, xb1, acc[r]);
            }
        }
    }
    for (; k < K16; k += WARP) {
        u32x4 w[ROWS];
#pragma unroll
        for (int r = 0; r < ROWS; ++r) w[r] = ld_nt(wp[r] + k);
        const u32x4 xa = x[2 * k];
        const u32x4 xb = x[2 * k + 1];
#pragma unroll
        for (int r = 0; r < ROWS; ++r) acc[r] = dot16_i8(w[r], xa, xb, acc[r]);
    }
#pragma unroll
    for (int r = 0; r < ROWS; ++r) acc[r] = warp_sum(acc[r]);
    if (lane < ROWS && row0 + lane < N) {
        float v = acc[0];
#pragma unroll
        for (int r = 1; r < ROWS; ++r) v = (lane == r) ? acc[r] : v;
        y[row0 + lane] = f32_to_bf16(v * scale[row0 + lane]);
    }
}

template <int ROWS>
DEVICE void gemv_i8_splitk_impl(const u32x4* __restrict__ W, const float* __restrict__ scale,
                                const u32x4* __restrict__ x, u16* __restrict__ y, int N, int K16,
                                float (*partial)[ROWS]) {
    const int t = (int)tid();
    const int lane = t & (WARP - 1);
    const int warp = t / WARP;
    const int row0 = (int)bid() * ROWS;
    float acc[ROWS];
    const u32x4* wp[ROWS];
#pragma unroll
    for (int r = 0; r < ROWS; ++r) {
        acc[r] = 0.f;
        const int row = (row0 + r < N) ? row0 + r : N - 1;
        wp[r] = W + (u64)row * (u64)K16;
    }
    for (int k = t; k < K16; k += BLOCK) {
        const u32x4 xa = x[2 * k];
        const u32x4 xb = x[2 * k + 1];
#pragma unroll
        for (int r = 0; r < ROWS; ++r) acc[r] = dot16_i8(ld_nt(wp[r] + k), xa, xb, acc[r]);
    }
#pragma unroll
    for (int r = 0; r < ROWS; ++r) {
        const float s = warp_sum(acc[r]);
        if (lane == 0) partial[warp][r] = s;
    }
    __builtin_amdgcn_fence(__ATOMIC_RELEASE, "workgroup");
    __builtin_amdgcn_s_barrier();
    __builtin_amdgcn_fence(__ATOMIC_ACQUIRE, "workgroup");
    if (t < ROWS && row0 + t < N) {
        float v = 0.f;
#pragma unroll
        for (int w = 0; w < WAVES; ++w) v += partial[w][t];
        y[row0 + t] = f32_to_bf16(v * scale[row0 + t]);
    }
}

#define ARGS_I8 const u32x4* __restrict__ W, const float* __restrict__ scale, const u32x4* __restrict__ x, \
                u16* __restrict__ y, int N, int K16

KERNEL void gemv_i8_r1(ARGS_I8) { gemv_i8_impl<1>(W, scale, x, y, N, K16); }
KERNEL KERNEL_OCC void gemv_i8_r2(ARGS_I8) { gemv_i8_impl<2>(W, scale, x, y, N, K16); }
KERNEL KERNEL_OCC void gemv_i8_r4(ARGS_I8) { gemv_i8_impl<4>(W, scale, x, y, N, K16); }
KERNEL void gemv_i8_sk2(ARGS_I8) {
    SHARED float partial[WAVES][2];
    gemv_i8_splitk_impl<2>(W, scale, x, y, N, K16, partial);
}
KERNEL void gemv_i8_sk4(ARGS_I8) {
    SHARED float partial[WAVES][4];
    gemv_i8_splitk_impl<4>(W, scale, x, y, N, K16, partial);
}

// ---------------------------------------------------------------------------
// FP8 (OCP E4M3fn) weight-only GEMV: y[n] = scale[n] * sum_k Wq[n, k] * x[k]
//   Wq: float8_e4m3fn stored as uint8 [N, K] row-major, per-row scale (fp32), x: bf16 [K].
// On RDNA4 (gfx1200/gfx1201) unpacks 2 bytes per instruction via v_cvt_pk_f32_fp8.
// On earlier RDNA3 arches falls back to an exact OCP E4M3fn IEEE decoder.

#if !defined(__gfx1200__) && !defined(__gfx1201__)
DEVICE float decode_fp8_e4m3fn_sw(u32 b) {
    const u32 sign = (b >> 7) & 1u;
    const u32 exp = (b >> 3) & 0xfu;
    const u32 mant = b & 0x7u;
    u32 bits;
    if (exp == 0u) {
        if (mant == 0u) {
            bits = sign << 31;
        } else {
            // Subnormal: mant * 2^-9; normalize into fp32 without libm.
            int shift = -9;
            u32 m = mant;
            while ((m & 0x8u) == 0u) {
                m <<= 1;
                --shift;
            }
            const u32 fexp = (u32)(shift + 3 + 127);
            const u32 fmant = (m & 0x7u) << 20;
            bits = (sign << 31) | (fexp << 23) | fmant;
        }
    } else if (exp == 15u && mant == 7u) {
        bits = 0x7fc00000u;  // canonical quiet NaN
    } else {
        const u32 fexp = (exp - 7u) + 127u;
        const u32 fmant = mant << 20;
        bits = (sign << 31) | (fexp << 23) | fmant;
    }
    return as_f(bits);
}
#endif

DEVICE void unpack4_fp8_e4m3(u32 packed, float& f0, float& f1, float& f2, float& f3) {
#if defined(__gfx1200__) || defined(__gfx1201__)
    const f32x2 lo = __builtin_amdgcn_cvt_pk_f32_fp8(packed, false);
    const f32x2 hi = __builtin_amdgcn_cvt_pk_f32_fp8(packed, true);
    f0 = lo.x;
    f1 = lo.y;
    f2 = hi.x;
    f3 = hi.y;
#else
    f0 = decode_fp8_e4m3fn_sw(packed & 0xffu);
    f1 = decode_fp8_e4m3fn_sw((packed >> 8) & 0xffu);
    f2 = decode_fp8_e4m3fn_sw((packed >> 16) & 0xffu);
    f3 = decode_fp8_e4m3fn_sw((packed >> 24) & 0xffu);
#endif
}

DEVICE float dot16_fp8(u32x4 w, u32x4 xa, u32x4 xb, float acc) {
    const u32 ws[4] = {w.x, w.y, w.z, w.w};
    const u32 xs[8] = {xa.x, xa.y, xa.z, xa.w, xb.x, xb.y, xb.z, xb.w};
#pragma unroll
    for (int i = 0; i < 4; ++i) {
        float w0, w1, w2, w3;
        unpack4_fp8_e4m3(ws[i], w0, w1, w2, w3);
        acc = __builtin_fmaf(w0, lo_bf16(xs[2 * i]), acc);
        acc = __builtin_fmaf(w1, hi_bf16(xs[2 * i]), acc);
        acc = __builtin_fmaf(w2, lo_bf16(xs[2 * i + 1]), acc);
        acc = __builtin_fmaf(w3, hi_bf16(xs[2 * i + 1]), acc);
    }
    return acc;
}

template <int ROWS>
DEVICE void gemv_fp8_impl(const u32x4* __restrict__ W, const float* __restrict__ scale,
                          const u32x4* __restrict__ x, u16* __restrict__ y, int N, int K16) {
    const int lane = (int)(tid() & (WARP - 1));
    const int warp = (int)(tid() / WARP);
    const int row0 = ((int)bid() * WAVES + warp) * ROWS;
    if (row0 >= N) return;
    float acc[ROWS];
    const u32x4* wp[ROWS];
#pragma unroll
    for (int r = 0; r < ROWS; ++r) {
        acc[r] = 0.f;
        const int row = (row0 + r < N) ? row0 + r : N - 1;
        wp[r] = W + (u64)row * (u64)K16;
    }
    int k = lane;
    if constexpr (ROWS <= 2) {
        for (; k + WARP < K16; k += 2 * WARP) {  // 2x unroll keeps 2-4 128-bit weight loads in flight
            u32x4 wa[ROWS], wb[ROWS];
#pragma unroll
            for (int r = 0; r < ROWS; ++r) {
                wa[r] = ld_nt(wp[r] + k);
                wb[r] = ld_nt(wp[r] + k + WARP);
            }
            {
                const u32x4 xa0 = x[2 * k];
                const u32x4 xa1 = x[2 * k + 1];
#pragma unroll
                for (int r = 0; r < ROWS; ++r) acc[r] = dot16_fp8(wa[r], xa0, xa1, acc[r]);
            }
            {
                const u32x4 xb0 = x[2 * (k + WARP)];
                const u32x4 xb1 = x[2 * (k + WARP) + 1];
#pragma unroll
                for (int r = 0; r < ROWS; ++r) acc[r] = dot16_fp8(wb[r], xb0, xb1, acc[r]);
            }
        }
    }
    for (; k < K16; k += WARP) {
        u32x4 w[ROWS];
#pragma unroll
        for (int r = 0; r < ROWS; ++r) w[r] = ld_nt(wp[r] + k);
        const u32x4 xa = x[2 * k];
        const u32x4 xb = x[2 * k + 1];
#pragma unroll
        for (int r = 0; r < ROWS; ++r) acc[r] = dot16_fp8(w[r], xa, xb, acc[r]);
    }
#pragma unroll
    for (int r = 0; r < ROWS; ++r) acc[r] = warp_sum(acc[r]);
    if (lane < ROWS && row0 + lane < N) {
        float v = acc[0];
#pragma unroll
        for (int r = 1; r < ROWS; ++r) v = (lane == r) ? acc[r] : v;
        y[row0 + lane] = f32_to_bf16(v * scale[row0 + lane]);
    }
}

template <int ROWS>
DEVICE void gemv_fp8_splitk_impl(const u32x4* __restrict__ W, const float* __restrict__ scale,
                                 const u32x4* __restrict__ x, u16* __restrict__ y, int N, int K16,
                                 float (*partial)[ROWS]) {
    const int t = (int)tid();
    const int lane = t & (WARP - 1);
    const int warp = t / WARP;
    const int row0 = (int)bid() * ROWS;
    float acc[ROWS];
    const u32x4* wp[ROWS];
#pragma unroll
    for (int r = 0; r < ROWS; ++r) {
        acc[r] = 0.f;
        const int row = (row0 + r < N) ? row0 + r : N - 1;
        wp[r] = W + (u64)row * (u64)K16;
    }
    for (int k = t; k < K16; k += BLOCK) {
        const u32x4 xa = x[2 * k];
        const u32x4 xb = x[2 * k + 1];
#pragma unroll
        for (int r = 0; r < ROWS; ++r) acc[r] = dot16_fp8(ld_nt(wp[r] + k), xa, xb, acc[r]);
    }
#pragma unroll
    for (int r = 0; r < ROWS; ++r) {
        const float s = warp_sum(acc[r]);
        if (lane == 0) partial[warp][r] = s;
    }
    __builtin_amdgcn_fence(__ATOMIC_RELEASE, "workgroup");
    __builtin_amdgcn_s_barrier();
    __builtin_amdgcn_fence(__ATOMIC_ACQUIRE, "workgroup");
    if (t < ROWS && row0 + t < N) {
        float v = 0.f;
#pragma unroll
        for (int w = 0; w < WAVES; ++w) v += partial[w][t];
        y[row0 + t] = f32_to_bf16(v * scale[row0 + t]);
    }
}

KERNEL void gemv_fp8_r1(ARGS_I8) { gemv_fp8_impl<1>(W, scale, x, y, N, K16); }
KERNEL KERNEL_OCC void gemv_fp8_r2(ARGS_I8) { gemv_fp8_impl<2>(W, scale, x, y, N, K16); }
KERNEL KERNEL_OCC void gemv_fp8_r4(ARGS_I8) { gemv_fp8_impl<4>(W, scale, x, y, N, K16); }
KERNEL void gemv_fp8_sk2(ARGS_I8) {
    SHARED float partial[WAVES][2];
    gemv_fp8_splitk_impl<2>(W, scale, x, y, N, K16, partial);
}
KERNEL void gemv_fp8_sk4(ARGS_I8) {
    SHARED float partial[WAVES][4];
    gemv_fp8_splitk_impl<4>(W, scale, x, y, N, K16, partial);
}
