# Midea AC over XYE – Home Assistant custom integration

> **Unofficial and experimental. Provided "as is", without any warranty; use it at your own risk.** XYE is an
> undocumented protocol; everything here is reverse engineered. Not affiliated with Midea.

Home Assistant becomes the master of a Midea **XYE** bus: the RS-485 line (terminals **X**, **Y**, **E**) that Midea
VRF and ducted indoor units use to talk to a CCM central controller. Every indoor unit on the bus becomes a device
with a climate entity, its coil temperatures and its error and protection codes, without the CCM and without the
cloud.

## Before you start

* **One master per bus.** XYE has no arbitration: Home Assistant replaces the CCM central controller (CCM03, CCM15,
  CCM30, ...). Disconnect it from X, Y and E first. The integration checks: it listens before it ever transmits, and
  stops transmitting (with a repair issue) while it hears another master.
* **An RS-485 adapter with automatic direction control,** wired **A → X, B → Y, ground → E**. Never connect anything
  to a wired controller's **HA/HB** terminals: they carry about 19 V.
  * A transparent TCP bridge on the network: an Elfin EW11/EE11, or a Waveshare RS485 TO (POE) ETH (B) (isolated).
    Set it to **4800 baud, 8N1**, protocol **None** (transparent), TCP server; it is added as `socket://HOST:PORT`.
  * A USB RS-485 adapter, or an ESPHome serial proxy: pick it from the serial port list.
* Each indoor unit needs its own network address (its address dial, 0-63).

## Installation

Home Assistant 2026.11 or later.

1. Install from the Home Assistant Marketplace (HACS): add this repository as a custom repository (category
   *Integration*), install **Midea AC over XYE**, restart.
2. **Settings → Devices & services → Add integration → Midea AC over XYE.** Pick the serial port, or type
   `socket://HOST:PORT` for a TCP bridge.
3. The integration listens for another master, then asks every address (about 20 s) and lists the indoor units that
   answered. Each becomes a device named "Indoor unit *N*", connected via an "Outdoor unit" device (on a VRF the
   bus is wired to the outdoor unit's X/Y/E port, which relays to the indoor units); rename the indoor units after
   their rooms and set their areas.

To change the port later, or to rescan after adding units: the integration's **⋮ → Reconfigure**.
To remove it: **⋮ → Delete**; nothing is left on the units. A unit removed from the bus can be deleted from its device
page once it has stopped answering.

## What you get, per indoor unit

| Entity | Notes |
|---|---|
| Climate | Off, heat/cool (see below), auto, cool, heat, dry, fan only; heating/cooling/idle status; setpoint (17-30 °C, 16-32 °C on units that report the extended range); fan auto/low/medium/high; eco preset; swing (on units that report it) |
| Unit setpoint | What the unit itself is set to (diagnostic); differs from the target with a room sensor |
| Coil inlet / outlet temperature | T2A and T2B (diagnostic) |
| Return air temperature | T1, also the climate's current temperature (disabled by default) |
| Outdoor temperature | T3 (disabled by default; VRF indoor units do not report it) |
| Current | Disabled by default; many units report nothing |
| Error code, protection code | The lowest active code (E0-EF, P0-PF), or none (diagnostic) |
| Fault, defrost, condensate pump, local controls locked | Binary sensors (diagnostic) |
| Auxiliary heat | Switch, disabled by default (not every unit has a heater) |

The units are polled every 2 seconds; a unit that has not answered for 30 seconds goes unavailable on its own.
Settings are sent as the unit's complete state, once (never retried), and show in Home Assistant at once.

On a VRF the outdoor unit answers for the indoor units from its own copy of their state, which it refreshes about
every 12.6 seconds. So a change made at a wall controller shows in Home Assistant after up to about 15 seconds, and a
setting sent from Home Assistant is held on screen until the unit reports it (if it has not after 25 seconds, the
unit's real state is shown again and a warning is logged).

## Thermostat features

The climate entity works like a smart thermostat on top of the unit's own control. The unit keeps regulating itself;
Home Assistant only chooses what to ask of it.

**Heat/cool.** Set a low and a high temperature (say 20–24 °C, at least 2 °C apart). Below the range the unit heats
to the low end, above it cools to the high end, and inside it keeps what it is doing and rests. It changes between
heating and cooling only once the room is 1 °C past the other end, so it does not flip back and forth. Setting a
single temperature (by voice, say) while in heat/cool makes a range of ±1 °C around it.

**Room sensor.** The unit measures the air it draws in, often near the ceiling, which can be a few degrees off from
where people are. In the integration's **Configure**, pick an indoor unit and a temperature sensor in its room. The
climate entity then shows the room's temperature, and the target is the room's: the unit's own setpoint is shifted by
the difference between its sensor and the room's (at most 5 °C, in whole degrees, at most every 2 minutes), so the room
reaches the target. The **Unit setpoint** sensor shows what the unit is actually set to. If the room sensor goes
unavailable, the unit's own temperature is used meanwhile.

**Status.** The climate entity shows heating, cooling, drying, idle, fan, defrosting or off, from the indoor coil
against the air (more than 4 °C apart means it is moving heat).

**The wall controller wins.** A change made at a unit's wall controller or remote ends heat/cool for that unit and is
left as it is (with a room sensor, the setpoint set at the wall becomes the room's target).

On a VRF, one outdoor unit serves every indoor unit and runs either heating or cooling, not both at once. If one room
asks for heat while another asks for cooling, the outdoor unit decides (usually by priority or by whichever came
first) and the other unit waits, so heat/cool works best with similar ranges in every room.

## Examples

Turn a room's unit off when its window opens:

```yaml
automation:
  - alias: Bedroom AC off when the window opens
    triggers:
      - trigger: state
        entity_id: binary_sensor.bedroom_window
        to: "on"
        for: "00:01:00"
    actions:
      - action: climate.turn_off
        target:
          entity_id: climate.bedroom
```

Get a notification when a unit reports an error code:

```yaml
automation:
  - alias: VRF error
    triggers:
      - trigger: state
        entity_id: sensor.bedroom_error_code
    conditions:
      - condition: template
        value_template: "{{ trigger.to_state.state not in ['none', 'unknown', 'unavailable'] }}"
    actions:
      - action: notify.notify
        data:
          message: "Bedroom AC: {{ state_translated('sensor.bedroom_error_code') }}"
```

## Known limitations

* Reverse engineered. Confirmed on a real Midea mini VRF (through its outdoor unit's X/Y/E port): 32-byte replies,
  the temperature offset, the modes (bit 7 is power), fan low/medium/high/auto (04/02/01/80; a wired controller's
  finer fan steps are reported as the nearest of these), set commands and swing. Eco and auxiliary heat use the same
  byte as swing but have not been tried on a real unit yet.
* VRF indoor units reportedly ignore follow-me (a room sensor sent to the unit), so the room sensor feature shifts
  the unit's setpoint from Home Assistant instead.
* Timers, lock/unlock and the extended query are not implemented.
* In auto mode some units report the mode they are running (cool or heat) instead of auto.
* Units added after setup appear after a rescan (Reconfigure).

## Troubleshooting

* **"Another master is polling this bus"**: a CCM (or another gateway) is still on X/Y/E. Disconnect it.
* **No indoor unit answered**: swap A and B (the most common mistake), check the bridge is at 4800 8N1 transparent,
  and that E is connected.
* **Diagnostics** (the integration's ⋮ → Download diagnostics) contain each unit's last raw reply and the recent bus
  traffic; attach them to a bug report.

## Tools

* `tools/xye_sniff.py HOST:PORT [--ccm15 HOST] [--units 0,1,2,3]`: listen-only capture of a bus (it never transmits),
  e.g. while a CCM is still the master. Logs every frame as JSON lines, and the CCM15's own view of the units
  alongside. The terminal shows only what is not a plain query and reply: other commands, other addresses (an
  outdoor unit), other frame lengths, and the status bytes that change (marking those not decoded yet); a summary
  per address follows at the end.
* `simulator/xye_simulator.py [PORT]`: a simulated bus with four indoor units behind a TCP bridge, to try the
  integration without hardware.

## Development

```
uv venv --python 3.14 && uv pip sync requirements_test.txt
pytest
```

## Credits

The protocol descriptions of [codeberg.org/xye/xye](https://codeberg.org/xye/xye),
[HomeOps/ESPHome-Midea-XYE](https://github.com/HomeOps/ESPHome-Midea-XYE),
[Bunicutz/ESP32_Midea_RS485](https://github.com/Bunicutz/ESP32_Midea_RS485) and
[wtahler/esphome-mideaXYE-rs485](https://github.com/wtahler/esphome-mideaXYE-rs485). No code was copied from them.

## License

Apache License 2.0.
