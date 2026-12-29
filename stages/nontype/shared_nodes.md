## Shared nodes, cycles and chain endpoints

The findings identify multiple retained paths to a mutable node, a cycle
of stored links or independently advanced endpoints of one chain. Evidence
can include writes to the same record type elsewhere. Check which nodes
actually share identity and which links own them.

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
head and tail positions in owned storage may suffice. For secondary
lookups, store positions in the primary collection. Avoid duplicating
shared nodes or retaining pointers across movement of the storage.
