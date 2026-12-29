## Escaping borrows from mutable global storage

A pointer to storage owned by a global or a function-local static escapes
through a return, an output parameter or a retained pointer. The evidence
identifies the owner, a possible mutation and one or more escape sites.
Trace each result to its last use. Check whether callers need a snapshot,
reuse the storage or expect to see later updates through the same pointer.

For scratch space, let the caller provide the storage. For example, if
`fill` fully initializes a record on success, this helper shares one slot.

```c
struct Row *next_row(void) {
    static struct Row row;
    return fill(&row) ? &row : NULL;
}
```

Move the slot to the caller and preserve the failure check.

```c
int next_row(struct Row *out) { return fill(out); }

struct Row row;
if (next_row(&row)) consume(&row);
```

Use separate slots for independent results that must coexist. A small
snapshot can also be returned by value. If shared identity or persistence
matters, pass the owning state through the call chain and access it briefly
when needed. Preserve initialization, capacity, reuse and cleanup. Avoid
unnecessary allocations. Never return a pointer to a local temporary.
