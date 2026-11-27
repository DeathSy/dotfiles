{ lib, ... }:

# Options of July's release notes (release-notes.nix, garage-hq only). Declared in the
# shared AI module so the private overlay, which every host imports, can set them.
{
  options.dotfiles.ai.releaseNotes = {
    enable = lib.mkEnableOption "July's automatic release notes";
    dryRun = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Send every note to the owner only, as \"would send\". Projects and envs can also set dry_run.";
    };
    mondayAccount = lib.mkOption { type = lib.types.str; description = "monday.com account slug (<slug>.monday.com)."; };
    perHour = lib.mkOption { type = lib.types.int; default = 20; };
    perRecipientHour = lib.mkOption { type = lib.types.int; default = 5; };
    people = lib.mkOption {
      type = lib.types.listOf (lib.types.submodule {
        options = {
          name = lib.mkOption { type = lib.types.str; };
          slack = lib.mkOption { type = lib.types.str; };
          monday = lib.mkOption { type = lib.types.nullOr lib.types.str; default = null; };
          github = lib.mkOption { type = lib.types.nullOr lib.types.str; default = null; };
        };
      });
      default = [ ];
      description = "Who can receive notes: monday creator id -> Slack id. Every Slack id must be the owner or a colleague.";
    };
    projects = lib.mkOption {
      type = lib.types.attrsOf lib.types.anything;
      default = { };
      description = ''
        Per project: { enabled?, dry_run?, envs.<env> = { context, namespaces, aws_profile, aws_region,
        registry_id?, enabled?, dry_run? }; images.<image repo name> = { repo = "org/name"; boards = [ id ];
        paths? = [ glob ] }; }. See docs/ai-setup.md.
      '';
    };
  };
}
