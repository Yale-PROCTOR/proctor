## Local variadic interfaces

Start with function bodies that take `...`, `VaList` or `VaListImpl`. Trace
all callers, including indirect calls, through forwarding helpers, list
copies, `.arg::<T>()` and library calls that consume a list. A foreign
variadic declaration or a direct call to a foreign function alone is
outside this scope.

Determine what tells each consumer **how many values to read, in which
order, and with which types**. Check against the values supplied by callers
after C argument promotions. Replace the local interface with the simplest
typed Rust interface that expresses the contract.

- Use ordinary parameters for a fixed shape. For a homogeneous sequence
  bounded by a count or sentinel, consider a slice. Preserve early stops,
  limits and distinctions between missing and empty values.
- If flags control the presence of an argument, consider an optional value.
  If an operation selects different types or arities, consider separate
  functions or an enum carrying each operation's arguments. Specialize to
  the operations used only when you can account for all reachable callers.
- A thin formatting wrapper may forward arguments directly at each call
  site. Consider `format_args!` for known formats when Rust formatting
  preserves the output. For runtime formats or C byte semantics, use a
  compatible formatter with typed arguments.
- For a custom format language, retain the parser and supply a typed
  argument sequence. Infer the meaning of directives from the code.

For example, if the count always equals the number of integer arguments
and only bounds the loop, replace `total(2, x, y)` with `total(&[x, y])`.

```rust
unsafe extern "C" fn total(n: usize, mut args: ...) -> i32 {
    let mut sum = 0_i32;
    for _ in 0..n {
        sum = sum.wrapping_add(args.arg::<i32>());
    }
    sum
}
```

```rust
fn total(values: &[i32]) -> i32 {
    let mut sum = 0_i32;
    for &value in values {
        sum = sum.wrapping_add(value);
    }
    sum
}
```

Preserve evaluation and side effects even for unused arguments. Cloned
lists may be read independently to measure and then write. Render once
when equivalent. Check byte lengths, embedded NULs, terminators, resizing,
streams, error paths and return values. Keep foreign signatures and
required external entry points intact.

### Formatting C bytes

When needed, add `proctor-libc = "0.4.0"` and, for the byte casts below,
`bytemuck = "1.24.0"` to the project's Cargo dependencies. The format
and string arguments are signed byte slices. The writer accepts bytes
and can be any `std::io::Write`.

```rust
use proctor_libc::{fprintf, Argument};

let mut out = Vec::new();
let (count, status) = fprintf(
    &mut out,
    bytemuck::cast_slice(b"%04d:%s\0"),
    &[Argument::Int(7), Argument::String(bytemuck::cast_slice(b"ok\0"))],
);
// On success, out == b"0007:ok" and count == 7.
```

The result is `(i32, std::io::Result<()>)`. Handle a count of -1 and
`Err` according to the original error path. No trailing NUL is added.
The `Argument` variants are `Int(i32)`, `UInt(u32)`, `Long(i64)`,
`ULong(u64)`, `Double(f64)`, `LongDouble(f128::f128)`, `String(&[i8])`
and `Pointer(usize)`. Supply star widths and precisions as `Int` arguments
in the order required by the format. Use `Int` for promoted `%c` arguments.
