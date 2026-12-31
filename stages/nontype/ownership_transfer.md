## Ownership transfer

A binding has incompatible roles across calls, branches or successive
assignments. Trace the reported argument, result or reused local from
its origin to the operation that transfers or releases it. Determine who
keeps the object after success, rejection, retry and failure.

Give each path a consistent ownership contract. For example, this helper
sometimes retains the incoming key and sometimes copies it.

```c
void save(struct Slot *s, char *key, int take) {
    s->key = take ? key : strdup(key);
}
```

Separate the entry points and route callers by the original decision.

```c
void save_owned(struct Slot *s, char *key) { s->key = key; }
void save_copy(struct Slot *s, const char *key) {
    save_owned(s, strdup(key));
}
```

This example assumes an empty slot and successful copying. Preserve any
lookup before copying, failure handling and disposal of replaced values.
For mixed results, separate borrowing from operations that produce or
detach an owned result. When a local changes roles, use distinct variables
for the borrowed value and the owned replacement. Avoid redundant copies
or changing object identity when a caller already transfers ownership.

When a caller compares a result with its input to decide what to free,
separate the borrowed match from the decision to retain a new entry.
Make cleanup on duplicates and failures explicit. A status code can
express that decision, but an erased payload still needs a clear owner.

Keep lookups and iteration borrowed while the collection holds the
value. If a caller needs ownership, detach the value from its original
slot before transferring it. Otherwise let the owner perform cleanup.
Preserve any other lookups made during iteration.
