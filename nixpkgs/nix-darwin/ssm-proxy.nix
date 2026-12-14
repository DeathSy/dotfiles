# Turns on home-manager/ssm-proxy.nix for this host and points every network
# service's automatic proxy configuration at its PAC file. networksetup needs
# root, hence this nix-darwin half. Every rebuild sets it again (and replaces
# any other PAC URL); to turn it off by hand until the next rebuild:
#   networksetup -setautoproxystate <service> off
{ config, lib, ... }:
let
  cfg = config.home-manager.users.ksotis.dotfiles.ssmProxy;
in {
  home-manager.users.ksotis.dotfiles.ssmProxy.enable = true;

  system.activationScripts.postActivation.text = lib.mkIf cfg.active (lib.mkAfter ''
    echo "ssm-proxy: setting the PAC URL on every network service" >&2
    /usr/sbin/networksetup -listallnetworkservices | /usr/bin/tail -n +2 | /usr/bin/sed 's/^\*//' |
      while IFS= read -r svc; do
        /usr/sbin/networksetup -setautoproxyurl "$svc" "http://127.0.0.1:${toString cfg.pacPort}/proxy.pac" ||
          echo "ssm-proxy: couldn't set the PAC URL on $svc" >&2
      done
  '');
}
