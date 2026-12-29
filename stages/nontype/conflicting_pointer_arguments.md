## Conflicting pointer arguments

The evidence groups argument positions at one call and describes how the
callee accesses them. Check all callers and the order of reads and writes.

**Overlapping storage.** When two parameters always refer to the same
object, merge their roles into one mutable parameter. For example, change
`combine(&x, &y, &x)` to `combine_in_place(&x, &y)` and update the helper
so later reads still observe earlier writes. Keep a separate path for
callers with independent arguments. For partial overlap, consider a
common base and offsets.

If the callee only needs the input's initial value, copy that value just
before the call and keep writes on the original destination. For example,
replace `step(&state, &state)` inside a retry loop with the following.

```c
struct State input = state;
step(&input, &state);
```

**Borrow into a mutable owner.** A call like `run(ctx, ctx->text)` may
replace or free the text while using it, including through callbacks.
The reported release or resize shows where this can happen. Check whether
it can affect this call. If the original contents must survive, snapshot
the needed data before the call and release the copy after its last use,
including on failure. Copying a pointer or a record containing that
pointer still shares its storage. If updates must remain visible, pass
the owner and a stable position or key and look up the data when needed.
