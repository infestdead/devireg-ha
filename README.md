# DEVIreg Smart for Home Assistant

Custom integration for Danfoss DEVIreg Smart Wi-Fi floor heating thermostats.

> **Status:** early but working. Runs daily against a real DEVIreg Smart
> (firmware 1.0.127): pairing, live push updates, mode and setpoint control.
> The protocol is a Python port of [OpenSDG](https://github.com/Sonic-Amiga/opensdg),
> with tests against a simulated Danfoss server. Danfoss Icon is not supported.

## How it works

DEVIreg Smart has no local API. The thermostats and the DEVIsmart app talk
through Danfoss's SecureDeviceGrid cloud relay. This integration joins your
house the same way another phone would: you generate a one-time code in the
app, Home Assistant pairs with the app, receives the list of thermostats, and
then connects to each one. Updates are pushed by the thermostats, no polling.

Things to know:

- A thermostat accepts only about two connections at once. If the app is open
  on two phones and Home Assistant connects too, one of them may be refused.
- Pairing creates a key that lives only in Home Assistant's config entry. If
  you remove the integration, pair again with a new code.

## Installation

[![Open your Home Assistant instance and open this repository in HACS.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=infestdead&repository=devireg-ha&category=integration)

1. Open **Marketplace** in Home Assistant 2026.11 or later (on older versions,
   **HACS**), search for **DEVIreg Smart**, select **Download**, and restart
   Home Assistant.
2. Go to Settings > Devices & services > Add integration > **DEVIreg Smart**.
3. In the DEVIsmart app, open Settings > Share house > Generate OTP, enter the
   code, and keep the app open until pairing finishes.

If the app keeps refusing to share the house ("couldn't send configuration"),
and you already have ha-devi-mqtt or devismart-mqtt working, choose **Import
devi_config.json** instead and paste that file. Home Assistant then uses the
same key as that tool, so stop the other tool first.

If DEVIreg Smart doesn't show up in the search, add this repository as a
custom repository (⋮ > Custom repositories, category *Integration*), then
continue with step 1.

## Entities (per thermostat)

| Platform | Entities |
| --- | --- |
| Climate | Target temperature; Auto (weekly schedule), Heat (manual), Off; presets *At home* (until next schedule period), *Vacation*, *Pause (frost protection)* |
| Sensor | Room temperature, floor temperature, heating time (7 days, 30 days, total), energy in kWh (7 days, 30 days, total), heater power; Wi-Fi signal and relay switch count (diagnostic, disabled by default) |
| Binary sensor | Heating, window open; problems: sensor disconnected, sensor short circuit, overheat, unrecoverable error |
| Switch | Open window detection, forecast, screen lock, minimum floor temperature |
| Number | Comfort, economy, manual, vacation and frost protection temperatures; min/max floor temperature; low temperature warning; display brightness |

The climate entity's current temperature is the sensor the thermostat
regulates on (floor or room, from its installer setup); both readings are
also available as attributes.

Energy is estimated the same way the DEVIsmart app does it: heater on-time
multiplied by the heater power set during installation. Use *Energy (total)*
in the Energy dashboard. Thermostats wired to an external relay report no
power, so their energy sensors stay empty.

In Auto mode, changing the target temperature holds it until the next
schedule period (the app's "at home" override), rather than editing the
weekly comfort/economy setpoints. Those are available as number entities.

## Weekly schedule

Each thermostat has a *Schedule* sensor. Its state is `comfort` or `economy`
right now, `next_change` says when that switches, and the `schedule`
attribute holds the whole week: up to five comfort periods a day, economy the
rest of the time.

Change it with the `devireg.set_schedule` action. Days you leave out stay as
they are; an empty list means economy all day. Times go in 15-minute steps.

```yaml
action: devireg.set_schedule
target:
  entity_id: sensor.bathroom_schedule
data:
  schedule:
    mon: [["06:00", "08:30"], ["17:00", "22:00"]]
    sat: []
```

Or use the schedule card that comes with the integration (no extra install):

```yaml
type: custom:devireg-schedule-card
entity: sensor.bathroom_schedule
```

Tap a day to change its periods with the −/+ buttons, and copy them to other
days with "Also apply to".

For thermostats that share a schedule (a zone in the app), list them all.
The card shows the first one's week, says if the others differ, and Save
writes to every one:

```yaml
type: custom:devireg-schedule-card
title: Shared schedule
entities:
  - sensor.living_room_schedule
  - sensor.kitchen_schedule
```

`title:` is optional. Without it the card uses the first thermostat's name.

## Development

```bash
pip install pytest-homeassistant-custom-component PyNaCl
pytest
```

`custom_components/devireg/sdg/` is the SecureDeviceGrid client,
`dominion.py` the thermostat message format, `api.py` the house/thermostat
model, and the rest is Home Assistant glue.

## License

Licensed under the GNU General Public License v3.0 (see `LICENSE`).

The SecureDeviceGrid client in `custom_components/devireg/sdg/` is a port of
[OpenSDG](https://github.com/Sonic-Amiga/opensdg) by Pavel Fedin, also GPL-3.0.

SecureDeviceGrid is proprietary technology of Trifork. This project is not
affiliated with or endorsed by Danfoss or Trifork.
