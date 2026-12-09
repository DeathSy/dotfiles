# The AI hub role, imported by the hub's nixpkgs/hosts/<host>.nix: the
# CLIProxyAPI gateway for every Mac (the others reach it through an SSH
# tunnel, docs/ai-setup.md), and the Mac where the Claude Code sessions run,
# with the tunnel to the workstation's local LLM server (ai/local-llm.nix).
# It never sleeps. Headroom (ai/headroom.nix) is a separate, opt-in import
# in the host file; it has been off since 2026-12-09.
{ config, ... }: {
  imports = [ ./never-sleep.nix ];

  homebrew.brews = [
    {
      name = "cliproxyapi";
      start_service = config.home-manager.users.ksotis.dotfiles.ai.gateway.server.startService;
    }
    "cliclick" # UI automation for a private skill
  ];

  home-manager.users.ksotis = {
    dotfiles.ai.gateway.server.enable = true;
    dotfiles.ai.localLlm.enable = true;
  };
}
