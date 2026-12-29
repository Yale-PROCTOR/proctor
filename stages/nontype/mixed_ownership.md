## Mixed storage ownership

The reported bindings can refer to stack or static storage and can also
supply a pointer to a release or resize. The evidence can describe different
paths or different uses of one variable. The original cleanup may be valid.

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

Avoid building a separate list of owners while another collection keeps
pointers into those objects. If callers never observe the original address
or updates through other aliases, store the value inline. Otherwise use
one owning collection and stable indices for secondary lookups.
