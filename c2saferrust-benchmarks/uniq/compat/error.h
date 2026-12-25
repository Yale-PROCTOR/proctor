#pragma once
#ifdef C2RUST
// Translate calls to libc directly. The gnulib wrapper uses compiler builtins.
#define _GL_NO_INLINE_ERROR 1
#endif
#include_next <error.h>
