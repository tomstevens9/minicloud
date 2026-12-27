"""Finds the addresses of this machine, which tasks may not connect to."""

import socket
from pathlib import Path

_IPV4 = Path("/proc/net/fib_trie")
_IPV6 = Path("/proc/net/if_inet6")


def own_addresses() -> frozenset[str]:
    """All but those that only the machine itself can use, which are different in a container."""
    found = _parse_ipv4(_IPV4.read_text())
    if _IPV6.exists():
        found |= _parse_ipv6(_IPV6.read_text())
    return found


def _parse_ipv4(table: str) -> frozenset[str]:
    """In the kernel's routing table, an address is above the line that says what it is for."""
    found = set()
    address = ""
    for line in table.splitlines():
        kind, _, rest = line.strip().partition(" ")
        if kind == "|--":
            address = rest
        elif rest == "host LOCAL" and not address.startswith("127."):
            found.add(address)
    return frozenset(found)


def _parse_ipv6(table: str) -> frozenset[str]:
    """Each line starts with an address, as 32 digits."""
    addresses = (bytes.fromhex(line.split()[0]) for line in table.splitlines())
    found = {socket.inet_ntop(socket.AF_INET6, address) for address in addresses}
    return frozenset(found - {"::1"})
