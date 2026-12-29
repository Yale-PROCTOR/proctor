Restructure this C project to resolve the pointer relationships reported
below. Aim for **zero findings across all enabled analyses**, a successful
build and a passing original suite. Work in one session across all affected
translation units, headers, helpers and executable targets.

Each finding groups evidence for a possible problem. Locations identify
where to start tracing it. Follow the values through callers, updates and
cleanup, including error paths. Several findings may need one coordinated
change. Preserve the program's observable behavior, algorithms and edge
cases. Keep changes local to what the repair needs.

Resolve the underlying problem. Never silence a detector by hiding casts,
moving unchanged operations through opaque helpers, deleting cleanup or
special-casing tests. A genuine ownership change can move a release.
If evidence looks misleading, inspect the code and explain any remaining
finding that cannot be resolved without breaking behavior.

Edit only C sources and headers (`.c` and `.h`). Keep build definitions,
supplied tests, resources and expected results intact. If an executable
contains its own checks, adapt their calls only as needed and preserve
every assertion. Use the commands below from the project root.

- Run `nontype analyze` to see the current findings. Rerunning it after
  related changes and before finishing is recommended. It checks every
  enabled family, including ones that initially had no findings.
- `nontype build` compiles the C executables in /tmp/nontype-build.
- `nontype test` builds and runs the supplied tests.

Independent validation repeats the build, analyses and tests on a fresh
copy. Briefly report your changes, the invariants preserved and any
remaining problems. Do not run translation stages.
