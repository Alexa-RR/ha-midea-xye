"""Constants for Midea AC over XYE."""
from datetime import timedelta
import logging

LOGGER = logging.getLogger(__package__)

DOMAIN = "midea_xye"
MANUFACTURER = "Midea"

CONF_UNITS = "units"  # the indoor unit addresses found on the bus

# A query takes ~170 ms, so polling often costs nothing. On a VRF the outdoor unit answers from its own copy of each
# indoor unit's state, refreshed about every 12.6 s; polling every 2 s adds at most 2 s to that.
SCAN_INTERVAL = timedelta(seconds=2)
UNAVAILABLE_AFTER = 30.0  # s without an answer before a unit's entities go unavailable
# A setting sent from Home Assistant is shown at once and held until the unit reports it (on a VRF that takes up to
# one outdoor-unit refresh); if the unit has not taken it by then, its real state is shown again.
REQUEST_HOLD = 25.0  # s
LISTEN_SECONDS = 1.5  # listening for another master before transmitting for the first time

ISSUE_ANOTHER_MASTER = "another_master"

CONF_ROOM_SENSORS = "room_sensors"  # options: {str(address): temperature sensor entity id}
