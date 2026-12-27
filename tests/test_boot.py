"""Boot test: set the integration up on the real Home Assistant core (latest release in CI), with the
device mocked, and fail on any error or deprecation warning it logs. Catches HA API changes that
hassfest and the unit tests can't. Run with `pip install homeassistant && python tests/test_boot.py`."""

import asyncio
import json
import logging
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import homeassistant.const as ha_const
from homeassistant import bootstrap, config_entries, core, loader
from homeassistant.helpers import device_registry as dr, entity_registry as er

ROOT = Path(__file__).resolve().parent.parent
SRC = Path(os.environ.get("BOOT_SRC", ROOT / "custom_components"))
DOMAIN = "att_bgw"
CODE = "boot-test-code"
problems: list[str] = []
logged: list[str] = []


class Collect(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        msg = record.getMessage()
        logged.append(msg)
        if record.levelno >= logging.WARNING and DOMAIN in msg + record.name and "has not been tested" not in msg:
            problems.append(f"{record.levelname}: {msg[:400]}")


def fail_if(condition: bool, message: str) -> None:
    if condition:
        problems.append(f"CHECK: {message}")


async def start_hass(config_dir: Path) -> core.HomeAssistant:
    hass = core.HomeAssistant(str(config_dir))
    hass.config.skip_pip = True
    hass.config_entries = config_entries.ConfigEntries(hass, {})
    loader.async_setup(hass)
    await bootstrap.async_load_base_functionality(hass)
    hass.set_state(core.CoreState.running)
    return hass


def make_entry(data: dict, options: dict) -> config_entries.ConfigEntry:
    return config_entries.ConfigEntry(
        domain=DOMAIN, title="boot test", version=1, minor_version=1, source="user", unique_id="boot-test",
        discovery_keys={}, subentries_data=None, data=data, options=options,
    )


def entities(hass: core.HomeAssistant, entry: config_entries.ConfigEntry) -> list[er.RegistryEntry]:
    return er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)


def devices(hass: core.HomeAssistant, entry: config_entries.ConfigEntry) -> list[dr.DeviceEntry]:
    return dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)


def check_available(hass: core.HomeAssistant, entry: config_entries.ConfigEntry, domain: str) -> None:
    enabled = [e for e in entities(hass, entry) if e.domain == domain and not e.disabled_by]
    fail_if(not enabled, f"no enabled {domain} entities")
    down = [e.entity_id for e in enabled if (s := hass.states.get(e.entity_id)) is None or s.state == "unavailable"]
    fail_if(bool(down), f"unavailable {domain}: {down[:5]}")


async def check_rename_and_reload(hass: core.HomeAssistant, entry: config_entries.ConfigEntry) -> None:
    """Registry edits re-add the entity, and that fails on some invalid device info (seen with via_device)."""
    ent = next(e for e in entities(hass, entry) if not e.disabled_by)
    new_id = f"{ent.domain}.boot_test_renamed"
    er.async_get(hass).async_update_entity(ent.entity_id, new_entity_id=new_id)
    await hass.async_block_till_done()
    fail_if(hass.states.get(new_id) is None, f"{ent.entity_id} was not re-added after a rename")
    fail_if(not await hass.config_entries.async_reload(entry.entry_id), "reload failed")
    await hass.async_block_till_done()


def run(main) -> None:
    logging.getLogger().addHandler(Collect())
    logging.getLogger().setLevel(logging.WARNING)
    logging.getLogger(f"custom_components.{DOMAIN}").setLevel(logging.DEBUG)
    config_dir = Path(tempfile.mkdtemp())
    try:
        shutil.copytree(SRC / DOMAIN, config_dir / "custom_components" / DOMAIN, ignore=shutil.ignore_patterns("__pycache__"))
        (config_dir / "custom_components" / "__init__.py").touch()
        manifest = config_dir / "custom_components" / DOMAIN / "manifest.json"
        # these would pull in the HTTP server (diagnostics), which isn't what's being tested
        manifest.write_text(json.dumps(json.loads(manifest.read_text()) | {"dependencies": []}))
        sys.path.insert(0, str(config_dir))
        asyncio.run(main(config_dir))
    finally:
        shutil.rmtree(config_dir, ignore_errors=True)
    print(f"Home Assistant {ha_const.__version__}")
    if problems:
        print("\n".join(problems))
        sys.exit(1)
    print("boot test passed")


def state(hass: core.HomeAssistant, entry: config_entries.ConfigEntry, key: str) -> str | None:
    ent = next((e for e in entities(hass, entry) if e.unique_id.endswith(f"_{key}")), None)
    return hass.states.get(ent.entity_id).state if ent else None


def reauth_flows(hass: core.HomeAssistant) -> list:
    return [f for f in hass.config_entries.flow.async_progress() if f["context"]["source"] == "reauth"]


def expect_problem(text: str) -> None:
    """Drop a warning the scenario is meant to cause, and fail if it never appeared."""
    found = [p for p in problems if text in p]
    fail_if(not found, f"expected a warning containing {text!r}")
    for p in found:
        problems.remove(p)


async def settle(hass: core.HomeAssistant) -> None:
    """Wait for the background NAT read too."""
    await hass.async_block_till_done(wait_background_tasks=True)


async def refresh_nat(hass: core.HomeAssistant, coordinator) -> None:
    coordinator._nat_due = 0
    await coordinator.async_refresh()
    await settle(hass)


async def check_nat_task(hass: core.HomeAssistant, entry: config_entries.ConfigEntry, gateway: dict) -> None:
    """The background read: outages, one request at a time, its deadline and unload."""
    coordinator_module = "custom_components.att_bgw.coordinator"
    coordinator = entry.runtime_data

    # an outage: the count from before it must not come back as current
    with patch(f"{coordinator_module}.fetch_page", AsyncMock(side_effect=TimeoutError)):
        await coordinator.async_refresh()
    expect_problem("Error fetching")
    gateway["hold"] = asyncio.Event()
    await coordinator.async_refresh()
    fail_if(state(hass, entry, "nat_sessions_in_use") != "unavailable", "NAT count from before an outage shown")

    # while that read is held: no second read, and the next poll waits its turn
    task = coordinator._nat_task
    coordinator._nat_due = 0
    coordinator._start_nat_read()
    fail_if(coordinator._nat_task is not task, "a second NAT read started while one was running")
    poll = asyncio.create_task(coordinator.async_refresh())
    await asyncio.wait([poll], timeout=0.2)
    fail_if(poll.done(), "polled the gateway during a NAT read")
    gateway["hold"].set()
    await poll
    await settle(hass)
    fail_if(state(hass, entry, "nat_sessions_in_use") != "510", "NAT count not back after an outage")

    # one deadline for the whole read, when polling and in a config flow
    gateway["hold"] = asyncio.Event()
    with patch(f"{coordinator_module}.NAT_TIMEOUT", 0.1):
        await refresh_nat_without_waiting(coordinator)
        await asyncio.wait([coordinator._nat_task], timeout=5)
    fail_if(not coordinator._nat_task.done(), "a hung NAT read has no deadline")
    expect_problem("Could not read the NAT table")

    flow = hass.config_entries.flow
    reconfigure = await flow.async_init(DOMAIN, context={"source": "reconfigure", "entry_id": entry.entry_id})
    with patch("custom_components.att_bgw.config_flow.NAT_TIMEOUT", 0.1):
        check = asyncio.create_task(flow.async_configure(
            reconfigure["flow_id"], {"host": "gw.test", "access_code": "changed"}
        ))
        await asyncio.wait([check], timeout=5)
    fail_if(not check.done() or check.result().get("errors") != {"base": "cannot_connect"},
            "a hung config flow login has no deadline")
    gateway["hold"].set()
    gateway["hold"] = None

    # re-authentication works while that Reconfigure dialog is still open
    reauth = await flow.async_init(
        DOMAIN, context={"source": "reauth", "entry_id": entry.entry_id, "unique_id": entry.unique_id}, data=entry.data
    )
    result = await flow.async_configure(reauth["flow_id"], {"access_code": "changed"})
    await settle(hass)
    fail_if(result.get("reason") != "reauth_successful", f"reauth beside a reconfigure dialog gave {result}")
    flow.async_abort(reconfigure["flow_id"])

    # unloading cancels a read in flight
    gateway["hold"] = asyncio.Event()
    coordinator = entry.runtime_data
    await refresh_nat_without_waiting(coordinator)
    task = coordinator._nat_task
    await hass.config_entries.async_unload(entry.entry_id)
    await asyncio.wait([task], timeout=1)
    fail_if(not task.cancelled(), "unload left the NAT read running")
    gateway["hold"].set()
    gateway["hold"] = None
    await hass.config_entries.async_setup(entry.entry_id)
    await settle(hass)


async def refresh_nat_without_waiting(coordinator) -> None:
    coordinator._nat_due = 0
    await coordinator.async_refresh()
    await asyncio.sleep(0.05)  # let the read reach the gateway


async def check_nat_table(hass: core.HomeAssistant, entry: config_entries.ConfigEntry, gateway: dict, original: str) -> None:
    """The session list sensors: counts, TCP states, churn, a broken list and a gateway reboot."""
    def got(*keys: str) -> list[str | None]:
        return [state(hass, entry, k) for k in keys]

    coordinator = entry.runtime_data
    counts = got(*(f"nat_sessions_{k}" for k in ("tcp", "udp", "other", "ipv4", "ipv6", "opened", "closed")))
    fail_if(counts != ["5", "3", "1", "7", "2", "0", "0"], f"NAT table sensor states {counts}")
    fail_if(got("nat_sessions_opened_per_minute") != ["unknown"], "churn rate known after one read")
    fail_if(got("nat_top_port", "nat_tcp_state_established", "nat_tcp_state_time_wait") != ["443/tcp", "4", "1"],
            "wrong top port or TCP state counts")

    # one session gone, one new, and a state not seen before
    gateway["page"] = original.replace("TIME_WAIT", "FIN_WAIT").replace("40004", "41004")
    await refresh_nat(hass, coordinator)
    churn = got("nat_sessions_opened", "nat_sessions_closed", "nat_tcp_state_fin_wait", "nat_tcp_state_time_wait")
    fail_if(churn != ["1", "1", "1", "0"], f"after a changed table {churn}")
    fail_if(got("nat_sessions_opened_per_minute") in (["unknown"], ["0.0"]), "no churn rate after two reads")

    # a state seen before keeps its sensor, at 0, after a reload without it
    gateway["page"] = original
    await hass.config_entries.async_reload(entry.entry_id)
    await settle(hass)
    fail_if(got("nat_tcp_state_fin_wait") != ["0"], f"FIN_WAIT after a reload {got('nat_tcp_state_fin_wait')}")
    coordinator = entry.runtime_data

    # only the session list broken: the summary sensors stay
    gateway["page"] = original.replace("nattable connections", "moved")
    await refresh_nat(hass, coordinator)
    fail_if(got("nat_sessions_in_use", "nat_sessions_tcp", "nat_tcp_state_established")
            != ["510", "unavailable", "unavailable"], "wrong sensors after a broken session list")
    expect_problem("Could not read the NAT session list")
    gateway["page"] = original.replace("40004", "42004")
    await refresh_nat(hass, coordinator)
    fail_if(got("nat_sessions_tcp", "nat_sessions_opened") != ["5", "1"], "session list did not recover")

    rebooted = (ROOT / "tests/fixtures/sysinfo.html").read_text(errors="replace")
    rebooted = rebooted.replace("05:00:30:14", "00:00:01:00")

    async def after_reboot(session, host: str, page: str) -> str:
        return rebooted if page == "sysinfo" else (ROOT / "tests/fixtures" / f"{page}.html").read_text(errors="replace")

    with patch("custom_components.att_bgw.coordinator.fetch_page", after_reboot):
        await coordinator.async_refresh()
        await settle(hass)
    fail_if(got("nat_sessions_opened", "nat_sessions_closed") != ["0", "0"], "churn totals kept over a reboot")
    gateway["page"] = original
    await coordinator.async_refresh()

    # the interval option
    options = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(
        options["flow_id"], {"scan_interval": 60, "reverse_dns": False, "track_new_devices": True, "nat_interval": 900}
    )
    await settle(hass)
    wait = entry.runtime_data._nat_due - time.monotonic()
    fail_if(not 800 < wait <= 895, f"NAT interval option not used, next read in {wait:.0f} s")


async def check_nat(hass: core.HomeAssistant, fixtures: Path, factory: MagicMock) -> None:
    """Config flow, NAT sensors, a failing NAT page, a rejected code and re-authentication."""
    original = (fixtures / "nattable.html").read_text()
    gateway = {"code": CODE, "broken": False, "reads": 0, "hold": None, "page": original}

    async def fetch_nat_page(client) -> str:
        gateway["reads"] += 1
        if gateway["hold"]:
            await gateway["hold"].wait()
        # without unsafe=True aiohttp drops cookies from an IP address, and no login would work
        jars = [call.kwargs.get("cookie_jar") for call in factory.call_args_list]
        fail_if(not jars or not all(j is not None and j._unsafe for j in jars), "session without an unsafe cookie jar")
        if client._code != gateway["code"]:
            raise AccessCodeRejected
        if gateway["broken"]:
            raise TimeoutError
        return gateway["page"]

    from custom_components.att_bgw.client import AccessCodeRejected, GatewayClient
    from custom_components.att_bgw.diagnostics import async_get_config_entry_diagnostics

    flow = hass.config_entries.flow
    with patch.object(GatewayClient, "fetch_nat_page", fetch_nat_page):
        form = await flow.async_init(DOMAIN, context={"source": "user"})
        result = await flow.async_configure(form["flow_id"], {"host": "gw.test", "access_code": "wrong"})
        fail_if(result.get("errors") != {"base": "invalid_auth"}, f"wrong code in setup gave {result}")
        result = await flow.async_configure(form["flow_id"], {"host": "gw.test", "access_code": CODE})
        await settle(hass)
        fail_if(result["type"] != "create_entry", f"setup with a code gave {result['type']}")
        entry = result["result"]
        got = [state(hass, entry, f"nat_sessions_{k}") for k in ("in_use", "available", "used")]
        fail_if(got != ["510", "8192", "6.2"], f"NAT sensor states {got}")

        await check_nat_table(hass, entry, gateway, original)

        coordinator = entry.runtime_data
        reads = gateway["reads"]
        await coordinator.async_refresh()
        fail_if(gateway["reads"] != reads, "NAT table read again before its interval")

        dump = json.dumps(await async_get_config_entry_diagnostics(hass, entry), default=str)
        fail_if(CODE in dump, "diagnostics contain the access code")
        fail_if('"in_use": 510' not in dump, "diagnostics lack the NAT counts")
        fail_if('"ipv6_sessions": 2' not in dump, "diagnostics lack the NAT table counts")
        fail_if("198.51.100." in dump or "2001:db8:1:" in dump, "diagnostics contain session addresses")

        # a slow table page must not hold up the other sensors
        gateway["hold"] = asyncio.Event()
        coordinator._nat_due = 0
        await asyncio.wait_for(coordinator.async_refresh(), 5)
        fail_if(not coordinator.last_update_success, "poll failed while the NAT page was loading")
        gateway["hold"].set()
        await settle(hass)
        gateway["hold"] = None

        gateway["broken"] = True
        await refresh_nat(hass, coordinator)
        fail_if(state(hass, entry, "nat_sessions_in_use") != "unavailable", "stale NAT value after a failure")
        fail_if(state(hass, entry, "devices_online") in (None, "unavailable"), "NAT failure hit other sensors")
        fail_if(bool(reauth_flows(hass)), "a timeout started re-authentication")
        expect_problem("Could not read the NAT table")

        gateway.update(broken=False, code="changed")
        await refresh_nat(hass, coordinator)
        reads = gateway["reads"]
        await refresh_nat(hass, coordinator)
        fail_if(gateway["reads"] != reads, "retried after the code was rejected")
        fail_if(state(hass, entry, "devices_online") in (None, "unavailable"), "rejected code hit other sensors")
        fail_if(len(reauth_flows(hass)) != 1, "no re-authentication asked for")
        expect_problem("rejected the Device Access Code")

        other = (fixtures / "sysinfo.html").read_text(errors="replace").replace("R00000000000000", "R99999999999999")
        elsewhere = await flow.async_init(DOMAIN, context={"source": "reauth", "entry_id": entry.entry_id, "unique_id": entry.unique_id}, data=entry.data)
        reads = gateway["reads"]
        with patch("custom_components.att_bgw.coordinator.fetch_page", AsyncMock(return_value=other)):
            result = await flow.async_configure(elsewhere["flow_id"], {"access_code": "changed"})
        fail_if(result.get("reason") != "wrong_device", f"reauth against another gateway gave {result}")
        fail_if(gateway["reads"] != reads, "sent the code to a different gateway")

        for pending in reauth_flows(hass):
            flow.async_abort(pending["flow_id"])
        form = await flow.async_init(DOMAIN, context={"source": "reauth", "entry_id": entry.entry_id, "unique_id": entry.unique_id}, data=entry.data)
        await flow.async_configure(form["flow_id"], {"access_code": "changed"})
        await settle(hass)
        fail_if(state(hass, entry, "nat_sessions_in_use") != "510", "NAT sensors did not recover")

        form = await flow.async_init(DOMAIN, context={"source": "reconfigure", "entry_id": entry.entry_id})
        result = await flow.async_configure(form["flow_id"], {"host": "gw.test"})
        await settle(hass)
        fail_if(result.get("reason") != "reconfigure_successful", f"reconfigure gave {result}")
        fail_if(entry.data.get("access_code") != "changed", "reconfigure without a code lost the stored one")

        await check_nat_task(hass, entry, gateway)

        options = await hass.config_entries.options.async_init(entry.entry_id)
        before = entry.runtime_data
        await hass.config_entries.options.async_configure(
            options["flow_id"], {"scan_interval": 120, "reverse_dns": False, "track_new_devices": True}
        )
        await settle(hass)
        fail_if(entry.runtime_data is before, "changing options did not reload")
        await hass.config_entries.async_remove(entry.entry_id)
        await settle(hass)


async def main(config_dir: Path) -> None:
    fixtures = ROOT / "tests" / "fixtures"

    async def fetch_page(session, host: str, page: str) -> str:
        return (fixtures / f"{page}.html").read_text(errors="replace")

    hass = await start_hass(config_dir)
    entry = make_entry({"host": "gw.test"}, {"reverse_dns": False})
    coordinator = "custom_components.att_bgw.coordinator"
    flow = "custom_components.att_bgw.config_flow"
    factory = MagicMock()  # stands in for async_create_clientsession
    with (
        patch(f"{coordinator}.fetch_page", fetch_page),
        patch(f"{coordinator}.async_get_clientsession", MagicMock()),
        patch(f"{coordinator}.async_create_clientsession", factory),
        patch(f"{flow}.async_get_clientsession", MagicMock()),
        patch(f"{flow}.async_create_clientsession", factory),
    ):
        await hass.config_entries.async_add(entry)
        await hass.async_block_till_done()
        for domain in ("sensor", "binary_sensor"):
            check_available(hass, entry, domain)
        trackers = [e for e in entities(hass, entry) if e.domain == "device_tracker"]
        fail_if(not trackers, "no trackers")
        fail_if(any(not e.device_id for e in trackers), "a tracker has no device")
        names = {d.id: d.name for d in devices(hass, entry)}
        fail_if(any(not n for n in names.values()), "a device has no name")
        print(f"{len(trackers)} trackers, {len(names)} devices")
        # a device's name must survive its tracker losing its hostname
        with patch(f"{coordinator}.BgwCoordinator._names", AsyncMock(return_value={})):
            fail_if(not await hass.config_entries.async_reload(entry.entry_id), "reload failed")
            await hass.async_block_till_done()
            after = {d.id: d.name for d in devices(hass, entry)}
            fail_if(after != names, "device names changed when the hostnames went away")
        await check_rename_and_reload(hass, entry)
        fail_if(state(hass, entry, "nat_sessions_in_use") is not None, "NAT sensors without an access code")
        await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()
        await check_nat(hass, fixtures, factory)
        fail_if(any(CODE in line for line in logged), "the access code was logged")
    await hass.async_stop(force=True)


run(main)
