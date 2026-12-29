## Incompatible function pointers

Each finding shows a conversion between different function signatures.
Trace the original function, where its address is stored or passed, and
each eventual call. Look for matching conversions that erase and then
restore the same signature.

When all targets have one signature, use it throughout the declarations,
parameters and storage. If callers require a different interface, use
a correctly typed adapter that explicitly converts arguments and results.

When a key or position determines the signature, give each role its own
typed field or registration function. For example, two slots in a
`void (*hooks[2])(void)` array might become

```c
struct Hooks {
    void (*notify)(int);
    int (*lookup)(const char *);
};
```

Update registration and dispatch together. For a runtime choice, keep
an explicit tag and call the matching typed function. Preserve empty
slots, replacement, save and restore, callback arguments and return
values. Avoid routing function addresses through data pointers, integers
or byte copies.
