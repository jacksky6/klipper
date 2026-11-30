# Host access to a PN532 UART port on a Klipper MCU
#
# Copyright (C) 2026 jacksky6 <43677241+jacksky6@users.noreply.github.com>
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import random
import threading


BRIDGE_VERSION = 1
MAX_FRAGMENT = 40
RX_BUFFER_SIZE = 4096
READ, WRITE, CLEAR_RX = range(3)
REQUEST_TIMEOUT = 0.250
STATUS_FLAGS = (
    "RX buffer overflow", "UART overrun", "UART framing error",
    "UART noise", "UART parity error", "TX buffer full", "invalid request",
)
QUERY = "pn532_uart_query oid=%c sequence=%u operation=%c data=%*s"
RESULT = "pn532_uart_result oid=%c sequence=%u status=%c data=%*s"
RX_DATA = "pn532_uart_rx oid=%c epoch=%u sequence=%u status=%c data=%*s"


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
        self._closed = False
        # RX callbacks run in Klipper's serial thread. Bound and update the
        # buffer there under a short lock, without queuing one reactor callback
        # per packet or allowing a stalled reactor to grow an unbounded queue.
        self._rx_lock = threading.Lock()
        self._rx_buffer = bytearray()
        self._rx_epoch = None
        self._rx_sequence = 0
        self._rx_error = None
        self._rx_reports = self._rx_bytes = 0
        self._config_error = config.error
        self._mcu.register_config_callback(self._build_config)
        printer.register_event_handler('klippy:shutdown', self._shutdown)
        printer.register_event_handler('klippy:disconnect', self._shutdown)

        gcode = printer.lookup_object('gcode')
        gcode.register_mux_command(
            'NFC_UART_LOOPBACK', 'PORT', self._section.split()[1],
            self.cmd_NFC_UART_LOOPBACK,
            desc="Test a PN532 UART port with TX wired to RX")

    def _build_config(self):
        constants = self._mcu.get_constants()
        if (constants.get('PN532_UART_BRIDGE_VERSION') != BRIDGE_VERSION
            or constants.get('PN532_UART_BRIDGE_RX_PUSH') != 1
            or constants.get('PN532_UART_BRIDGE_FRAGMENT') != MAX_FRAGMENT):
            raise self._config_error(
                "[%s] requires PN532 UART bridge firmware protocol %d with "
                "RX push support on '%s'; update firmware and plugin together"
                % (self._section, BRIDGE_VERSION, self._mcu.get_name()))
        self._mcu.add_config_cmd("config_pn532_uart oid=%d channel=%d"
                                 % (self._oid, self._channel))
        queue = self._mcu.alloc_command_queue()
        self._cmd = self._mcu.lookup_command(QUERY, cq=queue)
        # New Klipper takes the full response format. Older Klipper and
        # Kalico expose register_response() and take only the message name.
        for callback, fmt in ((self._handle_result, RESULT),
                              (self._handle_rx, RX_DATA)):
            if hasattr(self._mcu, 'register_serial_response'):
                self._mcu.register_serial_response(callback, fmt, self._oid)
            else:
                self._mcu.register_response(callback, fmt.split()[0], self._oid)

    def _handle_result(self, params):
        # The serial callback runs outside the reactor thread.
        pending = self._pending
        if pending is not None and params['sequence'] == pending[0]:
            self._reactor.async_complete(pending[1], params)

    @staticmethod
    def _status_error(status):
        details = [label for bit, label in enumerate(STATUS_FLAGS)
                   if status & (1 << bit)]
        return "status 0x%02x (%s)" % (
            status, ", ".join(details) or "unknown")

    def _handle_rx(self, params):
        with self._rx_lock:
            if (self._closed or self._rx_epoch is None
                or params['epoch'] != self._rx_epoch or self._rx_error):
                return
            data = bytes(params['data'])
            error = None
            if params['sequence'] != self._rx_sequence:
                error = "RX report sequence mismatch (expected %d, got %d)" % (
                    self._rx_sequence, params['sequence'])
            elif params['status']:
                error = self._status_error(params['status'])
            elif len(data) > MAX_FRAGMENT:
                error = "RX report exceeds firmware fragment limit"
            elif len(self._rx_buffer) + len(data) > RX_BUFFER_SIZE:
                error = "host RX buffer overflow"
            if error:
                self._rx_error = error
                self._rx_buffer.clear()
                return
            self._rx_sequence = (self._rx_sequence + 1) & 0xffffffff
            self._rx_reports += 1
            self._rx_bytes += len(data)
            self._rx_buffer.extend(data)

    def _shutdown(self):
        with self._rx_lock:
            self._closed = True
            self._rx_epoch = None
            self._rx_buffer.clear()
        pending, self._pending = self._pending, None
        if pending is not None:
            self._reactor.async_complete(pending[1], None)

    def _error(self, operation, message):
        return Pn532UartError("[%s] UART channel %d %s: %s"
                              % (self._section, self._channel,
                                 operation, message))

    def _request(self, operation, data=b''):
        operations = ('read', 'write', 'clear RX')
        name = operations[operation]
        if self._closed or self._cmd is None or self._mcu.is_fileoutput():
            raise self._error(name, "bridge is unavailable")
        self._sequence = (self._sequence + 1) & 0xffffffff
        if operation == CLEAR_RX:
            with self._rx_lock:
                # Install the new generation before sending the barrier. New
                # reports may arrive before its command confirmation is handled.
                self._rx_epoch = self._sequence
                self._rx_sequence = 0
                self._rx_buffer.clear()
                self._rx_error = None
        completion = self._reactor.completion()
        self._pending = (self._sequence, completion)
        try:
            deadline = self._reactor.monotonic() + REQUEST_TIMEOUT
            self._cmd.send([self._oid, self._sequence, operation, data])
            result = completion.wait(deadline)
        finally:
            self._pending = None
        if result is None:
            raise self._error(name, "bridge is unavailable" if self._closed
                              else "MCU response timed out")
        status = result['status']
        if status:
            raise self._error(name, self._status_error(status))
        return bytes(result['data'])

    def _write(self, data):
        for start in range(0, len(data), MAX_FRAGMENT):
            self._request(WRITE, data[start:start + MAX_FRAGMENT])

    def write(self, data):
        """Queue each fragment for transmission from the reactor thread."""
        with self._lock:
            self._write(bytes(data))

    def read(self, max_bytes=MAX_FRAGMENT):
        """Consume cached bytes immediately, without an MCU query or wait."""
        if max_bytes < 0:
            raise ValueError("max_bytes must be nonnegative")
        with self._rx_lock:
            if self._closed or self._cmd is None:
                raise self._error('read', "bridge is unavailable")
            if self._rx_error:
                raise self._error('read', self._rx_error)
            if self._rx_epoch is None:
                raise self._error('read', "RX is not synchronized; clear RX first")
            data = bytes(self._rx_buffer[:max_bytes])
            del self._rx_buffer[:max_bytes]
            return data

    def _clear_rx(self):
        try:
            self._request(CLEAR_RX)
        except Exception:
            with self._rx_lock:
                self._rx_epoch = None
                self._rx_buffer.clear()
            raise

    def clear_rx(self):
        """Clear both RX buffers and fence off old in-flight reports."""
        with self._lock:
            self._clear_rx()

    def get_status(self, eventtime):
        with self._rx_lock:
            return {'uart_channel': self._channel,
                    'rx_buffered': len(self._rx_buffer),
                    'rx_buffer_size': RX_BUFFER_SIZE,
                    'rx_reports': self._rx_reports, 'rx_bytes': self._rx_bytes,
                    'rx_error': self._rx_error,
                    'rx_synchronized': self._rx_epoch is not None,
                    'closed': self._closed}

    def cmd_NFC_UART_LOOPBACK(self, gcmd):
        count = gcmd.get_int('COUNT', 64, minval=1, maxval=511)
        expected = bytes(bytearray((i % 256 for i in range(count))))
        received = bytearray()
        try:
            with self._lock:
                self._clear_rx()
                self._write(expected)
                deadline = self._reactor.monotonic() + 1.
                while len(received) < count:
                    if self._reactor.monotonic() >= deadline:
                        break
                    data = self.read()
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
