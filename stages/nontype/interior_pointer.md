## Persistent interior pointers

Look for a base pointer and another pointer that denotes a position or range
within the same storage. The base can be fixed or growable. The view may
initially equal the base, advance independently, point one past the end,
or be rebuilt after storage moves. Trace initializers, copies, resets,
pointer differences, dereferences, and cleanup across functions and files.
Establish which allocation each position belongs to and what must survive
each change. A temporary pointer used for a single access usually needs no edit.

Store a position or range relative to its base and borrow or compute the
view at each use. Use element indices for element offsets and byte offsets
for byte arithmetic. Preserve absence separately if null and position zero
differ. Check backwards movement, compaction, swaps, terminators, logical
length and capacity wherever relevant. An offset survives relocation of a
preserved prefix. Removing bytes from the front may require adjusting it.

When several functions use the same portion of storage, consider a small
accessor that borrows that portion for each use. Prefer a bounded slice
when its initialized extent and borrow are clear. This keeps the bounds
in one place and avoids rebuilding the same raw pointer at every call.
Use a mutable view only for writes and end the borrow before resizing.

For example, a read cursor may be saved and rebuilt across growth.
The following excerpts assume successful allocation and a valid read.

```rust
struct Reader { data: *mut u8, next: *mut u8 }
unsafe fn grow(r: &mut Reader, n: usize) {
    let i = r.next.offset_from(r.data);
    r.data = realloc(r.data as *mut core::ffi::c_void, n) as *mut u8;
    r.next = r.data.offset(i);
}
unsafe fn read(r: &mut Reader) -> u8 {
    let byte = *r.next;
    r.next = r.next.offset(1);
    byte
}
```

Initialize the position to zero when the original cursor starts at the base.

```rust
struct Reader { data: *mut u8, next: usize }
unsafe fn grow(r: &mut Reader, n: usize) {
    r.data = realloc(r.data as *mut core::ffi::c_void, n) as *mut u8;
}
unsafe fn read(r: &mut Reader) -> u8 {
    let byte = *r.data.offset(r.next as isize);
    r.next += 1;
    byte
}
```

Adapt the representation to the actual program. Prefer to retain the raw
base, allocation, reallocation and free operations. A later compiler pass
can convert them. Introduce a collection when it recovers a real abstraction
such as an append sequence.
