# Turns on home-manager/ssm-proxy.nix for this host and points every network
# service's automatic proxy configuration at its PAC file (networksetup needs
# root, hence this nix-darwin half). Each rebuild sets it again where it
# differs, replacing any other PAC URL. If the feature is inactive (rebuilt
# without the private repo), services still on our PAC URL get auto proxy
# turned off. Removing this import leaves the setting behind; then run
#   networksetup -setautoproxystate <service> off
{ config, lib, ... }:
let
  cfg = config.home-manager.users.ksotis.dotfiles.ssmProxy;
  ns = "/usr/sbin/networksetup";
  base = "http://127.0.0.1:${toString cfg.pacPort}/proxy.pac";
in {
  home-manager.users.ksotis.dotfiles.ssmProxy.enable = true;

  system.activationScripts.postActivation.text = lib.mkAfter ''
    ssm_services=$(${ns} -listallnetworkservices | /usr/bin/tail -n +2 | /usr/bin/sed 's/^\*//') || ssm_services=
    while IFS= read -r svc; do
      [ -n "$svc" ] || continue
      cur=$(${ns} -getautoproxyurl "$svc" 2>/dev/null) || continue
      cur_url=$(printf '%s\n' "$cur" | /usr/bin/sed -n 's/^URL: //p')
      cur_on=$(printf '%s\n' "$cur" | /usr/bin/sed -n 's/^Enabled: //p')
      ${if cfg.active then ''
        if [ "$cur_url" != "${cfg.pacUrl}" ] || [ "$cur_on" != Yes ]; then
          echo "ssm-proxy: PAC URL on $svc" >&2
          ${ns} -setautoproxyurl "$svc" "${cfg.pacUrl}" || echo "ssm-proxy: couldn't set the PAC URL on $svc" >&2
        fi
      '' else ''
        case "$cur_url" in
          "${base}"*) if [ "$cur_on" = Yes ]; then
              echo "ssm-proxy: inactive, auto proxy off on $svc" >&2
              ${ns} -setautoproxystate "$svc" off || true
            fi ;;
        esac
      ''}
    done <<EOF
    $ssm_services
    EOF
  '';
}
