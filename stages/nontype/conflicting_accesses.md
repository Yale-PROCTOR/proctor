## Conflicting accesses

Find calls and local operations where converting pointers to references
would keep a mutable borrow live while another borrow covers some of
the same storage. Check repeated arguments, a whole object used alongside
one field, and loops that read and write through different views of a
buffer. Trace the actual ranges and the order of reads and writes.
A common base alone does not establish a conflict.

After any changes to ownership or stored links, address remaining
conflicts where the accesses occur. Leave ordinary pointer conversions
and temporary borrows that already work to Crat.

### A read needs the updated value

Check all callers, including indirect calls. If two parameters always
refer to the same object through compatible types, merge them and
update the callers together.

```rust
unsafe fn update(out: *mut i32, input: *const i32) {
    *out += 1;
    *out += *input;
}
unsafe fn step(p: *mut i32) { update(p, p); }
```

Starting at 3, the second statement reads 4 through both pointers.
Copying the input before the call would give 7 instead of 8.

```rust
unsafe fn update(out: *mut i32) {
    *out += 1;
    *out += *out;
}
unsafe fn step(p: *mut i32) { update(p); }
```

For local conflicts, end a borrow after its last use and borrow again
when the next read needs the current contents. For disjoint regions,
borrow separate fields or use `split_at_mut` at a known boundary.

### A read needs the previous value

Here `shift` reads the source once before overwriting the first element.
It never saves or compares the source pointer.

```rust
unsafe fn shift(pair: *mut [u8; 2], src: *const u8) {
    let next = *src;
    (*pair)[0] = (*pair)[1];
    (*pair)[1] = next;
}
unsafe fn rotate(pair: *mut [u8; 2]) {
    shift(pair, &raw const (*pair)[0]);
}
```

Copy just the byte that `shift` would read. No intervening write can
change it here. Keep `shift` unchanged and give it a source outside
the destination.

```rust
unsafe fn rotate(pair: *mut [u8; 2]) {
    let first = (*pair)[0];
    shift(pair, &first);
}
```

Preserve which writes each read observes, including across iterations
and callbacks. If aliasing differs across calls, keep the distinct-input
case and specialize the overlapping case when needed. Preserve argument
side effects. Use runtime borrow checks only when unavoidable and explain
why simpler access patterns cannot preserve the behavior.
