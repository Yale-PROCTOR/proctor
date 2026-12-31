## Shared nodes, cycles and chain endpoints

The findings identify multiple retained paths to a mutable node, a cycle
of stored links or independently advanced endpoints of one chain. Evidence
can include writes to the same record type elsewhere. Check which nodes
actually share identity and which links own them.

A retained field address can also conflict with transferring its enclosing
object, even for a read-only field. Trace both the stored address and the
owner through insertion and cleanup. Store the value inline only if its
identity and updates through other aliases are unobservable. Otherwise
keep one owner and look up the field by a stable index when needed.

Prefer one owner for the nodes and stable indices for links, roots and
secondary indexes. For example, two links can refer to the same child.

```c
a->next = child;
b->next = child;
++a->next->value;
```

With a pool of nodes, each link is a slot number. Both paths still
observe the same update.

```c
nodes[a].next = child;
nodes[b].next = child;
++nodes[nodes[a].next].value;
```

Reserve an absent index where null was meaningful. Preserve identity,
iteration order and reachability. Keep live indices stable across growth
and reuse a slot only after its previous lifetime ends. Keep collection
and reclamation behavior, including unreachable cycles. For a queue,
head and tail positions in owned storage may suffice.
Avoid duplicating shared nodes or retaining pointers across movement of
the storage.

For a private secondary index, keep even large, shared objects in the
primary collection. Store the key and stable position directly in each
index slot, e.g. `struct Entry { int key; size_t pos; };`. Look up the
live object at that position so all callers observe the same updates.
Prefer specializing the index and its callbacks over allocating a wrapper
per entry just to fit a `void *` API. Small values can also go inline
when their identity and updates through aliases are unobservable.
Preserve lookup complexity, observable iteration order, duplicate handling,
removal, key reuse, cleanup effects and error behavior.
