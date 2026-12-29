## Fork-based process creation

Each finding marks a call to `fork` or `vfork`. Trace both continuations
through helpers. When both processes reach the same write after a
successful `fork`, it runs twice. Preserve the number and order of
observable effects, even when a repeated effect looks accidental.
Identify what the child runs, what it inherits and how the parent
communicates with it and observes its termination.

For a child that runs another program, prefer `posix_spawn` for an
explicit path or `posix_spawnp` for a PATH search. For example, when
the child immediately calls `execvp(argv[0], argv)` with the inherited
environment, the parent can launch it with

```c
#include <spawn.h>
#include <stddef.h>
extern char **environ;
pid_t pid;
int rc = posix_spawnp(&pid, argv[0], NULL, NULL, argv, environ);
```

Check whether the original exec API has additional behavior. On Linux,
`execvp` can run an executable text file without a shebang through the
shell when execution returns `ENOEXEC`. A direct `posix_spawnp` can return
that error instead. Preserve the fallback for explicit paths and PATH
lookups using the resolved filename and the original trailing arguments.

The return value is an error number on failure. Use the PID only on
success. Preserve launch diagnostics, exit codes and the distinction
between launch failure and a child that exits unsuccessfully.

Use file actions for child redirections and closes, spawn attributes for
signal settings and an explicit environment for child-only changes.
Preserve argument boundaries and `argv[0]`. Keep pipe ownership, EOF,
read and write order, waits, resource accounting and cleanup correct on
all paths. Avoid shell command construction that changes quoting or
execution semantics. If the child does more than prepare for exec,
account for those effects before replacing the process split.
