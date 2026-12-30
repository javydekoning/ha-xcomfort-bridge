"""Bridge module for xComfort integration."""

import asyncio
import contextlib
from enum import Enum
import logging
import time

import aiohttp
import rx

from .app_info import format_app_info
from .comp import Comp, CompState  # noqa: F401
from .connection import (
    DEFAULT_KEEPALIVE_INTERVAL_S,
    AckDeadlineError,
    AckTimeoutError,
    CommandRejectedError,
    InvalidAuth,
    SecureBridgeConnection,
    setup_secure_connection,
)
from .constants import ClimateMode, ComponentTypes, DeviceTypes, Messages
from .devices import (
    Appliance,
    BridgeDevice,
    DoorSensor,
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
    WindowSensor,
)

# Some HA code relies on bridge having imported these:
from .room import RctModeRange, Room, RoomState  # noqa: F401
from .scene import Scene

_LOGGER = logging.getLogger(__name__)

# Reconnect backoff: retry right after a drop, then after 5 s, doubling up
# to 30 s while the bridge stays unreachable.
_RECONNECT_DELAY_MIN_S = 5.0
_RECONNECT_DELAY_MAX_S = 30.0
# A connection must stay up this long before the backoff resets. One that
# drops sooner counts as a failed attempt, so a bridge that accepts the login
# and then hangs up straight away can't make us reconnect in a tight loop.
_STABLE_CONNECTION_S = 60.0
# How long a command may wait for a connection that gets it through,
# reconnects included, before it fails.
COMMAND_TIMEOUT_S = 30.0


class BridgeUnavailableError(ConnectionError):
    """Raised when a command can't be delivered because the bridge is unreachable."""


def _format_duration(seconds):
    """Format a duration as e.g. '45 s', '4 min 12 s' or '5 h 3 min'."""
    seconds = round(seconds)
    if seconds < 60:
        return f"{seconds} s"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes} min {seconds} s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes} min"


def _describe_error(err):
    """Return the error message, or its repr when the message is empty."""
    return str(err) or repr(err)


class State(Enum):
    """Bridge state enumeration."""

    Uninitialized = 0
    Initializing = 1
    Ready = 2
    Closing = 10


class Bridge:
    """Main bridge class for xComfort communication."""

    def __init__(
        self,
        ip_address: str,
        authkey: str,
        session=None,
        username: str = "default",
        keepalive_interval: float | None = DEFAULT_KEEPALIVE_INTERVAL_S,
    ):
        """Initialize bridge with IP address, auth key and optional username.

        `username` defaults to "default" (device auth code flow); pass a
        named user account to log in as a user-mode account.

        `keepalive_interval` is how many seconds the bridge may stay silent
        before we send it a heartbeat to check the link. None turns it off.
        """
        self.ip_address = ip_address
        self.authkey = authkey
        self.username = username
        self.keepalive_interval = keepalive_interval

        if session is None:
            session = aiohttp.ClientSession()
            closeSession = True
        else:
            closeSession = False

        self._session = session
        self._closeSession = closeSession

        # Values determined from using setpoint slider in app.
        self.rctsetpointallowedvalues = {
            ClimateMode.Unknown: RctModeRange(5.0, 40.0),
            ClimateMode.FrostProtection: RctModeRange(5.0, 20.0),
            ClimateMode.Eco: RctModeRange(10.0, 30.0),
            ClimateMode.Comfort: RctModeRange(18.0, 40.0),
        }
        self._comps = {}
        self._devices = {}
        self._rooms = {}
        self._scenes = {}
        self.state = State.Uninitialized
        self.on_initialized = asyncio.Event()
        # Fires once SET_BRIDGE_DATA (303) has populated bridge_name / model.
        # SET_BRIDGE_DATA can arrive after SET_ALL_DATA's lastItem terminator,
        # so callers that need the metadata must wait on this event, not just
        # on on_initialized.
        self.on_metadata_received = asyncio.Event()
        self.connection = None
        self.connection_subscription = None
        # True while a connection is up and its message pump runs.
        self.connected = False
        # Set, then replaced, whenever `connected` or `state` changes, so
        # commands waiting for a connection can await the next change.
        self._connection_changed = asyncio.Event()
        # Cuts a reconnect delay short: a command is waiting, or we close.
        self._reconnect_now = asyncio.Event()

        # Bridge device information
        self.bridge_id = None
        self.bridge_name = None
        self.bridge_type = None
        self.fw_version = None
        self.home_scenes_count = 0
        self.home_scene_ids = []
        self.home_data = {}

        # Bridge state (for sensors)
        self.bridge_state = rx.subject.BehaviorSubject(None)

        # Remote-access ("allow cloud connection") state, pushed via SET_BRIDGE_DATA.
        # `remote_allowed` is the user-configured toggle; `remote_online` reflects
        # whether the bridge currently has an active cloud link.
        self.remote_allowed = rx.subject.BehaviorSubject(None)
        self.remote_online = rx.subject.BehaviorSubject(None)

        # Event streams for entity lifecycle — platforms subscribe here to add
        # or drop HA entities as the bridge reports changes. Plain Subject
        # (not BehaviorSubject) because these are edge events, not state:
        # late subscribers shouldn't replay "add" events and accidentally
        # create duplicate entities.
        self.scene_added = rx.subject.Subject()
        self.scene_removed = rx.subject.Subject()
        # Fires the Room instance every time we see a payload confirming the
        # room is climate-capable (temperatureOnly == False). Rooms often
        # arrive climate-capable in a *later* message than the initial room
        # record (specifically the roomHeating slice of SET_ALL_DATA), so a
        # one-shot climate-entity setup can miss them. Subscribers dedupe.
        self.room_became_climate = rx.subject.Subject()

        self.logger = _LOGGER.warning

        _LOGGER.info("Initialized xComfort bridge for %s", ip_address)

    @property
    def comps(self):
        """Get components dictionary."""
        return self._comps

    @property
    def devices(self):
        """Get devices dictionary."""
        return self._devices

    @property
    def rooms(self):
        """Get rooms dictionary."""
        return self._rooms

    @property
    def scenes(self):
        """Get scenes dictionary."""
        return self._scenes

    @property
    def scenes_count(self) -> int:
        """Return the number of scenes known to the bridge.

        Distinct from `home_scenes_count`, which reflects the 4-slot
        dashboard quick-access scene array (often contains zeros for
        empty slots).
        """
        return len(self._scenes)

    async def run(self):
        """Run the bridge main loop.

        Keeps the bridge connected: reconnects whenever the connection drops,
        with a growing delay while the bridge stays unreachable. Only a
        rejected login (InvalidAuth) or close() ends the loop.
        """
        if self.state != State.Uninitialized:
            raise RuntimeError("Run can only be called once at a time")

        self.state = State.Initializing
        _LOGGER.info("Starting bridge main loop")

        try:
            await self._run_connection_loop()
        finally:
            # Also on InvalidAuth or cancellation: commands waiting for a
            # connection must fail now, not at their deadline.
            self.state = State.Uninitialized
            self._notify_connection_changed()
            _LOGGER.info("Bridge main loop stopped")

    def _backoff_delay(self, failed_attempts):
        """Return the delay before the next connection attempt."""
        # Cap the exponent: failed_attempts grows for as long as the bridge
        # stays away, and 5.0 * 2**1024 raises OverflowError.
        exponent = min(failed_attempts - 1, 16)
        return min(_RECONNECT_DELAY_MIN_S * 2**exponent, _RECONNECT_DELAY_MAX_S)

    async def _run_connection_loop(self):
        """Connect, pump until the connection ends, and repeat until closed."""
        failed_attempts = 0
        lost_at = None  # time.monotonic() since when we have no connection
        failure_reported = False  # warned about this outage's connect failures

        while self.state != State.Closing:
            try:
                _LOGGER.debug("Connecting to bridge at %s", self.ip_address)
                await self._connect()
            except InvalidAuth:
                # Credentials will not spontaneously become valid — stop the
                # loop and let the config entry surface an auth-failed state.
                _LOGGER.error(
                    "Bridge rejected credentials; stopping run loop. "
                    "Remove and re-add the integration with the correct auth key."
                )
                self.state = State.Closing
                raise
            except Exception as err:  # noqa: BLE001 - never stop reconnecting
                if self.state == State.Closing:
                    break  # close() interrupted the attempt; nothing to report.
                if lost_at is None:
                    lost_at = time.monotonic()
                failed_attempts += 1
                delay = self._backoff_delay(failed_attempts)
                self._log_connect_failure(
                    err, failed_attempts, delay, loudly=not failure_reported
                )
                failure_reported = True
                await self._wait_before_reconnect(delay)
                continue

            if self.state == State.Closing:
                # close() ran while we were connecting.
                self.connection_subscription.dispose()
                await self.connection.close()
                break

            if lost_at is not None:
                _LOGGER.warning(
                    "Reconnected to xComfort bridge at %s after %s",
                    self.ip_address,
                    _format_duration(time.monotonic() - lost_at),
                )
            lost_at = None
            failure_reported = False
            self._reconnect_now.clear()
            self._set_connected(True)
            connected_at = time.monotonic()

            _LOGGER.info("Connected to bridge, starting message pump")
            try:
                await self.connection.pump()
                reason = self.connection.describe_close()
            except Exception as err:
                reason = _describe_error(err)
                if not isinstance(err, (OSError, aiohttp.ClientError)):
                    _LOGGER.exception("Unexpected error in the bridge message pump")
            finally:
                self._set_connected(False)
                if self.connection_subscription is not None:
                    self.connection_subscription.dispose()

            if self.state == State.Closing:
                break
            lost_at = time.monotonic()
            self.state = State.Initializing
            if lost_at - connected_at >= _STABLE_CONNECTION_S:
                failed_attempts = 0
                _LOGGER.warning(
                    "Lost connection to xComfort bridge at %s: %s. Reconnecting",
                    self.ip_address,
                    reason,
                )
                continue

            # The connection didn't last: back off as for a failed attempt.
            # (A command waiting to be sent still cuts the delay short.)
            failed_attempts += 1
            _LOGGER.warning(
                "Lost connection to xComfort bridge at %s after only %s: %s. "
                "Reconnecting",
                self.ip_address,
                _format_duration(lost_at - connected_at),
                reason,
            )
            await self._wait_before_reconnect(self._backoff_delay(failed_attempts))

    def _log_connect_failure(self, err, failed_attempts, delay, *, loudly):
        """Log a failed connection attempt: once per outage loudly, then quietly."""
        if loudly:
            _LOGGER.warning(
                "Could not connect to xComfort bridge at %s: %s. Retrying, "
                "at most %.0f s apart, until it is back",
                self.ip_address,
                _describe_error(err),
                _RECONNECT_DELAY_MAX_S,
                # A traceback only helps for errors that aren't plain network trouble.
                exc_info=not isinstance(err, (OSError, aiohttp.ClientError)),
            )
        else:
            _LOGGER.debug(
                "Connection attempt %d to %s failed: %r. Next attempt in %.0f s",
                failed_attempts,
                self.ip_address,
                err,
                delay,
            )

    async def _wait_before_reconnect(self, delay):
        """Sleep `delay` seconds, or less if a command is waiting or we close."""
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(delay):
                await self._reconnect_now.wait()
        self._reconnect_now.clear()

    def _set_connected(self, connected):
        """Record whether a connection is up and wake waiting commands."""
        self.connected = connected
        self._notify_connection_changed()

    def _notify_connection_changed(self):
        """Wake everyone waiting in _wait_for_connection."""
        self._connection_changed.set()
        self._connection_changed = asyncio.Event()

    async def _wait_for_connection(self, deadline, description, *, cut_backoff):
        """Return a live connection, waiting for a reconnect if needed.

        `deadline` is in event-loop time. Raises BridgeUnavailableError if no
        connection is up by then, or the bridge is closed. With `cut_backoff`,
        a pending reconnect delay is cut short, once: a command that keeps
        cutting it would defeat the backoff for a bridge that keeps hanging up.
        """
        while True:
            if self.state in (State.Closing, State.Uninitialized):
                raise BridgeUnavailableError(
                    f"Could not send {description}: the connection to the "
                    "xComfort bridge is closed"
                )
            connection = self.connection
            if self.connected and connection is not None and connection.is_alive:
                return connection

            if cut_backoff:
                self._reconnect_now.set()
                cut_backoff = False
            changed = self._connection_changed
            try:
                async with asyncio.timeout_at(deadline):
                    await changed.wait()
            except TimeoutError:
                message = (
                    f"Could not send {description}: no connection to the xComfort "
                    f"bridge at {self.ip_address} for {COMMAND_TIMEOUT_S:.0f} s"
                )
                # Debug only: Home Assistant logs the failed action itself.
                _LOGGER.debug(message)
                raise BridgeUnavailableError(message) from None

    def _describe_command(self, message_type, message):
        """Describe a command for log messages, naming the device if known."""
        device_id = message.get("deviceId") if isinstance(message, dict) else None
        device = self._devices.get(device_id)
        if device is not None:
            return f"{message_type.name} for '{device.name}' (device {device_id})"
        return f"{message_type.name} {message}"

    async def switch_device(self, device_id, message):
        """Switch a device on/off."""
        payload = {"deviceId": device_id}
        payload.update(message)
        _LOGGER.debug("Switching device %s with payload: %s", device_id, message)
        await self.send_message(Messages.ACTION_SWITCH_DEVICE, payload)

    async def slide_device(self, device_id, message):
        """Slide a device (dimmer/shade)."""
        payload = {"deviceId": device_id}
        payload.update(message)
        _LOGGER.debug("Sliding device %s with payload: %s", device_id, message)
        await self.send_message(Messages.ACTION_SLIDE_DEVICE, payload)

    async def send_message(self, message_type: Messages, message):
        """Send a message to the bridge and wait until the bridge ACKs it.

        A missing ACK means the link is dead, even though writing to it
        worked: drop the connection and send again once the run loop has
        reconnected. Raises BridgeUnavailableError when no connection gets
        the message through within COMMAND_TIMEOUT_S. A NACK is logged, not
        raised.
        """
        _LOGGER.debug("Sending message type %s: %s", message_type.name, message)
        description = self._describe_command(message_type, message)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + COMMAND_TIMEOUT_S
        retried = False
        while True:
            connection = await self._wait_for_connection(
                deadline, description, cut_backoff=not retried
            )
            try:
                await connection.send_message_acked(
                    message_type, message, max_wait=deadline - loop.time()
                )
            except CommandRejectedError as err:
                _LOGGER.warning("xComfort bridge rejected %s: %s", description, err)
                return
            except AckDeadlineError as err:
                # The bridge is alive, just slow: keep the connection.
                message = (
                    f"Could not send {description}: the xComfort bridge did not "
                    f"confirm it within {COMMAND_TIMEOUT_S:.0f} s ({err})"
                )
                _LOGGER.debug(message)
                raise BridgeUnavailableError(message) from err
            except AckTimeoutError as err:
                # The run loop logs this reason when it sees the connection end.
                connection.abort(f"{description} was not acknowledged ({err})")
            except OSError as err:
                # Make sure _wait_for_connection waits for a new connection
                # instead of handing this one straight back.
                connection.abort(f"sending {description} failed: {err!r}")
                _LOGGER.debug(
                    "Connection closed while sending %s (%r). Sending again "
                    "after reconnecting",
                    description,
                    err,
                )
            else:
                if retried:
                    _LOGGER.warning(
                        "Delivered %s after reconnecting to the xComfort bridge",
                        description,
                    )
                return
            retried = True

    def _add_comp(self, comp):
        """Add a component to the bridge."""
        self._comps[comp.comp_id] = comp
        _LOGGER.debug("Added component: %s (type: %s)", comp.name, comp.comp_type)

    @staticmethod
    def _update_device_temperature(device, payload):
        """Cache info-code 1109 (°C) onto the device if the payload carries it.

        Called centrally before dispatching a payload into a device's
        handle_state, so the cached value survives subsequent partial
        state updates that omit info[]. Kept at the bridge level (not
        the device base class) so every specialised handle_state override
        inherits the behaviour without remembering to call super().
        """
        if not isinstance(payload, dict):
            return
        for item in payload.get("info", []):
            if str(item.get("text", "")) == "1109":
                with contextlib.suppress(TypeError, ValueError):
                    device._device_temperature_c = float(item.get("value"))  # noqa: SLF001
                return

    def _add_device(self, device):
        """Add a device to the bridge."""
        self._devices[device.device_id] = device
        _LOGGER.debug(
            "Added device: %s (id: %s, type: %s)",
            device.name,
            device.device_id,
            type(device).__name__,
        )

        # Log component-to-device relationship if it exists
        if hasattr(device, "comp_id"):
            comp = self._comps.get(device.comp_id)
            if comp:
                _LOGGER.debug(
                    "Component-Device relationship: Comp(id=%s, name='%s', type=%s) -> Device(id=%s, name='%s', type=%s)",
                    comp.comp_id,
                    comp.name,
                    comp.comp_type,
                    device.device_id,
                    device.name,
                    type(device).__name__,
                )
            else:
                _LOGGER.debug(
                    "Device %s (id: %s, type: %s) has comp_id=%s but component not found yet",
                    device.name,
                    device.device_id,
                    type(device).__name__,
                    device.comp_id,
                )

    def _add_room(self, room):
        """Add a room to the bridge."""
        self._rooms[room.room_id] = room
        _LOGGER.debug("Added room: %s (id: %s)", room.name, room.room_id)

    def _add_scene(self, scene):
        """Add a scene to the bridge."""
        self._scenes[scene.scene_id] = scene
        _LOGGER.debug("Added scene: %s (id: %s)", scene.name, scene.scene_id)
        # Notify HA platform. Fired from both the initial SET_ALL_DATA pass
        # and runtime SET_SCENE / SET_SCENE_ID messages; the platform dedupes
        # by scene_id so replays are harmless.
        self.scene_added.on_next(scene)

    def _handle_SET_DEVICE_STATE(self, payload):
        """Handle device state updates."""
        try:
            device_id = payload["deviceId"]
            device = self._devices.get(device_id)

            if device is None:
                # Check if this is a virtual rocker for an RcTouch device
                potential_rctouch_id = device_id - 1
                potential_rctouch = self._devices.get(potential_rctouch_id)

                if potential_rctouch is not None and isinstance(
                    potential_rctouch, RcTouch
                ):
                    _LOGGER.debug(
                        "Redirecting state update for virtual rocker %s to RcTouch %s",
                        device_id,
                        potential_rctouch.name,
                    )
                    # Forward button state updates to RcTouch
                    potential_rctouch.handle_virtual_rocker_state(payload)
                    return

                _LOGGER.warning(
                    "Received state update for unknown device: %s", device_id
                )
                return

            _LOGGER.debug("Updating device state for %s: %s", device.name, payload)
            self._update_device_temperature(device, payload)
            device.handle_state(payload)
        except KeyError:
            _LOGGER.warning(
                "Received state update for unknown device: %s", payload.get("deviceId")
            )
            return

    def _handle_SET_STATE_INFO(self, payload):
        """Handle state info updates."""
        _LOGGER.debug("Handling state info update with %d items", len(payload["item"]))
        for item in payload["item"]:
            if "deviceId" in item:
                deviceId = item["deviceId"]
                device = self._devices.get(deviceId)
                if device:
                    _LOGGER.debug("State update for device %s: %s", device.name, item)
                    self._update_device_temperature(device, item)
                    device.handle_state(item)
                else:
                    # Check if this is a virtual rocker for an RcTouch device
                    potential_rctouch_id = deviceId - 1
                    potential_rctouch = self._devices.get(potential_rctouch_id)

                    if potential_rctouch is not None and isinstance(
                        potential_rctouch, RcTouch
                    ):
                        _LOGGER.debug(
                            "Redirecting state update for virtual rocker %s to RcTouch %s",
                            deviceId,
                            potential_rctouch.name,
                        )
                        # Forward button state updates to RcTouch
                        potential_rctouch.handle_virtual_rocker_state(item)
                        continue

                    _LOGGER.warning(
                        "Received state update for unknown device %s: %s",
                        deviceId,
                        item,
                    )

            elif "roomId" in item:
                roomId = item["roomId"]
                room = self._rooms.get(roomId)
                if room:
                    _LOGGER.debug("State update for room %s: %s", room.name, item)
                    room.handle_state(item)
                else:
                    _LOGGER.warning(
                        "Received state update for unknown room %s: %s", roomId, item
                    )

            elif "compId" in item:
                compId = item["compId"]
                comp = self._comps.get(compId)
                if comp:
                    _LOGGER.debug("State update for component %s: %s", comp.name, item)
                    comp.handle_state(item)
                else:
                    _LOGGER.warning(
                        "Received state update for unknown component %s: %s",
                        compId,
                        item,
                    )

            else:
                _LOGGER.warning(
                    "Unknown state info item (no deviceId, roomId, or compId): %s", item
                )

    def _create_comp_from_payload(self, payload):
        """Create a component from payload data."""
        comp_id = payload["compId"]
        name = payload["name"]
        comp_type = payload["compType"]

        return Comp(self, comp_id, comp_type, name, payload)

    def _create_device_from_payload(self, payload):
        """Create a device from payload data."""
        device_id = payload["deviceId"]
        name = payload["name"]
        dev_type = payload["devType"]
        comp_id = payload["compId"]

        _LOGGER.debug(
            "Creating device from payload: id=%s, name=%s, devType=%s, compId=%s",
            device_id,
            name,
            dev_type,
            comp_id,
        )
        _LOGGER.debug("Full device payload: %s", payload)

        # Log component relationship from payload (before device creation)
        comp = self._comps.get(comp_id)
        if comp:
            _LOGGER.debug(
                "Device creation - Component relationship: Comp(id=%s, name='%s', type=%s) -> Device(id=%s, name='%s', devType=%s)",
                comp.comp_id,
                comp.name,
                comp.comp_type,
                device_id,
                name,
                dev_type,
            )
        else:
            _LOGGER.debug(
                "Device creation - comp_id=%s not found yet for Device(id=%s, name='%s', devType=%s)",
                comp_id,
                device_id,
                name,
                dev_type,
            )

        if dev_type in (DeviceTypes.ACTUATOR_SWITCH, DeviceTypes.ACTUATOR_DIMM):
            usage = payload.get("usage", 0)
            dimmable = payload.get("dimmable", dev_type == DeviceTypes.ACTUATOR_DIMM)

            if usage == 0:
                # usage=0 is categorized as a light in xComfort.
                _LOGGER.debug("Creating Light device (dimmable=%s)", dimmable)
                return Light(self, device_id, name, dimmable, comp_id)
            # usage!=0 is categorized as appliance/load in xComfort.
            _LOGGER.debug("Creating Appliance device (usage=%s)", usage)
            return Appliance(self, device_id, name, comp_id)

        if dev_type == DeviceTypes.SHADING_ACTUATOR:
            _LOGGER.debug("Creating Shade device")
            return Shade(self, device_id, name, comp_id, payload)

        if dev_type == DeviceTypes.ACTUATOR_HEATING:
            _LOGGER.debug("Creating Heater device")
            return Heater(self, device_id, name, comp_id)

        if dev_type == DeviceTypes.HEATING_VALVE:
            _LOGGER.debug("Creating HeatingValve device")
            return HeatingValve(self, device_id, name, comp_id)

        if dev_type == DeviceTypes.RC_TOUCH:
            _LOGGER.debug("Creating RcTouch device")
            rctouch = RcTouch(self, device_id, name, comp_id)

            # Check if virtual rocker was already created (before RcTouch)
            # If so, remove it from devices list since it should not be separate
            virtual_rocker_id = device_id + 1
            if virtual_rocker_id in self._devices:
                virtual_rocker = self._devices[virtual_rocker_id]
                if isinstance(virtual_rocker, Rocker):
                    _LOGGER.info(
                        "Found pre-existing virtual rocker %s (id: %s) for RcTouch %s (id: %s) - removing separate device",
                        virtual_rocker.name,
                        virtual_rocker_id,
                        name,
                        device_id,
                    )
                    del self._devices[virtual_rocker_id]

            return rctouch

        if dev_type == DeviceTypes.WATER_SENSOR:
            _LOGGER.debug("Creating WaterSensor device")
            return WaterSensor(self, device_id, name, comp_id, payload)

        if dev_type == DeviceTypes.WEATHER_STATION:
            _LOGGER.debug("Creating WeatherStation device")
            return WeatherStation(self, device_id, name, comp_id, payload)

        if dev_type == DeviceTypes.TEMP_SENSOR:
            # Only standalone temperature sensor components (CTEU-02/01).
            # Rockers on multisensor variants may use a 410 channel as their
            # temp companion and expect a generic DeviceState stream from it.
            temp_comp = self._comps.get(comp_id)
            if temp_comp and temp_comp.comp_type == ComponentTypes.TEMPERATURE_SENSOR:
                _LOGGER.debug("Creating TemperatureSensor device")
                return TemperatureSensor(self, device_id, name, comp_id, payload)

        if dev_type == DeviceTypes.SWITCH:
            component: Comp | None = self._comps.get(comp_id)
            if component and component.comp_type == ComponentTypes.DOOR_WINDOW_SENSOR:
                if component.payload.get("mode") == "1310":
                    _LOGGER.debug("Creating DoorSensor device")
                    return DoorSensor(self, device_id, name, comp_id, payload)
                _LOGGER.debug("Creating WindowSensor device")
                return WindowSensor(self, device_id, name, comp_id, payload)

        elif dev_type in (
            DeviceTypes.MOTION_SENSOR,
            DeviceTypes.ROCKER_SENSOR,
            DeviceTypes.ROCKER_BINARY_INPUT,
        ):
            # devType 200/201/211 — push switch or rocker channels on sensors
            # and binary inputs.  The component type determines the real role.
            component = self._comps.get(comp_id)
            if (
                component
                and component.comp_type == ComponentTypes.MOTION_SENSOR
                and dev_type == DeviceTypes.MOTION_SENSOR
            ):
                _LOGGER.debug("Creating MotionSensor device")
                return MotionSensor(self, device_id, name, comp_id, payload)

            pushbutton_comp_types = (
                ComponentTypes.PUSH_BUTTON_1_CHANNEL,
                ComponentTypes.PUSH_BUTTON_2_CHANNEL,
                ComponentTypes.PUSH_BUTTON_4_CHANNEL,
                ComponentTypes.PUSH_BUTTON_MULTI_SENSOR_1_CHANNEL,
                ComponentTypes.PUSH_BUTTON_MULTI_SENSOR_2_CHANNEL,
                ComponentTypes.PUSH_BUTTON_MULTI_SENSOR_4_CHANNEL,
                ComponentTypes.BINARY_INPUT_230V,
                ComponentTypes.BINARY_INPUT_BATTERY,
            )
            if component and component.comp_type in pushbutton_comp_types:
                _LOGGER.debug(
                    "Creating Rocker device for devType %s on comp %s (compType %s)",
                    dev_type,
                    comp_id,
                    component.comp_type,
                )
                return Rocker(self, device_id, name, comp_id, payload)

            _LOGGER.debug(
                "devType %s on comp %s (compType %s) — not a pushbutton, creating generic device",
                dev_type,
                comp_id,
                component.comp_type if component else "unknown",
            )

        elif dev_type == DeviceTypes.ROCKER:
            # Check if this is a virtual rocker for an RcTouch device
            # RcTouch device ID is always rocker_id - 1
            potential_rctouch_id = device_id - 1
            potential_rctouch = self._devices.get(potential_rctouch_id)

            if potential_rctouch is not None and isinstance(potential_rctouch, RcTouch):
                _LOGGER.info(
                    "Rocker device %s (id: %s) is a virtual rocker for RcTouch %s (id: %s) - skipping separate device creation",
                    name,
                    device_id,
                    potential_rctouch.name,
                    potential_rctouch_id,
                )
                # Don't create a separate device - this rocker belongs to the RcTouch
                return None

            # What Xcomfort calls a rocker HomeAssistant (and most humans) call a
            # switch
            _LOGGER.debug("Creating Rocker device")
            return Rocker(self, device_id, name, comp_id, payload)

        _LOGGER.debug("Creating generic BridgeDevice (unrecognized device type)")
        return BridgeDevice(self, device_id, name, comp_id)

    def _create_room_from_payload(self, payload):
        """Create a room from payload data."""
        room_id = payload["roomId"]
        name = payload["name"]

        return Room(self, room_id, name)

    def _create_scene_from_payload(self, payload):
        """Create a scene from payload data."""
        scene_id = payload["sceneId"]
        name = payload.get("name", f"Scene {scene_id}")

        return Scene(self, scene_id, name, payload)

    def _handle_scene_payload(self, payload):
        """Handle scene payload."""
        scene_id = payload["sceneId"]
        scene = self._scenes.get(scene_id)

        if scene is None:
            scene = self._create_scene_from_payload(payload)
            if scene is None:
                return
            self._add_scene(scene)
        else:
            scene.update(payload)

    def _handle_comp_payload(self, payload):
        """Handle component payload."""
        comp_id = payload["compId"]

        comp = self._comps.get(comp_id)

        if comp is None:
            comp = self._create_comp_from_payload(payload)

            if comp is None:
                return

            self._add_comp(comp)

        comp.handle_state(payload)

    def _handle_device_payload(self, payload, emit_button_event: bool = True):
        """Handle device payload."""
        device_id = payload["deviceId"]

        device = self._devices.get(device_id)

        if device is None:
            device = self._create_device_from_payload(payload)

            if device is None:
                return

            # Stamp devType onto the instance so peers can tell channels
            # (rocker 211) apart from the companion temp/humidity sensor
            # (451) on the same component. Needed by multi-channel PBMS
            # rockers to find their shared sensor device.
            device.dev_type = payload.get("devType")
            self._add_device(device)

        self._update_device_temperature(device, payload)
        if isinstance(device, Rocker):
            device.handle_state(payload, emit_button_event=emit_button_event)
        else:
            device.handle_state(payload)

    def _handle_room_payload(self, payload):
        """Handle room payload."""
        room_id = payload["roomId"]

        room = self._rooms.get(room_id)

        if room is None:
            room = self._create_room_from_payload(payload)

            if room is None:
                return

            self._add_room(room)

        room.handle_state(payload)

        # Notify the climate platform that this room is (or has become)
        # climate-capable. Emitting on every matching update is fine —
        # the platform dedupes by room_id, so re-emits are no-ops.
        room_raw = getattr(room.state.value, "raw", None)
        if isinstance(room_raw, dict) and room_raw.get("temperatureOnly") is False:
            self.room_became_climate.on_next(room)

    def _handle_SET_ALL_DATA(self, payload):
        """Handle initial data setup."""
        if "lastItem" in payload:
            if self.state != State.Closing:
                self.state = State.Ready
            self.on_initialized.set()
            _LOGGER.info("Bridge initialization complete - all data loaded")
            _LOGGER.info(
                "Loaded %d devices, %d components, %d rooms",
                len(self._devices),
                len(self._comps),
                len(self._rooms),
            )

            # Log all component-device relationships after initialization
            _LOGGER.debug("=== Component-Device Relationships ===")
            for device in self._devices.values():
                if hasattr(device, "comp_id"):
                    comp = self._comps.get(device.comp_id)
                    if comp:
                        _LOGGER.debug(
                            "Comp(id=%s, name='%s', type=%s) -> Device(id=%s, name='%s', type=%s)",
                            comp.comp_id,
                            comp.name,
                            comp.comp_type,
                            device.device_id,
                            device.name,
                            type(device).__name__,
                        )
                    else:
                        _LOGGER.warning(
                            "Device(id=%s, name='%s', type=%s) references comp_id=%s which doesn't exist",
                            device.device_id,
                            device.name,
                            type(device).__name__,
                            device.comp_id,
                        )
            _LOGGER.debug("=== End Component-Device Relationships ===")

        # Process components BEFORE devices so that multisensor rockers can
        # classify themselves correctly at construction time (has_sensors needs
        # the component record to already exist). This matches the app's
        # reducer order for SET_ALL_DATA.
        if "comps" in payload:
            _LOGGER.debug(
                "Processing %d components from SET_ALL_DATA", len(payload["comps"])
            )
            for comp_payload in payload["comps"]:
                try:
                    self._handle_comp_payload(comp_payload)
                except (KeyError, ValueError):
                    _LOGGER.exception("Failed to handle comp payload: %s", comp_payload)

        if "devices" in payload:
            _LOGGER.debug(
                "Processing %d devices from SET_ALL_DATA", len(payload["devices"])
            )
            for device_payload in payload["devices"]:
                try:
                    # Initial snapshots must not emit button events.
                    self._handle_device_payload(device_payload, emit_button_event=False)
                except (KeyError, ValueError):
                    _LOGGER.exception(
                        "Failed to handle device payload: %s", device_payload
                    )

            # After all devices are loaded, wire up any multisensor rockers
            # whose companion sensor device wasn't yet created at the moment
            # they were constructed. Without this pass, temp/humidity stays
            # unknown until the user physically presses a button.
            for device in self._devices.values():
                if isinstance(device, Rocker) and device.has_sensors:
                    device.wire_up_sensor_companion()

        if "rooms" in payload:
            _LOGGER.debug(
                "Processing %d rooms from SET_ALL_DATA", len(payload["rooms"])
            )
            for room_payload in payload["rooms"]:
                try:
                    self._handle_room_payload(room_payload)
                except (KeyError, ValueError):
                    _LOGGER.exception("Failed to handle room payload: %s", room_payload)

        if "scenes" in payload:
            _LOGGER.debug(
                "Processing %d scenes from SET_ALL_DATA", len(payload["scenes"])
            )
            for scene_payload in payload["scenes"]:
                try:
                    self._handle_scene_payload(scene_payload)
                except (KeyError, ValueError):
                    _LOGGER.exception(
                        "Failed to handle scene payload: %s", scene_payload
                    )

        if "roomHeating" in payload:
            _LOGGER.debug(
                "Processing %d room heating configs from SET_ALL_DATA",
                len(payload["roomHeating"]),
            )
            for room_payload in payload["roomHeating"]:
                try:
                    self._handle_room_payload(room_payload)
                except (KeyError, ValueError):
                    _LOGGER.exception(
                        "Failed to handle room heating payload: %s", room_payload
                    )

    def _handle_SET_BRIDGE_DATA(self, payload):
        """Handle bridge data updates (formerly SET_HOME_DATA, msg 303)."""
        # Store the full payload for reference
        self.home_data = payload

        # Extract bridge-specific information
        self.bridge_id = payload.get("id")
        self.bridge_name = payload.get("name")
        self.bridge_type = payload.get("bridgeType")

        # Signal to setup that bridge metadata is available. The bridge may
        # push SET_BRIDGE_DATA repeatedly; only the first payload carrying
        # identifying fields matters for the one-shot "ready" event.
        if self.bridge_id is not None or self.bridge_name is not None:
            self.on_metadata_received.set()

        # Extract home scenes count
        home_scenes = payload.get("homeScenes", [])
        self.home_scene_ids = list(home_scenes)
        self.home_scenes_count = len(home_scenes)

        # Remote-access flags are optional keys — only emit when present so we
        # don't clobber a known value with None on unrelated SET_BRIDGE_DATA pushes.
        if "remoteAllowed" in payload:
            self.remote_allowed.on_next(bool(payload["remoteAllowed"]))
        if "remoteOnline" in payload:
            self.remote_online.on_next(bool(payload["remoteOnline"]))

        _LOGGER.debug(
            "Bridge info updated: id=%s, name=%s, type=%s, fw=%s, scenes=%s",
            self.bridge_id,
            self.bridge_name,
            self.bridge_type,
            self.fw_version,
            self.home_scenes_count,
        )

    async def set_remote_access(self, allowed: bool) -> None:
        """Toggle the bridge's remote-access (cloud connection) permission.

        Mirrors the "Allow Remote Access" switch in the Eaton app.
        Sends SET_REMOTE_CONFIG (288) with {remoteAllowed: bool}; the bridge
        echoes the new state back via a subsequent SET_BRIDGE_DATA message.
        """
        _LOGGER.info("Setting remote access to %s", allowed)
        await self.send_message(
            Messages.SET_REMOTE_CONFIG, {"remoteAllowed": bool(allowed)}
        )
        # Optimistically publish so the HA switch toggles immediately; the
        # bridge's own SET_BRIDGE_DATA will reconfirm shortly.
        self.remote_allowed.on_next(bool(allowed))

    def _handle_SET_SCENE(self, payload):
        """Handle scene updates."""
        if "sceneId" not in payload:
            _LOGGER.warning("SET_SCENE payload missing sceneId: %s", payload)
            return
        self._handle_scene_payload(payload)

    def _handle_SET_SCENE_ID(self, payload):
        """Handle scene updates by ID."""
        if "sceneId" not in payload:
            _LOGGER.warning("SET_SCENE_ID payload missing sceneId: %s", payload)
            return
        self._handle_scene_payload(payload)

    def _handle_SCENE_DELETED(self, payload):
        """Handle scene deletion."""
        scene_id = payload.get("sceneId")
        if scene_id is None:
            _LOGGER.warning("SCENE_DELETED payload missing sceneId: %s", payload)
            return
        removed = self._scenes.pop(scene_id, None)
        if removed:
            _LOGGER.info("Removed scene %s (id: %s)", removed.name, scene_id)
        # Emit regardless: an HA entity may exist from a prior session even if
        # the bridge-side object is already gone.
        self.scene_removed.on_next(scene_id)

    def _handle_APP_INFO(self, payload):
        """Log bridge-side app info notifications in human-readable form."""
        code, message = format_app_info(payload)
        _LOGGER.warning("Bridge app info [%s]: %s", code, message)

    def _handle_SET_COMP_INFO(self, payload):
        """Handle component info updates (signal, battery, mains status).

        Delegates to the comp payload handler, which updates the component's
        stored payload and emits on its state observable. Entities that
        subscribe to comp.state (e.g. the signal / battery sensors) pick up
        the new info on the next emission.
        """
        if "compId" not in payload:
            _LOGGER.warning("SET_COMP_INFO payload missing compId: %s", payload)
            return
        self._handle_comp_payload(payload)

    def _handle_SET_BRIDGE_STATE(self, payload):
        """Handle bridge state updates for sensors."""
        _LOGGER.debug(
            "Bridge %s (%s) state updated: %s",
            self.bridge_name or "Unknown",
            self.bridge_id or "Not initialized",
            payload,
        )

        # Only process if bridge is initialized
        if self.bridge_id is None:
            _LOGGER.warning(
                "Received bridge state update before bridge initialization complete - bridge_id not set yet"
            )
            return

        self.bridge_state.on_next(payload)

    def _handle_UNKNOWN(self, message_type, payload):
        """Handle unknown message types."""
        _LOGGER.warning("Unhandled message type [%s]: %s", message_type.name, payload)

    def _onMessage(self, message):
        """Handle incoming messages."""
        if "payload" in message:
            try:
                message_type = Messages(message["type_int"])
                method_name = "_handle_" + message_type.name
                _LOGGER.debug("Received message type: %s", message_type.name)
            except ValueError:
                # Unknown message type - log and skip
                _LOGGER.warning(
                    "Unknown message type: %s (payload: %s)",
                    message.get("type_int"),
                    message.get("payload"),
                )
                return

            method = getattr(
                self, method_name, lambda p: self._handle_UNKNOWN(message_type, p)
            )
            try:
                method(message["payload"])
            except (KeyError, ValueError):
                _LOGGER.exception("Error handling %s", method_name)
            except Exception:
                _LOGGER.exception(
                    "Unhandled exception while handling %s (message_type=%s, payload=%s)",
                    method_name,
                    message_type.name,
                    message["payload"],
                )
        else:
            _LOGGER.warning("Received message without payload: %s", message)

    async def _connect(self):
        """Establish connection to bridge."""
        _LOGGER.debug("Setting up secure connection to bridge")
        self.connection = await setup_secure_connection(
            self._session,
            self.ip_address,
            self.authkey,
            self.username,
            keepalive_interval=self.keepalive_interval,
        )
        self.connection_subscription = self.connection.messages.subscribe(
            self._onMessage
        )

        # Extract firmware version from connection
        self.fw_version = self.connection.device_version
        _LOGGER.info("Secure connection established and message subscription active")
        _LOGGER.info("Bridge firmware version: %s", self.fw_version)

    async def close(self):
        """Close the bridge connection."""
        _LOGGER.info("Closing bridge connection")
        self.state = State.Closing
        self.on_initialized.clear()
        self.on_metadata_received.clear()
        # Stop a pending reconnect delay and fail waiting commands now.
        self._reconnect_now.set()
        self._notify_connection_changed()

        if isinstance(self.connection, SecureBridgeConnection):
            self.connection_subscription.dispose()
            await self.connection.close()
            _LOGGER.debug("Connection and subscription closed")

        if self._closeSession:
            await self._session.close()
            _LOGGER.debug("Session closed")

    async def wait_for_initialization(self):
        """Wait for bridge initialization to complete."""
        return await self.on_initialized.wait()

    async def get_comps(self):
        """Get all components."""
        await self.wait_for_initialization()

        _LOGGER.debug("Getting all components - total count: %d", len(self._comps))
        for comp_id, comp in self._comps.items():
            _LOGGER.debug(
                "Component: id=%s, name=%s, type=%s",
                comp_id,
                comp.name,
                type(comp).__name__,
            )

        return self._comps

    async def get_devices(self):
        """Get all devices."""
        await self.wait_for_initialization()

        _LOGGER.debug("Getting all devices - total count: %d", len(self._devices))
        for device_id, device in self._devices.items():
            _LOGGER.debug(
                "Device: id=%s, name=%s, type=%s",
                device_id,
                device.name,
                type(device).__name__,
            )

        return self._devices

    async def get_rooms(self):
        """Get all rooms."""
        await self.wait_for_initialization()

        _LOGGER.debug("Getting all rooms - total count: %d", len(self._rooms))
        for room_id, room in self._rooms.items():
            _LOGGER.debug(
                "Room: id=%s, name=%s, type=%s", room_id, room.name, type(room).__name__
            )

        return self._rooms

    async def get_scenes(self):
        """Get all scenes."""
        await self.wait_for_initialization()

        _LOGGER.debug("Getting all scenes - total count: %d", len(self._scenes))
        for scene_id, scene in self._scenes.items():
            _LOGGER.debug("Scene: id=%s, name=%s", scene_id, scene.name)

        return self._scenes

    async def activate_scene(self, scene_id: int):
        """Activate a scene by ID."""
        _LOGGER.debug("Activating scene %s", scene_id)
        await self.send_message(Messages.ACTIVATE_SCENE, {"sceneId": scene_id})
