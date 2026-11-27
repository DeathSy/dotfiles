{ config, lib, pkgs, ... }:

# July's automatic release notes (hermes/release-notes/release_notes.py): a launchd
# job every 10 minutes on garage-hq, no model involved. It reads what each env runs
# with read-only kubectl, finds the PRs a deploy shipped and their monday tasks, and
# DMs each task's creator a fixed Thai note as July (bot token). Guide: docs/ai-setup.md,
# "Release notes". Imported by nixpkgs/hosts/garage-hq.nix next to hermes.nix.
#
# Everything that decides who gets a message is built here (read-only in the store):
# flags, limits, envs, images, boards and the people map. The private overlay sets the
# values. Note: the people map (names, Slack ids, monday ids, GitHub logins) ends up in
# the world-readable store, as the private overlay's other ids already do.
let
  cfg = config.dotfiles.ai.releaseNotes;
  hermes = config.dotfiles.ai.hermes;
  home = config.home.homeDirectory;
  stateDir = "${home}/.local/state/release-notes";
  allowed = lib.optional (hermes.ownerSlackId != null) hermes.ownerSlackId ++ hermes.colleagueSlackIds;
  configFile = pkgs.writeText "release-notes.json" (builtins.toJSON {
    dry_run = cfg.dryRun;
    owner_slack_id = hermes.ownerSlackId;
    allowed_slack_ids = allowed;
    monday_account = cfg.mondayAccount;
    limits = { per_hour = cfg.perHour; per_recipient_hour = cfg.perRecipientHour; };
    people = cfg.people;
    projects = cfg.projects;
  });
  code = pkgs.runCommand "release-notes" { } ''
    mkdir -p $out
    cp ${../../../hermes/release-notes/release_notes.py} $out/release_notes.py
    chmod 0555 $out/release_notes.py
  '';
in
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

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = hermes.ownerSlackId != null;
        message = "dotfiles.ai.releaseNotes needs dotfiles.ai.hermes.ownerSlackId.";
      }
      {
        assertion = lib.all (p: lib.elem p.slack allowed) cfg.people;
        message = "dotfiles.ai.releaseNotes.people names a Slack id that is neither the owner nor a colleague.";
      }
    ];

    home.activation.releaseNotesState = lib.hm.dag.entryAfter [ "writeBoundary" ] ''
      run mkdir -p ${stateDir}
      run chmod 0700 ${stateDir}
    '';

    launchd.agents.release-notes = {
      enable = true;
      config = {
        Label = "com.ksotis.release-notes";
        ProgramArguments = [ "/usr/bin/python3" "-I" "${code}/release_notes.py" ];
        EnvironmentVariables = {
          HOME = home;
          PATH = "/etc/profiles/per-user/${config.home.username}/bin:/opt/homebrew/bin:/usr/bin:/bin";
          RELEASE_NOTES_CONFIG = "${configFile}";
          RELEASE_NOTES_STATE = stateDir;
          RELEASE_NOTES_TEXTFILE_DIR = "${home}/.local/state/node-exporter/textfile";
        };
        StartInterval = 600;
        StandardOutPath = "${home}/Library/Logs/release-notes.log";
        StandardErrorPath = "${home}/Library/Logs/release-notes.log";
      };
    };

    # The dead-man (hermes.nix) also watches this job's last complete run.
    launchd.agents.inbox-monitor-deadman.config.EnvironmentVariables.RELEASE_NOTES_STATE = stateDir;
  };
}
