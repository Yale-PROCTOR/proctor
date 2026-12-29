Restructure this C project to resolve the findings below.
Aim for **zero findings across all enabled analyses**, a successful
build and a passing original suite. Work in one session across all affected
translation units, headers, helpers and executable targets.

Each finding groups evidence for a possible problem. Locations identify
where to start tracing it. Follow the data and control flow through callers,
updates and cleanup, including error paths. Several findings may need
one coordinated change. Preserve the program's observable behavior,
algorithms and edge cases. Keep changes local to what the repair needs.

Resolve the underlying problem. Never silence a detector by hiding casts,
moving unchanged operations through opaque helpers, deleting cleanup or
special-casing tests. A genuine ownership change can move a release.
Keep cleanup calls explicit. Implicit calls from compiler-specific
`cleanup` attributes can disappear during translation.
If evidence looks misleading, check it against the code before editing.

Edit only C sources and headers (`.c` and `.h`). Keep build definitions,
supplied tests, resources and expected results intact. If an executable
contains its own checks, adapt their calls only as needed and preserve
every assertion. You may use basic command-line utilities to inspect
and edit files. For validation, use only the following commands from
the project root.

- Run `nontype analyze` to see the current findings. Rerunning it after
  related changes and before finishing is recommended. It checks every
  enabled family, including ones that initially had no findings.
- `nontype build` compiles the C executables in /tmp/nontype-build.
- `nontype test` builds and runs the supplied tests.

Do not run debuggers or sanitizers, invoke compilers directly, create
custom test harnesses or run translation stages.

Independent validation repeats the build, analyses and tests on a fresh
copy.
