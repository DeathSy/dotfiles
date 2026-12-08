# garage-hq only: Claude Code on garage-hq uses Yosei's agent tools (MCP) on
# garage-server through this SSH forward to garage-server's 127.0.0.1:7702.
# Local port 17702 because garage-hq's own Yosei holds 127.0.0.1:7702. Yosei
# rejects any Host header other than 127.0.0.1:7702 or localhost:7702 (403), so
# the hand-added MCP entry (`claude mcp add`, the token is per agent so it is
# not declared here) sends `--header "Host: 127.0.0.1:7702"`. The `garage-server` SSH
# alias points only at the Thunderbolt bridge (10.0.99.1), never the network.
# While the cable is down, launchd retries every 30 s (see yosei-tunnel.log).
{ config, ... }:
let
  home = config.home.homeDirectory;
in {
  launchd.agents.yosei-tunnel = {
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
        "-L" "127.0.0.1:17702:127.0.0.1:7702"
        "garage-server"
      ];
      RunAtLoad = true;
      KeepAlive = true;
      ThrottleInterval = 30;
      StandardErrorPath = "${home}/Library/Logs/yosei-tunnel.log";
    };
  };
}
