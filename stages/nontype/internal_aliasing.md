## Internal aliasing

Look for positions and links the program retains for later use.
A pointer in a field, an array or a local may stay live while another
path mutates, moves or reclaims the storage. Trace where each path is
created, saved and used. Which updates must other paths observe? Does
the pointer remember a position in a buffer or the identity of an object?

Prefer one owner with offsets, indices or stable handles. Borrow the
target briefly at each use. Casting an address to an integer leaves the
aliasing problem intact. Conflicts confined to how a call or loop
accesses the data belong to the conflicting accesses family. Leave
ordinary borrows and uniquely owned trees without shared links to Crat.

Use reference counting (including `Rc` or manual counts) or runtime
borrow checks (`RefCell`) only when unavoidable. If you need either,
explain why indices and short borrows cannot preserve the behavior.
Avoid strong reference cycles. Use `Weak` for non-owning links when
reference counting is necessary.

### Interior pointers

Look for a base pointer and another pointer that denotes a position or range
within the same storage. The base can be fixed or growable. The view may
initially equal the base, advance independently, point one past the end,
or be rebuilt after storage moves. Trace initializers, copies, resets,
pointer differences, dereferences and cleanup across functions and files.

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

Keep the raw base and ordinary allocation, reallocation and free operations
for Crat where possible. Introduce a collection when it recovers a real
abstraction such as an append sequence.

### Shared nodes and cycles

Look for nodes reached through several links, roots or lookup tables.
Separate ownership from connectivity. Find the structure that controls
the nodes' lifetime or give it storage for the nodes. Convert all links,
saved roots and callers together. Keep one copy of each shared object.

For example, two separately allocated nodes form a cycle. Traversal can
start at either node and revisiting a node updates the same counter.

```rust
struct Node { next: *mut Node, visits: usize }
unsafe fn link(a: *mut Node, b: *mut Node) {
    (*a).next = b;
    (*b).next = a;
}
unsafe fn walk(p: *mut Node, steps: usize) {
    if steps == 0 { return; }
    (*p).visits += 1;
    walk((*p).next, steps - 1);
}
```

The caller can own a `Vec<Node>` and store indices for both starting
points. Copy the next index before recursion so the node borrow ends.

```rust
struct Node { next: usize, visits: usize }
fn link(nodes: &mut [Node], a: usize, b: usize) {
    nodes[a].next = b;
    nodes[b].next = a;
}
fn walk(nodes: &mut [Node], i: usize, steps: usize) {
    if steps == 0 { return; }
    let node = &mut nodes[i];
    node.visits += 1;
    let next = node.next;
    walk(nodes, next, steps - 1);
}
```

Preserve allocation and reclamation order, including which roots are
live during a call. Keep handles valid when storage grows or nodes are
reordered or deleted. For example, `Vec<Option<Node>>` can leave a vacant
slot without shifting live nodes. Reuse a slot only when stale handles
cannot reach its new occupant. Preserve null links separately.
