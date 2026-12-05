"""The camera's network, and the check that it stays clear of the home network.

A hotspot camera runs its own small network (usually a /24 such as 192.168.0.0/24),
and Home Assistant joins it with a fixed address on that network, no gateway and no
DNS, so the default route and name resolution stay on the home network.

That only works when the camera's network is its own: if it overlaps a network Home
Assistant is already on, the same addresses would point two ways and Home Assistant
could lose devices at home, or never reach the camera. So a camera whose network
overlaps one Home Assistant uses is not supported: the app says which networks clash
and leaves the camera paused until its network is changed (in the camera's own app
or settings) or the camera's subnet option is corrected.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Literal

from .errors import ConfigError

IPv4Net = ipaddress.IPv4Network
IPv4Addr = ipaddress.IPv4Address

# Networks inside Home Assistant OS itself: the Supervisor's network for apps and
# Docker's bridge. A camera network there would clash with Home Assistant's own.
INTERNAL_NETWORKS: tuple[tuple[str, IPv4Net], ...] = (
    ("Home Assistant's app network", ipaddress.IPv4Network("172.30.32.0/23")),
    ("Home Assistant's Docker network", ipaddress.IPv4Network("172.30.232.0/23")),
)


@dataclass(frozen=True, slots=True)
class CameraNetwork:
    """The camera's network, the camera's address and Home Assistant's address on it."""

    network: IPv4Net
    camera: IPv4Addr
    host: IPv4Addr

    @property
    def static_address(self) -> str:
        """Home Assistant's address with the network's prefix, e.g. 192.168.0.254/24."""
        return f"{self.host}/{self.network.prefixlen}"

    def describe(self) -> str:
        return str(self.network)


def _address(text: str, what: str) -> IPv4Addr:
    try:
        return ipaddress.IPv4Address(text.strip())
    except ValueError as err:
        raise ConfigError(f"{what} is not an IPv4 address: {text}") from err


def default_subnet(camera_ip: str) -> IPv4Net:
    """The /24 around the camera: what nearly every dashcam uses."""
    camera = _address(camera_ip, "the camera's address")
    return ipaddress.IPv4Network(f"{camera}/24", strict=False)


def parse_subnet(text: str) -> IPv4Net:
    """``192.168.10.0/24`` (or any address inside it with the prefix) as a network."""
    try:
        network = ipaddress.IPv4Network(text.strip(), strict=False)
    except ValueError as err:
        raise ConfigError(
            f"the camera subnet is not an IPv4 network like 192.168.10.0/24: {text}"
        ) from err
    if not 8 <= network.prefixlen <= 30:
        raise ConfigError(f"the camera subnet must be between /8 and /30, not /{network.prefixlen}")
    return network


def parse_host_address(text: str) -> IPv4Addr:
    """Home Assistant's address, written with or without a prefix (the subnet's is used)."""
    return _address(text.split("/", 1)[0], "Home Assistant's address")


def _usable(network: IPv4Net, addr: IPv4Addr) -> bool:
    return addr in network and addr not in (network.network_address, network.broadcast_address)


def pick_host(network: IPv4Net, camera: IPv4Addr) -> IPv4Addr:
    """The highest usable address that is not the camera's.

    Cameras hand out DHCP leases from the bottom of their network (often .100 or .2
    upwards), so the top end is the least likely to be taken.
    """
    top = int(network.broadcast_address) - 1
    for value in (top, top - 1):
        candidate = IPv4Addr(value)
        if candidate != camera and _usable(network, candidate):
            return candidate
    raise ConfigError(f"no free address for Home Assistant in {network}")


def camera_network(
    camera_ip: str, subnet: str | None = None, static_address: str | None = None
) -> CameraNetwork:
    """The camera's network from the options, with every address checked against it."""
    camera = _address(camera_ip, "the camera's address")
    network = parse_subnet(subnet) if subnet else default_subnet(camera_ip)
    if not _usable(network, camera):
        raise ConfigError(f"the camera's address {camera} is not a usable address in {network}")
    if static_address:
        host = parse_host_address(static_address)
        if not _usable(network, host):
            raise ConfigError(
                f"Home Assistant's address {host} is not a usable address in the camera subnet {network}"
            )
        if host == camera:
            raise ConfigError("Home Assistant and the camera cannot share an address")
    else:
        host = pick_host(network, camera)
    return CameraNetwork(network=network, camera=camera, host=host)


def parse_networks(addresses: Iterable[str]) -> list[IPv4Net]:
    """Turn ``['192.168.1.10/24', ...]`` from /network/info into networks."""
    nets: list[IPv4Net] = []
    for text in addresses:
        try:
            iface = ipaddress.ip_interface(text)
        except ValueError:
            continue
        if isinstance(iface, ipaddress.IPv4Interface):
            nets.append(iface.network)
    return nets


# network_unknown: the Supervisor has not told the app Home Assistant's networks yet, so
# nothing can be compared. Blocked like an overlap until it has (never "clear" by default).
OverlapResult = Literal["no_overlap", "subnet_overlap", "network_unknown"]


@dataclass(slots=True)
class OverlapReport:
    """Whether the camera's network is clear of every network Home Assistant uses."""

    result: OverlapResult
    network: CameraNetwork
    home_networks: list[str] = field(default_factory=list)
    # The networks the camera's network overlaps, e.g. "192.168.0.0/24 (home network)".
    conflicts: list[str] = field(default_factory=list)

    @property
    def blocked(self) -> bool:
        return self.result != "no_overlap"

    def message(self) -> str:
        """What to tell the user, with the networks that clash."""
        if not self.blocked:
            return f"The camera's network {self.network.network} is clear of your home network."
        if self.result == "network_unknown":
            return (
                f"Home Assistant's networks are not known yet (the Supervisor has not answered), "
                f"so the camera's network {self.network.network} cannot be checked against them. "
                "It is checked again within a minute; try again then."
            )
        return (
            f"The camera's network {self.network.network} overlaps "
            f"{', '.join(self.conflicts)}. Dashcam Sync only supports a camera on a network "
            "of its own: change the camera's Wi-Fi network (its IP address or subnet, in the "
            "camera's app or settings) to one Home Assistant does not use, for example "
            "192.168.200.0/24, then set the camera's address and subnet here to match."
        )

    def as_dict(self) -> dict[str, object]:
        return {
            "result": self.result,
            "blocked": self.blocked,
            "subnet": str(self.network.network),
            "camera": str(self.network.camera),
            "home_address": str(self.network.host),
            "static_address": self.network.static_address,
            "home_networks": self.home_networks,
            "conflicts": self.conflicts,
            "message": self.message(),
        }


def check_overlap(
    network: CameraNetwork,
    home_networks: Iterable[IPv4Net],
    other_cameras: Iterable[tuple[str, IPv4Net]] = (),
) -> OverlapReport:
    """Does the camera's network overlap a network Home Assistant is on, or its own?

    ``other_cameras`` are the other hotspot cameras' networks, by name: two cameras on
    overlapping networks would give Home Assistant the same routes on two adapters.
    """
    homes = list(home_networks)
    conflicts = find_conflicts(network.network, homes, other_cameras)
    return OverlapReport(
        result="subnet_overlap" if conflicts else "no_overlap",
        network=network,
        home_networks=[str(n) for n in homes],
        conflicts=conflicts,
    )


def find_conflicts(
    network: IPv4Net,
    home_networks: Iterable[IPv4Net],
    other_cameras: Iterable[tuple[str, IPv4Net]] = (),
) -> list[str]:
    """The networks ``network`` overlaps, named, e.g. ``192.168.0.0/24 (home network)``."""
    conflicts = [f"{net} (home network)" for net in home_networks if network.overlaps(net)]
    conflicts += [f"{net} (camera {name})" for name, net in other_cameras if network.overlaps(net)]
    conflicts += [f"{net} ({name})" for name, net in INTERNAL_NETWORKS if network.overlaps(net)]
    return conflicts
