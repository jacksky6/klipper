# Host access to a PN532 UART port on a Klipper MCU
#
# Copyright (C) 2026 jacksky6 <43677241+jacksky6@users.noreply.github.com>
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import random


BRIDGE_VERSION = 1
MAX_FRAGMENT = 46
READ, WRITE, CLEAR_RX = range(3)
REQUEST_TIMEOUT = 0.250
STATUS_FLAGS = (
    "RX buffer overflow", "UART overrun", "UART framing error",
    "UART noise", "UART parity error", "TX buffer full", "invalid request",
)
QUERY = "pn532_uart_query oid=%c sequence=%u operation=%c data=%*s"
RESULT = "pn532_uart_result oid=%c sequence=%u status=%c data=%*s"


class Pn532UartError(RuntimeError):
    pass


class Pn532Uart:
    def __init__(self, config):
        self._section = config.get_name()
        printer = config.get_printer()
        self._reactor = printer.get_reactor()
        mcu_name = config.get('uart_mcu')
        self._channel = config.getint('uart_channel', minval=0, maxval=3)
        mcu_object = 'mcu' if mcu_name == 'mcu' else 'mcu ' + mcu_name
        self._mcu = printer.lookup_object(mcu_object)
        for section, port in printer.lookup_objects('pn532_uart'):
            if port._mcu is self._mcu and port._channel == self._channel:
                raise config.error("[%s] and [%s] use the same UART channel"
                                   % (self._section, section))
        self._oid = self._mcu.create_oid()
        self._lock = self._reactor.mutex()
        self._sequence = random.getrandbits(32)
        self._pending = None
        self._cmd = None
        self._config_error = config.error
        self._mcu.register_config_callback(self._build_config)

        gcode = printer.lookup_object('gcode')
        gcode.register_mux_command(
            'NFC_UART_LOOPBACK', 'PORT', self._section.split()[1],
            self.cmd_NFC_UART_LOOPBACK,
            desc="Test a PN532 UART port with TX wired to RX")

    def _build_config(self):
        constants = self._mcu.get_constants()
        if (constants.get('PN532_UART_BRIDGE_VERSION') != BRIDGE_VERSION
            or constants.get('PN532_UART_BRIDGE_FRAGMENT') != MAX_FRAGMENT):
            raise self._config_error(
                "[%s] requires PN532 UART bridge firmware protocol %d on '%s'"
                % (self._section, BRIDGE_VERSION, self._mcu.get_name()))
        self._mcu.add_config_cmd("config_pn532_uart oid=%d channel=%d"
                                 % (self._oid, self._channel))
        queue = self._mcu.alloc_command_queue()
        self._cmd = self._mcu.lookup_command(QUERY, cq=queue)
        # New Klipper takes the full response format. Older Klipper and
        # Kalico expose register_response() and take only the message name.
        if hasattr(self._mcu, 'register_serial_response'):
            self._mcu.register_serial_response(
                self._handle_result, RESULT, self._oid)
        else:
            self._mcu.register_response(
                self._handle_result, RESULT.split()[0], self._oid)

    def _handle_result(self, params):
        # The serial callback runs outside the reactor thread.
        pending = self._pending
        if pending is not None and params['sequence'] == pending[0]:
            self._reactor.async_complete(pending[1], params)

    def _error(self, operation, message):
        return Pn532UartError("[%s] UART channel %d %s: %s"
                              % (self._section, self._channel,
                                 operation, message))

    def _request(self, operation, data=b''):
        operations = ('read', 'write', 'clear RX')
        name = operations[operation]
        if self._cmd is None or self._mcu.is_fileoutput():
            raise self._error(name, "bridge is unavailable")
        self._sequence = (self._sequence + 1) & 0xffffffff
        completion = self._reactor.completion()
        self._pending = (self._sequence, completion)
        try:
            deadline = self._reactor.monotonic() + REQUEST_TIMEOUT
            self._cmd.send([self._oid, self._sequence, operation, data])
            result = completion.wait(deadline)
        finally:
            self._pending = None
        if result is None:
            raise self._error(name, "MCU response timed out")
        status = result['status']
        if status:
            details = [label for bit, label in enumerate(STATUS_FLAGS)
                       if status & (1 << bit)]
            raise self._error(name, "status 0x%02x (%s)"
                              % (status, ", ".join(details) or "unknown"))
        return bytes(result['data'])

    def _write(self, data):
        for start in range(0, len(data), MAX_FRAGMENT):
            self._request(WRITE, data[start:start + MAX_FRAGMENT])

    def write(self, data):
        """Queue each fragment for transmission from the reactor thread."""
        with self._lock:
            self._write(bytes(data))

    def read(self):
        """Retrieve one fragment of available RX bytes, possibly empty."""
        with self._lock:
            return self._request(READ)

    def clear_rx(self):
        """Discard pending RX bytes and clear latched UART errors."""
        with self._lock:
            self._request(CLEAR_RX)

    def cmd_NFC_UART_LOOPBACK(self, gcmd):
        count = gcmd.get_int('COUNT', 64, minval=1, maxval=511)
        expected = bytes(bytearray((i % 256 for i in range(count))))
        received = bytearray()
        try:
            with self._lock:
                self._request(CLEAR_RX)
                self._write(expected)
                deadline = self._reactor.monotonic() + 1.
                while len(received) < count:
                    if self._reactor.monotonic() >= deadline:
                        break
                    data = self._request(READ)
                    received.extend(data)
                    if not data:
                        self._reactor.pause(self._reactor.monotonic() + .005)
        except Pn532UartError as e:
            raise gcmd.error(str(e))
        if received != bytearray(expected):
            raise gcmd.error("[%s] UART loopback mismatch (%d/%d bytes)"
                             % (self._section, len(received), count))
        gcmd.respond_info("[%s] UART loopback passed (%d bytes)"
                          % (self._section, count))


def load_config_prefix(config):
    return Pn532Uart(config)
