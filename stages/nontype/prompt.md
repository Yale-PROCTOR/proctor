Recover the abstractions described below in this Rust project translated
from C. In one session, check every requested family across all modules
and binaries. Apply all relevant transformations together, including any
changes to callers and helpers. If one family has no targets, continue
with the others. Preserve observable behavior, including edge cases.

{sections}
## Validation and report

Edit the Rust implementation and necessary Cargo files in the working
project. Use original C sources only for reference. Keep the supplied
tests, harness, expected outputs and project metadata intact. Never bypass
checks or change behavior to match a particular test input. Avoid unrelated
cleanup. Later compiler passes handle ordinary pointer and library calls.

Do not use `NonNull` or `MaybeUninit`. Prefer ordinary ownership,
initialized storage and `Option` where appropriate.

Use `cargo check` or `bash .scripts/run_tests.sh --json` when helpful.
The stage will independently build the project, check for restricted
types and run the full supplied suite. Do not run the subsequent
translation stages.

Briefly report what you found for each family, the invariants you kept
and any unresolved cases. Only if **none** of the requested families has an
applicable target, leave the project unchanged and begin your final answer
with NO_TARGET. If a target exists but you cannot complete the edit, report
the obstacle instead.
