## Heterogeneous allocations

Look for one allocation that the program manually divides into distinct
logical regions. Clues include a size computed from a header and trailing
arrays, typed pointers derived at successive offsets, metadata read before
the pointer callers receive, or pointers rebuilt after a copy or resize.
The regions can have the same element type. A cursor moving through one
ordinary array is insufficient evidence.

Trace the allocation from construction through access, copying, resizing
and cleanup. Identify the owner, the extent and units of each region, and
which parts can change independently. Check whether callers observe the
layout through overlapping writes, address differences, whole-block I/O
or an external interface. Keep shared storage and explicit ranges where
the layout matters.

Otherwise recover a record with named fields. Move hidden metadata into
the record and give independent arrays their own storage. Update callers
that previously passed a pointer into the block. Preserve observable tags,
logical lengths, writable capacity, terminators and growth rules.

For example, a zeroed allocation holds a count, then that many readings
and one flag byte per reading. Callers receive the first reading's address.
Assume the memory is aligned, the size fits and allocation succeeds.

```rust
unsafe fn create(n: usize) -> *mut u32 {
    let size = size_of::<usize>() + n * (size_of::<u32>() + 1);
    let base = calloc(1, size).cast::<usize>();
    *base = n;
    base.add(1).cast()
}
unsafe fn flags(p: *mut u32) -> *mut u8 {
    let n = *p.cast::<usize>().sub(1);
    p.add(n).cast()
}
```

If both arrays always have the same length and copies are independent,
the count can come from `readings.len()`. A write through `*flags(p).add(i)`
becomes a write to `batch.flags[i]`.

```rust
#[derive(Clone)]
struct Batch {
    readings: Vec<u32>,
    flags: Vec<u8>,
}
fn create(n: usize) -> Batch {
    Batch { readings: vec![0; n], flags: vec![0; n] }
}
```

Match the original copying and sharing behavior. A bytewise copy followed
by pointer fixups may become a deep clone. Keep aliases to shared data
attached to the same owner. Never free an interior pointer or byte-copy
owning Rust fields. Ensure each owned region is released exactly once.

Leave ordinary allocation, reallocation and free operations for Crat when
they manage a single region after the split. For example, after extracting
a hidden header, its resizable payload can remain a raw pointer field.
Use owned collections where they express the recovered ownership or copying.
