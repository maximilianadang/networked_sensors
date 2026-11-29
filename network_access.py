"""Browser access discovery/reporting, without starting or changing services.

Keep this module and tests/test_network_access.py byte-for-byte identical in
networked_sensors and zed-x-one-rig. Each repository remains standalone.
"""
from __future__ import annotations

import ipaddress
import argparse
import json
import re
import shutil
import socket
import subprocess
import sys
from urllib.parse import urlunsplit


def tailscale_status() -> dict:
    executable = shutil.which("tailscale")
    if executable is None:
        return {"state": "not installed", "addresses": [], "name": ""}
    try:
        result = subprocess.run([executable, "status", "--json"], capture_output=True,
                                text=True, timeout=2, check=True)
        status = json.loads(result.stdout)
        node = status.get("Self") or {}
        state = status.get("BackendState", "unknown")
        addresses = node.get("TailscaleIPs") or status.get("TailscaleIPs") or []
        name = node.get("DNSName") or ""
        if (not isinstance(state, str) or not isinstance(name, str)
                or not isinstance(addresses, list) or any(not isinstance(ip, str) for ip in addresses)):
            raise ValueError("Invalid Tailscale status")
        addresses = list(dict.fromkeys(str(ipaddress.ip_address(ip)) for ip in addresses))
        name = name.rstrip(".").lower()
        if name and not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,251}[a-z0-9]", name):
            raise ValueError("Invalid Tailscale hostname")
        if state == "Running" and node.get("Online") is not True:
            state = "offline"
        return {"state": state, "addresses": addresses, "name": name}
    except (OSError, subprocess.SubprocessError, ValueError, AttributeError):
        return {"state": "unavailable (could not read local Tailscale status)", "addresses": [], "name": ""}


def network_addresses() -> list[str]:
    """Use Linux's interface list when available; socket fallbacks cover Mac/Windows."""
    candidates = []
    executable = shutil.which("ip")
    if executable:
        try:
            result = subprocess.run([executable, "-j", "-4", "address", "show", "up"],
                                    capture_output=True, text=True, timeout=2, check=True)
            candidates = [entry.get("local", "") for interface in json.loads(result.stdout)
                          for entry in interface.get("addr_info", []) if entry.get("family") == "inet"]
        except (OSError, subprocess.SubprocessError, ValueError, AttributeError, TypeError):
            pass
    if not candidates:
        try:
            candidates.extend(item[4][0] for item in socket.getaddrinfo(socket.gethostname(), None,
                                                                        socket.AF_INET, socket.SOCK_STREAM))
        except OSError:
            pass
        try:
            # UDP connect selects a route without sending any data.
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
                route.connect(("192.0.2.1", 9))
                candidates.append(route.getsockname()[0])
        except OSError:
            pass
    addresses = set()
    for candidate in candidates:
        try:
            address = ipaddress.ip_address(candidate)
        except ValueError:
            continue
        if not (address.is_loopback or address.is_unspecified or address.is_link_local or address.is_multicast):
            addresses.add(str(address))
    return sorted(addresses)


def tailscale_host(status: dict | None = None) -> tuple[str, str]:
    """Strict opt-in sharing: never silently fall back to another interface."""
    status = tailscale_status() if status is None else status
    if status["state"] != "Running":
        raise ValueError(f"Tailscale sharing unavailable: {status['state']}. Connect/sign in before using --share.")
    host = next((ip for ip in status["addresses"] if ":" not in ip), None)
    if host is None:
        raise ValueError("Tailscale has no IPv4 address on this computer")
    return host, status["name"]


def browser_url(host: str, port: int, *, query: str = "", fragment: str = "") -> str:
    authority = f"{'[' + host + ']' if ':' in host else host}:{port}"
    return urlunsplit(("http", authority, "/", query, fragment))


def startup_message(host: str, port: int, *, label: str = "Dashboard",
                    query: str = "", fragment: str = "", local_port: int | None = None,
                    status: dict | None = None, stop_hint: str | None = None) -> str:
    tailscale = tailscale_status() if status is None else status
    def url(address, url_port=port):
        return browser_url(address, url_port, query=query, fragment=fragment)
    wildcard = host in ("0.0.0.0", "")
    local_host = "127.0.0.1" if wildcard or local_port is not None else host
    lines = [f"{label} is running.", f"  This computer: {url(local_host, local_port or port)}"]
    if wildcard:
        for address in network_addresses():
            if address not in tailscale["addresses"]:
                lines.append(f"  Local network: {url(address)}")
    elif local_port is not None and host not in tailscale["addresses"] and host not in ("127.0.0.1", "localhost"):
        lines.append(f"  Local network: {url(host)}")
    lines.append(f"  Tailscale: {tailscale['state']}")
    if tailscale["state"] == "Running":
        # The current HTTP server binds IPv4. Do not advertise its IPv6 peer IP.
        usable = [address for address in tailscale["addresses"]
                  if ":" not in address and (wildcard or address == host)]
        if usable:
            lines.append(f"  Other computer via Tailscale: {url(usable[0])}")
            if tailscale["name"]:
                lines.append(f"  Tailscale hostname: {url(tailscale['name'])}")
            lines.append("  The other computer must be connected to your Tailscale network and permitted to access this computer.")
        else:
            lines.append("  To allow Tailscale browser access, launch with --share.")
    elif tailscale["state"] in ("Stopped", "NeedsLogin", "Starting", "offline"):
        lines.append("  Connect/sign in to Tailscale for access from another network.")
    if fragment:
        lines.append("  Copy the complete access link, including its #fragment, to other viewers.")
    lines.append(stop_hint or f"Press Ctrl+C in this terminal to stop the {label.lower()}.")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tailscale-host", action="store_true", help="Print the sharing IPv4 address and hostname; no services started")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--local-port", type=int)
    parser.add_argument("--label", default="Dashboard")
    parser.add_argument("--query", default="")
    parser.add_argument("--fragment-stdin", action="store_true", help="Read private access-link fragment from stdin")
    parser.add_argument("--stop-hint")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535 or (args.local_port is not None and not 1 <= args.local_port <= 65535):
        parser.error("Ports must be between 1 and 65535")
    if args.tailscale_host:
        try:
            host, name = tailscale_host()
        except ValueError as error:
            raise SystemExit(str(error))
        print(host, name or "-")
    else:
        print(startup_message(args.host, args.port, label=args.label, query=args.query,
                              fragment=sys.stdin.read().strip() if args.fragment_stdin else "",
                              local_port=args.local_port, stop_hint=args.stop_hint))


if __name__ == "__main__":
    main()
