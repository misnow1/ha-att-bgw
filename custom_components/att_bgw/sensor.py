"""Gateway sensors: WAN throughput and totals, link, addresses, device counts, last boot,
and NAT sessions when the access code is set."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfDataRate, UnitOfInformation
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import BgwConfigEntry, BgwEntity
from .coordinator import BgwData


@dataclass(frozen=True, kw_only=True)
class BgwSensorDescription(SensorEntityDescription):
    value: Callable[[BgwData], Any]


def _counter(name: str) -> Callable[[BgwData], int | None]:
    return lambda d: d.broadband.counters.get(name)


SENSORS: tuple[BgwSensorDescription, ...] = (
    BgwSensorDescription(
        key="wan_download", icon="mdi:download-network",
        device_class=SensorDeviceClass.DATA_RATE, state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfDataRate.MEGABITS_PER_SECOND, suggested_display_precision=2,
        value=lambda d: d.download_mbps,
    ),
    BgwSensorDescription(
        key="wan_upload", icon="mdi:upload-network",
        device_class=SensorDeviceClass.DATA_RATE, state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfDataRate.MEGABITS_PER_SECOND, suggested_display_precision=2,
        value=lambda d: d.upload_mbps,
    ),
    BgwSensorDescription(
        key="wan_received", device_class=SensorDeviceClass.DATA_SIZE,
        state_class=SensorStateClass.TOTAL_INCREASING, native_unit_of_measurement=UnitOfInformation.BYTES,
        suggested_unit_of_measurement=UnitOfInformation.GIGABYTES, suggested_display_precision=2,
        value=_counter("Receive Bytes"),
    ),
    BgwSensorDescription(
        key="wan_sent", device_class=SensorDeviceClass.DATA_SIZE,
        state_class=SensorStateClass.TOTAL_INCREASING, native_unit_of_measurement=UnitOfInformation.BYTES,
        suggested_unit_of_measurement=UnitOfInformation.GIGABYTES, suggested_display_precision=2,
        value=_counter("Transmit Bytes"),
    ),
    BgwSensorDescription(
        key="link_speed", icon="mdi:speedometer", device_class=SensorDeviceClass.DATA_RATE,
        native_unit_of_measurement=UnitOfDataRate.MEGABITS_PER_SECOND, entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda d: d.broadband.link_speed_mbps,
    ),
    BgwSensorDescription(
        key="wan_ipv4", icon="mdi:ip-network", entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda d: d.broadband.ipv4 or None,
    ),
    BgwSensorDescription(
        key="wan_ipv6", icon="mdi:ip-network", entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False, value=lambda d: d.broadband.ipv6 or None,
    ),
    BgwSensorDescription(
        key="devices_online", icon="mdi:lan-connect", state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement="devices",
        value=lambda d: sum(x.online for x in d.devices.values()),
    ),
    BgwSensorDescription(
        key="devices_known", icon="mdi:lan", state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement="devices", value=lambda d: len(d.devices),
    ),
    BgwSensorDescription(
        key="last_boot", device_class=SensorDeviceClass.TIMESTAMP, entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda d: d.last_boot,
    ),
    *(
        BgwSensorDescription(
            key=key, icon="mdi:alert-circle-outline", state_class=SensorStateClass.TOTAL_INCREASING,
            entity_category=EntityCategory.DIAGNOSTIC, entity_registry_enabled_default=False,
            value=_counter(counter),
        )
        for key, counter in (
            ("wan_rx_errors", "Receive Errors"), ("wan_tx_errors", "Transmit Errors"),
            ("wan_rx_drops", "Receive Drops"), ("wan_tx_drops", "Transmit Drops"),
        )
    ),
)

# only with the access code, because the session table is behind it
NAT_SENSORS: tuple[BgwSensorDescription, ...] = (
    BgwSensorDescription(
        key="nat_sessions_in_use", icon="mdi:swap-horizontal", state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement="sessions", value=lambda d: d.nat.in_use,
    ),
    BgwSensorDescription(
        key="nat_sessions_available", icon="mdi:table", state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement="sessions", value=lambda d: d.nat.available,
    ),
    BgwSensorDescription(
        key="nat_sessions_used", icon="mdi:gauge", state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE, suggested_display_precision=1,
        value=lambda d: d.nat.used_percent,
    ),
)


def _count(key: str, field: str) -> BgwSensorDescription:
    return BgwSensorDescription(
        key=key, icon="mdi:swap-horizontal", state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement="sessions", value=lambda d: getattr(d.nat_table.counts, field),
    )


def _total(key: str, field: str) -> BgwSensorDescription:
    return BgwSensorDescription(
        key=key, icon="mdi:counter", state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement="sessions", value=lambda d: getattr(d.nat_table.churn, field),
    )


# from the session list on the same page
NAT_TABLE_SENSORS: tuple[BgwSensorDescription, ...] = (
    _count("nat_sessions_tcp", "tcp"),
    _count("nat_sessions_udp", "udp"),
    _count("nat_sessions_other", "other"),
    _count("nat_sessions_ipv4", "ipv4_sessions"),
    _count("nat_sessions_ipv6", "ipv6_sessions"),
    _total("nat_sessions_opened", "opened"),
    _total("nat_sessions_closed", "closed"),
    BgwSensorDescription(
        key="nat_sessions_opened_per_minute", icon="mdi:chart-line", state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement="sessions/min", suggested_display_precision=1,
        value=lambda d: d.nat_table.churn.opened_per_minute,
    ),
    BgwSensorDescription(
        key="nat_top_port", icon="mdi:podium",
        value=lambda d: d.nat_table.counts.top_ports[0][0] if d.nat_table.counts.top_ports else None,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: BgwConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    descriptions = SENSORS + (NAT_SENSORS if coordinator.nat_client else ())
    async_add_entities(
        (BgwNatSensor if desc in NAT_SENSORS else BgwSensor)(coordinator, desc) for desc in descriptions
    )
    if not coordinator.nat_client:
        return
    async_add_entities(BgwNatTableSensor(coordinator, desc) for desc in NAT_TABLE_SENSORS)

    # one sensor per TCP state, made when first seen; states seen before a restart come back at once
    prefix = f"{coordinator.data.sysinfo.serial}_nat_tcp_state_"
    added: set[str] = set()

    @callback
    def add_states(states) -> None:
        if new := sorted(set(states) - added):
            added.update(new)
            async_add_entities(BgwNatTcpState(coordinator, state) for state in new)

    @callback
    def add_seen() -> None:
        if detail := coordinator.data.nat_table:
            add_states(detail.counts.tcp_states)

    add_states(
        e.unique_id.removeprefix(prefix).upper()
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        if e.unique_id.startswith(prefix)
    )
    add_seen()
    entry.async_on_unload(coordinator.async_add_listener(add_seen))


class BgwSensor(BgwEntity, SensorEntity):
    entity_description: BgwSensorDescription
    _unrecorded_attributes = frozenset({"devices", "ports"})  # large, and they change on most reads

    def __init__(self, coordinator, description: BgwSensorDescription) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> Any:
        return self.entity_description.value(self.coordinator.data)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        d = self.coordinator.data
        if self.entity_description.key == "wan_ipv4":
            return {"gateway": d.broadband.gateway_ipv4, "dns": d.broadband.dns, "mtu": d.broadband.mtu,
                    "network_type": d.broadband.network_type, "source": d.broadband.source}
        if self.entity_description.key == "link_speed":
            return {"duplex": d.broadband.duplex, "line_state": d.broadband.line_state}
        if self.entity_description.key == "devices_known":
            return {"devices": self.coordinator.device_rows(d)}
        if self.entity_description.key == "nat_top_port" and d.nat_table:
            return {"ports": [{"port": port, "sessions": n} for port, n in d.nat_table.counts.top_ports]}
        if self.entity_description.key == "last_boot":
            return {"software_version": d.sysinfo.software_version, "model": d.sysinfo.model}
        return None


class BgwNatSensor(BgwSensor):
    @property
    def available(self) -> bool:
        return super().available and self.coordinator.data.nat is not None


class BgwNatTableSensor(BgwSensor):
    @property
    def available(self) -> bool:
        return super().available and self.coordinator.data.nat_table is not None


class BgwNatTcpState(BgwEntity, SensorEntity):
    _attr_icon = "mdi:swap-horizontal"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "sessions"

    def __init__(self, coordinator, state: str) -> None:
        super().__init__(coordinator, f"nat_tcp_state_{state.lower()}")
        self._state = state
        self._attr_translation_key = "nat_tcp_state"
        self._attr_translation_placeholders = {"state": state}

    @property
    def available(self) -> bool:
        return super().available and self.coordinator.data.nat_table is not None

    @property
    def native_value(self) -> int | None:
        detail = self.coordinator.data.nat_table
        return detail.counts.tcp_states.get(self._state, 0) if detail else None
