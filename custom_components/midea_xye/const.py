"""Constants for Midea AC over XYE."""
from datetime import timedelta
import logging

LOGGER = logging.getLogger(__package__)

DOMAIN = "midea_xye"
MANUFACTURER = "Midea"

CONF_UNITS = "units"  # the indoor unit addresses found on the bus

SCAN_INTERVAL = timedelta(seconds=10)
MISSES_BEFORE_UNAVAILABLE = 3  # polls a unit may miss before its entities go unavailable
LISTEN_SECONDS = 1.5  # listening for another master before transmitting for the first time

ISSUE_ANOTHER_MASTER = "another_master"
