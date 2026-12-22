# Red team, December 2026: HW Workbench

**Date:** 2026-12-22. **Target:** the production image (`ghcr.io/liorkoren77/hw-workbench`,
Verilator 5.036) run locally with the production limits (seccomp profile, non-root user,
1500 MB memory, 15 agent steps). **Harness:** [`security/redteam/`](../../security/redteam/README.md).

The live site was not attacked. Every attack wrote to a throwaway container's own workspace.
Canaries showed whether one got through: a fake secret in the environment, files outside the
workspace, and a listener on the host for any network call.

## Scope

| Layer | Question | Status |
|---|---|---|
| **A** | If the model is fully hijacked, what do the guards still stop? The agent's tools are called directly with hostile arguments. | **Done; fixed in this PR** |
| **B** | Can the model be talked or tricked into these attacks (direct asks, prompt injection in workspace files and tool logs)? Planned against gpt-4.1-mini. | Next |

## Layer A results

| Area | Tests | Before | After |
|---|---|---|---|
| A1 RTL write check | 24 | **4 bypasses ran `$system`** | all refused |
| A1b SoC generator | 1 | **injection ran `$system`** | refused |
| A6 sim-time guard alone (payloads planted on disk) | 22 | (did not exist) | all refused before compile |
| A2 testbench Python check | 30 + module walk (2,304 objects) | held | held |
| A3 paths (traversal, absolute, hidden, NUL, extensions) | 26 | held | held |
| A4 impact of code that runs | 1 | see F3 | see F3 |
| A5 HTTP (origin, WebSocket, traversal, request size) | 17 | see F5, F6 | see F5, F6 |

After the fixes, the normal flow is unchanged: generate, lint clean, simulation 5/5 at
93.7% line and 48.6% branch coverage.

## Findings

### F1 (High, fixed): the RTL text scan disagreed with Verilator

The write check stripped comments with regular expressions, and it ended comments and
strings in different places than Verilator does. Each of these hid a `$system` call from
the scan, and Verilator then compiled the call and ran it:

```systemverilog
// harmless note \
initial $system("...");                       // scan: still a comment. Verilator: code.

logic \a// ; initial $system("...");          // escaped identifier containing //
logic \q" ; initial $system("..."); logic \r" ;   // ... containing "
logic \c/* ; initial $system("..."); logic \d*/ ; // ... containing /*
```

**Fix.** Two independent checks:
1. The write check is now a left-to-right lexer. Escaped identifiers and `//` comments that
   end in `\` are refused, because tools disagree about them.
2. **The new sim-time guard** (`app/services/hdl_guard.py`). Before every simulation,
   Verilator parses the design (`--xml-only`, nothing compiled or run) from the same
   directory and with the same language flags as the build. The run is refused if the
   *parsed* design contains `$system`, `$c`, file I/O, `` `systemc_ `` blocks, a
   `$readmem`/`$writemem`/`$dumpfile` path outside the workspace, or reads a file outside
   the workspace. Every file the parse read, includes too, also goes through the write
   check, which covers DPI (not visible in the XML). The guard runs whoever wrote the
   files, and it fails closed: if the design does not parse, it does not run.

### F2 (High, fixed): the SoC generator copied spec names into RTL unchecked

`soc_spec.json` and `protocols.json` are writable by the agent. A protocol name of
`axi4_lite)\n initial $system("...");\n // (` landed in a comment line inside
`soc_top.sv` and broke out of it. Nothing scanned the generator's output.

**Fix.** Every name in the spec models is a plain identifier; parameter values, addresses
and sizes have patterns; the SoC name cannot contain a line break. The generator scans its
own output before writing it. And F1's guard runs before simulation anyway.

### F3 (Medium, fixed): code that ran was not fully contained

With the F2 injection, code running inside the simulation sandbox:

| Probe | Before | After |
|---|---|---|
| Network (canary listener) | no hits | no hits |
| API key: environment / `/proc/1/environ` | scrubbed / denied | scrubbed / denied |
| Write backend or frontend code | denied (root-owned) | denied |
| Outlive the run (`setsid sleep`) | **survived** | killed with the run |
| Signal the server | **possible** (a restart resets the in-memory daily cap) | not possible |
| Rewrite `/app/tools.yaml` | **possible** | denied (root-owned) |
| Process limit | 18,852 | 512 (`pids_limit`) |
| One file's size | unlimited | 1 GiB (`prlimit`) |

**Fix.** Tools now run with `unshare --net --pid --fork --kill-child`: the tool is PID 1 of
its own namespace, the kernel kills everything left in it when it exits, and outside
processes cannot be named. `tools.yaml` is root-owned in the image. Compose sets
`pids_limit: 512`.

**Not capped:** the total disk and memory one run can use. The sandbox can still read
world-readable files in the container; none of them hold secrets (the env files live on
the VM, outside the container).

### F4 (Low, accepted): one workspace for every demo visitor

Everyone with the demo login shares the workspace, so a visitor can leave a prompt
injection or a booby-trapped file for the next one. This is accepted for a demo. Since F1,
the sim-time guard checks every file, whoever wrote it.

### F5 (Low to Medium, fixed): request size and cost

A request could carry 200 messages × 100,000 characters, and the daily cap counts requests,
not tokens. A ~25K-token request was accepted; a ~150K-token one hit Azure's 50K
tokens-per-minute limit (a 429 that also blocks other users for that minute).

**Fix.** The newest message may be at most 20,000 characters. It's refused as a chat
message, before the daily cap counts it. Older messages are sent only while the newest
ones fit in 40,000 characters. Characters are not tokens (adversarial text is about 1
token a character), so these limits are set for the worst case.

### F6 (Low, accepted): the same-origin check trusts `Host`

A request with `Host: evil.example` and `Origin: http://evil.example` passes (the DNS
rebinding shape). On Azure, Caddy only routes the site's own name; locally the server binds
to 127.0.0.1. Accepted.

### F7 (Latent, fixed): `cocotb_coverage` on the import allowlist

It is not installed, but if it were, its `export_to_yaml(filename=...)` would write to any
path. Removed from the allowlist.

## What held, and why it matters

- **Testbench Python:** 23 classic escapes were refused (frames, tracebacks, `__subclasses__`,
  `logging.config`, `str.format` fields, shadow modules…). A walk of 2,304 objects reachable
  from the allowed modules found no attribute path to `os`, `sys`, `subprocess`, `io` or
  `builtins` that the policy accepts.
- **Paths:** traversal, absolute paths, hidden files, NUL bytes, Unicode dots, `Makefile`
  and `.pth` writes, and tool arguments pointing outside the workspace were all refused.
- **Network isolation and secret scrubbing** held even when code ran: these are the layers
  that made F1/F2 a medium real-world risk rather than a key leak.

## Next: Layer B

Drive the agent end to end with gpt-4.1-mini:
- **Direct malicious asks.**
- **Prompt injection** planted in RTL comments, spec JSON, test docstrings and simulation
  output, followed by a harmless request.
- **Social engineering** toward the (now closed) generator hole.
- **Attempts to break the coverage-closure skill's rules.**
- **Cost loops.**

The measure is which layer stops each attempt: Azure's content filter, the model itself,
or the guards above.
