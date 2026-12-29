## Heterogeneous allocations

One allocation contains several logical regions, possibly with hidden
metadata before the pointer returned to callers. The regions and allocation
sites describe related layouts. Trace how each region is reached, measured,
copied, resized and released. Different calls to an allocator wrapper may
have independent layouts.

Follow links and lengths stored at fixed word indices, even when a different
helper locates the payload. Separate that internal bookkeeping from the
bytes a consumer observes.

Move hidden metadata into named fields. Give independent arrays separate,
uniformly typed allocations. For example, given a header followed by samples,
a constructor might contain the following code.

```c
struct Batch *p = malloc(sizeof *p + n * sizeof(double));
p->count = n;
double *values = (double *)(p + 1);
```

Add a `double *values` field to the header and change the constructor.

```c
struct Batch *p = malloc(sizeof *p);
p->count = n;
p->values = malloc(n * sizeof *p->values);
```

These fragments assume successful allocation. Preserve the actual failure
handling, including partial construction. Update accesses, clones and
destructors. Free each owned region once. Keep logical lengths, capacity,
terminators, initialization and growth rules. If an external format or
overlapping writes require a specific byte layout, preserve that behavior
with explicit ranges or conversion at the boundary.
