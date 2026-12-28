"""Support for Xcomfort sensors."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import logging
import math
import time
from typing import cast

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_IP_ADDRESS,
    LIGHT_LUX,
    PERCENTAGE,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfSpeed,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    CONF_ADD_APPLIANCE_POWER_SENSORS,
    CONF_ADD_HEATER_POWER_SENSORS,
    CONF_ADD_LIGHT_POWER_SENSORS,
    CONF_ADD_ROOM_POWER_SENSORS,
    CONF_POWER_ENERGY_SECTION,
    DOMAIN,
)
from .device_info import (
    get_heating_valve_device_info,
    get_rctouch_device_info,
    get_temperature_sensor_device_info,
    get_weather_station_device_info,
    temperature_sensor_device_identifier,
    weather_station_device_identifier,
)
from .entity_lifecycle import (
    async_write_state_safely,
    init_entity_lifecycle,
    mark_entity_added,
    subscribe_observable,
)
from .hub import XComfortHub
from .xcomfort.bridge import Room
from .xcomfort.constants import ComponentTypes
from .xcomfort.devices import (
    Appliance,
    Heater,
    HeatingValve,
    Light,
    MotionSensor,
    RcTouch,
    Rocker,
    Shade,
    TemperatureSensor,
    WaterSensor,
    WeatherStation,
)

_LOGGER = logging.getLogger(__name__)

# Multi-channel component types that should be grouped into a single device
MULTI_CHANNEL_COMPONENTS = {
    ComponentTypes.PUSH_BUTTON_2_CHANNEL,
    ComponentTypes.PUSH_BUTTON_4_CHANNEL,
    ComponentTypes.PUSH_BUTTON_MULTI_SENSOR_2_CHANNEL,
    ComponentTypes.PUSH_BUTTON_MULTI_SENSOR_4_CHANNEL,
    ComponentTypes.REMOTE_CONTROL_2_CHANNEL,
}


def _is_multi_channel_component(comp_type: int) -> bool:
    """Check if a component type is multi-channel."""
    return comp_type in MULTI_CHANNEL_COMPONENTS


def _get_power_sensor_options(entry: ConfigEntry) -> tuple[bool, bool, bool, bool]:
    """Return options for power/energy sensor creation."""
    options = entry.options
    section_options = options.get(CONF_POWER_ENERGY_SECTION, {})
    add_room = section_options.get(CONF_ADD_ROOM_POWER_SENSORS, True)
    add_heater = section_options.get(CONF_ADD_HEATER_POWER_SENSORS, False)
    add_light = section_options.get(CONF_ADD_LIGHT_POWER_SENSORS, False)
    add_appliance = section_options.get(CONF_ADD_APPLIANCE_POWER_SENSORS, False)
    return add_room, add_heater, add_light, add_appliance


def _remove_power_energy_entities(
    hass: HomeAssistant,
    entry: ConfigEntry,
    hub: XComfortHub,
    add_room_power_sensors: bool,
    add_heater_power_sensors: bool,
    add_light_power_sensors: bool,
    add_appliance_power_sensors: bool,
) -> None:
    """Remove power/energy entities when options are disabled."""
    entity_registry = er.async_get(hass)
    registry_entries = er.async_entries_for_config_entry(
        entity_registry, entry.entry_id
    )

    def _remove_entities_for_unique_ids(unique_ids: set[str], label: str) -> None:
        if not unique_ids:
            return
        removed = 0
        for reg_entry in registry_entries:
            if reg_entry.domain != "sensor":
                continue
            if reg_entry.unique_id in unique_ids:
                _LOGGER.info(
                    "Removing %s sensor entity due to options change: %s",
                    label,
                    reg_entry.entity_id,
                )
                entity_registry.async_remove(reg_entry.entity_id)
                removed += 1
        if removed:
            _LOGGER.debug("Removed %s %s entities", removed, label)

    def _power_energy_ids(iterable) -> set[str]:
        ids: set[str] = set()
        for dev in iterable:
            ids.add(f"power_{dev.name}_{dev.device_id}")
            ids.add(f"energy_{dev.name}_{dev.device_id}")
        return ids

    if not add_room_power_sensors:
        room_unique_ids: set[str] = set()
        for room in hub.rooms:
            room_unique_ids.add(f"energy_{room.room_id}")
            room_unique_ids.add(f"energy_kwh_{room.room_id}")
        _remove_entities_for_unique_ids(room_unique_ids, "room power/energy")

    if not add_heater_power_sensors:
        _remove_entities_for_unique_ids(
            _power_energy_ids(hub.get_heaters()), "heater power/energy"
        )

    if not add_light_power_sensors:
        _remove_entities_for_unique_ids(
            _power_energy_ids(hub.get_lights()), "light power/energy"
        )

    if not add_appliance_power_sensors:
        _remove_entities_for_unique_ids(
            _power_energy_ids(hub.get_appliances()), "appliance power/energy"
        )


def _build_device_sensors(
    hub: XComfortHub,
    devices: list,
    add_heater_power_sensors: bool,
    add_light_power_sensors: bool,
    add_appliance_power_sensors: bool,
) -> list[SensorEntity]:
    """Create sensors based on devices."""
    sensors: list[SensorEntity] = []
    processed_multi_sensor_comps = set()

    for device in devices:
        if isinstance(device, RcTouch):
            _LOGGER.debug(
                "Adding temperature and humidity sensors for RcTouch device %s",
                device.name,
            )
            sensors.append(XComfortRcTouchTemperatureSensor(hub, device))
            sensors.append(XComfortRcTouchHumiditySensor(hub, device))
        elif isinstance(device, HeatingValve):
            _LOGGER.debug(
                "Adding ambient temperature, device temperature, and valve position sensors for HeatingValve device %s",
                device.name,
            )
            sensors.append(XComfortHeatingValveAmbientTemperatureSensor(hub, device))
            sensors.append(XComfortHeatingValveDeviceTemperatureSensor(hub, device))
            sensors.append(XComfortHeatingValvePositionSensor(hub, device))
        elif isinstance(device, Heater):
            if add_heater_power_sensors:
                _LOGGER.debug(
                    "Adding temperature, heating demand, power, and energy sensors for Heater device %s",
                    device.name,
                )
            else:
                _LOGGER.debug(
                    "Adding temperature and heating demand sensors for Heater device %s",
                    device.name,
                )
            sensors.append(XComfortHeaterTemperatureSensor(hub, device))
            sensors.append(XComfortHeaterHeatingDemandSensor(hub, device))
            if add_heater_power_sensors:
                sensors.append(XComfortHeaterPowerSensor(hub, device))
                sensors.append(XComfortHeaterEnergySensor(hub, device))
        elif isinstance(device, Light) and add_light_power_sensors:
            _LOGGER.debug(
                "Adding power and energy sensors for Light device %s", device.name
            )
            sensors.append(XComfortLightPowerSensor(hub, device))
            sensors.append(XComfortLightEnergySensor(hub, device))
        elif isinstance(device, Appliance) and add_appliance_power_sensors:
            _LOGGER.debug(
                "Adding power and energy sensors for Appliance device %s", device.name
            )
            sensors.append(XComfortAppliancePowerSensor(hub, device))
            sensors.append(XComfortApplianceEnergySensor(hub, device))
        elif isinstance(device, TemperatureSensor):
            _LOGGER.debug(
                "Adding temperature sensor for temperature input %s", device.name
            )
            sensors.append(XComfortTemperatureInputSensor(hub, device))
        elif isinstance(device, WeatherStation):
            _LOGGER.debug("Adding weather sensors for weather station %s", device.name)
            sensors.extend(
                XComfortWeatherStationSensor(hub, device, description)
                for description in WEATHER_STATION_SENSORS
            )
        elif isinstance(device, Rocker) and device.has_sensors:
            comp = device.bridge._comps.get(device.comp_id)  # noqa: SLF001
            if not comp:
                _LOGGER.warning(
                    "Rocker %s has sensors but no component, skipping", device.name
                )
                continue

            # For multi-channel components, only create sensors once (not per button)
            if _is_multi_channel_component(comp.comp_type):
                if comp.comp_id in processed_multi_sensor_comps:
                    _LOGGER.debug(
                        "Skipping sensor creation for %s - already created for component %s",
                        device.name,
                        comp.name,
                    )
                    continue
                processed_multi_sensor_comps.add(comp.comp_id)
                _LOGGER.debug(
                    "Adding temperature and humidity sensors for multi-channel multisensor component %s",
                    comp.name,
                )
            else:
                _LOGGER.debug(
                    "Adding temperature and humidity sensors for multisensor Rocker %s",
                    device.name,
                )

            sensors.append(XComfortRockerTemperatureSensor(hub, device))
            sensors.append(XComfortRockerHumiditySensor(hub, device))

    return sensors


def _build_room_sensors(
    hub: XComfortHub,
    rooms: list,
    add_room_power_sensors: bool,
) -> list[SensorEntity]:
    """Create sensors based on rooms."""
    sensors: list[SensorEntity] = []

    for room in rooms:
        if room.state.value is None or not hasattr(room.state.value, "raw"):
            continue

        raw = room.state.value.raw

        if "lightsOn" in raw:
            sensors.append(XComfortRoomLightsOnSensor(hub, room))
        if "windowsOpen" in raw:
            sensors.append(XComfortRoomWindowsOpenSensor(hub, room))
        if "doorsOpen" in raw:
            sensors.append(XComfortRoomDoorsOpenSensor(hub, room))

        if add_room_power_sensors and "power" in raw:
            sensors.append(XComfortPowerSensor(hub, room))
            sensors.append(XComfortEnergySensor(hub, room))

        if "temperatureOnly" in raw:
            if "temp" in raw:
                sensors.append(XComfortRoomTemperatureSensor(hub, room))
            if "humidity" in raw:
                sensors.append(XComfortRoomHumiditySensor(hub, room))

            if raw.get("temperatureOnly") is False:
                if "currentMode" in raw:
                    sensors.append(XComfortRoomCurrentModeSensor(hub, room))
                sensors.append(XComfortRoomValveSensor(hub, room))

    return sensors


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up xComfort sensor devices."""
    hub = XComfortHub.get_hub(hass, entry)

    (
        add_room_power_sensors,
        add_heater_power_sensors,
        add_light_power_sensors,
        add_appliance_power_sensors,
    ) = _get_power_sensor_options(entry)

    _LOGGER.debug(
        "Power/energy sensor options: room=%s heater=%s light=%s appliance=%s",
        add_room_power_sensors,
        add_heater_power_sensors,
        add_light_power_sensors,
        add_appliance_power_sensors,
    )

    if add_light_power_sensors:
        _LOGGER.debug("Light power/energy sensors are enabled in options")
    if add_appliance_power_sensors:
        _LOGGER.debug("Appliance power/energy sensors are enabled in options")

    # Get IP address from config
    ip = str(entry.data.get(CONF_IP_ADDRESS))

    # Add hub diagnostic sensors immediately
    hub_sensors = [
        XComfortHubSensor(hub, entry, "hub_id", "Hub ID", "mdi:identifier"),
        XComfortHubSensor(
            hub, entry, "firmware_version", "Firmware Version", "mdi:chip"
        ),
        XComfortHubSensor(hub, entry, "bridge_name", "Bridge Name", "mdi:bridge"),
        XComfortHubSensor(hub, entry, "bridge_model", "Bridge Model", "mdi:devices"),
        XComfortHubSensor(hub, entry, "ip_address", "IP Address", "mdi:ip-network", ip),
        # Keep the old "home_scenes_count" attribute key to preserve the
        # existing entity's unique_id; the hub-side property now returns
        # the total scene count rather than the dashboard-slot count.
        XComfortHubSensor(
            hub,
            entry,
            "home_scenes_count",
            "Scenes Count",
            "mdi:script-text-outline",
        ),
    ]

    async_add_entities(hub_sensors)

    async def _wait_for_hub_then_setup():
        await hub.has_done_initial_load.wait()

        devices = list(hub.devices)
        rooms = list(hub.rooms)

        _LOGGER.debug("Found %s xcomfort devices", len(devices))
        _remove_power_energy_entities(
            hass,
            entry,
            hub,
            add_room_power_sensors,
            add_heater_power_sensors,
            add_light_power_sensors,
            add_appliance_power_sensors,
        )

        sensors = _build_device_sensors(
            hub,
            devices,
            add_heater_power_sensors,
            add_light_power_sensors,
            add_appliance_power_sensors,
        )

        _LOGGER.debug("Found %s xcomfort rooms", len(rooms))
        sensors.extend(_build_room_sensors(hub, rooms, add_room_power_sensors))

        # Diagnostic sensors: Signal + Battery + Device Temperature per
        # physical component, as applicable. Each one is attached to the
        # primary device of the component.
        signal_devices = hub.get_components_with_signal()
        battery_devices = hub.get_components_with_battery()
        # Device temperature is per-channel (silicon-level), not per-component
        # — so it's keyed by device, not primary-device-of-comp.
        device_temperature_devices = hub.get_devices_with_device_temperature()
        _LOGGER.debug(
            "Found %s components with signal info, %s with battery info, "
            "%s devices with device temperature",
            len(signal_devices),
            len(battery_devices),
            len(device_temperature_devices),
        )
        sensors.extend(XComfortSignalSensor(hub, d) for d in signal_devices)
        sensors.extend(XComfortBatterySensor(hub, d) for d in battery_devices)
        sensors.extend(
            XComfortDeviceTemperatureSensor(hub, d) for d in device_temperature_devices
        )

        _LOGGER.debug("Added %s sensor entities", len(sensors))
        async_add_entities(sensors)

    entry.async_create_task(hass, _wait_for_hub_then_setup())


class XComfortHubSensor(SensorEntity):
    """Sensor entity for xComfort hub diagnostics."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_has_entity_name = True

    def __init__(
        self,
        hub: XComfortHub,
        entry: ConfigEntry,
        attribute: str,
        name: str,
        icon: str,
        value: str | None = None,
    ):
        """Initialize the hub sensor.

        Args:
            hub: XComfortHub instance
            entry: ConfigEntry instance
            attribute: Hub attribute to display (hub_id, firmware_version, bridge_name, bridge_model, ip_address, or scenes_count)
            name: Display name for the sensor
            icon: MDI icon for the sensor
            value: Optional fixed value (for IP address)

        """
        self.hub = hub
        self._attribute = attribute
        self._fixed_value = value
        self._attr_name = name
        self._attr_icon = icon
        self._attr_unique_id = f"{hub.hub_id}_{attribute}"

        # Link to the hub device
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, hub.hub_id)},
        )

    @property
    def native_value(self) -> str | None:
        """Return the current value of the sensor."""
        # Return fixed value if provided (for IP address)
        if self._fixed_value is not None:
            return self._fixed_value
        # Otherwise get from hub attribute
        return getattr(self.hub, self._attribute, None)


class XComfortPowerSensor(SensorEntity):
    """Entity class for xComfort power sensors."""

    def __init__(self, hub: XComfortHub, room: Room):
        """Initialize the power sensor entity.

        Args:
            hub: XComfortHub instance
            room: Room instance

        """
        self.entity_description = SensorEntityDescription(
            key="current_consumption",
            device_class=SensorDeviceClass.POWER,
            native_unit_of_measurement=UnitOfPower.WATT,
            state_class=SensorStateClass.MEASUREMENT,
            name="Current consumption",
        )
        self.hub = hub
        self._room = room
        self._attr_name = f"{self._room.name} Power"
        # Keep the historical prod-compatible unique_id for room power sensors.
        # Although the name is misleading, changing it creates duplicate
        # `*_power_2` entities in existing installs.
        self._attr_unique_id = f"energy_{self._room.room_id}"
        self._unique_id = f"energy_{self._room.room_id}"
        self._state = None
        init_entity_lifecycle(self)

        device_id = f"room_{DOMAIN}_{hub.identifier}_{room.room_id}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, device_id)},
            name=self._room.name,
            manufacturer="Eaton",
            model="xComfort Room",
            via_device=(DOMAIN, hub.hub_id),
        )

    async def async_added_to_hass(self) -> None:
        """Subscribe to room state after entity attachment."""
        await super().async_added_to_hass()
        mark_entity_added(self)
        subscribe_observable(self, self._room.state, self._state_change, "room.state")

    def _state_change(self, state):
        """Handle state changes from the device."""
        should_update = self._state is not None

        self._state = state
        if should_update:
            async_write_state_safely(self, "room.state")

    @property
    def native_value(self):
        """Return the current power consumption."""
        if self._state is None:
            return None
        return self._state and self._state.power


class XComfortEnergySensor(RestoreSensor):
    """Entity class for xComfort energy sensors."""

    def __init__(self, hub: XComfortHub, room: Room):
        """Initialize the energy sensor entity.

        Args:
            hub: XComfortHub instance
            room: Room instance

        """
        self.entity_description = SensorEntityDescription(
            key="energy_used",
            device_class=SensorDeviceClass.ENERGY,
            native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
            state_class=SensorStateClass.TOTAL_INCREASING,
            name="Energy consumption",
        )
        self.hub = hub
        self._room = room
        self._attr_name = f"{self._room.name} Energy"
        self._attr_unique_id = f"energy_kwh_{self._room.room_id}"
        self._unique_id = f"energy_kwh_{self._room.room_id}"
        self._state = None
        init_entity_lifecycle(self)
        self._updateTime = time.monotonic()
        self._consumption = 0

        device_id = f"room_{DOMAIN}_{hub.identifier}_{room.room_id}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, device_id)},
            name=self._room.name,
            manufacturer="Eaton",
            model="xComfort Room",
            via_device=(DOMAIN, hub.hub_id),
        )

    async def async_added_to_hass(self) -> None:
        """Call when entity about to be added to hass."""
        await super().async_added_to_hass()
        savedstate = await self.async_get_last_sensor_data()
        if savedstate:
            self._consumption = cast("float", savedstate.native_value)
        mark_entity_added(self)
        subscribe_observable(self, self._room.state, self._state_change, "room.state")

    def _state_change(self, state):
        should_update = self._state is not None
        self._state = state
        if should_update:
            async_write_state_safely(self, "room.state")

    def calculate(self, power):
        """Calculate energy consumption since last update."""
        now = time.monotonic()
        timediff = math.floor(
            now - self._updateTime
        )  # number of seconds since last update
        self._consumption += (
            power / 3600 / 1000 * timediff
        )  # Calculate, in kWh, energy consumption since last update.
        self._updateTime = now

    @property
    def native_value(self):
        """Return the current value."""
        if self._state and self._state.power is not None:
            self.calculate(self._state.power)
            return self._consumption
        return None


class XComfortRcTouchTemperatureSensor(SensorEntity):
    """Entity class for xComfort RC Touch temperature sensors."""

    def __init__(self, hub: XComfortHub, device: RcTouch):
        """Initialize the temperature sensor entity.

        Args:
            hub: XComfortHub instance
            device: RcTouch device instance

        """
        self.entity_description = SensorEntityDescription(
            key="temperature",
            device_class=SensorDeviceClass.TEMPERATURE,
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
            state_class=SensorStateClass.MEASUREMENT,
            name="Temperature",
        )
        self._device = device
        self._attr_name = f"{self._device.name} Temperature"
        self._attr_unique_id = (
            f"temperature_{self._device.name}_{self._device.device_id}"
        )

        self.hub = hub
        self._state = None
        init_entity_lifecycle(self)

        self._attr_device_info = get_rctouch_device_info(hub, device)

    async def async_added_to_hass(self) -> None:
        """Subscribe to device state after entity attachment."""
        await super().async_added_to_hass()
        mark_entity_added(self)
        subscribe_observable(
            self, self._device.state, self._state_change, "device.state"
        )

    def _state_change(self, state):
        should_update = self._state is not None

        self._state = state
        if should_update:
            async_write_state_safely(self, "device.state")

    @property
    def native_value(self):
        """Return the current value."""
        return self._state and self._state.temperature


class XComfortRcTouchHumiditySensor(SensorEntity):
    """Entity class for xComfort RC Touch humidity sensors."""

    def __init__(self, hub: XComfortHub, device: RcTouch):
        """Initialize the humidity sensor entity.

        Args:
            hub: XComfortHub instance
            device: RcTouch device instance

        """
        self.entity_description = SensorEntityDescription(
            key="humidity",
            device_class=SensorDeviceClass.HUMIDITY,
            native_unit_of_measurement=PERCENTAGE,
            state_class=SensorStateClass.MEASUREMENT,
            name="Humidity",
        )
        self._device = device
        self._attr_name = f"{self._device.name} Humidity"
        self._attr_unique_id = f"humidity_{self._device.name}_{self._device.device_id}"

        self.hub = hub
        self._state = None
        init_entity_lifecycle(self)

        self._attr_device_info = get_rctouch_device_info(hub, device)

    async def async_added_to_hass(self) -> None:
        """Subscribe to device state after entity attachment."""
        await super().async_added_to_hass()
        mark_entity_added(self)
        subscribe_observable(
            self, self._device.state, self._state_change, "device.state"
        )

    def _state_change(self, state):
        should_update = self._state is not None

        self._state = state
        if should_update:
            async_write_state_safely(self, "device.state")

    @property
    def native_value(self):
        """Return the current value."""
        return self._state and self._state.humidity


class XComfortHeaterTemperatureSensor(SensorEntity):
    """Entity class for xComfort Heater temperature sensors."""

    def __init__(self, hub: XComfortHub, device: Heater):
        """Initialize the temperature sensor entity.

        Args:
            hub: XComfortHub instance
            device: Heater device instance

        """
        self.entity_description = SensorEntityDescription(
            key="temperature",
            device_class=SensorDeviceClass.TEMPERATURE,
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
            state_class=SensorStateClass.MEASUREMENT,
            name="Temperature",
        )
        self._device = device
        self._attr_name = f"{self._device.name} Temperature"
        self._attr_unique_id = (
            f"temperature_{self._device.name}_{self._device.device_id}"
        )

        self.hub = hub
        self._state = None
        init_entity_lifecycle(self)

        # Create device info for the heater
        device_id = f"heater_{DOMAIN}_{hub.identifier}-{device.device_id}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, device_id)},
            name=device.name,
            manufacturer="Eaton",
            model="xComfort Heating Actuator",
            via_device=(DOMAIN, hub.hub_id),
        )

    async def async_added_to_hass(self) -> None:
        """Subscribe to device state after entity attachment."""
        await super().async_added_to_hass()
        mark_entity_added(self)
        subscribe_observable(
            self, self._device.state, self._state_change, "device.state"
        )

    def _state_change(self, state):
        should_update = self._state is not None

        self._state = state
        if should_update:
            async_write_state_safely(self, "device.state")

    @property
    def native_value(self):
        """Return the current value."""
        return self._state and self._state.device_temperature


class XComfortHeaterHeatingDemandSensor(SensorEntity):
    """Entity class for xComfort Heater heating demand sensors."""

    def __init__(self, hub: XComfortHub, device: Heater):
        """Initialize the heating demand sensor entity.

        Args:
            hub: XComfortHub instance
            device: Heater device instance

        """
        self.entity_description = SensorEntityDescription(
            key="heating_demand",
            native_unit_of_measurement=PERCENTAGE,
            state_class=SensorStateClass.MEASUREMENT,
            name="Heating Demand",
        )
        self._device = device
        self._attr_name = f"{self._device.name} Heating Demand"
        self._attr_unique_id = (
            f"heating_demand_{self._device.name}_{self._device.device_id}"
        )
        self._attr_icon = "mdi:radiator"

        self.hub = hub
        self._state = None
        init_entity_lifecycle(self)

        # Link to the same device as the temperature sensor
        device_id = f"heater_{DOMAIN}_{hub.identifier}-{device.device_id}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, device_id)},
        )

    async def async_added_to_hass(self) -> None:
        """Subscribe to device state after entity attachment."""
        await super().async_added_to_hass()
        mark_entity_added(self)
        subscribe_observable(
            self, self._device.state, self._state_change, "device.state"
        )

    def _state_change(self, state):
        should_update = self._state is not None

        self._state = state
        if should_update:
            async_write_state_safely(self, "device.state")

    @property
    def native_value(self):
        """Return the current value."""
        return self._state and self._state.heating_demand


class XComfortHeaterPowerSensor(SensorEntity):
    """Entity class for xComfort Heater power sensors."""

    def __init__(self, hub: XComfortHub, device: Heater):
        """Initialize the power sensor entity.

        Args:
            hub: XComfortHub instance
            device: Heater device instance

        """
        self.entity_description = SensorEntityDescription(
            key="power",
            device_class=SensorDeviceClass.POWER,
            native_unit_of_measurement=UnitOfPower.WATT,
            state_class=SensorStateClass.MEASUREMENT,
            name="Power",
        )
        self._device = device
        self._attr_name = f"{self._device.name} Power"
        self._attr_unique_id = f"power_{self._device.name}_{self._device.device_id}"

        self.hub = hub
        self._state = None
        init_entity_lifecycle(self)

        # Link to the same device as the temperature sensor
        device_id = f"heater_{DOMAIN}_{hub.identifier}-{device.device_id}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, device_id)},
        )

    async def async_added_to_hass(self) -> None:
        """Subscribe to device state after entity attachment."""
        await super().async_added_to_hass()
        mark_entity_added(self)
        subscribe_observable(
            self, self._device.state, self._state_change, "device.state"
        )

    def _state_change(self, state):
        should_update = self._state is not None
        self._state = state
        if should_update:
            async_write_state_safely(self, "device.state")

    @property
    def native_value(self):
        """Return the current value."""
        return self._state and self._state.power


class XComfortHeaterEnergySensor(RestoreSensor):
    """Entity class for xComfort Heater energy sensors."""

    def __init__(self, hub: XComfortHub, device: Heater):
        """Initialize the energy sensor entity.

        Args:
            hub: XComfortHub instance
            device: Heater device instance

        """
        self.entity_description = SensorEntityDescription(
            key="energy",
            device_class=SensorDeviceClass.ENERGY,
            native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
            state_class=SensorStateClass.TOTAL_INCREASING,
            name="Energy",
        )
        self._device = device
        self._attr_name = f"{self._device.name} Energy"
        self._attr_unique_id = f"energy_{self._device.name}_{self._device.device_id}"

        self.hub = hub
        self._state = None
        self._update_time = time.monotonic()
        self._consumption = 0.0
        init_entity_lifecycle(self)

        # Link to the same device as the temperature sensor
        device_id = f"heater_{DOMAIN}_{hub.identifier}-{device.device_id}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, device_id)},
        )

    async def async_added_to_hass(self) -> None:
        """Call when entity about to be added to hass."""
        await super().async_added_to_hass()
        saved_state = await self.async_get_last_sensor_data()
        if saved_state and saved_state.native_value is not None:
            self._consumption = cast("float", saved_state.native_value)
        mark_entity_added(self)
        subscribe_observable(
            self, self._device.state, self._state_change, "device.state"
        )

    def _state_change(self, state):
        should_update = self._state is not None
        self._state = state
        if should_update:
            async_write_state_safely(self, "device.state")

    def _calculate(self, power: float) -> None:
        """Calculate energy consumption since last update."""
        now = time.monotonic()
        time_diff = now - self._update_time  # number of seconds since last update
        self._consumption += (
            power / 3600 / 1000 * time_diff
        )  # Calculate, in kWh, energy consumption since last update
        self._update_time = now

    @property
    def native_value(self):
        """Return the current value."""
        if self._state and self._state.power is not None:
            self._calculate(self._state.power)
            return round(self._consumption, 3)
        return None


class XComfortLightPowerSensor(SensorEntity):
    """Entity class for xComfort Light power sensors."""

    def __init__(self, hub: XComfortHub, device: Light):
        """Initialize the power sensor entity.

        Args:
            hub: XComfortHub instance
            device: Light device instance

        """
        self.entity_description = SensorEntityDescription(
            key="power",
            device_class=SensorDeviceClass.POWER,
            native_unit_of_measurement=UnitOfPower.WATT,
            state_class=SensorStateClass.MEASUREMENT,
            name="Power",
        )
        self._device = device
        self._attr_name = f"{self._device.name} Power"
        self._attr_unique_id = f"power_{self._device.name}_{self._device.device_id}"

        self.hub = hub
        self._state = None
        init_entity_lifecycle(self)

        device_id = f"light_{DOMAIN}_{hub.identifier}-{device.device_id}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, device_id)},
            name=device.name,
            manufacturer="Eaton",
            model="xComfort Light",
            via_device=(DOMAIN, hub.hub_id),
        )

    async def async_added_to_hass(self) -> None:
        """Subscribe to device state after entity attachment."""
        await super().async_added_to_hass()
        mark_entity_added(self)
        subscribe_observable(
            self, self._device.state, self._state_change, "device.state"
        )

    def _state_change(self, state):
        should_update = self._state is not None
        self._state = state
        if should_update:
            async_write_state_safely(self, "device.state")

    @property
    def native_value(self):
        """Return the current value."""
        return self._state and getattr(self._state, "power", None)


class XComfortLightEnergySensor(RestoreSensor):
    """Entity class for xComfort Light energy sensors."""

    def __init__(self, hub: XComfortHub, device: Light):
        """Initialize the energy sensor entity.

        Args:
            hub: XComfortHub instance
            device: Light device instance

        """
        self.entity_description = SensorEntityDescription(
            key="energy",
            device_class=SensorDeviceClass.ENERGY,
            native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
            state_class=SensorStateClass.TOTAL_INCREASING,
            name="Energy",
        )
        self._device = device
        self._attr_name = f"{self._device.name} Energy"
        self._attr_unique_id = f"energy_{self._device.name}_{self._device.device_id}"

        self.hub = hub
        self._state = None
        init_entity_lifecycle(self)
        self._update_time = time.monotonic()
        self._consumption = 0.0

        device_id = f"light_{DOMAIN}_{hub.identifier}-{device.device_id}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, device_id)},
            name=device.name,
            manufacturer="Eaton",
            model="xComfort Light",
            via_device=(DOMAIN, hub.hub_id),
        )

    async def async_added_to_hass(self) -> None:
        """Call when entity about to be added to hass."""
        await super().async_added_to_hass()
        saved_state = await self.async_get_last_sensor_data()
        if saved_state and saved_state.native_value is not None:
            self._consumption = cast("float", saved_state.native_value)
        mark_entity_added(self)
        subscribe_observable(
            self, self._device.state, self._state_change, "device.state"
        )

    def _state_change(self, state):
        should_update = self._state is not None
        self._state = state
        if should_update:
            async_write_state_safely(self, "device.state")

    def _calculate(self, power: float) -> None:
        """Calculate energy consumption since last update."""
        now = time.monotonic()
        time_diff = now - self._update_time
        self._consumption += power / 3600 / 1000 * time_diff
        self._update_time = now

    @property
    def native_value(self):
        """Return the current value."""
        if self._state and getattr(self._state, "power", None) is not None:
            self._calculate(self._state.power)
            return round(self._consumption, 3)
        return None


class XComfortAppliancePowerSensor(SensorEntity):
    """Entity class for xComfort Appliance power sensors."""

    def __init__(self, hub: XComfortHub, device: Appliance):
        """Initialize the power sensor entity.

        Args:
            hub: XComfortHub instance
            device: Appliance device instance

        """
        self.entity_description = SensorEntityDescription(
            key="power",
            device_class=SensorDeviceClass.POWER,
            native_unit_of_measurement=UnitOfPower.WATT,
            state_class=SensorStateClass.MEASUREMENT,
            name="Power",
        )
        self._device = device
        self._attr_name = f"{self._device.name} Power"
        self._attr_unique_id = f"power_{self._device.name}_{self._device.device_id}"

        self.hub = hub
        self._state = None
        init_entity_lifecycle(self)

        # Link to the same HA device as the switch entity for this appliance.
        device_id = f"switch_{DOMAIN}_{hub.identifier}-{device.device_id}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, device_id)},
            name=device.name,
            manufacturer="Eaton",
            model="Other appliance",
            via_device=(DOMAIN, hub.hub_id),
        )

    async def async_added_to_hass(self) -> None:
        """Subscribe to device state after entity attachment."""
        await super().async_added_to_hass()
        mark_entity_added(self)
        subscribe_observable(
            self, self._device.state, self._state_change, "device.state"
        )

    def _state_change(self, state):
        should_update = self._state is not None
        self._state = state
        if should_update:
            async_write_state_safely(self, "device.state")

    @property
    def native_value(self):
        """Return the current value."""
        return self._state and getattr(self._state, "power", None)


class XComfortApplianceEnergySensor(RestoreSensor):
    """Entity class for xComfort Appliance energy sensors."""

    def __init__(self, hub: XComfortHub, device: Appliance):
        """Initialize the energy sensor entity.

        Args:
            hub: XComfortHub instance
            device: Appliance device instance

        """
        self.entity_description = SensorEntityDescription(
            key="energy",
            device_class=SensorDeviceClass.ENERGY,
            native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
            state_class=SensorStateClass.TOTAL_INCREASING,
            name="Energy",
        )
        self._device = device
        self._attr_name = f"{self._device.name} Energy"
        self._attr_unique_id = f"energy_{self._device.name}_{self._device.device_id}"

        self.hub = hub
        self._state = None
        init_entity_lifecycle(self)
        self._update_time = time.monotonic()
        self._consumption = 0.0

        # Link to the same HA device as the switch entity for this appliance.
        device_id = f"switch_{DOMAIN}_{hub.identifier}-{device.device_id}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, device_id)},
            name=device.name,
            manufacturer="Eaton",
            model="Other appliance",
            via_device=(DOMAIN, hub.hub_id),
        )

    async def async_added_to_hass(self) -> None:
        """Call when entity about to be added to hass."""
        await super().async_added_to_hass()
        saved_state = await self.async_get_last_sensor_data()
        if saved_state and saved_state.native_value is not None:
            self._consumption = cast("float", saved_state.native_value)
        mark_entity_added(self)
        subscribe_observable(
            self, self._device.state, self._state_change, "device.state"
        )

    def _state_change(self, state):
        should_update = self._state is not None
        self._state = state
        if should_update:
            async_write_state_safely(self, "device.state")

    def _calculate(self, power: float) -> None:
        """Calculate energy consumption since last update."""
        now = time.monotonic()
        time_diff = now - self._update_time
        self._consumption += power / 3600 / 1000 * time_diff
        self._update_time = now

    @property
    def native_value(self):
        """Return the current value."""
        if self._state and getattr(self._state, "power", None) is not None:
            self._calculate(self._state.power)
            return round(self._consumption, 3)
        return None


class XComfortRockerTemperatureSensor(SensorEntity):
    """Entity class for xComfort Rocker multisensor temperature sensors."""

    def __init__(self, hub: XComfortHub, device: Rocker):
        """Initialize the temperature sensor entity.

        Args:
            hub: XComfortHub instance
            device: Rocker device instance with sensor capabilities

        """
        self.entity_description = SensorEntityDescription(
            key="temperature",
            device_class=SensorDeviceClass.TEMPERATURE,
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
            state_class=SensorStateClass.MEASUREMENT,
            name="Temperature",
        )
        self._device = device
        comp = device.bridge._comps.get(device.comp_id)  # noqa: SLF001
        comp_name = comp.name if comp else "Unknown"
        self._attr_name = f"{comp_name} Temperature"
        self._attr_unique_id = f"temperature_rocker_{device.device_id}"

        # Link to the same device as the event entity
        # All pushbutton components now use component-based device identifier
        # xComfort Component = Home Assistant Device
        device_identifier = f"event_{DOMAIN}_comp_{device.comp_id}"

        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, device_identifier)},
        )

        self.hub = hub
        self._state = None
        init_entity_lifecycle(self)

    async def async_added_to_hass(self) -> None:
        """Subscribe to device state after entity attachment."""
        await super().async_added_to_hass()
        mark_entity_added(self)
        subscribe_observable(
            self, self._device.state, self._state_change, "device.state"
        )

    def _state_change(self, state):
        should_update = self._state is not None

        self._state = state
        if should_update:
            async_write_state_safely(self, "device.state")

    @property
    def native_value(self):
        """Return the current value."""
        if self._state is None:
            return None
        # Handle both RockerSensorState and legacy bool states
        if hasattr(self._state, "temperature"):
            return self._state.temperature
        return None


class XComfortRockerHumiditySensor(SensorEntity):
    """Entity class for xComfort Rocker multisensor humidity sensors."""

    def __init__(self, hub: XComfortHub, device: Rocker):
        """Initialize the humidity sensor entity.

        Args:
            hub: XComfortHub instance
            device: Rocker device instance with sensor capabilities

        """
        self.entity_description = SensorEntityDescription(
            key="humidity",
            device_class=SensorDeviceClass.HUMIDITY,
            native_unit_of_measurement=PERCENTAGE,
            state_class=SensorStateClass.MEASUREMENT,
            name="Humidity",
        )
        self._device = device
        comp = device.bridge._comps.get(device.comp_id)  # noqa: SLF001
        comp_name = comp.name if comp else "Unknown"
        self._attr_name = f"{comp_name} Humidity"
        self._attr_unique_id = f"humidity_rocker_{device.device_id}"

        # Link to the same device as the event entity
        # All pushbutton components now use component-based device identifier
        # xComfort Component = Home Assistant Device
        device_identifier = f"event_{DOMAIN}_comp_{device.comp_id}"

        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, device_identifier)},
        )

        self.hub = hub
        self._state = None
        init_entity_lifecycle(self)

    async def async_added_to_hass(self) -> None:
        """Subscribe to device state after entity attachment."""
        await super().async_added_to_hass()
        mark_entity_added(self)
        subscribe_observable(
            self, self._device.state, self._state_change, "device.state"
        )

    def _state_change(self, state):
        should_update = self._state is not None

        self._state = state
        if should_update:
            async_write_state_safely(self, "device.state")

    @property
    def native_value(self):
        """Return the current value."""
        if self._state is None:
            return None
        # Handle both RockerSensorState and legacy bool states
        if hasattr(self._state, "humidity"):
            return self._state.humidity
        return None


class XComfortRoomSensorBase(SensorEntity):
    """Base class for xComfort room sensors."""

    _attr_has_entity_name = True

    def __init__(
        self,
        hub: XComfortHub,
        room: Room,
        key: str,
        name: str,
        icon: str,
        state_key: str,
        device_class: SensorDeviceClass | None = None,
        unit: str | None = None,
        state_class: SensorStateClass | None = SensorStateClass.MEASUREMENT,
        value_fn=None,
    ):
        """Initialize the room sensor entity.

        Args:
            hub: XComfortHub instance
            room: Room instance
            key: Sensor key
            name: Sensor name
            icon: MDI icon
            state_key: Key to read from room state
            device_class: Sensor device class (optional)
            unit: Unit of measurement (optional)
            state_class: State class (optional)
            value_fn: Custom value function (optional)

        """
        self.entity_description = SensorEntityDescription(
            key=key,
            device_class=device_class,
            native_unit_of_measurement=unit,
            state_class=state_class,
            name=name,
        )
        self.hub = hub
        self._room = room
        self._state_key = state_key
        self._value_fn = value_fn
        self._attr_name = name
        self._attr_unique_id = f"room_{key}_{room.room_id}"
        self._attr_icon = icon
        self._state = None
        init_entity_lifecycle(self)

        device_id = f"room_{DOMAIN}_{hub.identifier}_{room.room_id}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, device_id)},
            name=room.name,
            manufacturer="Eaton",
            model="xComfort Room",
            via_device=(DOMAIN, hub.hub_id),
        )

    async def async_added_to_hass(self) -> None:
        """Subscribe to room state after entity attachment."""
        await super().async_added_to_hass()
        mark_entity_added(self)
        subscribe_observable(self, self._room.state, self._state_change, "room.state")

    def _state_change(self, state):
        """Handle state changes from the room."""
        should_update = self._state is not None
        self._state = state
        if should_update:
            async_write_state_safely(self, "room.state")

    @property
    def native_value(self):
        """Return the current value."""
        if self._state is None or not hasattr(self._state, "raw"):
            return None

        value = self._state.raw.get(self._state_key)
        if self._value_fn:
            return self._value_fn(value, self._state.raw)
        return value


# Room sensor factory functions
def XComfortRoomLightsOnSensor(hub: XComfortHub, room: Room):
    """Create a room lights on sensor."""
    return XComfortRoomSensorBase(
        hub, room, "lights_on", "Lights On", "mdi:lightbulb-on", "lightsOn"
    )


def XComfortRoomWindowsOpenSensor(hub: XComfortHub, room: Room):
    """Create a room windows open sensor."""
    return XComfortRoomSensorBase(
        hub,
        room,
        "windows_open",
        "Windows Open",
        "mdi:window-open-variant",
        "windowsOpen",
    )


def XComfortRoomDoorsOpenSensor(hub: XComfortHub, room: Room):
    """Create a room doors open sensor."""
    return XComfortRoomSensorBase(
        hub, room, "doors_open", "Doors Open", "mdi:door-open", "doorsOpen"
    )


def XComfortRoomTemperatureSensor(hub: XComfortHub, room: Room):
    """Create a room temperature sensor."""
    return XComfortRoomSensorBase(
        hub,
        room,
        "temperature",
        "Temperature",
        None,
        "temp",
        device_class=SensorDeviceClass.TEMPERATURE,
        unit=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
    )


def XComfortRoomHumiditySensor(hub: XComfortHub, room: Room):
    """Create a room humidity sensor."""
    return XComfortRoomSensorBase(
        hub,
        room,
        "humidity",
        "Humidity",
        None,
        "humidity",
        device_class=SensorDeviceClass.HUMIDITY,
        unit=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
    )


def XComfortRoomCurrentModeSensor(hub: XComfortHub, room: Room):
    """Create a room current mode sensor."""

    def map_mode(value, raw):
        """Map mode value to friendly name."""
        current_mode = value or raw.get("mode")
        if current_mode == 0:
            return "Unknown"
        if current_mode == 1:
            return "Frost Protection"
        if current_mode == 2:
            return "Eco"
        if current_mode == 3:
            return "Comfort"
        return current_mode

    return XComfortRoomSensorBase(
        hub,
        room,
        "current_mode",
        "Current Mode",
        "mdi:thermostat",
        "currentMode",
        state_class=None,
        value_fn=map_mode,
    )


def XComfortRoomValveSensor(hub: XComfortHub, room: Room):
    """Create a room valve/heating demand sensor."""
    return XComfortRoomSensorBase(
        hub,
        room,
        "heating_demand",
        "Heating Demand",
        "mdi:radiator",
        "valve",
        unit=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
    )


class XComfortHeatingValveAmbientTemperatureSensor(SensorEntity):
    """Entity class for xComfort HeatingValve ambient temperature sensors."""

    def __init__(self, hub: XComfortHub, device: HeatingValve):
        """Initialize the ambient temperature sensor entity.

        Args:
            hub: XComfortHub instance
            device: HeatingValve device instance

        """
        self.entity_description = SensorEntityDescription(
            key="temperature",
            device_class=SensorDeviceClass.TEMPERATURE,
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
            state_class=SensorStateClass.MEASUREMENT,
            name="Temperature",
        )
        self._device = device
        self._attr_name = f"{self._device.name} Temperature"
        self._attr_unique_id = (
            f"temperature_{self._device.name}_{self._device.device_id}"
        )

        self.hub = hub
        self._state = None
        init_entity_lifecycle(self)

        self._attr_device_info = get_heating_valve_device_info(hub, device)

    async def async_added_to_hass(self) -> None:
        """Subscribe to device state after entity attachment."""
        await super().async_added_to_hass()
        mark_entity_added(self)
        subscribe_observable(
            self, self._device.state, self._state_change, "device.state"
        )

    def _state_change(self, state):
        should_update = self._state is not None
        self._state = state
        if should_update:
            async_write_state_safely(self, "device.state")

    @property
    def native_value(self):
        """Return the current value."""
        return self._state and self._state.ambient_temperature


class XComfortHeatingValveDeviceTemperatureSensor(SensorEntity):
    """Entity class for xComfort HeatingValve device temperature sensors."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, hub: XComfortHub, device: HeatingValve):
        """Initialize the device temperature sensor entity.

        Args:
            hub: XComfortHub instance
            device: HeatingValve device instance

        """
        self.entity_description = SensorEntityDescription(
            key="device_temperature",
            device_class=SensorDeviceClass.TEMPERATURE,
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
            state_class=SensorStateClass.MEASUREMENT,
            name="Device Temperature",
        )
        self._device = device
        self._attr_name = f"{self._device.name} Device Temperature"
        self._attr_unique_id = (
            f"device_temperature_{self._device.name}_{self._device.device_id}"
        )

        self.hub = hub
        self._state = None
        init_entity_lifecycle(self)

        # Link to the same HA device
        self._attr_device_info = DeviceInfo(
            identifiers={
                (DOMAIN, f"heating_valve_{DOMAIN}_{hub.identifier}-{device.device_id}")
            },
        )

    async def async_added_to_hass(self) -> None:
        """Subscribe to device state after entity attachment."""
        await super().async_added_to_hass()
        mark_entity_added(self)
        subscribe_observable(
            self, self._device.state, self._state_change, "device.state"
        )

    def _state_change(self, state):
        should_update = self._state is not None
        self._state = state
        if should_update:
            async_write_state_safely(self, "device.state")

    @property
    def native_value(self):
        """Return the current value."""
        return self._state and self._state.device_temperature


class XComfortHeatingValvePositionSensor(SensorEntity):
    """Entity class for xComfort HeatingValve position sensors."""

    def __init__(self, hub: XComfortHub, device: HeatingValve):
        """Initialize the valve position sensor entity.

        Args:
            hub: XComfortHub instance
            device: HeatingValve device instance

        """
        self.entity_description = SensorEntityDescription(
            key="valve_position",
            native_unit_of_measurement=PERCENTAGE,
            state_class=SensorStateClass.MEASUREMENT,
            name="Valve Position",
        )
        self._device = device
        self._attr_name = f"{self._device.name} Valve Position"
        self._attr_unique_id = (
            f"valve_position_{self._device.name}_{self._device.device_id}"
        )
        self._attr_icon = "mdi:valve"

        self.hub = hub
        self._state = None
        init_entity_lifecycle(self)

        # Link to the same HA device
        self._attr_device_info = DeviceInfo(
            identifiers={
                (DOMAIN, f"heating_valve_{DOMAIN}_{hub.identifier}-{device.device_id}")
            },
        )

    async def async_added_to_hass(self) -> None:
        """Subscribe to device state after entity attachment."""
        await super().async_added_to_hass()
        mark_entity_added(self)
        subscribe_observable(
            self, self._device.state, self._state_change, "device.state"
        )

    def _state_change(self, state):
        should_update = self._state is not None
        self._state = state
        if should_update:
            async_write_state_safely(self, "device.state")

    @property
    def native_value(self):
        """Return the current value."""
        return self._state and self._state.valve_position


class XComfortTemperatureInputSensor(SensorEntity):
    """Temperature reading of a temperature sensor input (CTEU-02/01).

    One entity per input channel. All inputs of a component share the
    component's device card, so the entity is named after the channel
    (e.g. "Outdoor probe") unless that equals the component name.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, hub: XComfortHub, device: TemperatureSensor) -> None:
        """Initialise sensor tied to a temperature input channel."""
        self.hub = hub
        self._device = device
        init_entity_lifecycle(self)
        self._attr_unique_id = (
            f"temperature_input_{DOMAIN}_{hub.identifier}-{device.device_id}"
        )
        self._attr_device_info = get_temperature_sensor_device_info(hub, device)
        comp = hub.bridge.comps.get(device.comp_id)
        self._attr_name = (
            None if comp is not None and device.name == comp.name else device.name
        )

    async def async_added_to_hass(self) -> None:
        """Subscribe to device state so new readings flow to the UI."""
        await super().async_added_to_hass()
        mark_entity_added(self)
        subscribe_observable(self, self._device.state, self._on_state, "device.state")

    def _on_state(self, _state) -> None:
        async_write_state_safely(self, "device.state")

    @property
    def native_value(self) -> float | None:
        """Return the temperature in °C, or None if unknown."""
        return self._device.temperature


@dataclass(frozen=True, kw_only=True)
class XComfortWeatherStationSensorEntityDescription(SensorEntityDescription):
    """Describes a weather station reading."""

    value_fn: Callable[[WeatherStation], float | None]


WEATHER_STATION_SENSORS: tuple[XComfortWeatherStationSensorEntityDescription, ...] = (
    XComfortWeatherStationSensorEntityDescription(
        key="temperature",
        name="Temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda station: station.temperature,
    ),
    XComfortWeatherStationSensorEntityDescription(
        key="wind_speed",
        name="Wind speed",
        device_class=SensorDeviceClass.WIND_SPEED,
        native_unit_of_measurement=UnitOfSpeed.METERS_PER_SECOND,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda station: station.wind_speed,
    ),
    XComfortWeatherStationSensorEntityDescription(
        key="illuminance",
        name="Illuminance",
        device_class=SensorDeviceClass.ILLUMINANCE,
        native_unit_of_measurement=LIGHT_LUX,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda station: station.brightness_main,
    ),
    XComfortWeatherStationSensorEntityDescription(
        key="illuminance_left",
        name="Illuminance left",
        device_class=SensorDeviceClass.ILLUMINANCE,
        native_unit_of_measurement=LIGHT_LUX,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda station: station.brightness_left,
    ),
    XComfortWeatherStationSensorEntityDescription(
        key="illuminance_middle",
        name="Illuminance middle",
        device_class=SensorDeviceClass.ILLUMINANCE,
        native_unit_of_measurement=LIGHT_LUX,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda station: station.brightness_middle,
    ),
    XComfortWeatherStationSensorEntityDescription(
        key="illuminance_right",
        name="Illuminance right",
        device_class=SensorDeviceClass.ILLUMINANCE,
        native_unit_of_measurement=LIGHT_LUX,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda station: station.brightness_right,
    ),
)


class XComfortWeatherStationSensor(SensorEntity):
    """A reading of an xComfort weather station (CWSA-04/01).

    "Illuminance" is the light sensor the bridge uses as its main
    brightness (the station's bType setting); left/middle/right expose
    the three individual light sensors.
    """

    entity_description: XComfortWeatherStationSensorEntityDescription
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self,
        hub: XComfortHub,
        device: WeatherStation,
        description: XComfortWeatherStationSensorEntityDescription,
    ) -> None:
        """Initialise sensor tied to a weather station reading."""
        self.entity_description = description
        self.hub = hub
        self._device = device
        init_entity_lifecycle(self)
        self._attr_unique_id = (
            f"weather_{description.key}_{DOMAIN}_{hub.identifier}-{device.device_id}"
        )
        self._attr_device_info = get_weather_station_device_info(hub, device)

    async def async_added_to_hass(self) -> None:
        """Subscribe to device state so new readings flow to the UI."""
        await super().async_added_to_hass()
        mark_entity_added(self)
        subscribe_observable(self, self._device.state, self._on_state, "device.state")

    def _on_state(self, _state) -> None:
        async_write_state_safely(self, "device.state")

    @property
    def native_value(self) -> float | None:
        """Return the current reading, or None if unknown."""
        return self.entity_description.value_fn(self._device)


def _component_device_identifier(hub: XComfortHub, device) -> str:
    """Return the HA-device identifier of the platform that owns `device`.

    Diagnostic sensors (signal, battery) should land on the same HA device
    card as the primary entity for that component — otherwise they show
    up orphaned on the bridge card. Each platform uses its own identifier
    scheme; this resolver reproduces those schemes so the diagnostic
    sensors can attach to the matching device.

    Falls back to the hub's identifier for device types that don't
    currently register a device card of their own (binary sensors).
    """
    if isinstance(device, Light):
        return f"light_{DOMAIN}_{hub.identifier}-{device.device_id}"
    if isinstance(device, Appliance):
        return f"switch_{DOMAIN}_{hub.identifier}-{device.device_id}"
    if isinstance(device, Shade):
        return f"shade_{DOMAIN}_{hub.identifier}-{device.device_id}"
    if isinstance(device, Heater):
        return f"heater_{DOMAIN}_{hub.identifier}-{device.device_id}"
    if isinstance(device, HeatingValve):
        return f"heating_valve_{DOMAIN}_{hub.identifier}-{device.device_id}"
    if isinstance(device, RcTouch):
        return f"climate_{DOMAIN}_{hub.identifier}-{device.device_id}"
    if isinstance(device, MotionSensor):
        # Matches get_motion_sensor_device_info() in device_info.py.
        return f"motion_{DOMAIN}_{hub.identifier}-{device.device_id}"
    if isinstance(device, WaterSensor):
        # Matches get_water_sensor_device_info() in device_info.py.
        return f"water_{DOMAIN}_{hub.identifier}-{device.device_id}"
    if isinstance(device, TemperatureSensor):
        return temperature_sensor_device_identifier(hub, device.comp_id)
    if isinstance(device, WeatherStation):
        return weather_station_device_identifier(hub, device.device_id)
    if isinstance(device, Rocker):
        # Pushbuttons / remotes group all rocker channels under one HA
        # device keyed by comp_id (see event.py).
        return f"event_{DOMAIN}_comp_{device.comp_id}"
    # Door/window sensors and other unknown types — no platform-specific
    # device card exists, so attach to the bridge instead.
    return hub.hub_id


class _XComfortComponentDiagnosticBase(SensorEntity):
    """Shared plumbing for component-level diagnostic sensors.

    Signal quality and battery level are reported by the bridge on the
    component, not per channel. These entities therefore subscribe to the
    component's state stream (not a single device's) and re-read from the
    Comp helpers whenever a new comp payload arrives.
    """

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_should_poll = False

    def __init__(self, hub: XComfortHub, device) -> None:
        """Initialise with the primary device representing a component."""
        self.hub = hub
        self._device = device
        self._comp = hub.bridge.comps.get(device.comp_id)
        init_entity_lifecycle(self)
        # Attach to the same HA device that the owning platform created so
        # the diagnostic shows up on the component's card, not on the bridge.
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, _component_device_identifier(hub, device))},
        )

    async def async_added_to_hass(self) -> None:
        """Subscribe to comp state so info[] refreshes reach the UI."""
        await super().async_added_to_hass()
        mark_entity_added(self)
        if self._comp is not None:
            subscribe_observable(
                self, self._comp.state, self._on_comp_state, "comp.state"
            )

    def _on_comp_state(self, _state) -> None:
        async_write_state_safely(self, "comp.state")


class XComfortSignalSensor(_XComfortComponentDiagnosticBase):
    """Signal quality label for an xComfort component ("Good", "Fair", ...)."""

    _attr_icon = "mdi:signal"
    # With has_entity_name=True HA prepends the owning device's name, so
    # "Signal" becomes e.g. "Living Room Dimmer Signal" in the UI.
    _attr_name = "Signal"

    def __init__(self, hub: XComfortHub, device) -> None:
        """Initialise sensor tied to the component's primary device."""
        super().__init__(hub, device)
        self._attr_unique_id = f"signal_{DOMAIN}_{hub.identifier}-{device.comp_id}"

    @property
    def native_value(self) -> str | None:
        """Return signal quality label, or None if the comp hasn't reported."""
        return self._comp.signal_quality_label if self._comp is not None else None


class XComfortBatterySensor(_XComfortComponentDiagnosticBase):
    """Battery level (as percentage bucket) for a battery-powered component."""

    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_name = "Battery"

    def __init__(self, hub: XComfortHub, device) -> None:
        """Initialise sensor tied to the component's primary device."""
        super().__init__(hub, device)
        self._attr_unique_id = f"battery_{DOMAIN}_{hub.identifier}-{device.comp_id}"

    @property
    def native_value(self) -> int | None:
        """Return battery percentage (0/25/50/75/100), or None if unknown."""
        return self._comp.battery_percent if self._comp is not None else None


class XComfortDeviceTemperatureSensor(SensorEntity):
    """Internal device (channel) temperature, diagnostic.

    Reported in the device payload's info[] under text code 1109 — silicon
    temperature used by some actuators for overload protection. This is a
    per-channel reading (not per physical component), so each channel gets
    its own sensor attached to the channel's own HA device card.
    """

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_should_poll = False
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_name = "Device temperature"

    def __init__(self, hub: XComfortHub, device) -> None:
        """Initialise sensor tied to a specific device channel."""
        self.hub = hub
        self._device = device
        init_entity_lifecycle(self)
        self._attr_unique_id = (
            f"device_temperature_{DOMAIN}_{hub.identifier}-{device.device_id}"
        )
        # Attach to whatever HA device card the owning platform created, so
        # the reading shows up on e.g. the Light/Appliance/Heater card.
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, _component_device_identifier(hub, device))},
        )

    async def async_added_to_hass(self) -> None:
        """Subscribe to device state so new 1109 readings flow to the UI."""
        await super().async_added_to_hass()
        mark_entity_added(self)
        subscribe_observable(self, self._device.state, self._on_state, "device.state")

    def _on_state(self, _state) -> None:
        async_write_state_safely(self, "device.state")

    @property
    def native_value(self) -> float | None:
        """Return the internal hardware temperature in °C, or None."""
        return self._device.device_temperature_c
