"""The camera's network: it must be its own, and Home Assistant's address on it."""

from __future__ import annotations

import ipaddress

import pytest

from dashcam_sync.errors import ConfigError
from dashcam_sync.netblock import (
    camera_network,
    check_overlap,
    default_subnet,
    parse_networks,
    pick_host,
)

HOME = [ipaddress.IPv4Network("192.168.0.0/24")]


def test_defaults_are_the_cameras_24_and_its_top_address() -> None:
    net = camera_network("192.168.200.1")
    assert str(net.network) == "192.168.200.0/24"
    assert str(net.host) == "192.168.200.254"
    assert net.static_address == "192.168.200.254/24"
    assert str(default_subnet("10.42.7.9")) == "10.42.7.0/24"


def test_the_top_address_is_skipped_when_it_is_the_cameras() -> None:
    net = camera_network("192.168.200.254")
    assert str(net.host) == "192.168.200.253"
    assert (
        str(pick_host(ipaddress.IPv4Network("10.0.0.0/30"), ipaddress.IPv4Address("10.0.0.2")))
        == "10.0.0.1"
    )


def test_subnet_and_address_options_are_used_and_checked() -> None:
    net = camera_network("10.9.0.1", "10.9.0.0/16", "10.9.255.1")
    assert net.static_address == "10.9.255.1/16"
    # Written with a prefix (as older versions stored it), only the address is used.
    assert (
        camera_network("10.9.0.1", "10.9.0.0/16", "10.9.255.1/32").static_address == "10.9.255.1/16"
    )
    # Any address inside the subnet with its prefix means that subnet.
    assert str(camera_network("10.9.0.1", "10.9.3.3/16").network) == "10.9.0.0/16"


@pytest.mark.parametrize(
    ("camera", "subnet", "address", "message"),
    [
        ("192.168.1.1", "192.168.2.0/24", None, "not a usable address"),  # camera outside
        ("192.168.2.0", "192.168.2.0/24", None, "not a usable address"),  # network address
        (
            "192.168.2.1",
            "192.168.2.0/24",
            "192.168.3.9",
            "not a usable address in the camera subnet",
        ),
        ("192.168.2.1", "192.168.2.0/24", "192.168.2.1", "cannot share"),
        ("192.168.2.1", "192.168.2.0/31", None, "between /8 and /30"),
        ("192.168.2.1", "nonsense", None, "not an IPv4 network"),
        ("camera.local", None, None, "not an IPv4 address"),
        ("192.168.2.1", None, "nope", "not an IPv4 address"),
    ],
)
def test_inconsistent_settings_say_what_is_wrong(
    camera: str, subnet: str | None, address: str | None, message: str
) -> None:
    with pytest.raises(ConfigError, match=message):
        camera_network(camera, subnet, address)


def test_a_camera_network_of_its_own_is_clear() -> None:
    report = check_overlap(camera_network("192.168.200.1"), HOME)
    assert not report.blocked and report.result == "no_overlap" and report.conflicts == []
    assert report.as_dict()["static_address"] == "192.168.200.254/24"


def test_a_camera_network_inside_the_home_network_is_refused_and_says_why() -> None:
    """The real case: an SGK camera on 192.168.0.1 with a home network on 192.168.0.0/24."""
    report = check_overlap(camera_network("192.168.0.1"), HOME)
    assert report.blocked and report.result == "subnet_overlap"
    assert report.conflicts == ["192.168.0.0/24 (home network)"]
    message = report.message()
    assert "192.168.0.0/24 overlaps 192.168.0.0/24 (home network)" in message
    assert "change the camera's Wi-Fi network" in message
    assert report.as_dict()["message"] == message and report.as_dict()["blocked"] is True


def test_a_partial_overlap_counts_too() -> None:
    """A /16 camera network that contains the home /24, and a /24 inside a home /16."""
    assert check_overlap(camera_network("192.168.7.1", "192.168.0.0/16"), HOME).blocked
    assert check_overlap(camera_network("10.1.2.1"), [ipaddress.IPv4Network("10.1.0.0/16")]).blocked


def test_home_assistants_own_networks_are_off_limits() -> None:
    report = check_overlap(camera_network("172.30.33.1"), [])
    assert report.blocked and "app network" in report.conflicts[0]


def test_parse_networks_skips_garbage_and_ipv6() -> None:
    assert parse_networks(["192.168.1.10/24", "fe80::1/64", "junk"]) == [
        ipaddress.IPv4Network("192.168.1.0/24")
    ]
