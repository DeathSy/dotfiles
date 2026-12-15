{ config, lib, pkgs, ... }:

# Local LLM: the LiteLLM gateway of the workstation cluster
# (OpenAI-compatible API, model `qwen4-35b-a3b`, per-user keys; the owner's is
# pass workstation/qwen4-gateway-key) on the workstation (node6), port 18083
# (docs/ai-setup.md, "Local LLM"). This tunnels the workstation's loopback
# port to the same port on this Mac's loopback only. While the gateway is
# down the tunnel stays up: ssh accepts each connection and then closes it, so
# clients see a reset or an empty reply rather than "connection refused".
let
  cfg = config.dotfiles.ai.localLlm;
  home = config.home.homeDirectory;
in
{
  options.dotfiles.ai.localLlm = with lib; {
    enable = mkEnableOption "the tunnel to the workstation's local LLM server";

    host = mkOption {
      type = types.str;
      default = "workstation";
      description = "SSH alias of the machine running the LLM server (from ~/.ssh/config).";
    };

    lanUrl = mkOption {
      type = types.nullOr types.str;
      default = null;
      example = "http://node6.example:18083";
      description = ''
        Gateway URL colleagues use (office LAN), printed in `qwen4-new-key`'s
        handover note. Set in the private repo; without it the command isn't
        installed.
      '';
    };
  };

  config = lib.mkIf cfg.enable {
    # `qwen4-new-key <email>`: a colleague's gateway user and key, plus a
    # handover note (docs/ai-setup.md, "Key for a colleague").
    home.packages = lib.optional (cfg.lanUrl != null) (pkgs.writeShellApplication {
      name = "qwen4-new-key";
      runtimeInputs = [ pkgs.curl pkgs.jq ];
      text = "lan_url=${lib.escapeShellArg cfg.lanUrl}\n" + builtins.readFile ./qwen4-new-key.sh;
    });

    # Same shape as the RPA tunnel (rpa-tunnel.nix).
    launchd.agents.local-llm-tunnel = {
      enable = true;
      config = {
        ProgramArguments = [
          "/usr/bin/ssh" "-N" "-T"
          "-o" "BatchMode=yes"
          "-o" "StrictHostKeyChecking=yes"
          "-o" "ExitOnForwardFailure=yes"
          "-o" "ConnectTimeout=10"
          "-o" "ServerAliveInterval=15"
          "-o" "ServerAliveCountMax=3"
          "-o" "ControlMaster=no"
          "-o" "ControlPath=none"
          "-L" "127.0.0.1:18083:127.0.0.1:18083"
          cfg.host
        ];
        RunAtLoad = true;
        KeepAlive = true;
        ThrottleInterval = 30;
        StandardErrorPath = "${home}/Library/Logs/local-llm-tunnel.log";
      };
    };
  };
}
