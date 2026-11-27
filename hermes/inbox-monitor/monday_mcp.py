#!/usr/bin/python3 -I
"""July chat's monday.com MCP server, read-only.

Starts the pinned @mondaydotcomorg/monday-api-mcp (installed from hermes/monday-mcp/package-lock.json with
`npm ci --ignore-scripts` at activation) in read-only mode (`--read-only true` and MONDAY_READONLYMODE: its parser ignores a bare flag). The server then
registers only its READ tools
(write tools are filtered out before registration, so its manage_tools can't enable them) and all_api_read
refuses mutations. Hermes' tools.include then allows only a fixed list of read tools, so even a server that
ignored read-only mode would expose no write tool.

The token is read from the login Keychain here (hermes-agent/monday-api-token) and handed to the server in its
environment only, never on a command line or in config.yaml. monday personal tokens are full read-write: the
read-only part is the server's tool filter, not the token (docs/ai-setup.md).
"""
import os, subprocess, sys

INSTALL = os.environ.get("MONDAY_MCP_DIR", "")
NODE = os.environ.get("MONDAY_MCP_NODE", "")
ENTRY = os.path.join(INSTALL, "node_modules", "@mondaydotcomorg", "monday-api-mcp", "dist", "index.js")


def fail(msg):
    print(f"monday-mcp: {msg}", file=sys.stderr)
    sys.exit(1)


def main():
    if not (INSTALL and NODE and os.path.isfile(ENTRY) and os.access(NODE, os.X_OK)):
        fail("the server isn't installed (rebuild garage-hq)")
    try:
        p = subprocess.run(["/usr/bin/security", "find-generic-password", "-s", "hermes-agent", "-a",
                            "monday-api-token", "-w"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        fail("the Keychain can't be read")
    token = p.stdout.strip() if p.returncode == 0 else ""
    if not token:
        fail("Keychain item hermes-agent/monday-api-token is missing or locked")
    os.chdir(INSTALL)  # its dotenv loads ./.env: make sure that's not Hermes' folder
    env = {"MONDAY_TOKEN": token,  # 3.3.1 reads MONDAY_<ARG> (args.service.js), not the README's monday_token
           "MONDAY_READONLYMODE": "true",  # its flag parser needs a value: a bare --read-only is silently ignored
           "PATH": "/usr/bin:/bin", "HOME": os.path.expanduser("~"), "NODE_ENV": "production"}
    os.execve(NODE, [NODE, ENTRY, "--read-only", "true"], env)


if __name__ == "__main__":
    main()
