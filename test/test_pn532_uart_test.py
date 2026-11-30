import configparser
import contextlib
from pathlib import Path
import sys
import unittest


ROOT = Path(__file__).resolve().parent
REPO = ROOT.parent
if not (REPO / "klippy").is_dir():
    REPO = REPO / "修改专用版klipper" / "klipper"
sys.path.insert(0, str(REPO))
from klippy import gcode
from klippy.extras import pn532_uart, pn532_uart_test as module


class FakeReactor:
    def __init__(self):
        self.now = 0.

    def monotonic(self):
        return self.now

    def pause(self, waketime):
        self.now = waketime

    def mutex(self):
        return contextlib.nullcontext()


class FakeTransport:
    def __init__(self):
        self.buffer = bytearray()
        self.writes = []
        self.fail_opcode = None
        self.scan_timeout = False
        self.tag = False
        self.sam_configured = False

    def clear_rx(self):
        self.buffer.clear()

    def write(self, frame):
        self.writes.append(frame)
        if frame == module.WAKE or frame == module.ACK:
            return
        has_wake = frame.startswith(module.WAKE)
        if has_wake:
            frame = frame[len(module.WAKE):]
        opcode = frame[6]
        if opcode == self.fail_opcode:
            raise module.Pn532UartError("UART framing error")
        # Reproduce the USB/TTL hardware result: before SAM completes,
        # a separate wake write does not make a later command respond.
        if not self.sam_configured and not has_wake:
            return
        replies = {
            0x02: b"\x32\x01\x06\x07",
            0x14: b"",
            0x32: b"",
            0x4a: b"\x01\x01\x04\x00\x08\x04\xde\xad\xbe\xef"
                if self.tag else b"\x00",
            0x52: b"\x00",
        }
        self.buffer.extend(module.ACK)
        if opcode == 0x4a and self.scan_timeout:
            return
        data = bytes([0xd5, opcode + 1]) + replies[opcode]
        self.buffer.extend(
            b"\x00\x00\xff" + bytes([len(data), -len(data) & 255])
            + data + bytes([-sum(data) & 255, 0]))
        if opcode == 0x14:
            self.sam_configured = True

    def read(self):
        data = bytes(self.buffer[:3])
        del self.buffer[:3]
        return data


class FakeGcode:
    def __init__(self):
        self.commands = {}

    def register_command(self, name, callback, desc=None):
        self.commands[name] = callback


class FakePrinter:
    def __init__(self):
        self.reactor = FakeReactor()
        self.gcode = FakeGcode()
        self.ports = {"pn532_uart port%d" % i: FakeTransport()
                      for i in range(1, 5)}
        self.events = {}

    def get_reactor(self):
        return self.reactor

    def get_start_args(self):
        return {}

    def load_object(self, config, name):
        return self.ports[name]

    def lookup_object(self, name):
        assert name == "gcode"
        return self.gcode

    def register_event_handler(self, event, callback):
        self.events[event] = callback


class FakeConfig:
    error = ValueError

    def __init__(self):
        self.file = configparser.RawConfigParser()
        self.file.read(REPO / "config" / "sample-pn532-uart-test.cfg",
                       encoding="utf-8")
        self.printer = FakePrinter()

    def get_printer(self):
        return self.printer

    def getlist(self, option):
        return [name.strip() for name in
                self.file.get("pn532_uart_test", option).split(",")]

    def getboolean(self, option, default):
        return self.file.getboolean("pn532_uart_test", option,
                                    fallback=default)

    def has_section(self, name):
        return self.file.has_section(name)


class FakeCommand:
    error = ValueError

    def __init__(self, **params):
        self.params = params
        self.output = []

    def get(self, name, default):
        return self.params.get(name, default)

    def respond_info(self, message):
        self.output.append(message)


class PluginTests(unittest.TestCase):
    def setUp(self):
        self.config = FakeConfig()
        self.plugin = module.load_config(self.config)
        self.ports = list(self.config.printer.ports.values())

    def run_command(self, **params):
        command = FakeCommand(**params)
        self.config.printer.gcode.commands["NFC_UART_TEST"](command)
        return command.output

    def test_config_loads_and_registers_without_pn532_io(self):
        self.assertEqual(len(self.plugin.readers), 4)
        self.assertTrue(all(not port.writes for port in self.ports))
        self.assertIn("klippy:shutdown", self.config.printer.events)
        self.assertEqual(
            self.config.file.getint("pn532_uart port4", "uart_channel"), 3)

    def test_command_runs_through_klipper_gcode_parser(self):
        name = next(iter(self.config.printer.gcode.commands))
        dispatch = gcode.GCodeDispatch(self.config.printer)
        self.config.printer.gcode = dispatch
        plugin = module.load_config(self.config)
        output = []
        dispatch.register_output_handler(output.append)
        dispatch._handle_ready()
        dispatch.run_script_from_command(name + " ACTION=INIT PORT=1")
        self.assertTrue(plugin.readers[0].initialized)
        self.assertTrue(any("port 1" in line for line in output))

    def test_initialize_all(self):
        output = self.run_command(ACTION="INIT", PORT="ALL")
        self.assertEqual(len(output), 4)
        self.assertTrue(all(reader.initialized
                            for reader in self.plugin.readers))
        self.assertTrue(all("initialized" in line for line in output))
        for port in self.ports:
            self.assertEqual(port.writes[-1],
                             module.make_frame(b"\x32\x01\x00"))

    def test_version_sends_wake_and_query_in_one_write(self):
        output = self.run_command(ACTION="VERSION", PORT="1")
        self.assertIn("PN532 firmware 1.6", output[0])
        self.assertEqual(self.ports[0].writes, [
            module.WAKE + module.make_frame(b"\x02")])
        self.assertFalse(self.plugin.readers[0].initialized)
        self.assertFalse(self.ports[0].sam_configured)

    def test_init_prefixes_version_and_sam_before_plain_commands(self):
        self.run_command(ACTION="INIT", PORT="1")
        port = self.ports[0]
        self.assertEqual(port.writes, [
            module.WAKE + module.make_frame(b"\x02"),
            module.WAKE + module.make_frame(b"\x14\x01\x00\x00"),
            module.make_frame(b"\x32\x05\xff\x01\x00"),
            module.make_frame(b"\x32\x01\x00"),
        ])
        # Each complete initialization write must fit one CAN bridge
        # request, so the transport cannot split wake from the command.
        self.assertEqual([len(data) for data in port.writes[:2]], [25, 28])
        self.assertTrue(all(len(data) <= pn532_uart.MAX_FRAGMENT
                            for data in port.writes[:2]))
        self.assertTrue(self.plugin.readers[0].initialized)

    def test_sam_failure_does_not_mark_ready_and_next_init_recovers(self):
        port = self.ports[0]
        port.fail_opcode = 0x14
        with self.assertLogs(module.LOG, level="WARNING"):
            output = self.run_command(ACTION="INIT", PORT="1")
        self.assertIn("SAMConfiguration (0x14): UART write", output[0])
        self.assertFalse(self.plugin.readers[0].initialized)
        self.assertFalse(port.sam_configured)
        self.assertEqual(len(port.writes), 2)
        port.fail_opcode = None
        output = self.run_command(ACTION="INIT", PORT="1")
        self.assertIn("initialized", output[0])
        self.assertTrue(self.plugin.readers[0].initialized)
        self.assertEqual(port.writes[2:4], [
            module.WAKE + module.make_frame(b"\x02"),
            module.WAKE + module.make_frame(b"\x14\x01\x00\x00")])

    def test_initialized_scan_uses_plain_frames(self):
        self.run_command(ACTION="INIT", PORT="1")
        self.ports[0].writes.clear()
        output = self.run_command(ACTION="READ", PORT="1")
        self.assertIn("no tag", output[0])
        self.assertEqual(self.ports[0].writes, [
            module.make_frame(b"\x4a\x01\x00"),
            module.make_frame(b"\x32\x01\x00")])

    def test_read_all_continues_after_one_uart_failure(self):
        self.ports[0].fail_opcode = 0x02
        self.ports[1].tag = True
        with self.assertLogs(module.LOG, level="WARNING"):
            output = self.run_command(ACTION="READ", PORT="ALL")
        self.assertIn("port 1 [port1]", output[0])
        self.assertIn("WARNING:", output[0])
        self.assertIn("GetFirmwareVersion (0x02): UART write", output[0])
        self.assertIn("UID DE:AD:BE:EF", output[1])
        self.assertIn("no tag", output[2])
        self.assertIn("no tag", output[3])
        self.assertFalse(self.plugin.readers[0].initialized)

    def test_read_selection_and_subsequent_initialization(self):
        self.ports[0].fail_opcode = 0x02
        with self.assertLogs(module.LOG, level="WARNING"):
            self.run_command(ACTION="READ", PORT="1")
        self.ports[0].fail_opcode = None
        output = self.run_command(ACTION="READ", PORT="3,1,1")
        self.assertEqual(len(output), 2)
        self.assertIn("port 1", output[0])
        self.assertIn("port 3", output[1])
        self.assertTrue(self.plugin.readers[0].initialized)
        self.assertEqual(self.plugin.readers[0].last_error, "")
        self.assertFalse(self.ports[1].writes)
        self.assertFalse(self.ports[3].writes)

    def test_status_does_not_send(self):
        self.assertEqual(len(self.run_command()), 4)
        self.assertTrue(all(not port.writes for port in self.ports))
        self.assertFalse(
            self.plugin.get_status(0)["ports"]["port1"]["initialized"])

    def test_invalid_arguments_do_not_send(self):
        for params in ({"PORT": "0"}, {"PORT": "5"},
                       {"ACTION": "INVALID"}):
            with self.assertRaises(ValueError):
                self.run_command(**params)
        self.assertTrue(all(not port.writes for port in self.ports))

    def test_scan_timeout_is_aborted_and_releases_rf(self):
        self.ports[0].scan_timeout = True
        with self.assertLogs(module.LOG, level="WARNING"):
            output = self.run_command(ACTION="READ", PORT="1")
        self.assertIn("InListPassiveTarget (0x4A): PN532 info timeout",
                      output[0])
        self.assertIn(module.ACK, self.ports[0].writes)
        self.assertEqual(self.ports[0].writes[-1],
                         module.make_frame(b"\x32\x01\x00"))

    def test_shutdown_invalidates_readiness(self):
        self.run_command(ACTION="INIT")
        before = [len(port.writes) for port in self.ports]
        self.config.printer.events["klippy:shutdown"]()
        self.assertTrue(all(not reader.initialized
                            for reader in self.plugin.readers))
        self.assertEqual(before, [len(port.writes) for port in self.ports])

    def test_bad_configuration_is_rejected(self):
        for names in ("port1,port1", "missing", ""):
            config = FakeConfig()
            config.file.set("pn532_uart_test", "ports", names)
            with self.assertRaises(ValueError):
                module.load_config(config)

    def test_fragmented_frames_and_checksums(self):
        frames = module.HsuFrames()
        frames.buffer.extend(b"\x99\x00")
        self.assertIsNone(frames.pop())
        frames.buffer.extend(module.ACK[2:] + b"\x00\x00\xff\x02")
        self.assertEqual(frames.pop(), ("ack", b""))
        self.assertIsNone(frames.pop())
        frames.buffer.extend(bytes.fromhex("fe d5 15 16 00"))
        self.assertEqual(frames.pop(), ("info", b"\xd5\x15"))
        frames.buffer = bytearray.fromhex("00 00 ff 02 fe d5 15 17")
        with self.assertRaisesRegex(module.TestError, "data checksum"):
            frames.pop()


if __name__ == "__main__":
    unittest.main()
