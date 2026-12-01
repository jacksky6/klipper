# Klipper / Fluidd test commands for the four-port PN532 UART bridge.
#
# Copyright (C) 2026 jacksky6 <43677241+jacksky6@users.noreply.github.com>
# PN532 HSU framing adapted from Happy Hare's pn532_uart_driver.py,
# Copyright (C) 2022-2026 moggieuk <moggieuk@hotmail.com>.
# PN532 commands and target fields follow Happy Hare's pn532_driver.py,
# Copyright (C) 2026 WoodWorker.
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
# Install alongside pn532_uart.py and pn532_ndef.py in Klipper's klippy/extras/.
# See config/sample-pn532-uart-test.cfg and docs/PN532_UART.md.
import json
import logging
import math

from .pn532_uart import Pn532UartError
from .pn532_ndef import (TagDataError, NonNdefLayout, locate_ndef, decode_ndef,
                         decode_raw_content)


ACK = bytes.fromhex("00 00 ff 00 ff 00")
WAKE = b"\x55\x55" + bytes(14)
LOG = logging.getLogger(__name__)
# Same dB values and CIU_RFCfg encodings as Happy Hare's rx_gain.py.
RX_GAIN_CODES = {18: 2, 23: 3, 33: 4, 38: 5, 43: 6, 48: 7}
RX_GAIN_VALUES = (0,) + tuple(sorted(RX_GAIN_CODES))
DEFAULT_RX_GAIN = 23
# UM0701-02, Table 19: Type A 106 kbps analog settings in wire order.
TYPE_A_106_ANALOG = bytes.fromhex("59 f4 3f 11 4d 85 61 6f 26 62 87")


class TestError(RuntimeError):
    pass


class FrameTimeout(TestError):
    pass


def configured_rx_gain(config, default):
    value = config.getint("rx_gain", default, minval=0)
    if value not in RX_GAIN_VALUES:
        raise config.error("rx_gain must be 0 (keep current setting) or "
                           "18, 23, 33, 38, 43, 48 dB")
    return value


def make_frame(command):
    data = b"\xd4" + command
    return (b"\x00\x00\xff" + bytes([len(data), -len(data) & 0xff]) + data
            + bytes([-sum(data) & 0xff, 0]))


class HsuFrames:
    """Keep partial HSU frames across reads and validate checksums."""
    def __init__(self):
        self.buffer = bytearray()

    def pop(self):
        buf = self.buffer
        start = buf.find(b"\x00\xff")
        if start < 0:
            buf[:] = b"\x00" if buf[-1:] == b"\x00" else b""
            return None
        del buf[:start]
        if len(buf) < 5:
            return None
        length, lcs = buf[2:4]
        if (length, lcs) in ((0, 0xff), (0xff, 0)):
            if buf[4] != 0:
                raise TestError("Invalid PN532 ACK/NACK frame")
            del buf[:5]
            return "ack" if length == 0 else "nack", b""
        if (length, lcs) == (0xff, 0xff):
            raise TestError("Unexpected PN532 extended frame")
        if not length or (length + lcs) & 0xff:
            raise TestError("Invalid PN532 length checksum")
        end = length + 5
        if len(buf) < end:
            return None
        data = bytes(buf[4:end - 1])
        if (sum(data) + buf[end - 1]) & 0xff:
            raise TestError("Invalid PN532 data checksum")
        # The trailing 00 may arrive in a later CAN fragment.
        del buf[:end]
        return "info", data


class Reader:
    def __init__(self, transport, reactor, name, debug=False,
                 rx_gain=DEFAULT_RX_GAIN):
        self.transport = transport
        self.reactor = reactor
        self.name = name
        self.debug = debug
        self.rx_gain = rx_gain
        self.frames = HsuFrames()
        self.initialized = False
        self.last_result = "not initialized"
        self.last_error = ""
        self.last_data = None

    def _pause(self, seconds):
        self.reactor.pause(self.reactor.monotonic() + seconds)

    def _clear(self):
        self.frames.buffer.clear()
        try:
            self.transport.clear_rx()
        except Pn532UartError as error:
            raise TestError("UART clear RX: %s" % error) from error

    def _write(self, data):
        if self.debug:
            LOG.info("PN532 [%s] TX %s", self.name, data.hex(" "))
        try:
            self.transport.write(data)
        except Pn532UartError as error:
            raise TestError("UART write: %s" % error) from error

    def _wait(self, expected, timeout):
        deadline = self.reactor.monotonic() + timeout
        while self.reactor.monotonic() < deadline:
            frame = self.frames.pop()
            if frame is not None:
                kind, data = frame
                if kind == "nack":
                    raise TestError("PN532 returned NACK")
                if kind != expected:
                    raise TestError("Expected %s, received %s"
                                    % (expected, kind))
                return data
            try:
                data = self.transport.read()
            except Pn532UartError as error:
                raise TestError("UART read: %s" % error) from error
            if data:
                if self.debug:
                    LOG.info("PN532 [%s] RX %s", self.name, data.hex(" "))
                self.frames.buffer.extend(data)
                if len(self.frames.buffer) > 512:
                    raise TestError("PN532 frame buffer overflow")
            else:
                self._pause(.005)
        raise FrameTimeout("PN532 %s timeout" % expected)

    def _command(self, name, command, timeout=.35, wake=False,
                 allow_response_timeout=False):
        try:
            self._clear()
            frame = make_frame(command)
            if wake:
                # Before SAM completes, a separate wake and delayed command
                # can be ignored. Queue both in one bridge write (25/28 bytes).
                frame = WAKE + frame
            self._write(frame)
            self._wait("ack", .25)
            try:
                reply = self._wait("info", timeout)
            except FrameTimeout:
                # Only a response timeout AFTER a valid ACK can be a scan miss.
                # The caller must abort the still-running passive activation.
                if allow_response_timeout:
                    return None
                raise
            if reply[:2] != bytes([0xd5, command[0] + 1]):
                raise TestError("Unexpected response " + reply.hex(" "))
            return reply[2:]
        except TestError as error:
            raise TestError("%s (0x%02X): %s"
                            % (name, command[0], error)) from error

    def _field_off(self):
        self._command("RFConfiguration(field off)", b"\x32\x01\x00")

    def set_rx_gain(self, db):
        if db not in RX_GAIN_VALUES:
            raise TestError("Unsupported rx_gain %s" % db)
        if db:
            # Passive activation reloads the Type A analog settings. Update
            # that profile as well as the live register so initialization,
            # immediate queries and subsequent scans all use this selection.
            value = ((TYPE_A_106_ANALOG[0] & ~0x70)
                     | (RX_GAIN_CODES[db] << 4))
            self._command(
                "RFConfiguration(rx_gain)",
                b"\x32\x0a" + bytes([value]) + TYPE_A_106_ANALOG[1:],
                timeout=.200)
            self._command(
                "WriteRegister(rx_gain)",
                b"\x08\x63\x16" + bytes([value]), timeout=.200)
            actual = self._read_rx_gain_register()
            if (actual & 0x70) != (value & 0x70):
                raise TestError("rx_gain verification failed: requested %d dB, "
                                "CIU_RFCfg=0x%02X" % (db, actual))
        self.rx_gain = db
        return ("rx_gain=%d dB" % db if db else
                "rx_gain=0: hardware gain unchanged")

    def _read_rx_gain_register(self):
        value = self._command("ReadRegister(rx_gain)", b"\x06\x63\x16",
                              timeout=.200)
        if len(value) != 1:
            raise TestError("ReadRegister(rx_gain): expected one byte")
        return value[0]

    def read_rx_gain(self):
        if not self.initialized:
            raise TestError("Reader is not initialized; run ACTION=INIT first")
        register = self._read_rx_gain_register()
        code = (register >> 4) & 7
        db = next((db for db, encoded in RX_GAIN_CODES.items()
                   if encoded == code), None)
        actual = "%d dB" % db if db is not None else "unknown (code %d)" % code
        return ("CIU_RFCfg=0x%02X | actual_rx_gain=%s | selected_rx_gain=%d"
                % (register, actual, self.rx_gain))

    def version(self):
        reply = self._command("GetFirmwareVersion", b"\x02", wake=True)
        if len(reply) != 4 or reply[0] != 0x32:
            raise TestError("GetFirmwareVersion: unexpected payload "
                            + reply.hex(" "))
        return "PN532 firmware %d.%d, support 0x%02X" % tuple(reply[1:])

    def init(self):
        self.initialized = False
        self.last_data = None
        version = self.version()
        self._command("SAMConfiguration", b"\x14\x01\x00\x00", wake=True)
        # Let the chip keep searching like the standard HSU polling flow.
        # The host bounds each read and aborts a no-tag scan before cleanup.
        self._command("RFConfiguration(retries)", b"\x32\x05\xff\x01\xff")
        if self.rx_gain:
            self.set_rx_gain(self.rx_gain)
        self._field_off()
        self.initialized = True
        return version + " | initialized"

    def _abort_command(self):
        self._write(ACK)
        self._pause(.020)
        self._clear()

    def scan(self, timeout=1.0, read_data=False):
        self.last_data = None
        if not self.initialized:
            self.init()
        try:
            self._command("RFConfiguration(field on)", b"\x32\x01\x01")
            self._pause(.010)
            result, card_data = self._scan_target(timeout, read_data)
        except (TestError, TagDataError):
            try:
                self._field_off()
            except TestError as error:
                self.initialized = False
                LOG.warning("PN532 [%s] field-off cleanup: %s",
                            self.name, error)
            raise
        self._field_off()
        self.last_data = card_data
        return result

    def _scan_target(self, timeout, read_data):
        try:
            data = self._command("InListPassiveTarget", b"\x4a\x01\x00",
                                 timeout, allow_response_timeout=True)
        except TestError:
            try:
                self._abort_command()
            except TestError as error:
                LOG.warning("PN532 [%s] scan abort: %s", self.name, error)
            raise
        if data is None:
            self._abort_command()
            return "no tag", None
        if data == b"\x00":
            return "no tag", None
        if (len(data) < 6 or data[0] != 1 or data[5] not in (4, 7, 10)
                or len(data) < 6 + data[5]):
            raise TestError("InListPassiveTarget: invalid target data "
                            + data.hex(" "))
        uid = data[6:6 + data[5]].hex(":").upper()
        description = "UID %s | ATQA %s | SAK %02X" % (
            uid, data[2:4].hex().upper(), data[4])
        try:
            card_data = self._read_ntag(data) if read_data else None
        except (TestError, TagDataError):
            try:
                self._release_target(data[1])
            except TestError as error:
                self.initialized = False
                LOG.warning("PN532 [%s] target cleanup: %s", self.name, error)
            raise
        self._release_target(data[1])
        if card_data is not None:
            if card_data['format'] == 'ndef':
                description += " | NDEF bytes=%d | records=%d" % (
                    len(bytes.fromhex(card_data["ndef_hex"])),
                    len(card_data["records"]))
            else:
                description += " | format=%s | user bytes=%d" % (
                    card_data['format'], len(bytes.fromhex(card_data['raw_hex'])))
        return description, card_data

    def _release_target(self, target):
        release = self._command("InRelease", bytes([0x52, target]))
        if release != b"\x00":
            raise TestError("InRelease: unexpected status "
                            + release.hex(" "))

    def _read_type2_block(self, target, page, deadline):
        remaining = deadline - self.reactor.monotonic()
        if remaining <= 0:
            raise TestError("Type 2 content read exceeded 10 seconds")
        # NTAG READ (30h) returns four pages / sixteen bytes. No writes.
        try:
            reply = self._command("InDataExchange(page %d)" % page,
                                  bytes([0x40, target, 0x30, page]),
                                  min(.35, remaining))
        except TestError:
            # A timed-out exchange can still be running on the chip. Abort
            # it before InRelease / field-off, just as for passive scans.
            try:
                self._abort_command()
            except TestError as error:
                LOG.warning("PN532 [%s] read abort: %s", self.name, error)
            raise
        if not reply or reply[0] != 0:
            raise TestError("Type 2 page %d: PN532 status %s" % (
                page, "missing" if not reply else "0x%02X" % reply[0]))
        if len(reply) != 17:
            raise TestError("Type 2 page %d: expected 16 bytes, received %d"
                            % (page, len(reply) - 1))
        LOG.info("PN532 [%s] Type2 page %d: %s",
                 self.name, page, reply[1:].hex(" "))
        return reply[1:]

    def _read_ntag(self, target):
        if target[4] != 0:
            raise TagDataError("DATA supports NTAG / Type 2 tags with SAK 00")
        deadline = self.reactor.monotonic() + 10.
        cc = self._read_type2_block(target[1], 3, deadline)[:4]
        capacity = cc[2] * 8
        # This diagnostic supports the one-sector NTAG213/215/216 layout.
        if (cc[0] != 0xe1 or cc[1] >> 4 != 1 or cc[3] >> 4 != 0
                or not 16 <= capacity <= 872):
            raise TagDataError("Unsupported Type 2 Capability Container: "
                               + cc.hex(" "))
        memory = bytearray()
        raw_layout = False
        while True:
            # Overlap the final block if necessary; don't read past the
            # advertised data area into lock/configuration pages.
            start = min(len(memory), capacity - 16)
            block = self._read_type2_block(target[1], 4 + start // 4, deadline)
            memory.extend(block[len(memory) - start:])
            if raw_layout:
                if len(memory) == capacity:
                    break
                continue
            try:
                extent = locate_ndef(memory, capacity)
            except NonNdefLayout as error:
                LOG.info('PN532 [%s] %s; reading full %d-byte raw user area',
                         self.name, error, capacity)
                raw_layout = True
                if len(memory) == capacity:
                    break
                continue
            except TagDataError:
                LOG.warning("PN532 [%s] Type2 raw user bytes: %s",
                            self.name, memory.hex(" "))
                raise
            if extent is not None:
                offset, length = extent
                if len(memory) >= offset + length:
                    break
        if raw_layout:
            # Read the whole CC-bounded area before interpreting anything,
            # including data after FE and JSON that appears in an early block.
            LOG.info('PN532 [%s] raw user area (%d bytes): %s',
                     self.name, len(memory), memory.hex(' '))
            content = decode_raw_content(bytes(memory))
            message = b''
        else:
            message = bytes(memory[offset:offset + length])
            # A malformed standard NDEF message must not enter raw fallback.
            content = {'format': 'ndef', 'records': decode_ndef(message),
                       'candidate_spool_ids': []}
        result = {"uid": target[6:6 + target[5]].hex(":").upper(),
                "atqa": target[2:4].hex().upper(), "sak": "%02X" % target[4],
                "cc": cc.hex(), "capacity": capacity,
                "raw_hex": memory.hex(), "ndef_hex": message.hex(),
                "spool_ids": list(dict.fromkeys(
                    record["spool_id"] for record in content['records']
                    if "spool_id" in record))}
        result.update(content)
        return result


class PN532UartTest:
    def __init__(self, config):
        printer = config.get_printer()
        self.reactor = printer.get_reactor()
        self.lock = self.reactor.mutex()
        names = config.getlist("ports")
        if not 1 <= len(names) <= 4 or len(set(names)) != len(names):
            raise config.error("ports must list 1 to 4 unique pn532_uart names")
        debug = config.getboolean("debug", False)
        # Preserve the original global option as a fallback for existing
        # configurations; each reader section can select its own gain.
        default_gain = configured_rx_gain(config, DEFAULT_RX_GAIN)
        self.readers = []
        for name in names:
            section = "pn532_uart " + name
            if not config.has_section(section):
                raise config.error("Missing [%s] section" % section)
            rx_gain = configured_rx_gain(config.getsection(section), default_gain)
            transport = printer.load_object(config, section)
            self.readers.append(Reader(transport, self.reactor, name, debug,
                                       rx_gain))
        self.gcode = printer.lookup_object("gcode")
        self.loops = {}
        self.loop_timer = self.reactor.register_timer(self._poll)
        self.gcode.register_command(
            "NFC_UART_TEST", self.cmd_NFC_UART_TEST,
            desc="Initialize or read configured PN532 UART test readers")
        printer.register_event_handler("klippy:shutdown", self._shutdown)
        printer.register_event_handler("klippy:disconnect", self._shutdown)

    def _shutdown(self):
        self.loops.clear()
        self.reactor.update_timer(self.loop_timer, self.reactor.NEVER)
        for reader in self.readers:
            reader.initialized = False
            reader.last_data = None

    def _ports(self, gcmd):
        selection = gcmd.get("PORT", "ALL").strip().upper()
        if selection == "ALL":
            return range(len(self.readers))
        choices = [str(i + 1) for i in range(len(self.readers))]
        ports = [port.strip() for port in selection.split(",")]
        if any(port not in choices for port in ports):
            raise gcmd.error("PORT must be ALL or a list from %s"
                             % ", ".join(choices))
        return sorted({int(port) - 1 for port in ports})

    def cmd_NFC_UART_TEST(self, gcmd):
        loop = gcmd.get_int("LOOP", None, minval=0, maxval=1)
        action = gcmd.get("ACTION", "STATUS").strip().upper()
        if action not in ("INIT", "READ", "DATA", "VERSION", "STATUS", "GAIN"):
            raise gcmd.error("ACTION must be INIT, READ, DATA, VERSION, "
                             "STATUS or GAIN")
        ports = self._ports(gcmd)
        if loop == 0:
            # Do not wait for the I/O lock: an in-flight scan finishes its
            # target/RF cleanup, but no further loop reads are scheduled.
            for index in ports:
                self.loops.pop(index, None)
                gcmd.respond_info("PN532 port %d [%s] | loop stopped" % (
                    index + 1, self.readers[index].name))
            self.reactor.update_timer(self.loop_timer, self._next_poll())
            return
        timeout = 1.0
        gain = None
        if action in ("READ", "DATA"):
            timeout = gcmd.get_float("TIMEOUT", 1.0, minval=.05, maxval=10.)
            if not math.isfinite(timeout):
                raise gcmd.error("TIMEOUT must be finite")
        elif action == "GAIN":
            gain = gcmd.get_int("RX_GAIN", None, minval=0)
            if gain is not None and gain not in RX_GAIN_VALUES:
                raise gcmd.error("GAIN requires RX_GAIN=0,18,23,33,38,43,48")
        if loop == 1:
            if action not in ("READ", "DATA"):
                raise gcmd.error("LOOP=1 requires ACTION=READ or DATA")
            interval = gcmd.get_float("INTERVAL", 3.0, minval=.1)
            if not math.isfinite(interval):
                raise gcmd.error("INTERVAL must be finite")
            for index in ports:
                self.loops[index] = {"action": action, "timeout": timeout,
                                     "interval": interval,
                                     "next": self.reactor.monotonic()}
                gcmd.respond_info(
                    "PN532 port %d [%s] | %s loop started | interval=%g s"
                    % (index + 1, self.readers[index].name, action, interval))
            self.reactor.update_timer(self.loop_timer, self._next_poll())
            return
        with self.lock:
            for index in ports:
                self._run_reader(gcmd, index, action, timeout, gain)

    def _next_poll(self):
        return min((loop["next"] for loop in self.loops.values()),
                   default=self.reactor.NEVER)

    def _poll(self, eventtime):
        # One timer and the same lock as one-shot commands serialize all RF
        # operations, even when a bridge request yields to the reactor.
        for index, loop in sorted(self.loops.items()):
            if loop["next"] > self.reactor.monotonic():
                continue
            with self.lock:
                if self.loops.get(index) is not loop:
                    continue
                self._run_reader(self.gcode, index, loop["action"],
                                 loop["timeout"])
            if self.loops.get(index) is loop:
                # Measure the interval after cleanup; never catch up missed
                # samples or overwrite a stop/restart received during I/O.
                loop["next"] = self.reactor.monotonic() + loop["interval"]
        return self._next_poll()

    def _run_reader(self, gcmd, index, action, timeout, gain=None):
        reader = self.readers[index]
        identity = "PN532 port %d [%s]" % (index + 1, reader.name)
        if action == "STATUS":
            loop = self.loops.get(index, {})
            gcmd.respond_info(
                "%s | initialized=%s | rx_gain=%s | last=%s | error=%s"
                " | loop=%s | interval=%s"
                % (identity, reader.initialized, reader.rx_gain,
                   reader.last_result, reader.last_error or "none",
                   loop.get("action", "off"), loop.get("interval", "none")))
            return
        try:
            if action == "INIT":
                result = reader.init()
            elif action in ("READ", "DATA"):
                result = reader.scan(timeout, read_data=action == "DATA")
            elif action == "GAIN":
                if gain is None:
                    result = reader.read_rx_gain()
                else:
                    if gain and not reader.initialized:
                        reader.init()
                    result = reader.set_rx_gain(gain)
            else:
                result = reader.version()
        except (TestError, TagDataError) as error:
            if isinstance(error, TestError):
                reader.initialized = False
            reader.last_error = str(error)
            message = "%s | %s failed | %s" % (identity, action, error)
            LOG.warning(message)
            gcmd.respond_info("WARNING: " + message)
            return
        reader.last_error = ""
        reader.last_result = result
        LOG.info("%s | %s | %s", identity, action, result)
        gcmd.respond_info("%s | %s" % (identity, result))
        if action == "DATA" and reader.last_data is not None:
            self._respond_data(gcmd, identity, reader.last_data)

    def _respond_data(self, gcmd, identity, data):
        LOG.info("%s | DATA content | %s", identity,
                 json.dumps(data, ensure_ascii=False))
        gcmd.respond_info("%s | CC %s | capacity=%d bytes" % (
            identity, data["cc"].upper(), data["capacity"]))
        if data['format'] == 'raw_json':
            gcmd.respond_info('%s | non-NDEF JSON at user byte offset %d'
                              % (identity, data['json_offset']))
        elif data['format'] == 'raw':
            gcmd.respond_info('WARNING: %s | %s' % (
                identity, data['parse_warning']))
            gcmd.respond_info('%s | raw text (escaped): %s' % (
                identity, json.dumps(data['raw_text'], ensure_ascii=False)))
        for index, record in enumerate(data["records"], 1):
            label = "%s | Record %d [%s]" % (identity, index, record["type"])
            if "json" in record:
                content = json.dumps(record["json"], ensure_ascii=False, indent=2)
                gcmd.respond_info(label + " JSON:\n" + content)
            elif "text" in record:
                gcmd.respond_info(label + " text: " + json.dumps(
                    record["text"], ensure_ascii=False))
            else:
                gcmd.respond_info(label + " hex: " + record["payload_hex"])
        for spool in data["spool_ids"]:
            gcmd.respond_info("%s | spool_id=%s (display only)" % (identity, spool))
        for spool in data['candidate_spool_ids']:
            gcmd.respond_info('%s | candidate spool_id=%s '
                              '(unverified raw field; display only)'
                              % (identity, spool))

    def get_status(self, eventtime):
        return {"ports": {
            reader.name: {"initialized": reader.initialized,
                          "rx_gain": reader.rx_gain,
                          "last_result": reader.last_result,
                          "last_error": reader.last_error,
                          "last_data": reader.last_data,
                          "loop": index in self.loops,
                          "loop_action": self.loops.get(index, {}).get("action"),
                          "loop_interval": self.loops.get(index, {}).get("interval")}
            for index, reader in enumerate(self.readers)}}


def load_config(config):
    return PN532UartTest(config)
