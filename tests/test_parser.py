"""Parser tests against sanitized pages from a real BGW210-700 (firmware 4.28.8).
Runs with plain `python tests/test_parser.py` (no Home Assistant needed) or pytest."""

import importlib.util
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIX = Path(__file__).resolve().parent / "fixtures"

_spec = importlib.util.spec_from_file_location("bgw_parser", ROOT / "custom_components/att_bgw/parser.py")
p = importlib.util.module_from_spec(_spec)
sys.modules["bgw_parser"] = p
_spec.loader.exec_module(p)

_churn = importlib.util.spec_from_file_location("bgw_churn", ROOT / "custom_components/att_bgw/churn.py")
c = importlib.util.module_from_spec(_churn)
sys.modules["bgw_churn"] = c
_churn.loader.exec_module(c)


def page(name: str) -> str:
    return (FIX / f"{name}.html").read_text(encoding="utf-8")


def test_sysinfo():
    s = p.parse_sysinfo(page("sysinfo"))
    assert (s.manufacturer, s.model, s.serial) == ("ARRIS", "BGW210-700", "R00000000000000")
    assert s.software_version == "4.28.8"
    assert s.uptime == timedelta(days=5, minutes=30, seconds=14)
    assert s.clock == datetime(2026, 10, 25, 7, 42, 42)
    assert s.mac.count(":") == 5


def test_broadband():
    b = p.parse_broadband(page("broadbandstatistics"))
    assert (b.connection, b.source, b.line_state, b.duplex) == ("Up", "ETHERNET", "Up", "full")
    assert b.link_speed_mbps == 1000 and b.mtu == 1500
    assert b.ipv4.startswith("203.0.113.") and b.gateway_ipv4.startswith("203.0.113.")
    assert b.ipv6.startswith("2001:db8::") and b.ipv6_status == "Available"
    assert b.counters["Receive Bytes"] == 375255001720
    assert b.counters["Transmit Bytes"] == 341168898709
    assert {"Receive Errors", "Transmit Errors", "Receive Drops", "Transmit Drops"} <= b.counters.keys()


def test_lan():
    lan = p.parse_lan(page("lanstatistics"))
    assert lan.gateway_ip == "10.20.30.254" and lan.dhcp_server is False
    assert (lan.active_devices, lan.inactive_devices) == (53, 85)
    assert [(x.port, x.up, x.speed_bps) for x in lan.ports] == [
        (1, False, 0), (2, True, 1_000_000_000), (3, False, 0), (4, False, 0)
    ]


def test_devices():
    devs = p.parse_devices(page("devices"))
    assert len(devs) == 133
    assert sum(d.online for d in devs) == 52
    assert sum(bool(d.ip) for d in devs) == 56
    assert all(d.mac.count(":") == 5 for d in devs) and len({d.mac for d in devs}) == 133
    assert all(d.last_activity for d in devs)
    assert {d.connection for d in devs} == {"Ethernet LAN-2", "Ethernet LAN-3", "Ethernet LAN-4"}
    assert not any(d.name for d in devs)  # this gateway doesn't run DHCP, so it knows no names
    first = devs[0]
    assert first.online and first.allocation == "static" and first.ip.startswith("10.20.30.")
    assert len(first.ipv6) == 2


def test_nat():
    nat = p.parse_nat(page("nattable"))
    assert (nat.available, nat.in_use, nat.used_percent) == (8192, 510, 6.2)
    for bad in ("<html>Access Code Required</html>", page("nattable").replace("in use", "busy")):
        try:
            p.parse_nat(bad)
        except p.ParseError:
            continue
        raise AssertionError("parse_nat accepted a page without the session summary")


def test_nat_sessions():
    table = p.summarize_nat(p.parse_nat_sessions(page("nattable")))
    assert (table.tcp, table.udp, table.other) == (5, 3, 1)
    assert (table.ipv4_sessions, table.ipv6_sessions) == (7, 2)
    assert table.tcp_states == {"ESTABLISHED": 4, "TIME_WAIT": 1}
    assert table.top_ports == [("443/tcp", 4), ("53/udp", 2), ("443/udp", 1), ("80/tcp", 1)]
    assert p.summarize_nat([], top=10).top_ports == []


def test_nat_sessions_columns_by_name():
    original = page("nattable")
    swapped = original.replace('<th scope="col">Protocol</th>', '<th scope="col">TMP</th>')
    swapped = swapped.replace('<th scope="col">TCP State</th>', '<th scope="col">Protocol</th>')
    swapped = swapped.replace('<th scope="col">TMP</th>', '<th scope="col">TCP State</th>')
    swapped = re.sub(r"<td>(tcp|udp|icmp)</td>(<td>\d+</td><td>\d+</td>)<td>([^<]*)</td>",
                     r"<td>\3</td>\2<td>\1</td>", swapped)
    assert p.parse_nat_sessions(swapped) == p.parse_nat_sessions(original)
    # the key leaves out what changes while a session lives
    later = original.replace("13849", "13000").replace("TIME_WAIT", "close-wait")
    keys = lambda t: [s.key for s in p.parse_nat_sessions(t)]
    assert keys(later) == keys(original) and len(set(keys(original))) == 9
    assert "CLOSE_WAIT" in p.summarize_nat(p.parse_nat_sessions(later)).tcp_states


def test_nat_sessions_bad_pages():
    original = page("nattable")
    empty = re.sub(r"<tbody>.*</tbody>", "<tbody></tbody>", original, flags=re.S)
    for bad in (
        "<html>Access Code Required</html>",
        original.replace("nattable connections", "something else"),
        original.replace(">TCP State<", ">State<"),
        empty,  # the summary still says 510 in use
    ):
        try:
            p.parse_nat_sessions(bad)
        except p.ParseError:
            continue
        raise AssertionError("parse_nat_sessions accepted a page it can't read")
    assert p.parse_nat_sessions(empty.replace("<td>510", "<td>0")) == []


def test_churn():
    churn = c.NatChurn()
    assert churn.update({1, 2, 3}, 100.0) == c.Churn(0, 0, None)  # only the starting point
    assert churn.update({2, 3, 4, 5}, 160.0) == c.Churn(2, 1, 2.0)
    assert churn.update({2, 3, 4, 5}, 220.0) == c.Churn(2, 1, 0.0)
    assert churn.update({6, 7, 8}, 820.0) == c.Churn(5, 5, 0.3)  # a longer gap, after failed reads
    churn.reset()
    assert churn.update({9}, 900.0) == c.Churn(0, 0, None)


def test_names_and_bad_pages():
    row = '<th scope="row">{}</th><td>{}</td>'
    html_ = "LAN-side device" + "".join(
        row.format(k, v) for k, v in [
            ("MAC Address", "AA:BB:CC:DD:EE:01"), ("IPv4 Address / Name", "10.0.0.5 / printer"),
            ("Status", "on"), ("MAC Address", "aa:bb:cc:dd:ee:02"), ("Name", "doorbell"), ("Status", "off"),
            ("MAC Address", "aa:bb:cc:dd:ee:03"), ("Name", "unknownaabbccddee03"),
        ]
    )
    a, b, c = p.parse_devices(html_)
    assert (a.mac, a.ip, a.name, a.online) == ("aa:bb:cc:dd:ee:01", "10.0.0.5", "printer", True)
    assert (b.ip, b.name, b.online) == ("", "doorbell", False)
    assert c.name == ""
    for fn in (p.parse_sysinfo, p.parse_broadband, p.parse_devices):
        try:
            fn("<html>login page</html>")
        except p.ParseError:
            continue
        raise AssertionError(f"{fn.__name__} accepted a non-BGW page")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
    print("OK")
