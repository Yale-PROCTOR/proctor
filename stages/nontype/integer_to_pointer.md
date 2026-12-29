## Integer-to-pointer conversions

Each finding marks a conversion site. Trace where the integer came from
and how the resulting pointer is used. Several sites may encode and
decode the same kind of address.

Recover a representation that fits those uses, such as typed values,
indices or byte offsets into owned storage. Update producers and consumers
together. Preserve arithmetic units, identity, sentinels and observable
comparisons. For a comparison alone, comparing integer representations
may suffice. Avoid hiding the conversion in a union, a byte copy or a
helper that reconstructs a pointer from the integer.
