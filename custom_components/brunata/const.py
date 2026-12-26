"""Constants for the Brunata integration."""

DOMAIN = "brunata"

# Title of a config entry. Never the email: Home Assistant writes the title in
# the log when setup or login fails.
ENTRY_TITLE = "Brunata"

# Prefix of a meter device's identifier, e.g. ("brunata", "brunata_7822808").
# Written in sensor.py and read back in __init__.py and config_flow.py.
DEVICE_ID_PREFIX = "brunata_"

# Brunata's meterType for a heat cost allocator (radiator).
HEAT_COST_ALLOCATOR_TYPE = 1

# Suffix of the total sensor's device identifier, after the entry id. Not
# DEVICE_ID_PREFIX, which marks a meter's device.
ALLOCATOR_TOTAL_DEVICE_SUFFIX = "_heat_cost_allocators"
