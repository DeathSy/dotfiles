# garage-hq: the Mac Studio, the AI hub (../nix-darwin/ai-hub.nix). Added on
# top of the shared config in flake.nix.
{ inputs, lib, ... }: {
  imports = [ ../nix-darwin/ai-hub.nix ];

  networking.computerName = "ksotis-hq";

  # A server: no desktop-only apps or settings (nixpkgs/nix-darwin/desktop-extras.nix).
  dotfiles.desktopExtras = false;

  # Trial of herdr (https://herdr.dev), an agent-native terminal multiplexer,
  # alongside tmux, which stays the default. Keybindings: ../home-manager/herdr.nix.
  # herdr-core (`hc`, the runtime the Herdr phone/desktop app connects to over
  # SSH) has no formula: it comes from https://releases.herdr.dev/core/install.sh
  # into ~/.local and updates itself with `hc update`.
  # pi (https://pi.dev), a multi-provider coding agent CLI (incl. local models).
  homebrew.brews = [ "herdr" "pi-coding-agent" ];

  # Google Antigravity CLI (`agy`), a terminal coding agent; not the desktop
  # app. The cask turns off agy's self-update (use `brew upgrade --cask
  # antigravity-cli`, not `agy update`), so the activation upgrade updates it.
  homebrew.casks = [ "antigravity-cli" ];

  home-manager.users.ksotis.imports = [
    ../home-manager/ai/hermes.nix
    # ../home-manager/ai/release-notes.nix  # off since 2026-12-09, see docs/ai-setup.md
    # ../home-manager/ai/headroom.nix  # off since 2026-12-09, see docs/ai-setup.md
    ../home-manager/ai-usage-exporter.nix
    ../home-manager/token-usage-exporter.nix
    ../home-manager/herdr.nix
    ../home-manager/node-exporter.nix
    ../home-manager/node-exporter-tunnel.nix
    ../home-manager/rpa-tunnel.nix
    ../home-manager/yosei-tunnel.nix
  ];

  # July's task monitor (com.ksotis.july-tasks, hermes.nix) is off since
  # 2026-12-09: task sessions' replies no longer reach Slack and finished task
  # terminals stay until closed by hand. Drop this line to turn it back on.
  home-manager.users.ksotis.launchd.agents.july-tasks.enable = lib.mkForce false;
}
