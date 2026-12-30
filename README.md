# cargo-slots

Several coding agents in separate git worktrees will happily start several Rust builds at once, and a handful of concurrent link steps is enough to push a workstation into swap. `cargo-slots` is a `cargo` shim that caps how many compiling Cargo commands run at the same time on one machine. Extra builds queue and say so. It is a single Python 3.9+ script with no dependencies, for macOS and Linux.

## Install

The script has two modes, chosen by the name it is run as: `cargo` is the shim, `cargo-slots` prints status. The real cargo is expected at `~/.cargo/bin/cargo` (rustup); otherwise set `CARGO_SLOT_REAL`.

With git:

```sh
git clone https://github.com/fengjiachun/cargo-slots ~/.local/share/cargo-slots
mkdir -p ~/bin
ln -sf ~/.local/share/cargo-slots/cargo-slots ~/bin/cargo-slots
ln -sf cargo-slots ~/bin/cargo
```

Or with curl:

```sh
mkdir -p ~/bin
curl -fsSL https://raw.githubusercontent.com/fengjiachun/cargo-slots/main/cargo-slots -o ~/bin/cargo-slots
chmod +x ~/bin/cargo-slots
ln -sf cargo-slots ~/bin/cargo
```

Then put `~/bin` ahead of `~/.cargo/bin` in `~/.zshenv`, the only user startup file that non-interactive `zsh -c` shells read:

```zsh
. "$HOME/.cargo/env"
path=("$HOME/bin" ${path:#$HOME/bin})
```

Verify from a bare environment:

```sh
env -i HOME="$HOME" zsh -c 'which cargo'
# /Users/you/bin/cargo
```

Bash: non-interactive `bash -c` reads no startup file by default. Set `PATH` in whatever launches your agents, or point `BASH_ENV` at a file that does. Under zsh, agents that spawn a fresh `zsh -c` per command pick up `~/.zshenv` on the next command; already-open interactive terminal tabs and long-lived processes that invoke `cargo` without a new `zsh` keep their old `PATH` until restarted.

## How it works

- **Compile-only allowlist.** `build`, `check`, `test`, `nextest`, `clippy`, `run`, `bench`, `doc`, `install`, `rustc`, `rustdoc`, `fix`, `miri`, `fuzz`, `udeps`, `flamegraph`, `sqlness` and Cargo's short aliases take a slot. Everything else (`fmt`, `metadata`, `tree`, `--version`) is `exec`'d straight into the real cargo.
- **Kernel locks.** A slot is an exclusive `flock` on `~/.cache/cargo-slots/slotN.lock`, held until the build exits. The kernel drops it however the shim dies, so there are no stale locks.
- **Nested calls.** The build runs with `CARGO_SLOT_HELD=1`. Any `cargo` it starts passes through under the same slot, so nesting cannot deadlock.
- **Visible FIFO queue.** A queued build publishes a locked waiter file for `cargo-slots` to list, and writes a heartbeat to stderr immediately and every 120 seconds. An agent can tell a queued build from a hung one. Free slots go to the earliest live waiter (broken by PID); killed waiters lose their lock and are reaped automatically so they never stall the queue.
- **Signals.** `SIGINT`, `SIGTERM`, `SIGHUP` and `SIGQUIT` are forwarded to the build. If the build dies from a signal, so does the shim.

## Output

```text
$ cargo-slots
slot1: busy 3m12s  pid 48219  cargo nextest run -p storage -j 4  [compaction]
       cwd /src/worktrees/compaction
slot2: busy 1m47s  pid 48304  cargo clippy --all-targets  [catalog-ddl]
       cwd /src/worktrees/catalog-ddl
waiting: pid 48411  waited 42s  cargo check --tests  [export]
         cwd /src/worktrees/export
```

A queued build, on stderr:

```text
[build-slot] waiting: 2/2 busy — slot1: compaction cargo nextest run -p storage -j 4 [compaction] since 14:22; slot2: catalog-ddl cargo clippy --all-targets [catalog-ddl] since 14:24
[build-slot] waiting (2m00s): 2/2 busy — slot1: compaction cargo nextest run -p storage -j 4 [compaction] since 14:22; slot2: catalog-ddl cargo clippy --all-targets [catalog-ddl] since 14:24
[build-slot] acquired slot1 after 2m38s
```

## Environment variables

| Variable | Default | Effect |
| --- | --- | --- |
| `CARGO_SLOTS` | `2` | Number of slots. Use the same value everywhere, e.g. export it in `~/.zshenv`. |
| `CARGO_SLOT_JOBS` | `2` | `CARGO_BUILD_JOBS` for slotted builds, unless the caller already set it. Overrides `build.jobs` in Cargo config. Set to the empty string to let Cargo decide. |
| `CARGO_SLOT_REPORT_EVERY` | `120` | Seconds between waiting heartbeats. |
| `CARGO_SLOT_WAIT` | unset | `0`: exit 75 (`EX_TEMPFAIL`) instead of queueing. |
| `CARGO_SLOT_DISABLE` | unset | `1`: bypass the shim. |
| `CARGO_SLOT_LABEL` | `$T3_THREAD_TITLE` | Name shown for this build in status and heartbeats. |
| `CARGO_SLOT_REAL` | `~/.cargo/bin/cargo` | Path to the real cargo. |
| `CARGO_SLOT_DIR` | `~/.cache/cargo-slots` | Lock and waiter directory. Must be writable, including from sandboxed agents, and on a local file system. |
| `CARGO_SLOT_HELD` | set by the shim | `1` marks processes running under a slot. Do not set it yourself. |

## Uninstall

```sh
rm ~/bin/cargo ~/bin/cargo-slots
```

Remove the `path=(...)` line from `~/.zshenv`, and the clone if you made one. Run `rm -rf ~/.cache/cargo-slots` only when no builds are running: deleting a held lock file lets new builds lock a fresh one and exceed the limit.

## Non-goals and caveats

- **No daemon.** Waiters poll once a second, so handoff after a slot frees can take up to a second. FIFO order uses wall-clock timestamps (`waiting_since`), so a backward clock jump can invert arrival order across the jump. A stopped (`SIGSTOP`) waiter still holds its waiter lock and reserves one eligible slot until resumed or killed (stopping a process during the brief `queue.lock` critical section delays queueing operations until it resumes; `cargo-slots` status and `CARGO_SLOT_WAIT=0` do not block on it).
- **No Windows.** It relies on `flock` and POSIX signals.
- **Do not share `CARGO_TARGET_DIR` between worktrees.** Builds would hold slots while blocked on Cargo's own build directory lock.
- **A slot is held for the whole command.** A dev server under `cargo run`, or a long `cargo test`, occupies a slot until it exits. Start those with `CARGO_SLOT_DISABLE=1`, or build first and run the binary directly.
- **`kill -9` on the shim orphans the build.** The slot is released while the real cargo keeps running.
- **Ctrl-C arrives twice.** The terminal signals the whole process group and the shim forwards its own copy. This matters for `cargo run` programs that treat a second Ctrl-C as a forced quit.
- **Test threads are not limited.** Bound them with `cargo nextest run -j 4` or `cargo test -- --test-threads=4`.
- **Cargo aliases are not resolved.** An alias such as `cargo xtask` passes through without a slot, and so may the builds it starts: rustup puts its own `cargo` first in `PATH` for child processes.
- **rust-analyzer uses slots too** if your editor inherits this `PATH`. To keep its checks out of the queue, set:

  ```json
  "rust-analyzer.cargo.extraEnv": { "CARGO_SLOT_DISABLE": "1" }
  ```

## When to use something else

- [`cargo-steward`](https://github.com/0xdoublesharp/cargo-steward) is a `rustc` wrapper with an optional `cargo` proxy. It limits concurrent compilers and whole builds, and also cleans up build directories and warm-starts new worktrees. Choose it if disk usage is part of the problem, or if you want finer-grained limits than whole Cargo commands.
- [`heavy`](https://github.com/mokevnin/heavy) is a machine-wide semaphore for any command (`heavy -- go test ./...`), with Windows support, timeouts and separate pools. Choose it for mixed-language work where you can wrap each command explicitly. `cargo-slots` needs no change to the commands agents type.
- [`remote_compilation_helper`](https://github.com/Dicklesworthstone/remote_compilation_helper) (`rch`) sends builds to other machines over SSH through agent hooks and a local daemon. Choose it if you have remote workers. `cargo-slots` only rations the machine you have.

## Development

```sh
python3 -m unittest discover -s tests -v
```

## License

[MIT](LICENSE)
