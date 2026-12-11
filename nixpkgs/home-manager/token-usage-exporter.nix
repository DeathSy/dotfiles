# garage-hq only (where Claude Code, Codex, pi, agy, Hermes and CLIProxyAPI run):
# every 60 s counts tokens from local session logs / SQLite state and drains
# CLIProxyAPI's per-request usage queue (using the management key synced into
# Keychain by ai-usage-exporter.nix), writing ai_tokens_total and
# ai_proxy_{tokens,requests}_total / ai_proxy_up to node_exporter's textfile
# directory (see token-usage-exporter.py, docs/monitoring.md).
{ config, pkgs, ... }:
let
  home = config.home.homeDirectory;
in
{
  launchd.agents.token-usage-exporter = {
    enable = true;
    config = {
      ProgramArguments = [
        "${pkgs.python3}/bin/python3"
        "-I"
        "${./token-usage-exporter.py}"
        "--cliproxy-url"
        config.dotfiles.ai.gateway.url
        "--keychain-service"
        "ai-usage-exporter"
        "--keychain-account"
        "cliproxy-management-secret"
        "${home}/.local/state/token-usage-exporter/state.json"
        "${home}/.local/state/node-exporter/textfile/ai_tokens.prom"
      ];
      RunAtLoad = true;
      StartInterval = 60;
      StandardOutPath = "${home}/Library/Logs/token-usage-exporter.log";
      StandardErrorPath = "${home}/Library/Logs/token-usage-exporter.log";
    };
  };
}
