# Sandbox isolation requirements

Strategy and indicator code is untrusted: it is written by users, run on behalf
of users, and can be edited by anyone with access to the IDE. The backend never
runs it in-process. Each execution starts a short-lived worker
(`app/utils/safe_exec_worker.py`) with `python -I`, an empty environment, a
temporary working directory, a timeout and a memory ceiling, and before any user
code executes that worker installs two kernel boundaries:

| Boundary | Mechanism | What it prevents |
| --- | --- | --- |
| Filesystem | Landlock (`landlock_create_ruleset`, syscalls 444-446) | Reading `/app/.env`, credentials, the application tree, or any host file outside the interpreter's own libraries |
| Capability | seccomp filter + `PR_SET_NO_NEW_PRIVS` | Network sockets, `execve`, `fork`, process control, namespace changes, file mutation |

Both are installed *before* the user module is imported, so a strategy cannot
observe, delay or undo them. If either cannot be installed the run fails; there
is no silent fallback.

## What the kernel must provide

Landlock was merged in Linux 5.13 and requires `CONFIG_SECURITY_LANDLOCK=y`.
Distribution kernels enable it (Ubuntu 22.04+, Debian 12+, Fedora 34+). A
container shares its **host's** kernel, so the check is about the machine
running Docker, not the image.

Known hosts that do **not** provide it:

| Host | Status |
| --- | --- |
| Docker Desktop for macOS | **Not supported.** Its LinuxKit VM is built without `CONFIG_SECURITY_LANDLOCK`; `/sys/kernel/security/lsm` lists capability and bpf only. |
| Docker Desktop for Windows (WSL2) | Depends on the WSL kernel build; verify before relying on it. |
| NAS/appliance distributions (Unraid, some Synology builds) | Frequently built without it. |
| Kubernetes nodes with a custom kernel | Depends on the node image. |

Check any host in one command:

```bash
docker run --rm python:3.12-alpine python -c \
  "import ctypes;l=ctypes.CDLL(None,use_errno=True);l.syscall.restype=ctypes.c_long;\
print('abi', l.syscall(444,None,0,1), 'errno', ctypes.get_errno())"
```

A non-negative `abi` means Landlock is available.

## The error you get when it is missing

```
Sandbox worker error: RuntimeError: Landlock is unavailable (errno=38): this
kernel does not implement landlock_create_ruleset. Docker Desktop for macOS
ships a LinuxKit kernel built without CONFIG_SECURITY_LANDLOCK ...
```

`errno=38` is `ENOSYS` and `95` is `EOPNOTSUPP`. Both mean the syscall does not
exist, not that permissions were denied.

## Options when the kernel has no Landlock

1. **Run the backend where the kernel supports it** - a Linux host, or a VM with
   a distribution kernel (Ubuntu 22.04+, Debian 12+). This is the only option
   that keeps the full boundary.
2. **Accept the downgrade explicitly** by setting `SAFE_EXEC_ALLOW_NO_LANDLOCK=1`
   on the backend (and any worker that executes strategy or indicator code).
   The sandbox then runs with seccomp and `no_new_privs` only.

## What the downgrade actually costs

Without Landlock the *capability* boundary is unchanged: no sockets, no
`execve`, no `fork`, no file mutation, no namespace changes. What is lost is
read confinement. Strategy code could read any file the backend process can
read - including `/app/.env`, which holds the database password, `SECRET_KEY`
and any exchange or SMTP credentials present there.

That makes the flag appropriate for exactly one situation: a single operator on
their own machine, running their own code, with no other users' secrets in the
container. It is not appropriate for a shared or public deployment. The backend
logs a warning at startup, another every time it builds a sandbox worker with
the flag on, and the worker repeats it on stderr so it appears in the strategy's
error text.

## When the platform is not Linux

The boundary above is three separate kernel capabilities, and a platform can
provide some, all, or none of them. Each has its own opt-out because each is a
separate decision with a separate cost.

| Capability | Mechanism | Flag | Missing on |
| --- | --- | --- | --- |
| Filesystem confinement | Landlock | `SAFE_EXEC_ALLOW_NO_LANDLOCK` | kernels without `CONFIG_SECURITY_LANDLOCK`, macOS, Windows |
| Syscall filtering | seccomp-BPF (no sockets, `execve`, `fork`, `ptrace`, SysV IPC) | `SAFE_EXEC_ALLOW_NO_SECCOMP` | macOS, Windows |
| Address-space ceiling | `setrlimit(RLIMIT_AS)` before third-party imports | `SAFE_EXEC_ALLOW_NO_MEMORY_LIMIT` | macOS (`RLIMIT_AS` exists but is not honoured for `mmap`, which is how numpy allocates); Windows uses a parent Job object instead |

Without the flags the workers fail closed, which is the intended default: a
sandbox that silently degrades is worse than no sandbox, because operators stop
looking. With them set, the sandbox on macOS is:

- **still true**: a separate process, `-I` and a clean environment, restricted
  builtins, a wall-clock timeout, an output cap, and a Python-level socket block;
- **not true**: strategy code can read any file the backend can read (including
  `/app/.env`), can open sockets from a native extension, and can exhaust the
  host's memory.

That combination is appropriate for a single operator running their own code on
their own laptop, and for nothing else.

Two implementation notes that matter if you touch this code:

- **Every flag must reach every worker.** Discovery and the runtime callback
  worker are separate processes with their own environment allowlists. A flag
  that is set in `.env` but not forwarded is indistinguishable from not setting
  it, and the symptom is a refusal, not a warning. Both channels are pinned by
  `tests/test_sandbox_platform_gates.py`.
- **Each limit is applied independently.** The memory limit used to be set in
  the same `try` as `RLIMIT_CPU`, `RLIMIT_FSIZE` and `RLIMIT_NOFILE`, so a kernel
  refusing `RLIMIT_AS` silently dropped the other three as well. A worker with
  no CPU ceiling is worse than the bug it reported.

## Confirming which mode a running instance is in

The backend states its mode once at startup:

```bash
docker compose logs backend | grep "Sandbox isolation"
```

| Line | Meaning |
| --- | --- |
| `INFO ... landlock ABI=N + seccomp` | Full confinement. |
| `WARNING ... seccomp only` | The flag is active; filesystem confinement is off. |
| `ERROR ... unavailable` | No Landlock and no flag: every run will fail. |
| `WARNING ... Sandbox memory: unenforced` | The memory flag is active: no address-space ceiling. |
| `ERROR ... Sandbox memory: unenforced` | No memory ceiling and no flag: discovery will fail. |
| `WARNING ... python only` | Landlock and seccomp are both absent and opted out of. |

The warning and error lines also appear if the flag was set in the wrong file -
a `WARNING` where you expected `INFO`, or an `ERROR` despite the flag, means it
never reached the process. `.env` reaches the backend because it is mounted at
`/app/.env` and loaded by the application, not because compose passes it.

## Verifying the boundary still holds

`tests/test_sandbox_landlock.py` pins the default (fail closed), the opt-in
plumbing, the wording of the diagnostic, and - by simulating an ENOSYS kernel -
both outcomes. `tests/test_sandbox_memory_limit.py` does the same for the memory ceiling,
including the regression where one refused limit discarded the others.
`tests/test_sandbox_platform_gates.py` covers the non-Linux path: the refusal,
the consent, what each warning admits, and that all three flags reach both
worker processes. `tests/test_safe_exec.py` and `tests/test_sandbox_numpy_file_io.py`
exercise the boundary itself: file reads outside the approved roots, network
calls and `os.exec` must all be refused.
