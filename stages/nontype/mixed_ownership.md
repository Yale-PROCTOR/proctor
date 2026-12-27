## Mixed ownership and conditional transfer

Find locals, fields, parameters and results where a non-null pointer is
borrowed on one path and owned or consumed on another.
Look for comparisons with fixed storage before a free, conditional copies,
and functions that sometimes return an existing object. Trace each source
through the shared use to cleanup. Check all callers, including callbacks.
Who still holds the object after success, failure or retry? A flag, an
optional output or the calling context may select the ownership rule.
Even a newly allocated object can be borrowed if another owner keeps it.

### Fixed or allocated storage

Keep the owner separate from the view used by the common operation.
Here `process` uses exactly `n` bytes during the call. Both examples
assume successful allocations and valid lengths.

```rust
unsafe fn run(n: usize) {
    let mut local = [0u8; 64];
    let p = if n <= local.len() {
        local.as_mut_ptr()
    } else {
        calloc(n, 1).cast()
    };
    process(p, n);
    if p != local.as_mut_ptr() { free(p.cast()); }
}
```

```rust
fn run(n: usize) {
    let mut local = [0u8; 64];
    let mut heap;
    let bytes = if n <= local.len() {
        &mut local[..n]
    } else {
        heap = vec![0u8; n];
        &mut heap[..]
    };
    process(bytes);
}
```

For persistent storage, keep the owner alive across uses. Reborrow after
growth or replacement. Preserve any results that must coexist.

### Borrow or take ownership

A helper may take an allocation from one caller and copy another caller's
bytes. Both paths give its consumer an owned result.

```rust
unsafe fn retain(p: *mut u8, n: usize, take: bool) -> *mut u8 {
    if take { return p; }
    let copy = malloc(n).cast::<u8>();
    copy.copy_from_nonoverlapping(p, n);
    copy
}
```

Split the paths at the callers or make the choice explicit.

```rust
enum Input<'a> { Borrowed(&'a [u8]), Owned(Box<[u8]>) }

fn retain(input: Input<'_>) -> Box<[u8]> {
    match input {
        Input::Borrowed(bytes) => bytes.into(),
        Input::Owned(bytes) => bytes,
    }
}
```

Update producers and callers together. Move the original owner on transfer
and keep it with the caller on a borrow. If transfer depends on success,
preserve who owns the value on failure. For a result that can be fresh or
still held elsewhere, check what the consumer keeps or frees. Copy only
when value semantics suffice. Preserve observable identity, mutation through
aliases and the point at which a copy becomes necessary.

Nullability, ordinary moves, reallocation, a conditional free or a cursor
into one owner's storage alone are insufficient evidence. Leave ordinary
pointer conversions to Crat. OS handles and recovery of erased payload
types are outside this family.
