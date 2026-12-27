"""Polls the gateway's status pages and keeps the derived state (rates, names, known MACs)."""

from __future__ import annotations

import asyncio
import logging
import socket
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import aiohttp

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_create_clientsession, async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .churn import Churn, NatChurn
from .client import AccessCodeRejected, GatewayClient, LoginError
from .const import (
    CONF_ACCESS_CODE,
    CONF_NAT_INTERVAL,
    CONF_REVERSE_DNS,
    CONF_SCAN_INTERVAL,
    DEFAULT_NAT_INTERVAL,
    DEFAULT_REVERSE_DNS,
    DEFAULT_SCAN_INTERVAL,
    DNS_CACHE,
    DOMAIN,
    EVENT_NEW_DEVICE,
    NAT_TIMEOUT,
    REQUEST_TIMEOUT,
)
from .parser import (
    Broadband,
    Lan,
    LanDevice,
    Nat,
    NatSession,
    NatTable,
    ParseError,
    SystemInfo,
    parse_broadband,
    parse_devices,
    parse_lan,
    parse_nat,
    parse_nat_sessions,
    parse_sysinfo,
    summarize_nat,
)

_LOGGER = logging.getLogger(__name__)


async def fetch_page(session: aiohttp.ClientSession, host: str, page: str) -> str:
    async with session.get(
        f"http://{host}/cgi-bin/{page}.ha", timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT)
    ) as resp:
        resp.raise_for_status()
        return await resp.text(errors="replace")


async def fetch_sysinfo(session: aiohttp.ClientSession, host: str) -> SystemInfo:
    return parse_sysinfo(await fetch_page(session, host, "sysinfo"))


@dataclass
class NatDetail:
    """From the session list: what is in the table now, and how much has come and gone."""

    counts: NatTable
    churn: Churn


@dataclass
class BgwData:
    sysinfo: SystemInfo
    broadband: Broadband
    lan: Lan
    devices: dict[str, LanDevice]  # by MAC
    names: dict[str, str]  # MAC -> best name (reverse DNS, else gateway name)
    download_mbps: float | None = None
    upload_mbps: float | None = None
    last_boot: datetime | None = None
    new_macs: list[str] = field(default_factory=list)
    nat: Nat | None = None  # needs the access code
    nat_table: NatDetail | None = None  # same page, the session list


class BgwCoordinator(DataUpdateCoordinator[BgwData]):
    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(
                seconds=entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
            ),
        )
        self.host: str = entry.data[CONF_HOST]
        self._session = async_get_clientsession(hass)
        self._store: Store[list[str]] = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}.known_macs")
        self.known_macs: set[str] | None = None  # None until loaded; empty store = first run
        self._dns: dict[str, tuple[str, float]] = {}  # ip -> (name, resolved at)
        self._last_counters: tuple[int, int, float] | None = None  # rx, tx, monotonic

        self.nat_client: GatewayClient | None = None
        if code := entry.data.get(CONF_ACCESS_CODE):
            # its own session for the login cookie; Home Assistant detaches it when the entry unloads
            session = async_create_clientsession(hass, cookie_jar=aiohttp.CookieJar(unsafe=True))
            self.nat_client = GatewayClient(session, self.host, code)
        self._nat: Nat | None = None
        self._nat_table: NatDetail | None = None
        self._nat_interval: int = entry.options.get(CONF_NAT_INTERVAL, DEFAULT_NAT_INTERVAL)
        self._nat_due = 0.0  # monotonic
        self._churn = NatChurn()
        self._uptime: timedelta | None = None
        self._nat_list_failing = False
        self._nat_failing = False
        self._nat_rejected = False
        self._nat_task: asyncio.Task[None] | None = None
        self._gateway = asyncio.Lock()  # one conversation with the gateway at a time

    async def async_load_known(self) -> None:
        stored = await self._store.async_load()
        self.known_macs = set(stored) if stored is not None else None

    async def _async_update_data(self) -> BgwData:
        try:
            # one page at a time: the gateway's web server is slow under parallel load
            async with self._gateway:
                pages = {p: await fetch_page(self._session, self.host, p)
                         for p in ("sysinfo", "broadbandstatistics", "lanstatistics", "devices")}
            sysinfo = parse_sysinfo(pages["sysinfo"])
            broadband = parse_broadband(pages["broadbandstatistics"])
            lan = parse_lan(pages["lanstatistics"])
            devices = {d.mac: d for d in parse_devices(pages["devices"])}
        except (aiohttp.ClientError, TimeoutError) as err:
            self._forget_nat()
            raise UpdateFailed(f"Gateway at {self.host} not reachable: {err}") from err
        except ParseError as err:
            self._forget_nat()
            raise UpdateFailed(f"Unexpected page from {self.host}: {err}") from err

        data = BgwData(sysinfo, broadband, lan, devices, names={})
        self._rates(data)
        self._boot_time(data)
        self._detect_reboot(sysinfo.uptime)
        self._start_nat_read()
        data.names = await self._names(devices)
        await self._detect_new(data)
        data.nat, data.nat_table = self._nat, self._nat_table  # last, so a read that finished during the awaits above is included
        return data

    # ---- derived values ---------------------------------------------------------

    def _rates(self, data: BgwData) -> None:
        rx = data.broadband.counters.get("Receive Bytes")
        tx = data.broadband.counters.get("Transmit Bytes")
        now = time.monotonic()
        if rx is None or tx is None:
            return
        if self._last_counters:
            prx, ptx, pt = self._last_counters
            dt = now - pt
            if dt > 0 and rx >= prx and tx >= ptx:  # counters reset on reboot: skip that sample
                data.download_mbps = round((rx - prx) * 8 / dt / 1e6, 2)
                data.upload_mbps = round((tx - ptx) * 8 / dt / 1e6, 2)
        self._last_counters = (rx, tx, now)

    def _boot_time(self, data: BgwData) -> None:
        if not data.sysinfo.uptime:
            return
        boot = (dt_util.utcnow() - data.sysinfo.uptime).replace(second=0, microsecond=0)
        previous = self.data.last_boot if self.data else None
        # page timing jitters by a few seconds; keep the old value unless it really moved
        data.last_boot = previous if previous and abs(boot - previous) < timedelta(minutes=2) else boot

    def _forget_nat(self) -> None:
        """After an outage the last counts are old: drop them and read again with the next good poll."""
        self._nat, self._nat_table, self._nat_due = None, None, 0.0

    def _detect_reboot(self, uptime: timedelta | None) -> None:
        """A reboot empties the gateway's table: start the churn totals over."""
        if uptime is None:
            return
        if self._uptime is not None and uptime < self._uptime:
            self._churn.reset()
            self._forget_nat()
        self._uptime = uptime

    def _start_nat_read(self) -> None:
        """Read the session counts in the background, less often than the open pages, so a slow
        table page doesn't hold up this poll or setup."""
        if self.nat_client is None or self._nat_rejected or time.monotonic() < self._nat_due:
            return
        if self._nat_task and not self._nat_task.done():
            return
        self._nat_due = time.monotonic() + self._nat_interval - 5  # slack, so poll jitter doesn't add a cycle
        self._nat_task = self.config_entry.async_create_background_task(
            self.hass, self._read_nat(), f"{DOMAIN} NAT table", eager_start=False
        )

    async def _read_nat(self) -> None:
        nat: Nat | None = None
        detail: NatDetail | None = None
        try:
            # one deadline for the whole read, login included: the next poll waits behind it
            async with self._gateway, asyncio.timeout(NAT_TIMEOUT):
                page = await self.nat_client.fetch_nat_page()
            read_at = time.monotonic()
            nat = parse_nat(page)
        except AccessCodeRejected:
            # no retries with a bad code; the reload after re-authentication starts over
            self._nat_rejected = True
            _LOGGER.warning("%s rejected the Device Access Code; NAT sensors stopped", self.host)
            self.config_entry.async_start_reauth(self.hass)
        except (aiohttp.ClientError, TimeoutError, LoginError, ParseError) as err:
            log = _LOGGER.debug if self._nat_failing else _LOGGER.warning
            log("Could not read the NAT table from %s: %s", self.host, str(err) or type(err).__name__)
            self._nat_failing = True
        else:
            if self._nat_failing:
                _LOGGER.info("Reading the NAT table from %s works again", self.host)
            self._nat_failing = False
            detail = await self._nat_detail(page, read_at)
        self._nat, self._nat_table = nat, detail
        if self.data:
            self.data.nat, self.data.nat_table = nat, detail
            self.async_update_listeners()

    async def _nat_detail(self, page: str, read_at: float) -> NatDetail | None:
        """The session list. If only this can't be read, the summary sensors carry on."""
        try:
            # a full table is megabytes: parse it off the event loop
            counts, keys = await self.hass.async_add_executor_job(_read_sessions, page)
        except ParseError as err:
            log = _LOGGER.debug if self._nat_list_failing else _LOGGER.warning
            log("Could not read the NAT session list from %s: %s", self.host, err)
            self._nat_list_failing = True
            return None
        self._nat_list_failing = False
        return NatDetail(counts, self._churn.update(keys, read_at))

    async def _names(self, devices: dict[str, LanDevice]) -> dict[str, str]:
        names = {mac: d.name for mac, d in devices.items() if d.name}
        if not self.config_entry.options.get(CONF_REVERSE_DNS, DEFAULT_REVERSE_DNS):
            return names
        now = time.monotonic()
        todo = {d.ip for d in devices.values() if d.ip and (
            d.ip not in self._dns or now - self._dns[d.ip][1] > DNS_CACHE.total_seconds())}
        if todo:
            sem = asyncio.Semaphore(8)

            async def lookup(ip: str) -> None:
                async with sem:
                    self._dns[ip] = (await self.hass.async_add_executor_job(_reverse_dns, ip), now)

            await asyncio.gather(*(lookup(ip) for ip in todo))
        for mac, d in devices.items():
            if d.ip and (name := self._dns.get(d.ip, ("", 0))[0]):
                names[mac] = name
        return names

    def dns_name(self, ip: str) -> str:
        return self._dns.get(ip, ("", 0))[0] if ip else ""

    def device_rows(self, data: BgwData) -> list[dict]:
        """All devices as plain dicts, sorted by IPv4 - for dashboard tables. Field names match the
        old lan-devices poller (dns / bgw_name / status / ip_sort) so existing templates keep working."""
        rows = []
        for mac, d in data.devices.items():
            last = d.last_activity
            rows.append({
                "mac": mac, "ip": d.ip, "name": data.names.get(mac, ""), "dns": self.dns_name(d.ip),
                "bgw_name": d.name, "status": "on" if d.online else "off", "allocation": d.allocation,
                "connection": d.connection, "last_activity": last.strftime("%Y-%m-%d %H:%M") if last else "",
                "ipv6": len(d.ipv6), "ip_sort": _ip_sort(d.ip),
            })
        return sorted(rows, key=lambda r: (r["ip_sort"], r["mac"]))

    async def _detect_new(self, data: BgwData) -> None:
        macs = set(data.devices)
        if self.known_macs is None:  # first run ever: seed, don't announce the whole LAN
            self.known_macs = macs
            await self._store.async_save(sorted(macs))
            return
        data.new_macs = sorted(macs - self.known_macs)
        for mac in data.new_macs:
            d = data.devices[mac]
            self.hass.bus.async_fire(
                EVENT_NEW_DEVICE,
                {"mac": mac, "ip": d.ip, "name": data.names.get(mac, ""), "connection": d.connection,
                 "online": d.online, "gateway": self.host},
            )
            _LOGGER.info("New LAN device %s (%s) on %s", mac, data.names.get(mac) or d.ip or "no IPv4", d.connection)
        if data.new_macs:
            self.known_macs |= macs
            await self._store.async_save(sorted(self.known_macs))


def _read_sessions(page: str) -> tuple[NatTable, set[tuple[str, ...]]]:
    sessions: list[NatSession] = parse_nat_sessions(page)
    return summarize_nat(sessions), {s.key for s in sessions}


def _ip_sort(ip: str) -> int:
    try:
        return int.from_bytes(socket.inet_aton(ip), "big")
    except OSError:
        return 1 << 32  # devices without IPv4 sort last


def _reverse_dns(ip: str) -> str:
    try:
        name = socket.gethostbyaddr(ip)[0]
    except OSError:
        return ""
    # some resolvers (Pi-hole) answer unknown PTRs with the address itself
    return "" if name == ip else name.split(".")[0]
