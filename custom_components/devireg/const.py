"""Constants for the DEVIreg Smart integration."""

from typing import Final

DOMAIN: Final = "devireg"

CONF_PRIVATE_KEY: Final = "private_key"
CONF_HOUSE_NAME: Final = "house_name"
CONF_ROOMS: Final = "rooms"
CONF_PEER_ID: Final = "peer_id"
CONF_NAME: Final = "name"
CONF_OTP: Final = "otp"
CONF_USER_NAME: Final = "user_name"

MIN_TEMP: Final = 5.0
MAX_TEMP: Final = 35.0
TEMP_STEP: Final = 0.5

# Option: show comfort and economy as a range on the climate card in schedule mode
CONF_SCHEDULE_RANGE: Final = "schedule_range"
