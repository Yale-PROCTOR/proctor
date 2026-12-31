## Conflicting pointer arguments

The evidence identifies overlapping arguments or a borrow into an owner.
Check all callers and the order of reads and writes.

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

**Borrow used after a call.** A local pointer can remain live across
`run(ctx)` even when the call takes only the owner. Check the later use,
including a return or restoration of a saved link. A callback can replace
or change the entry while the call runs. When the caller needs the current
value, save a stable key or index before the call and look up the same
entry again afterward. Preserve its original scope even if the active
scope changes. Copying a watched value before running its callback can
return stale data. Check that any saved index survives insertions, moves
and deletions, and handle missing entries according to the original behavior.
