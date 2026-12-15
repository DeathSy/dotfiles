#!/usr/bin/env python3
"""Probe LAN router, internet link, router DNS, HTTPS, and the active ISP into a node_exporter textfile.

Usage: network-probe [--interface IFACE] [--state PATH] [--dry-run] [<output.prom>]
Metrics: network_probe_success{probe}, network_probe_duration_seconds{probe},
network_probe_last_run_seconds (probes: router, internet, dns, https),
network_wan_provider_info, network_wan_provider_lookup_success.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

PING = "/sbin/ping"
ROUTE = "/sbin/route"
DIG = "/usr/bin/dig"
CURL = "/usr/bin/curl"

DEFAULT_INTERFACE = "en0"
PROBES = ("router", "internet", "dns", "https")
INTERNET_TARGETS = ("1.1.1.1", "8.8.8.8")
DNS_QUERY_HOST = "www.google.com"
HTTPS_URL = "https://www.google.com/generate_204"
TRACE_URL = "https://1.1.1.1/cdn-cgi/trace"
PING_RTT_RE = re.compile(r"\btime=([0-9]+(?:\.[0-9]+)?)\s*ms\b")
# Team Cymru ASNs mapped to a short provider name (AIS wired line, TRUE 5G failover).
PROVIDER_NAMES = {131445: "AIS", 133481: "AIS", 45430: "AIS", 7470: "TRUE", 132061: "TRUE", 24378: "TRUE"}


def log(msg):
    sys.stderr.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} network-probe: {msg}\n")


def first_line(text):
    lines = (text or "").strip().splitlines()
    return lines[0][:160] if lines else ""


def get_default_gateway(interface):
    """Return (gateway, error) from `/sbin/route -n get -ifscope <interface> default`."""
    try:
        res = subprocess.run(
            [ROUTE, "-n", "get", "-ifscope", interface, "default"],
            capture_output=True, text=True, timeout=2,
        )
    except Exception as exc:
        return None, f"route lookup on {interface} failed ({type(exc).__name__})"
    if res.returncode != 0:
        detail = first_line(res.stderr or res.stdout)
        return None, f"route lookup on {interface} rc={res.returncode}" + (f": {detail}" if detail else "")
    gateway = None
    for line in res.stdout.splitlines():
        if ":" not in line:
            continue
        key, val = (part.strip() for part in line.split(":", 1))
        if key == "gateway" and val:
            gateway = val
            break
    if not gateway:
        return None, f"route on {interface} missing gateway"
    return gateway, None


def run_ping(interface, target):
    t0 = time.monotonic()
    try:
        res = subprocess.run(
            [PING, "-c", "3", "-o", "-t", "2", "-b", interface, target],
            capture_output=True, text=True, timeout=3,
        )
        wall = time.monotonic() - t0
    except Exception as exc:
        return False, None, f"ping {target} ({type(exc).__name__})"
    if res.returncode == 0:
        match = PING_RTT_RE.search(res.stdout)
        dur = float(match.group(1)) / 1000.0 if match else wall
        return True, dur, None
    detail = first_line(res.stderr)
    return False, None, f"ping {target} rc={res.returncode}" + (f": {detail}" if detail else "")


def probe_router(gateway, interface):
    if not gateway or not interface:
        return False, None, f"no default gateway on {interface}"
    return run_ping(interface, gateway)


def probe_internet(interface):
    if not interface:
        return False, None, "no interface specified"
    errors = []
    for target in INTERNET_TARGETS:
        ok, dur, err = run_ping(interface, target)
        if ok:
            return True, dur, None
        errors.append(err)
    return False, None, "; ".join(errors)


def probe_dns(gateway):
    if not gateway:
        return False, None, "no default gateway"
    t0 = time.monotonic()
    try:
        res = subprocess.run(
            [DIG, f"@{gateway}", "+time=2", "+tries=1", DNS_QUERY_HOST, "A"],
            capture_output=True, text=True, timeout=3,
        )
        dur = time.monotonic() - t0
    except Exception as exc:
        return False, None, f"dig @{gateway} ({type(exc).__name__})"
    if res.returncode != 0:
        detail = first_line(res.stderr or res.stdout)
        return False, None, f"dig @{gateway} rc={res.returncode}" + (f": {detail}" if detail else "")
    status_match = re.search(r"\bstatus:\s*([A-Z0-9]+)\b", res.stdout)
    answer_match = re.search(r"\bANSWER:\s*(\d+)\b", res.stdout)
    status = status_match.group(1) if status_match else "UNKNOWN"
    answers = int(answer_match.group(1)) if answer_match else 0
    if status == "NOERROR" and answers >= 1:
        return True, dur, None
    return False, None, f"dig @{gateway} status={status} answers={answers}"


def probe_https():
    t0 = time.monotonic()
    try:
        res = subprocess.run(
            [CURL, "-sS", "-o", "/dev/null", "-m", "5", "-w", "%{http_code}", HTTPS_URL],
            capture_output=True, text=True, timeout=6,
        )
        dur = time.monotonic() - t0
    except Exception as exc:
        return False, None, f"curl ({type(exc).__name__})"
    code = res.stdout.strip()
    if res.returncode == 0 and code == "204":
        return True, dur, None
    detail = first_line(res.stderr)
    return False, None, f"curl rc={res.returncode} http={code or 'none'}" + (f": {detail}" if detail else "")


def get_public_ip(interface):
    """Return (ipv4, error) from Cloudflare's trace endpoint bound to `interface`."""
    try:
        res = subprocess.run(
            [CURL, "-sS", "-m", "4", "--interface", interface, TRACE_URL],
            capture_output=True, text=True, timeout=5,
        )
    except Exception as exc:
        return None, f"curl trace ({type(exc).__name__})"
    if res.returncode != 0:
        return None, f"curl trace rc={res.returncode}"
    ip = None
    for line in (res.stdout or "").splitlines():
        if line.startswith("ip="):
            ip = line[3:].strip()
            break
    if not ip:
        return None, "curl trace missing ip="
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return None, "curl trace ip not parseable"
    if addr.version != 4:
        return None, "curl trace ip not IPv4"
    return str(addr), None


def _cymru_lines(server, host):
    """Run a dig TXT query and return every answer line without quotes ([] on failure)."""
    res = subprocess.run(
        [DIG, *server, "+short", "+time=2", "+tries=2", "TXT", host],
        capture_output=True, text=True, timeout=5,
    )
    if res.returncode != 0:
        return []
    return [line.strip().strip('"')
            for line in (res.stdout or "").splitlines()
            if line.strip() and not line.strip().startswith(";")]


def _lookup_as_name(server, asn):
    """Return the AS name for an ASN via Team Cymru, or "" when unavailable."""
    try:
        lines = _cymru_lines(server, f"AS{asn}.asn.cymru.com")
    except Exception:
        return ""
    if lines:
        parts = [f.strip() for f in lines[0].split("|")]
        if len(parts) >= 5:
            return re.sub(r", [A-Z]{2}$", "", parts[4]).strip()
    return ""


def _prefix_len(fields):
    """Prefix length from the 2nd '|' field (e.g. '1.2.3.0/24'), or -1 when unparsable."""
    if len(fields) < 2 or "/" not in fields[1]:
        return -1
    tail = fields[1].split("/", 1)[1]
    return int(tail) if tail.isdigit() else -1


def lookup_asn(ip, gateway=None):
    """Return (asn, as_name, error) for an IPv4 address via Team Cymru DNS."""
    server = [f"@{gateway}"] if gateway else []
    reverse = ".".join(reversed(ip.split("."))) + ".origin.asn.cymru.com"
    try:
        lines = _cymru_lines(server, reverse)
    except Exception as exc:
        return None, None, f"dig origin lookup ({type(exc).__name__})"
    if not lines:
        return None, None, "dig origin lookup: no answer"
    # One line per covering BGP prefix, in varying order: take the most specific route.
    # Ties or unparsable prefixes keep the first such line.
    best, best_len = None, None
    for line in lines:
        plen = _prefix_len([f.strip() for f in line.split("|")])
        if best is None or plen > best_len:
            best, best_len = line, plen
    fields = [f.strip() for f in best.split("|")]
    asn_tokens = fields[0].split() if fields else []
    if not asn_tokens or not asn_tokens[0].isdigit():
        return None, None, "dig origin lookup: no valid ASN"
    asn = int(asn_tokens[0])
    return asn, _lookup_as_name(server, asn), None


def read_state(path):
    """Load the provider cache JSON; a missing or broken file yields an empty dict."""
    if not path:
        return {}
    try:
        with open(Path(path).expanduser(), encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    if isinstance(data.get("asn"), bool) or not isinstance(data.get("asn"), int):
        return {}
    if not isinstance(data.get("ip"), str) or not isinstance(data.get("as_name"), str):
        return {}
    return data


def write_state(path, state):
    path = Path(path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f"{path.name}.tmp"
    with tmp_path.open("w", encoding="utf-8") as fh:
        json.dump(state, fh)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_path, path)


def resolve_provider(interface, gateway=None, state_path=None):
    """Return (info, ok, error). `info` is the cached dict when known, else None."""
    cache = read_state(state_path)
    ip, err = get_public_ip(interface)
    if not ip:
        return (cache or None), False, err or "no public IP"
    if cache.get("ip") == ip and cache.get("asn"):
        cached = dict(cache)
        if not cached["as_name"]:
            # The ASN is known, so the lookup still counts as successful; just retry the name.
            name = _lookup_as_name([f"@{gateway}"] if gateway else [], cached["asn"])
            if name:
                cached["as_name"] = name
                cached["provider"] = (PROVIDER_NAMES.get(cached["asn"]) or name
                                      or f"AS{cached['asn']}")
                if state_path:
                    try:
                        write_state(state_path, cached)
                    except Exception as exc:
                        log(f"state write failed: {exc}")
        cached["provider"] = PROVIDER_NAMES.get(cached["asn"]) or cached["as_name"] or f"AS{cached['asn']}"
        return cached, True, None
    asn, as_name, err = lookup_asn(ip, gateway)
    if asn is None:
        return (cache or None), False, err
    provider = PROVIDER_NAMES.get(asn) or as_name or f"AS{asn}"
    info = {"ip": ip, "asn": asn, "as_name": as_name, "provider": provider}
    if state_path:
        try:
            write_state(state_path, info)
        except Exception as exc:
            log(f"state write failed: {exc}")
    return info, True, None


def safe_run(fn, *args):
    try:
        return fn(*args)
    except Exception as exc:
        return False, None, f"unexpected error ({type(exc).__name__})"


def escape_label(value):
    return (str(value)
            .replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("\n", "\\n"))


def render(results, last_run, provider=None, provider_ok=False):
    success_lines = [
        f'network_probe_success{{probe="{name}"}} {1 if results[name][0] else 0}'
        for name in PROBES
    ]
    duration_lines = [
        f'network_probe_duration_seconds{{probe="{name}"}} {results[name][1]:.6f}'
        for name in PROBES
        if results[name][0] and results[name][1] is not None
    ]
    provider_info_lines = []
    if provider:
        provider_info_lines = [
            'network_wan_provider_info{{asn="{asn}",provider="{provider}",as_name="{as_name}"}} 1'.format(
                asn=escape_label(provider.get("asn", "")),
                provider=escape_label(provider.get("provider", "")),
                as_name=escape_label((provider.get("as_name") or "")[:100]),
            )
        ]
    families = [
        ("network_probe_success", "Whether the network probe succeeded (1) or failed (0).", success_lines),
        ("network_probe_duration_seconds",
         "Round-trip (ping) or wall-clock (dns, https) time of the last successful probe in seconds.",
         duration_lines),
        ("network_probe_last_run_seconds", "Unix timestamp of the last network probe run.",
         [f"network_probe_last_run_seconds {int(last_run)}"]),
        ("network_wan_provider_info",
         "Active internet provider (current or cached), labelled by ASN, short name and full AS name.",
         provider_info_lines),
        ("network_wan_provider_lookup_success",
         "Whether the active-provider lookup succeeded (1) or failed (0).",
         [f"network_wan_provider_lookup_success {1 if provider_ok else 0}"]),
    ]
    out = []
    for name, help_text, samples in families:
        if samples:
            out += [f"# HELP {name} {help_text}", f"# TYPE {name} gauge", *samples]
    return "\n".join(out) + "\n"


def write_atomic(output_path, content):
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output_path.parent / f"{output_path.name}.tmp"
    with tmp_path.open("w", encoding="utf-8") as fh:
        fh.write(content)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_path, output_path)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Export LAN/WAN/DNS/HTTPS probe metrics to node_exporter textfile.")
    parser.add_argument("output", nargs="?", help="Destination .prom file path (required unless --dry-run).")
    parser.add_argument("--dry-run", action="store_true", help="Print Prometheus metrics to stdout instead of writing.")
    parser.add_argument(
        "--interface", default=DEFAULT_INTERFACE,
        help=f"Network interface to bind probes and gateway lookup to (default: {DEFAULT_INTERFACE}).",
    )
    parser.add_argument(
        "--state", default=None,
        help="Optional JSON state file caching the active provider by public IP (no cache when unset).",
    )
    args = parser.parse_args(argv)
    if not args.dry_run and not args.output:
        parser.error("output path is required unless --dry-run is set")

    interface = args.interface
    gateway, route_err = get_default_gateway(interface)
    if route_err:
        log(route_err)

    tasks = {
        "router": (probe_router, gateway, interface),
        "internet": (probe_internet, interface),
        "dns": (probe_dns, gateway),
        "https": (probe_https,),
        "provider": (resolve_provider, interface, gateway, args.state),
    }
    results = {}
    with ThreadPoolExecutor(max_workers=len(PROBES) + 1) as pool:
        futures = {name: pool.submit(safe_run, *spec) for name, spec in tasks.items()}
        for name in PROBES:
            ok, dur, err = futures[name].result()
            results[name] = (ok, dur)
            if not ok:
                log(f"{name} failed: {err}")
        provider, provider_ok, provider_err = futures["provider"].result()
        if not provider_ok:
            log(f"provider failed: {provider_err}")

    text = render(results, time.time(), provider=provider, provider_ok=provider_ok)
    if args.dry_run:
        sys.stdout.write(text)
    else:
        write_atomic(Path(args.output).expanduser(), text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
