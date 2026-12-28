"""Binary sensor devices for xComfort integration."""

import logging

from .constants import DeviceStateUpdateText
from .device_base import BridgeDevice

_LOGGER = logging.getLogger(__name__)


class DoorWindowSensor(BridgeDevice):
    """Door/window sensor device class."""

    def __init__(self, bridge, device_id, name, comp_id, payload):
        """Initialize door/window sensor device."""
        BridgeDevice.__init__(self, bridge, device_id, name)

        self.comp_id = comp_id
        self.payload = payload
        self.is_open: bool | None = None
        self.is_closed: bool | None = None

    def handle_state(self, payload):
        """Handle door/window sensor state updates."""
        if (state := payload.get("curstate")) is not None:
            self.is_closed = state == 1
            self.is_open = not self.is_closed
            _LOGGER.debug(
                "Door/Window sensor %s state update: %s",
                self.name,
                "CLOSED" if self.is_closed else "OPEN",
            )

        self.state.on_next(self.is_closed)


class WindowSensor(DoorWindowSensor):
    """Window sensor device class."""


class DoorSensor(DoorWindowSensor):
    """Door sensor device class."""


class MotionSensor(BridgeDevice):
    """Motion sensor device (component type 29, device type 200).

    Motion is reported on the device channel. Battery and signal live on
    the component and are exposed by the generic diagnostic sensors.
    """

    def __init__(self, bridge, device_id, name, comp_id, payload):
        """Initialize motion sensor device."""
        BridgeDevice.__init__(self, bridge, device_id, name, comp_id)
        self.payload = payload
        self.motion: bool | None = None

        if "curstate" in payload:
            self.motion = self._parse_curstate(payload["curstate"])
            self.state.on_next(self.motion)

    @staticmethod
    def _parse_curstate(value) -> bool | None:
        try:
            return int(value) != 0
        except (TypeError, ValueError):
            return None

    def handle_state(self, payload):
        """Handle motion sensor state updates."""
        motion = self.motion
        if "curstate" in payload:
            motion = self._parse_curstate(payload["curstate"])
        else:
            _LOGGER.debug(
                "Motion sensor %s: state update without curstate: %s",
                self.name,
                payload,
            )

        _LOGGER.debug(
            "Motion sensor %s state update: %s (payload: %s)",
            self.name,
            "MOTION" if motion else "NO MOTION",
            payload,
        )
        self.motion = motion
        self.state.on_next(motion)


# Info text codes that report the water state; their `value` is the time of
# the last state change as "DD.MM.YYYY HH:MM" (bridge local time).
_WATER_STATE_INFO_CODES = {
    str(DeviceStateUpdateText.WATER_DETECTED),
    str(DeviceStateUpdateText.WATER_OK),
    str(DeviceStateUpdateText.WATER_SENSOR_UNKNOWN),
}


class WaterSensor(BridgeDevice):
    """Water sensor channel (component type 85, device type 499).

    Hardware: CWGA-0D/01. The wet/dry state is reported on the device
    channel via `curstate`: 0 = dry, 1 = water detected, anything else
    (2 after a bridge restart) = unknown. Battery and signal live on the
    component and are exposed by the generic diagnostic sensors.
    """

    def __init__(self, bridge, device_id, name, comp_id, payload):
        """Initialize water sensor device."""
        BridgeDevice.__init__(self, bridge, device_id, name, comp_id)
        self.payload = payload
        self.water_detected: bool | None = None
        self.last_changed: str | None = None

    @staticmethod
    def _parse_curstate(value) -> bool | None:
        try:
            state = int(value)
        except (TypeError, ValueError):
            return None
        if state == 0:
            return False
        if state == 1:
            return True
        return None

    def handle_state(self, payload):
        """Handle water sensor state updates."""
        if "curstate" in payload:
            self.water_detected = self._parse_curstate(payload["curstate"])

        for item in payload.get("info") or []:
            if str(item.get("text")) in _WATER_STATE_INFO_CODES and item.get("value"):
                self.last_changed = item["value"]

        _LOGGER.debug(
            "Water sensor %s state update: %s (payload: %s)",
            self.name,
            {True: "WATER", False: "DRY", None: "UNKNOWN"}[self.water_detected],
            payload,
        )
        self.state.on_next(self.water_detected)


# Info text codes carrying a temperature reading on a temperature sensor
# channel, in order of preference. The value is the bare number in °C.
_TEMPERATURE_INFO_CODES = (
    str(DeviceStateUpdateText.AMBIENT_TEMPERATURE),
    str(DeviceStateUpdateText.PT1000_TEMPERATURE),
)
# Info text codes reported instead of a reading when the sensor has no
# valid value (e.g. probe disconnected).
_TEMPERATURE_INVALID_INFO_CODES = {
    str(DeviceStateUpdateText.VALUE_UNKNOWN),
    str(DeviceStateUpdateText.VALUE_ERROR),
}


def parse_temperature_info(info: list[dict]) -> tuple[bool, float | None]:
    """Return (found, temperature °C) from a device info[] array.

    `found` is False when the array carries no temperature-related entry
    at all, so callers can keep the last known reading on partial updates.
    """
    by_code = {str(item.get("text")): item for item in info}
    for code in _TEMPERATURE_INFO_CODES:
        if code in by_code:
            try:
                return True, float(by_code[code].get("value"))
            except (TypeError, ValueError):
                return True, None
    if _TEMPERATURE_INVALID_INFO_CODES & by_code.keys():
        return True, None
    return False, None


class TemperatureSensor(BridgeDevice):
    """Temperature sensor channel (component type 23, device type 410).

    Hardware: CTEU-02/01 battery temperature input. Each sensor input is
    its own device channel; the reading arrives in the channel's info[]
    array under text code 1222, e.g. {"text": "1222", "value": "6.6"}.
    Battery and signal live on the component and are exposed by the
    generic diagnostic sensors.
    """

    def __init__(self, bridge, device_id, name, comp_id, payload):
        """Initialize temperature sensor device."""
        BridgeDevice.__init__(self, bridge, device_id, name, comp_id)
        self.payload = payload
        self.temperature: float | None = None

    def handle_state(self, payload):
        """Handle temperature sensor state updates."""
        found, temperature = parse_temperature_info(payload.get("info") or [])
        if found:
            self.temperature = temperature

        _LOGGER.debug(
            "Temperature sensor %s state update: %s°C (payload: %s)",
            self.name,
            self.temperature,
            payload,
        )
        self.state.on_next(self.temperature)


_WIND_SPEED_INFO_CODE = str(DeviceStateUpdateText.WIND_SPEED)
_RAIN_INFO_CODE = str(DeviceStateUpdateText.RAIN)
_NO_RAIN_INFO_CODE = str(DeviceStateUpdateText.NO_RAIN)
_BRIGHTNESS_INFO_CODE = str(DeviceStateUpdateText.BRIGHTNESS)
# bType: which brightness sensor the bridge uses as the main reading.
_BRIGHTNESS_TYPES = {1: 0, 2: 1, 3: 2}  # left, middle, right → index


def _parse_float(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def parse_brightness(value) -> list[float]:
    """Parse a 1243 brightness value into lux readings.

    The bridge reports the three light sensors as e.g. "212, 300, 242 Lux"
    (left, middle, right). Like the app, delete commas (which also strips
    thousands separators such as "1,212") and split on whitespace, keeping
    the numeric tokens.
    """
    if not isinstance(value, str):
        value = "" if value is None else str(value)
    readings = []
    for token in value.replace(",", "").split():
        reading = _parse_float(token)
        if reading is not None:
            readings.append(reading)
    return readings


class WeatherStation(BridgeDevice):
    """Weather station channel (component type 90, device type 510).

    Hardware: CWSA-04/01. All readings arrive in the channel's info[]
    array; each one keeps its last value when an update omits it:

    - 1222: temperature in °C, e.g. "-1.5"
    - 1240: wind speed in m/s, e.g. "0.0"
    - 1241 / 1242: raining / not raining (no value)
    - 1243: brightness in lux for the left, middle and right light
      sensors, e.g. "212, 300, 242 Lux"

    The device payload's bType (1-3) selects which light sensor the bridge
    treats as the main brightness. Signal lives on the component and is
    exposed by the generic diagnostic sensors.
    """

    def __init__(self, bridge, device_id, name, comp_id, payload):
        """Initialize weather station device."""
        BridgeDevice.__init__(self, bridge, device_id, name, comp_id)
        self.payload = payload
        self.temperature: float | None = None
        self.wind_speed: float | None = None
        self.is_raining: bool | None = None
        self.brightness: list[float] = []
        self.brightness_type = payload.get("bType")

    def _brightness_at(self, index: int) -> float | None:
        if len(self.brightness) == len(_BRIGHTNESS_TYPES):
            return self.brightness[index]
        return None

    @property
    def brightness_left(self) -> float | None:
        """Return the left light sensor reading in lux."""
        return self._brightness_at(0)

    @property
    def brightness_middle(self) -> float | None:
        """Return the middle light sensor reading in lux."""
        return self._brightness_at(1)

    @property
    def brightness_right(self) -> float | None:
        """Return the right light sensor reading in lux."""
        return self._brightness_at(2)

    @property
    def brightness_main(self) -> float | None:
        """Return the main brightness in lux.

        The sensor selected by bType when all three are reported; the only
        reading if just one is reported; otherwise the brightest.
        """
        if not self.brightness:
            return None
        if len(self.brightness) == 1:
            return self.brightness[0]
        index = _BRIGHTNESS_TYPES.get(self.brightness_type)
        if index is not None and index < len(self.brightness):
            return self.brightness[index]
        return max(self.brightness)

    def handle_state(self, payload):
        """Handle weather station state updates."""
        if "bType" in payload:
            self.brightness_type = payload["bType"]

        info = payload.get("info") or []
        found, temperature = parse_temperature_info(info)
        if found:
            self.temperature = temperature

        for item in info:
            code = str(item.get("text"))
            if code == _WIND_SPEED_INFO_CODE:
                self.wind_speed = _parse_float(item.get("value"))
            elif code == _RAIN_INFO_CODE:
                self.is_raining = True
            elif code == _NO_RAIN_INFO_CODE:
                self.is_raining = False
            elif code == _BRIGHTNESS_INFO_CODE:
                self.brightness = parse_brightness(item.get("value"))

        _LOGGER.debug(
            "Weather station %s state update: temp=%s wind=%s rain=%s "
            "brightness=%s (payload: %s)",
            self.name,
            self.temperature,
            self.wind_speed,
            self.is_raining,
            self.brightness,
            payload,
        )
        self.state.on_next(self)
