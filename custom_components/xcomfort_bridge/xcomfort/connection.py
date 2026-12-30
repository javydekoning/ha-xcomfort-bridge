"""Connection module for xComfort integration."""

import asyncio
from base64 import b64decode, b64encode
from enum import IntEnum
import json
import logging
import secrets
import string
import time

import aiohttp
from Crypto.Cipher import AES, PKCS1_v1_5
from Crypto.Hash import SHA256
from Crypto.PublicKey import RSA
from Crypto.Random import get_random_bytes
import rx
import rx.operators as ops

from .constants import Messages

_LOGGER = logging.getLogger(__name__)

# Timings below follow the Eaton app (ATBSecureChannel) unless noted.
#
# How long to wait for the bridge to ACK a message before resending it once.
ACK_TIMEOUT_S = 3.0
# Upper bound on waiting for an ACK while the bridge is evidently alive: it
# sent WAIT4ACK, or it keeps sending other traffic. A busy bridge must not be
# mistaken for a dead link.
EXTENDED_ACK_TIMEOUT_S = 30.0
# Send a HEARTBEAT after this many seconds without traffic from the bridge.
# The app uses 74 s; we default lower so a dead link is noticed sooner.
DEFAULT_KEEPALIVE_INTERVAL_S = 30.0
# Upper bound for the TCP connect plus the whole login handshake. Not from
# the app; without it a reconnect can hang forever on a half-open link.
HANDSHAKE_TIMEOUT_S = 10.0
# How long closing a websocket waits for the bridge's close frame. aiohttp's
# default is 10 s; on a dead link the frame never comes.
_WS_CLOSE_TIMEOUT_S = 2.0


# Background websocket closes. asyncio only keeps weak references to tasks,
# so hold them here until they finish.
_background_tasks = set()


def _spawn(coro):
    """Run `coro` in the background, keeping a reference until it finishes."""
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


class InvalidAuth(ConnectionError):
    """Raised when the bridge rejects the supplied credentials.

    Distinct from generic ConnectionError so that callers (config flow,
    the run-loop) can stop retrying — a bad auth key will never succeed
    until the user fixes it.
    """


class AckTimeoutError(ConnectionError):
    """Raised when the bridge doesn't acknowledge a message.

    On a half-open TCP connection (for example after a switch reboot) writes
    still succeed, so a missing ACK is the only sign that the bridge never
    got the message. Callers should drop the connection and reconnect.
    """


class AckDeadlineError(Exception):
    """Raised when the caller's time budget runs out while the bridge is busy.

    The bridge is evidently alive (it sent WAIT4ACK or other traffic), so the
    connection should be kept; only this message failed.
    """


class CommandRejectedError(Exception):
    """Raised when the bridge answers a message with a NACK.

    The link is fine; the bridge refused this particular message.
    """


class ConnectionState(IntEnum):
    """Connection state enumeration."""

    Initial = 1
    Loading = 2
    Loaded = 3


def generateSalt():
    """Generate a random salt string."""
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for i in range(12))


def hash_password(deviceId, authKey, salt):
    """Hash password for authentication."""
    hasher = SHA256.new()
    hasher.update(deviceId)
    hasher.update(authKey)
    inner = hasher.hexdigest().encode()
    hasher = SHA256.new()
    hasher.update(salt)
    hasher.update(inner)

    return hasher.hexdigest()


def _pad_string(value):
    """Zero-pad to a multiple of the AES block size.

    Input that already fills its last block is returned unchanged. This
    matches CryptoJS ZeroPadding as used by the Eaton app. The bridge closes
    the connection when it receives an extra block of zero bytes.
    """
    remainder = len(value) % AES.block_size
    if remainder == 0:
        return value
    return value + b"\x00" * (AES.block_size - remainder)


def _raise_connection_error(msg):
    """Raise connection error."""
    raise ConnectionError(msg)


def _raise_login_error(msg):
    """Raise login error (invalid auth key)."""
    raise InvalidAuth(msg)


def _raise_secure_connection_error(msg):
    """Raise secure connection error."""
    raise ConnectionError(msg)


def _raise_token_error(msg):
    """Raise token error."""
    raise ConnectionError(msg)


def _raise_renew_token_error(msg):
    """Raise renew token error."""
    raise ConnectionError(msg)


async def setup_secure_connection(
    session,
    ip_address,
    authkey,
    username="default",
    *,
    keepalive_interval=DEFAULT_KEEPALIVE_INTERVAL_S,
    timeout=HANDSHAKE_TIMEOUT_S,
):
    """Set up secure connection to xComfort bridge.

    `username` selects which bridge account is used for AUTH_LOGIN (msg 30).
    Use the default ("default") for the bridge's single device-wide auth code;
    pass an app-configured user name to log in as a named user account.
    In both cases `authkey` is the secret entered in the corresponding app
    screen (device auth code, or user password).

    `keepalive_interval` is passed on to the returned connection (see
    `SecureBridgeConnection`). The TCP connect and the handshake together
    must finish within `timeout` seconds, otherwise ConnectionError is raised.
    """
    _LOGGER.info(
        "Setting up secure connection to %s as user '%s'", ip_address, username
    )

    async def __receive(ws):
        """Receive message from websocket."""
        msg = await ws.receive()
        if msg.type != aiohttp.WSMsgType.TEXT:
            _raise_connection_error(
                f"Bridge closed the connection during the handshake ({msg.type.name})"
            )
        msg = msg.data[:-1]
        parsed = json.loads(msg)
        _LOGGER.debug("Received websocket message type: %s", parsed.get("type_int"))
        return parsed

    async def __send(ws, data):
        """Send message to websocket."""
        msg = json.dumps(data)
        _LOGGER.debug("Sending websocket message type: %s", data.get("type_int"))
        await ws.send_str(msg)

    async def __handshake(ws):
        """Run the connection, secure-channel and login handshake."""
        msg = await __receive(ws)

        # {'type_int': 0, 'ref': -1, 'info': 'no client-connection available (all used)!'}
        if msg["type_int"] == Messages.NACK:
            # The run loop or config flow reports the failure; debug here
            # avoids an ERROR on every retry while the bridge has no free slot.
            _LOGGER.debug("Connection rejected: %s", msg.get("info"))
            _raise_connection_error(msg["info"])

        deviceId = msg["payload"]["device_id"]
        deviceVersion = msg["payload"].get("device_version", "Unknown")
        connectionId = msg["payload"]["connection_id"]
        _LOGGER.debug(
            "Received device_id: %s, device_version: %s, connection_id: %s",
            deviceId,
            deviceVersion,
            connectionId,
        )

        _LOGGER.debug("Sending connection confirmation")
        await __send(
            ws,
            {
                "type_int": 11,
                "mc": -1,
                "payload": {
                    "client_type": "shl-app",
                    "client_id": "c956e43f999f8004",
                    "client_version": "3.0.0",
                    "connection_id": connectionId,
                },
            },
        )

        msg = await __receive(ws)

        if msg["type_int"] == Messages.CONNECTION_DECLINED:
            _LOGGER.debug(
                "Connection declined: %s", msg["payload"].get("error_message")
            )
            _raise_connection_error(msg["payload"]["error_message"])

        _LOGGER.debug("Initiating secure connection")
        await __send(ws, {"type_int": 14, "mc": -1})

        msg = await __receive(ws)
        publicKey = msg["payload"]["public_key"]
        _LOGGER.debug("Received public key for encryption")

        rsa = RSA.import_key(publicKey)

        key = get_random_bytes(32)
        iv = get_random_bytes(16)
        _LOGGER.debug("Generated AES key and IV")

        cipher = PKCS1_v1_5.new(rsa)
        secret = b64encode(cipher.encrypt((key.hex() + ":::" + iv.hex()).encode()))
        secret = secret.decode()
        _LOGGER.debug("Encrypted session secret with RSA")

        await __send(ws, {"type_int": 16, "mc": -1, "payload": {"secret": secret}})

        connection = SecureBridgeConnection(
            ws, key, iv, deviceId, deviceVersion, keepalive_interval
        )
        _LOGGER.debug("Created SecureBridgeConnection instance")

        # Start LOGIN
        _LOGGER.debug("Starting authentication process")

        msg = await connection.receive()

        if msg["type_int"] != 17:
            _LOGGER.debug(
                "Secure connection not established (expected type 17, got %s)",
                msg["type_int"],
            )
            _raise_secure_connection_error("Failed to establish secure connection")

        salt = generateSalt()
        password = hash_password(deviceId.encode(), authkey.encode(), salt.encode())
        _LOGGER.debug("Generated authentication credentials")

        await connection.send_message(
            30, {"username": username, "password": password, "salt": salt}
        )

        msg = await connection.receive()

        if msg["type_int"] == Messages.AUTH_LOGIN_DENIED:
            _LOGGER.debug("Login denied by bridge")
            _raise_login_error("Login failed")
        if msg["type_int"] != Messages.AUTH_LOGIN_SUCCESS:
            # Only an explicit denial means bad credentials (as in the app).
            # Anything else is transient and must not stop the reconnect loop.
            _LOGGER.debug("Unexpected reply to login: type %s", msg["type_int"])
            _raise_connection_error(
                f"Unexpected reply to login (type {msg['type_int']})"
            )

        token = msg["payload"]["token"]
        _LOGGER.debug("Login successful, received auth token")

        await connection.send_message(33, {"token": token})

        # {"type_int":34,"mc":-1,"payload":{"valid":true,"remaining":8640000}}
        msg = await connection.receive()
        _LOGGER.debug(
            "Token validation response: valid=%s, remaining=%s",
            msg.get("payload", {}).get("valid"),
            msg.get("payload", {}).get("remaining"),
        )

        # Renew token
        _LOGGER.debug("Renewing auth token")
        await connection.send_message(37, {"token": token})

        msg = await connection.receive()

        if msg["type_int"] != 38:
            _LOGGER.debug(
                "Token renewal failed (expected type 38, got %s)", msg["type_int"]
            )
            _raise_renew_token_error("Token renewal failed")

        token = msg["payload"]["token"]
        _LOGGER.debug("Token renewed successfully")

        await connection.send_message(33, {"token": token})

        # {"type_int":34,"mc":-1,"payload":{"valid":true,"remaining":8640000}}
        msg = await connection.receive()
        _LOGGER.debug(
            "Renewed token validation: valid=%s, remaining=%s",
            msg.get("payload", {}).get("valid"),
            msg.get("payload", {}).get("remaining"),
        )
        return connection

    ws = None
    try:
        async with asyncio.timeout(timeout):
            _LOGGER.debug("Connecting websocket to http://%s/", ip_address)
            ws = await session.ws_connect(
                f"http://{ip_address}/",
                timeout=aiohttp.ClientWSTimeout(ws_close=_WS_CLOSE_TIMEOUT_S),
            )
            connection = await __handshake(ws)
    except BaseException as err:
        # Callers log the failure; a traceback on every reconnect attempt
        # during an outage would flood the log.
        _LOGGER.debug("Secure connection setup with %s failed: %r", ip_address, err)
        if ws is not None:
            await ws.close()
        if isinstance(err, TimeoutError):
            raise ConnectionError(
                f"Bridge did not complete the handshake within {timeout:.0f} s"
            ) from err
        raise

    _LOGGER.info("Secure connection setup complete")
    return connection


class SecureBridgeConnection:
    """Secure connection to xComfort bridge.

    While `pump()` runs, the connection checks that the bridge is still
    there. After `keepalive_interval` seconds without traffic from the bridge
    it sends a HEARTBEAT. If the bridge doesn't ACK it, the link is presumed
    dead and the connection is aborted, which ends `pump()`.
    """

    def __init__(
        self,
        websocket,
        key,
        iv,
        device_id,
        device_version,
        keepalive_interval=DEFAULT_KEEPALIVE_INTERVAL_S,
    ):
        """Initialize secure connection.

        Set `keepalive_interval` to None to turn the keep-alive off.
        """
        self.websocket = websocket
        self.key = key
        self.iv = iv
        self.device_id = device_id
        self.device_version = device_version
        self.keepalive_interval = keepalive_interval

        self.state = ConnectionState.Initial
        self._messageSubject = rx.subject.Subject()
        self.mc = 0

        self.messages = self._messageSubject.pipe(ops.as_observable())

        # time.monotonic() of the last frame received from the bridge.
        self.last_received = time.monotonic()
        # Why the connection ended, if we ended it ourselves.
        self.close_reason = None
        self._closing = False
        self._close_task = None
        # mc -> future that completes when the bridge ACKs or NACKs it.
        self._pending_acks = {}
        self._wait4ack_until = 0.0

    @property
    def is_alive(self):
        """Return True until the connection is closed or aborted."""
        return not self._closing and not self.websocket.closed

    def __cipher(self):
        """Get AES cipher for encryption/decryption."""
        return AES.new(self.key, AES.MODE_CBC, self.iv)

    def __decrypt(self, data):
        """Decrypt received data."""
        ct = b64decode(data)
        data = self.__cipher().decrypt(ct)
        data = data.rstrip(b"\x00")

        if not data:
            return {}

        return json.loads(data.decode())

    async def pump(self):
        """Pump messages from the connection until it closes."""
        self.state = ConnectionState.Loading
        _LOGGER.debug("Starting message pump")

        keepalive = None
        try:
            _LOGGER.debug("Requesting initial data from bridge")
            await self.send_message(240, {})
            await self.send_message(242, {})
            await self.send_message(2, {})

            if self.keepalive_interval:
                keepalive = asyncio.create_task(self._keepalive())

            _LOGGER.info("Message pump active, listening for messages")
            async for msg in self.websocket:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    self.last_received = time.monotonic()
                    try:
                        result = self.__decrypt(msg.data)
                    except ValueError as err:
                        # One bad frame must not cost the whole connection,
                        # or a frame that is bad every time would make the
                        # run loop reconnect forever.
                        _LOGGER.warning(
                            "Skipping a message from the bridge that could not "
                            "be decoded: %r",
                            err,
                        )
                        continue
                    self._handle_transport_message(result)

                    if "mc" in result:
                        # ACK
                        _LOGGER.debug(
                            "Sending ACK for message counter %s", result["mc"]
                        )
                        await self.send({"type_int": 1, "ref": result["mc"]})

                    if "payload" in result:
                        _LOGGER.debug(
                            "Publishing message to subscribers: type=%s",
                            result.get("type_int"),
                        )
                        self._messageSubject.on_next(result)

                elif msg.type == aiohttp.WSMsgType.ERROR:
                    _LOGGER.debug("Websocket error received, breaking pump loop")
                    break
        finally:
            self._closing = True
            if keepalive is not None:
                keepalive.cancel()
            self._cancel_pending_acks()
            if not self.websocket.closed and self._close_task is None:
                self._close_task = _spawn(self.websocket.close())

        _LOGGER.info("Message pump stopped")

    def _handle_transport_message(self, message):
        """Match ACK, NACK and WAIT4ACK replies to the messages we sent."""
        type_int = message.get("type_int")
        if type_int in (Messages.ACK, Messages.NACK) and "ref" in message:
            future = self._pending_acks.get(message["ref"])
            if future is None or future.done():
                return
            if type_int == Messages.ACK:
                future.set_result(None)
            else:
                future.set_exception(
                    CommandRejectedError(message.get("info") or "NACK")
                )
        elif type_int == Messages.WAIT4ACK:
            _LOGGER.debug("Bridge sent WAIT4ACK, extending the ACK timeout")
            self._wait4ack_until = time.monotonic() + EXTENDED_ACK_TIMEOUT_S
        elif type_int == Messages.HEARTBEAT:
            _LOGGER.debug("Received heartbeat from bridge")

    def _cancel_pending_acks(self):
        """Wake everyone waiting for an ACK: the connection is gone."""
        for future in self._pending_acks.values():
            future.cancel()

    async def _keepalive(self):
        """Send a HEARTBEAT whenever the bridge has gone quiet.

        Aborts the connection if the bridge doesn't answer. Without this, a
        link that died without a TCP reset (network outage, switch reboot)
        goes unnoticed until the next command is lost in it.
        """
        interval = self.keepalive_interval
        while self.is_alive:
            idle = time.monotonic() - self.last_received
            if idle < interval:
                await asyncio.sleep(interval - idle)
                continue

            _LOGGER.debug("No data from bridge for %.0f s, sending heartbeat", idle)
            try:
                await self.send_message_acked(Messages.HEARTBEAT)
            except AckTimeoutError:
                silent = time.monotonic() - self.last_received
                self.abort(
                    f"no answer to heartbeat, nothing received for {silent:.0f} s"
                )
            except CommandRejectedError:
                pass  # A NACK still proves the bridge is there.
            except OSError as err:
                self.abort(f"sending heartbeat failed: {err!r}")
            else:
                _LOGGER.debug("Heartbeat acknowledged")

    async def close(self):
        """Close the connection."""
        _LOGGER.debug("Closing websocket connection")
        self._closing = True
        self._cancel_pending_acks()
        await self.websocket.close()

    def abort(self, reason):
        """Drop a connection that is presumed dead, without waiting.

        Ends `pump()`. A clean close waits for the bridge to confirm, which
        never happens on a dead link, so the close runs in the background.
        """
        if self._closing:
            return
        _LOGGER.debug("Aborting bridge connection: %s", reason)
        self._closing = True
        self.close_reason = reason
        self._cancel_pending_acks()
        self._close_task = _spawn(self.websocket.close())

    def describe_close(self):
        """Return a readable reason why the connection ended."""
        if self.close_reason:
            return self.close_reason
        if (exc := self.websocket.exception()) is not None:
            return f"websocket error: {exc!r}"
        if (code := self.websocket.close_code) is not None:
            return f"connection closed (websocket close code {code})"
        return "connection closed"

    async def receive(self):
        """Receive a message from the connection."""
        msg = await self.websocket.receive()
        if msg.type != aiohttp.WSMsgType.TEXT:
            _raise_connection_error(f"Bridge closed the connection ({msg.type.name})")
        decrypted = self.__decrypt(msg.data)
        _LOGGER.debug(
            "Received and decrypted message type: %s", decrypted.get("type_int")
        )
        return decrypted

    def _next_message(self, message_type, payload):
        """Build a message carrying the next message counter."""
        self.mc += 1

        if isinstance(message_type, Messages):
            message_type_name = message_type.name
            message_type = message_type.value
        else:
            message_type_name = message_type

        data = {"type_int": message_type, "mc": self.mc}
        if payload is not None:
            data["payload"] = payload
        return data, message_type_name

    async def send_message(self, message_type, payload):
        """Send a message through the connection without waiting for an ACK."""
        data, message_type_name = self._next_message(message_type, payload)
        _LOGGER.debug("Sending message type %s (mc=%s)", message_type_name, data["mc"])
        await self.send(data)

    async def send_message_acked(
        self, message_type, payload=None, *, max_wait=EXTENDED_ACK_TIMEOUT_S
    ):
        """Send a message and wait until the bridge acknowledges it.

        Only works while `pump()` runs, because the pump reads the ACKs.

        Like the Eaton app, resends once (same message counter) when no ACK
        arrives within ACK_TIMEOUT_S. Keeps waiting while the bridge has sent
        WAIT4ACK or is still sending other traffic, so a busy bridge isn't
        taken for a dead link. Waits at most `max_wait` seconds in total,
        but never less than one full send-and-resend cycle, and never more
        than EXTENDED_ACK_TIMEOUT_S.

        Raises AckTimeoutError if the bridge never answers (the link is
        presumed dead), AckDeadlineError if `max_wait` runs out while the
        bridge is visibly busy (the link is fine), ConnectionError if the
        connection closes first, and CommandRejectedError on a NACK. A failed
        write aborts the connection before raising.
        """
        if not self.is_alive:
            _raise_connection_error(
                self.close_reason or "Connection to bridge is closed"
            )

        data, message_type_name = self._next_message(message_type, payload)
        mc = data["mc"]
        future = asyncio.get_running_loop().create_future()
        self._pending_acks[mc] = future
        try:
            _LOGGER.debug(
                "Sending message type %s (mc=%s), waiting for ACK",
                message_type_name,
                mc,
            )
            await self._send_or_abort(data, message_type_name)
            started = time.monotonic()
            # Always allow one full send-and-resend cycle, so a connection
            # that just came up isn't judged in no time.
            limit = max(min(max_wait, EXTENDED_ACK_TIMEOUT_S), 2 * ACK_TIMEOUT_S)
            resent = False
            while not future.done():
                remaining = limit - (time.monotonic() - started)
                await asyncio.wait(
                    {future}, timeout=max(min(ACK_TIMEOUT_S, remaining), 0)
                )
                if future.done():
                    break

                now = time.monotonic()
                elapsed = now - started
                bridge_busy = (
                    now < self._wait4ack_until
                    or now - self.last_received < ACK_TIMEOUT_S
                )
                if elapsed >= EXTENDED_ACK_TIMEOUT_S:
                    # Even a busy bridge must answer within this.
                    raise AckTimeoutError(
                        f"No ACK for {message_type_name} (mc={mc}) "
                        f"after {elapsed:.0f} s"
                    )
                if bridge_busy:
                    if elapsed >= limit:
                        # The caller's budget is spent, but the link is fine.
                        raise AckDeadlineError(
                            f"no ACK for {message_type_name} (mc={mc}) after "
                            f"{elapsed:.0f} s while the bridge was busy"
                        )
                    continue  # The bridge is alive, just busy.
                if resent or elapsed >= limit:
                    raise AckTimeoutError(
                        f"No ACK for {message_type_name} (mc={mc}) and nothing "
                        f"received for {now - self.last_received:.0f} s"
                    )

                _LOGGER.debug(
                    "No ACK for %s (mc=%s) after %.0f s, resending",
                    message_type_name,
                    mc,
                    now - started,
                )
                await self._send_or_abort(data, message_type_name)
                resent = True
        finally:
            self._pending_acks.pop(mc, None)
            if future.done() and not future.cancelled():
                future.exception()  # Mark retrieved; result() below re-raises.

        if future.cancelled():
            _raise_connection_error(self.close_reason or "Connection to bridge closed")
        future.result()

    async def _send_or_abort(self, data, message_type_name):
        """Send `data`; if the write fails, abort the connection and re-raise.

        A write fails once the transport is closing. aiohttp raises that
        without yielding to the event loop, so a caller that simply retried
        would spin forever without the pump ever getting to notice the close.
        """
        try:
            await self.send(data)
        except OSError as err:
            self.abort(f"sending {message_type_name} failed: {err!r}")
            raise

    async def send(self, data):
        """Send data through the connection."""
        msg = json.dumps(data)
        msg = _pad_string(msg.encode())
        msg = self.__cipher().encrypt(msg)
        msg = b64encode(msg).decode() + "\u0004"
        _LOGGER.debug("Encrypted and sending message: type=%s", data.get("type_int"))
        await self.websocket.send_str(msg)
