## Interior pointers and local cursors

A `stored_interior` finding connects saved positions to their backing
storage. A `local_cursor` finding identifies overlapping uses of a base
and a cursor, often around a write. Follow all positions in the group,
including copies that survive resizing or a change of the active buffer.

Keep one base pointer for the storage. Represent saved positions with
indices or offsets and derive short-lived views at the point of use.
For example, a reader stores its next position inside an owned buffer.

```c
struct Reader { unsigned char *data, *next; };
r->next = r->data;
*r->next++ = byte;
```

The initial position and advance can use a byte index.

```c
struct Reader { unsigned char *data; size_t next; };
r->next = 0;
r->data[r->next++] = byte;
```

For local cursors, replace a position like `p = data + k` with an index
initialized to `k`, or shorten the lifetime of the conflicting access.

Follow registration helpers and aggregate initializers into pointer
tables, record fields and linked lists. If a lookup can reach a buffer
that is still in direct use, keep one path to its storage. For example,
pass the buffer separately to the lookup for the duration of each
operation and keep only its range or ID in the registry. Alternatively,
use the registry entry for all accesses. Preserve address arithmetic,
lookup order and bounds. Writes must remain visible through every path.

Use the original units and preserve backward movement, one-past positions,
missing positions and sentinels. Keep offsets valid through compaction,
reallocation, copying and resets. Preserve the order of overlapping reads
and writes. Leave ordinary single-region allocations and resizes in C.
