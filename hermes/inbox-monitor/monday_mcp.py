#!/usr/bin/python3 -I
"""July chat's monday.com MCP server, read-only.

Starts the pinned @mondaydotcomorg/monday-api-mcp (installed from hermes/monday-mcp/package-lock.json with
`npm ci --ignore-scripts` at activation) in read-only API mode. Its arg parser needs a value after a flag (a bare
`--read-only` is silently ignored), so the flags carry one and the matching MONDAY_* variables are set too. The
server then registers only its READ tools (write tools are filtered out before registration) and all_api_read
refuses mutations; Hermes' tools.include allows only a fixed list of read tools on top of that.

Every path here is fixed at build time (hermes.nix replaces the @...@ markers), never taken from the environment,
so this script can't be pointed at another program. The token is read from the login Keychain
(hermes-agent/monday-api-token) and handed to node on fd 3, where a preload puts it into process.env: it never
appears in argv, config.yaml or the exec environment (`ps eww`). The server runs from a read-only store folder,
so its dotenv finds no .env to load, and its API endpoint is pinned. monday personal tokens are full
read-write: read-only is the server's tool filter plus Hermes' allowlist, not the token (docs/ai-setup.md).
"""
import os, subprocess, sys

INSTALL = "@MONDAY_DIR@"     # ~/.local/share/hermes-monday-mcp/current
NODE = "@NODE@"              # Nix's Node 22
PRELOAD = "@PRELOAD@"        # monday_preload.cjs, next to this script in the store
WORKDIR = "@WORKDIR@"        # this script's read-only store folder
ENTRY = os.path.join(INSTALL, "node_modules", "@mondaydotcomorg", "monday-api-mcp", "dist", "index.js")
ARGS = ["--read-only", "true", "--mode", "api", "--enable-dynamic-api-tools", "false"]
ENV = {"MONDAY_READONLYMODE": "true", "MONDAY_MODE": "api", "MONDAY_ENABLEDYNAMICAPITOOLS": "false",
       "MONDAY_API_ENDPOINT": "https://api.monday.com/v2", "NODE_ENV": "production", "PATH": "/usr/bin:/bin"}


def fail(msg):
    print(f"monday-mcp: {msg}", file=sys.stderr)
    sys.exit(1)


def main():
    if any(p.startswith("@") for p in (INSTALL, NODE, PRELOAD, WORKDIR)):
        fail("run the installed copy (~/.local/share/hermes-inbox/code), not the repo file")
    if not (os.path.isfile(ENTRY) and os.path.isfile(PRELOAD) and os.access(NODE, os.X_OK)):
        fail("the server isn't installed (rebuild garage-hq)")
    try:
        p = subprocess.run(["/usr/bin/security", "find-generic-password", "-s", "hermes-agent", "-a",
                            "monday-api-token", "-w"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        fail("the Keychain can't be read")
    token = p.stdout.strip() if p.returncode == 0 else ""
    if not token:
        fail("Keychain item hermes-agent/monday-api-token is missing or locked")
    r, w = os.pipe()
    os.write(w, token.encode())
    os.close(w)
    if r != 3:
        os.dup2(r, 3)
        os.close(r)
    os.set_inheritable(3, True)
    os.chdir(WORKDIR)
    # HOME is the read-only store folder too: Node's module search ($HOME/.node_modules) and anything that
    # writes to ~ find nothing of the user's. --disable-sigusr1: a same-user `kill -USR1` can't open the inspector.
    env = dict(ENV, HOME=WORKDIR)
    os.execve(NODE, [NODE, "--disable-sigusr1", "--require", PRELOAD, ENTRY] + ARGS, env)


if __name__ == "__main__":
    main()
