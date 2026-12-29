## Variadic interfaces

Each finding identifies a project function that accepts `...` or a
`va_list` parameter, including aliases and pointers to lists. Trace the
whole chain from callers through forwarding helpers to each consumer.
Replace these interfaces with typed C parameters and update declarations,
function pointers and call sites together. Direct calls to library
functions such as `printf`, `snprintf` and `open` are allowed.

- For fixed arguments, use ordinary parameters. If flags or an operation
  determine which types are present, split the operations or pass an
  explicit tag and typed values. Check the types after default argument
  promotions.
- For a sequence of one type, use an array with a count or sentinel.
  For example, when the count only bounds the loop, change
  `total(2, x, y)` to `total((const int[]){x, y}, 2)` with parameters
  `const int *values, size_t count`. Keep the array alive for all uses.
- For a formatting wrapper, consider making the library call where the
  arguments are still available and keeping shared work in fixed-arity
  helpers. For a custom format language, keep the parser and supply a
  typed argument sequence. Preserve runtime formats and argument order.
  For mixed types, prefer a struct with separate fields initialized at
  the call site. Keep an explicit tag if the consumer needs one. Avoid
  introducing untagged unions or encoding unrelated types in integer
  or `void *` slots.

Evaluate side effects once, including those of unused arguments. Check
whether copied lists are consumed independently for sizing and writing.
Preserve byte counts, embedded NULs, terminators, truncation, stream
selection, errors and return values.
