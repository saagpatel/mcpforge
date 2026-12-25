# `generate --watch`: a trust card beside the code

> **Experimental.** Limits first:
>
> - A clean card is evidence, not proof of safety.
> - Only tools labelled read only are called, with made-up inputs, in one short
>   session. Tools without the label are never run, and file reads are not recorded.
> - The label is a claim. mcpforge adds it from the tool's name and method, which is a
>   guess, and it never skips a check because of it. `generate` prints a "Label
>   mismatch" line when a labelled tool's code (or a helper in the same file) shows a
>   write it recognises. That check is partial. The sealed run is the stronger one.
> - A server that needs real keys is not run. The reason is printed.
> - Python projects only. Remote servers and TypeScript are out of scope.
> - `--watch` runs the generated server, so it is skipped when you pass `--no-execute`.
> - It needs MCPAudit **4.1.0 or newer** (`mcp-audit trust local:PATH`) and a running
>   container app (Docker Desktop, colima or OrbStack). If either is missing,
>   `generate` still finishes, prints one line saying that no card was made, and
>   exits 0.

```sh
mcpforge generate "A read-only file reader" --watch
```

After the server is written and validated, mcpforge runs
`mcp-audit trust local:<project>`. MCPAudit copies the folder (never mounts it, and
leaves out `.env*`, `.git`, `.venv` and key files), installs its dependencies in an
install container, then runs the server in a sealed container with no network and
records the files it writes and the hosts it tries.

Saved next to the code: `trust-card.json` and `trust-card.html`. An older card in that
folder is removed first, because it would describe code that was just replaced. The
watch step itself makes no model call and sends your code nowhere.

Install or upgrade MCPAudit: `uv tool install 'mcp-audits>=4.1.0'`.
