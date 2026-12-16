# Midea AC over XYE – Home Assistant custom integration

> **Unofficial and experimental. Provided "as is", without any warranty; use it at your own risk.** It controls air
> conditioners through XYE, an undocumented protocol: everything here was reverse engineered, and I tested it on a
> single system, my own Midea mini VRF. I am not affiliated with Midea. See [Disclaimer](#disclaimer).

> **Built on other people's protocol work.** What is known about XYE comes from
> [codeberg.org/xye/xye](https://codeberg.org/xye/xye),
> [HomeOps/ESPHome-Midea-XYE](https://github.com/HomeOps/ESPHome-Midea-XYE),
> [Bunicutz/ESP32_Midea_RS485](https://github.com/Bunicutz/ESP32_Midea_RS485) and
> [wtahler/esphome-mideaXYE-rs485](https://github.com/wtahler/esphome-mideaXYE-rs485). Thank you to their authors and
> contributors. This integration is a new implementation (no code was copied) and is not affiliated with them; see
> [Credits](#credits).

> **Your CCM central controller may not work again afterwards.** When I tested this, I disconnected my CCM15 and tried
> an RS-485 adapter on its bus. When I reconnected the CCM15, it no longer saw any indoor unit, then dropped off the
> network, and a factory reset did not bring it back. I do not know why (my indoor and outdoor units were not
> affected). Only replace your CCM if you are prepared to lose it.

Home Assistant becomes the master of a Midea **XYE** bus: the RS-485 line (terminals **X**, **Y**, **E**) that Midea
VRF and ducted indoor units use to talk to a CCM central controller. Every indoor unit on the bus becomes a device
with a climate entity, its coil temperatures and its error and protection codes, without the CCM and without the
cloud.

## Before you start

* **One master per bus.** XYE has no arbitration: Home Assistant replaces the CCM central controller (CCM03, CCM15,
  CCM30, ...). Disconnect it from X, Y and E first. The integration checks: it listens before it ever transmits, and
  stops transmitting (with a repair issue) while it hears another master. See the warning above: the CCM15 used in
  testing did not work again after it was replaced.
* **An RS-485 adapter with automatic direction control,** wired **A → X, B → Y, ground → E**. Never connect anything
  to a wired controller's **HA/HB** terminals: they carry about 19 V.
  * A transparent TCP bridge on the network: an Elfin EW11/EE11, or a Waveshare RS485 TO (POE) ETH (B) (isolated).
    Set it to **4800 baud, 8N1**, protocol **None** (transparent), TCP server; it is added as `socket://HOST:PORT`.
  * A USB RS-485 adapter, or an ESPHome serial proxy: pick it from the serial port list.
* Each indoor unit needs its own network address (its address dial, 0-63).

## Installation

Home Assistant 2026.11 or later.

1. In HACS, search for **Midea AC over XYE**, download it and restart Home Assistant. Or open it directly:

   [![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=Alexa-RR&repository=ha-midea-xye&category=integration)

   (Until it is in the HACS catalog, add this repository as a custom repository first, category *Integration*.)
2. Add the integration:

   [![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=midea_xye)

   or **Settings → Devices & services → Add integration → Midea AC over XYE.** Pick the serial port, or type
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
Settings are sent as the unit's complete state, once (never retried), and show in Home Assistant at once. XYE has no
partial update, so changing one setting also sends the unit's mode, fan speed and target. These are always the
unit's own values, never made-up defaults: what it reports, or else what it last reported or was sent (a unit that is
off does not report its fan speed, and one in fan mode has no target; these are remembered across restarts). If one
is not known yet, the change is refused with a message asking you to set it first. Switching off always works.

### Why changes take a while to show on a VRF

On a VRF the bus ends at the outdoor unit, not at the indoor units. The outdoor unit answers for every indoor unit
from its own copy of their state, and it refreshes that copy from the indoor units only about every **12.6 seconds**.
It passes a setting from Home Assistant on to the indoor unit, but its reply (and every poll until its next refresh)
still shows the old state. On the test system a setting showed up in the replies 5 to 19 seconds after it was sent.
Polling faster does not help: the copy only changes when the outdoor unit refreshes it.

What you see in Home Assistant:

* **A setting made in Home Assistant** shows at once and is held on screen until the unit reports it. If the unit has
  not reported it after 25 seconds, its real state is shown again and a warning is logged.
* **A change made at a wall controller or remote** shows after up to about 15 seconds.
* The unit itself (and its wall controller) may take a few more seconds to react than with a CCM.

A ducted unit wired straight to the bus (no outdoor unit in between) answers with its own state and shows changes
within one poll.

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
* Timers and lock/unlock are not implemented.
* No outdoor unit data. A mini VRF reports no outdoor temperature (T3 reads 0xFF), and answers the extended query
  (0xC4, which on some units carries outdoor temperature, compressor frequency and protection flags) with an empty
  reply (0xC5, all 0x00 / 0xFF). The extended query is not implemented.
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

This integration would not exist without the people who worked out the XYE protocol and published it:

* [codeberg.org/xye/xye](https://codeberg.org/xye/xye): the original XYE protocol description (frames, commands,
  checksum).
* [HomeOps/ESPHome-Midea-XYE](https://github.com/HomeOps/ESPHome-Midea-XYE): the most detailed protocol notes
  (`PROTOCOL.md`), including the temperature encoding, fan and mode flags, and the extended query's layout, which
  was used to test the extended query on a VRF.
* [Bunicutz/ESP32_Midea_RS485](https://github.com/Bunicutz/ESP32_Midea_RS485) and
  [wtahler/esphome-mideaXYE-rs485](https://github.com/wtahler/esphome-mideaXYE-rs485): ESP32/ESPHome implementations
  that confirmed the frame layout on real units.

Where they disagree, the choices made here were checked on a real Midea mini VRF (see `Profile` in `xye.py`). No code
was copied from these projects.

## Disclaimer

This is an independent, unofficial project. It is not affiliated with, authorised, endorsed or supported by Midea,
Elfin / Hi-Flying, Waveshare, Home Assistant or Nabu Casa. Product names and trademarks belong to their respective
owners and are used only to describe what the integration works with.

The integration controls air conditioners through a protocol that is not publicly documented and was worked out from
other people's notes and by testing a single Midea mini VRF. It may behave differently, or not work at all, on other
units, models or firmware versions. Features marked as untested (for example eco and auxiliary heat) have never been
tried on a real unit. In testing, the CCM15 central controller it replaced did not work again afterwards (see the
warning at the top).

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE
WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NON-INFRINGEMENT. YOU USE IT ENTIRELY AT YOUR OWN
RISK. TO THE MAXIMUM EXTENT PERMITTED BY APPLICABLE LAW, THE AUTHORS AND ANY CONTRIBUTORS SHALL NOT BE LIABLE FOR ANY
CLAIM, DAMAGES OR OTHER LIABILITY OF ANY KIND, WHETHER IN CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN
CONNECTION WITH THE SOFTWARE OR ITS USE, INCLUDING BUT NOT LIMITED TO DAMAGE TO THE AIR CONDITIONERS, THEIR CENTRAL
CONTROLLERS OR OTHER EQUIPMENT, DAMAGE TO PROPERTY, LOSS OF DATA, PERSONAL INJURY, DISCOMFORT OR ENERGY COSTS.

Using third-party software with an air conditioner may affect the manufacturer's warranty. The full disclaimer of
warranty and limitation of liability are in sections 7 and 8 of the licence ([`LICENSE`](LICENSE)).

## License

Apache License 2.0.
