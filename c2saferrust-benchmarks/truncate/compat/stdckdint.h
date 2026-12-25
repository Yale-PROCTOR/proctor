#pragma once
#include_next <stdckdint.h>

#ifdef C2RUST
// Use builtins with matching operand types so C2Rust can translate the
// overflow checks without expanding gnulib's generic fallback.
#undef ckd_mul
#undef ckd_add
#define ckd_mul(r, a, b) __builtin_mul_overflow((a), (__typeof__(*(r)))(b), (r))
#define ckd_add(r, a, b) __builtin_add_overflow((a), (__typeof__(*(r)))(b), (r))
#endif
