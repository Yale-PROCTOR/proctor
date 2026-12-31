## Incompatible function pointers

Findings identify conversions between incompatible function signatures
and unions that store pointers to such functions in overlapping fields.
Trace the original function, where its address is stored or passed, and
each eventual call. Look for matching conversions that erase and then
restore the same signature.

When all targets have one signature, use it throughout the declarations,
parameters and storage. If callers require a different interface, use
a correctly typed adapter that explicitly converts arguments and results.

When a key or position determines the signature, give each role its own
typed field and setter. For example, replace `void (*hooks[2])(void)`
or a union of two different callbacks with independent fields and setters.

```c
struct Hooks {
    void (*notify)(int);
    int (*lookup)(const char *);
};
void set_notify(struct Hooks *hooks, void (*notify)(int));
void set_lookup(struct Hooks *hooks, int (*lookup)(const char *));
```

Installing or clearing one callback must leave independent slots unchanged.
Union members share storage, so writing one can make another appear set.
Even when a tagged union is only a temporary registration argument, pass
the callback directly to its typed setter instead.

Update registration and dispatch together. For mutually exclusive
choices, keep the tag and call the matching typed function. Preserve
empty slots, replacement, save and restore, callback arguments and
return values. Avoid routing function addresses through data pointers,
integers or byte copies.
