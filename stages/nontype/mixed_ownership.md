## Mixed storage ownership

The reported bindings can borrow stack or static storage, command-line
arguments or part of an allocation. They can also supply a pointer to a
release or resize. The evidence can describe different paths or different
uses of one variable. The original cleanup may be valid.

Keep an allocation's owner separate from the borrowed pointer used for
common work. For example, with a scratch array and a larger heap fallback,
the same pointer may currently select the buffer and control cleanup.

```c
char *p = n <= sizeof local ? local : malloc(n);
if (!p) return -1;
process(p, n);
if (p != local) free(p);
```

Give the heap pointer its own lifetime. Here `process` only borrows the bytes.

```c
char *heap = NULL;
if (n > sizeof local) {
    heap = malloc(n);
    if (!heap) return -1;
}
process(heap ? heap : local, n);
free(heap);
```

For persistent storage, keep the fixed fallback and the optional owned
allocation separate. Select the active view at use sites. On growth,
preserve existing bytes and update only the owner. Keep all cleanup paths
and the original allocation and fallback policy.

When one table holds both borrowed arguments and owned allocations, keep
the two sets of entries separate. Resolve each lookup against the right set
and release only owned entries. Preserve observable identity, offsets and
updates. A flag or index check can guard cleanup while leaving both roles
in the same pointer field.

Moving an array to the heap still leaves `&items[i]` and `&items[i].value`
as borrows. If each slot takes ownership, give it a separate allocation.
Store values inline when callers never observe the original address or
updates through other aliases. Avoid a second list of owners behind a
collection of pointers. Use stable indices for secondary lookups.
