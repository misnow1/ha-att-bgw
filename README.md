<p align="center"><img src="assets/icon.svg" width="140" alt="Gateway icon"></p>

# AT&T BGW Gateway (Local)

A Home Assistant integration for AT&T fiber gateways (**BGW210**, likely **BGW320**). It reads the gateway's own status pages on your LAN:

- **Broadband:** connected or not, WAN **download/upload in Mbit/s**, total data, link speed, WAN IPv4/IPv6, last reboot.
- **LAN:** link state of each Ethernet port, number of devices online and known.
- **NAT sessions** (needs the Device Access Code): how full the gateway's session table is, what is in it and how fast it turns over.
- **Presence:** a router-style **device tracker for every device** the gateway has seen.
- **New devices:** an `att_bgw_new_device` event the first time a new MAC shows up on the network.

It needs **no cloud and no extra Python packages**. Everything except the NAT sensors comes from pages that need no password, and the integration never changes any settings.

## Installation

### HACS

1. HACS → ⋮ → **Custom repositories** → add `https://github.com/RodrigoR78/ha-att-bgw`, category **Integration**.
2. Install **AT&T BGW Gateway (Local)** and restart Home Assistant.

### Manual

Copy `custom_components/att_bgw` into `config/custom_components/` and restart.

## Setup

**Settings → Devices & services → Add integration → AT&T BGW Gateway (Local)**, then enter the gateway's address (default `192.168.1.254`). The integration reads the gateway's system information page to make sure it's a BGW before adding it.

The **Device Access Code** (on the gateway's label) is optional and only adds the NAT session sensors. Home Assistant stores it in plain text in its configuration storage and backups, and the login goes over HTTP on your LAN with an MD5 hash, which is all the gateway offers.

**Options** (integration → ⚙ Configure):

| Option | Default | |
|---|---|---|
| Polling interval | 60 s | 15-3600 s. Each poll reads four pages, about 140 KB in total. |
| Name devices from reverse DNS | on | Use this when another server (Pi-hole, AdGuard, a router in IP passthrough) does DHCP and DNS, so the gateway itself doesn't know device names. |
| Create trackers for newly seen devices | on | New devices still fire the event when this is off. |
| NAT table interval | 300 s | 60-3600 s, shown only with an access code. The table is read on the first poll after this time. |

To change the address or add the code later, open the integration → ⋮ → **Reconfigure**. An empty code field keeps the stored code; to remove it, delete the integration and add it again.

## Entities

On the gateway device:

| Entity | Notes |
|---|---|
| Broadband (binary sensor) | connectivity; attributes: status, line state, IPv6 status |
| WAN download / WAN upload | Mbit/s, worked out from the byte counters between polls |
| WAN data received / sent | total bytes (shown in GB), usable in the Energy-style statistics graphs |
| Devices online / Devices known | counts from the device list |
| WAN link speed | diagnostic; attributes: duplex, line state |
| WAN IPv4 address | diagnostic; attributes: gateway, DNS, MTU, network type |
| WAN IPv6 address | diagnostic, disabled by default |
| Last boot | diagnostic timestamp |
| NAT sessions in use / available / used % | needs the access code; read about every 5 minutes by default. "Available" is the gateway's word for the size of the table, not the free slots |
| NAT sessions TCP / UDP / other protocols | counts from the session list |
| NAT sessions IPv4 / IPv6 | counts from the session list |
| NAT TCP *state* (e.g. NAT TCP ESTABLISHED) | one sensor per TCP state, created the first time the gateway lists it; 0 while no session is in it |
| NAT sessions opened / closed | running totals of sessions that appeared and disappeared between reads |
| NAT sessions opened per minute | between the last two reads |
| NAT busiest destination port | for example `443/tcp`; the top 10 with their session counts are in the `ports` attribute |
| LAN port 1-4 (binary sensors) | diagnostic; link state and speed |
| WAN receive/transmit errors and drops | diagnostic, disabled by default |

### NAT session churn

The gateway only shows the table as it is now, so churn is found by comparing each read with the one before:

- It is a **lower bound**. A session that opens and closes between two reads is never seen. A shorter NAT table interval misses fewer.
- The opened and closed totals start again at 0 when the gateway reboots, and also when the integration reloads or Home Assistant restarts. Home Assistant's long-term statistics carry on across those resets, so use them to compare over long periods.

### Device trackers

There's one tracker per MAC address the gateway lists, and it shows **Home** while the gateway reports the device as online. These follow Home Assistant's standard rules for router trackers:

- A tracker is **enabled automatically only if another integration already knows the device** (an ESPHome node, a Sonos speaker, a printer…).
- **All the others are created disabled.** Enable the ones you care about in **Settings → Entities** (filter by this integration).

Attributes: `connection` (for example `Ethernet LAN-2`), `allocation` (dhcp/static), `last_activity`, `ipv6_addresses`.

Note that the gateway sees devices by MAC on its own LAN ports. If your Wi-Fi access points or switches sit behind one port, every device behind them shows that port as its connection.

### New-device event

The first time a MAC appears, the integration fires `att_bgw_new_device` with `mac`, `ip`, `name`, `connection`, `online` and `gateway`. On first setup, the current device list is stored silently, so you don't get one event per existing device.

```yaml
automation:
  - alias: New device on the LAN
    triggers:
      - trigger: event
        event_type: att_bgw_new_device
    actions:
      - action: notify.notify
        data:
          title: New LAN device
          message: >
            {{ trigger.event.data.name or 'Unnamed device' }} ({{ trigger.event.data.mac }})
            {{ 'at ' ~ trigger.event.data.ip if trigger.event.data.ip }} via {{ trigger.event.data.connection }}
```

## Supported gateways

| Model | Status |
|---|---|
| BGW210-700 (firmware 4.28.8) | tested |
| BGW320-500 / -505 | expected to work (same web interface), untested: please open an issue with your results |

Other models are added with "(untested model)" in their title. If a page layout differs, the integration reports that it got an unexpected page, and the diagnostics download (integration → ⋮ → **Download diagnostics**, with addresses redacted) shows what was parsed.

## How it works

Every poll reads `sysinfo.ha`, `broadbandstatistics.ha`, `lanstatistics.ha` and `devices.ha` from `http://<gateway>/cgi-bin/`, one page at a time, because the gateway's web server is slow under parallel requests. With an access code, it also reads `nattable.ha` on the first poll after 5 minutes have passed (so every 5 minutes with the default settings; the NAT table interval is an option), in the background so a slow table page doesn't delay setup. The only thing it ever posts is the login form. The login follows [pallemannen/hass-scrape-att-gateway](https://github.com/pallemannen/hass-scrape-att-gateway) (MIT). The parser (`custom_components/att_bgw/parser.py`) has no Home Assistant dependencies and is tested against sanitized pages from a real gateway (`tests/`).

## Troubleshooting

| Symptom | Fix |
|---|---|
| "Could not reach the gateway" | Wrong address, or Home Assistant is on another network. Open `http://<address>/cgi-bin/sysinfo.ha` in a browser from the same network. |
| "Not a BGW gateway's system information page" | Something else answered on that address (another router, Pi-hole…). |
| NAT sensors are unavailable, the rest work | The session table could not be read; see the log. If the code was rejected, Home Assistant asks for it again under **Devices & services**. |
| Devices show MAC addresses instead of names | The gateway doesn't run DHCP on your network. Keep **reverse DNS** on and make sure your DNS server has PTR records (Pi-hole does, for its DHCP clients). |
| WAN download/upload unknown | They need two polls; wait one polling interval. After a gateway reboot the counters reset, and that one sample is skipped. |

## Disclaimer

An unofficial project, not affiliated with or endorsed by AT&T or the gateway manufacturers. "AT&T" and model names identify compatible hardware only.

## License

MIT
