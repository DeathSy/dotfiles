{ pkgs, ... }:

# pi-sandboxed: pi (Qwen4) with a shell inside a macOS sandbox (pi-sandboxed.sb), so a worker can
# run its own checks: writes only its worktree, no credentials, network only to the Qwen4 gateway.
{
  home.packages = [ (pkgs.writeShellScriptBin "pi-sandboxed" ''
    exec /usr/bin/python3 -I ${./pi-sandboxed.py} --profile=${./pi-sandboxed.sb} "$@"
  '') ];
}
