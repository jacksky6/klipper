import configparser
import contextlib
import json
from pathlib import Path
import sys
import unittest
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parent
REPO = ROOT.parent
if not (REPO / "klippy").is_dir():
    REPO = REPO / "修改专用版klipper" / "klipper"
sys.path.insert(0, str(REPO))
from klippy import configfile, gcode
from klippy.extras import pn532_uart, pn532_uart_test as module


class FakeReactor:
    NEVER = 1.e16

    def __init__(self):
        self.now = 0.
        self.timers = []

    def monotonic(self):
        return self.now

    def pause(self, waketime):
        self.now = waketime

    def mutex(self):
        return contextlib.nullcontext()

    def register_timer(self, callback, waketime=NEVER):
        timer = SimpleNamespace(callback=callback, waketime=waketime,
                                running=False)
        self.timers.append(timer)
        return timer

    def update_timer(self, timer, waketime):
        # Klipper ignores update_timer while the callback is suspended in I/O.
        if not timer.running:
            timer.waketime = waketime

    def run_next_timer(self):
        timer = min(self.timers, key=lambda t: t.waketime)
        if timer.waketime == self.NEVER:
            return False
        self.now = max(self.now, timer.waketime)
        timer.waketime = self.NEVER
        timer.running = True
        try:
            timer.waketime = timer.callback(self.now)
        finally:
            timer.running = False
        return True


class FakeTransport:
    def __init__(self):
        self.buffer = bytearray()
        self.writes = []
        self.fail_opcode = None
        self.fail_config = None
        self.scan_timeout = False
        self.scan_ack_timeout = False
        self.tag = False
        self.target_data = bytes.fromhex("01 01 04 00 08 04 de ad be ef")
        self.sam_configured = False
        self.rx_gain_register = None
        self.rx_gain_profile = None
        self.ignore_gain_write = False
        self.memory = bytearray(1024)
        self.memory[12:16] = bytes.fromhex("e1 10 3e 00")
        self.read_pages = []
        self.fail_page = None
        self.short_page = None
        self.timeout_page = None
        self.target_selected = False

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
        if opcode == 0x32 and frame[7] == self.fail_config:
            raise module.Pn532UartError("UART framing error")
        # Reproduce the USB/TTL hardware result: before SAM completes,
        # a separate wake write does not make a later command respond.
        if not self.sam_configured and not has_wake:
            return
        if opcode == 0x4a:
            # Real PN532 firmware loads the Type A analog profile on activation.
            self.rx_gain_register = (
                self.rx_gain_profile if self.rx_gain_profile is not None else 0x59)
            self.target_selected = self.tag
        page_reply = b""
        if opcode == 0x40:
            assert self.target_selected, "Target released before content read"
            assert frame[8] == 0x30, "Only read-only Type 2 READ is allowed"
            page = frame[9]
            self.read_pages.append(page)
            page_reply = b"\x00" + self.memory[page * 4:page * 4 + 16]
            if page == self.fail_page:
                page_reply = b"\x01"
            if page == self.short_page:
                page_reply = page_reply[:-1]
        if opcode == 0x52:
            self.target_selected = False
        if opcode == 0x32 and frame[7] == 0x0a:
            self.rx_gain_profile = frame[8]
        replies = {
            0x02: b"\x32\x01\x06\x07",
            0x06: bytes([self.rx_gain_register
                         if self.rx_gain_register is not None else 0x59]),
            0x14: b"",
            0x32: b"",
            0x4a: self.target_data if self.tag else b"\x00",
            0x52: b"\x00",
            0x08: b"",
            0x40: page_reply,
        }
        if opcode == 0x4a and self.scan_ack_timeout:
            return
        self.buffer.extend(module.ACK)
        if opcode == 0x4a and self.scan_timeout:
            return
        if opcode == 0x40 and frame[9] == self.timeout_page:
            return
        data = bytes([0xd5, opcode + 1]) + replies[opcode]
        self.buffer.extend(
            b"\x00\x00\xff" + bytes([len(data), -len(data) & 255])
            + data + bytes([-sum(data) & 255, 0]))
        if opcode == 0x14:
            self.sam_configured = True
        if opcode == 0x08 and not self.ignore_gain_write:
            self.rx_gain_register = frame[9]

    def read(self):
        data = bytes(self.buffer[:3])
        del self.buffer[:3]
        return data


class FakeGcode:
    def __init__(self):
        self.commands = {}
        self.output = []

    def register_command(self, name, callback, desc=None):
        self.commands[name] = callback

    def respond_info(self, message):
        self.output.append(message)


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
        self.access_tracking = {}

    def get_printer(self):
        return self.printer

    def getlist(self, option):
        return [name.strip() for name in
                self.file.get("pn532_uart_test", option).split(",")]

    def getboolean(self, option, default):
        return self.file.getboolean("pn532_uart_test", option,
                                    fallback=default)

    def getint(self, option, default, minval=None):
        value = self.file.getint("pn532_uart_test", option, fallback=default)
        if minval is not None and value < minval:
            raise self.error("Invalid " + option)
        return value

    def has_section(self, name):
        return self.file.has_section(name)

    def getsection(self, name):
        return configfile.ConfigWrapper(self.printer, self.file,
                                        self.access_tracking, name)


class FakeCommand:
    error = ValueError

    def __init__(self, **params):
        self.params = params
        self.output = []

    def get(self, name, default):
        return self.params.get(name, default)

    def get_int(self, name, default=None, minval=None, maxval=None):
        value = int(self.params[name]) if name in self.params else default
        if value is not None and ((minval is not None and value < minval)
                                  or (maxval is not None and value > maxval)):
            raise self.error("Invalid " + name)
        return value

    def get_float(self, name, default=None, minval=None, maxval=None):
        value = float(self.params[name]) if name in self.params else default
        if value is not None and ((minval is not None and value < minval)
                                  or (maxval is not None and value > maxval)):
            raise self.error("Invalid " + name)
        return value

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

    def test_data_loop_defaults_to_three_seconds_and_keeps_reading(self):
        port, _ = self.set_card('{"spool_id":123}')
        output = self.run_command(ACTION="DATA", PORT="1", LOOP="1")
        self.assertIn("DATA loop started | interval=3 s", output[0])
        self.assertFalse(port.writes)  # The start command returns before I/O.
        reactor = self.config.printer.reactor
        self.assertTrue(reactor.run_next_timer())
        self.assertIn("spool_id=123", '\n'.join(self.config.printer.gcode.output))
        self.assertEqual(self.plugin.loop_timer.waketime, reactor.now + 3.)
        pages = list(port.read_pages)
        self.assertTrue(reactor.run_next_timer())
        self.assertEqual(port.read_pages, pages + pages)
        self.assertFalse(port.target_selected)
        self.assertEqual(port.writes[-1],
                         module.make_frame(b"\x32\x01\x00"))
        self.assertTrue(self.plugin.get_status(0)["ports"]["port1"]["loop"])

    def test_loop_read_only_selection_and_separate_intervals(self):
        self.ports[0].tag = True
        self.ports[2].tag = True
        self.run_command(ACTION="READ", PORT="1", LOOP="1", INTERVAL="5")
        self.run_command(ACTION="READ", PORT="3", LOOP="1", INTERVAL="2")
        reactor = self.config.printer.reactor
        reactor.run_next_timer()
        before = [len(port.writes) for port in self.ports]
        self.assertFalse(self.ports[1].writes or self.ports[3].writes)
        reactor.run_next_timer()
        self.assertEqual(len(self.ports[0].writes), before[0])
        self.assertGreater(len(self.ports[2].writes), before[2])
        self.assertFalse(any(port.read_pages for port in self.ports))
        self.assertEqual(len(reactor.timers), 1)

    def test_loop_waits_full_interval_after_slow_read_without_catching_up(self):
        reader = self.plugin.readers[0]
        original = reader.scan

        def slow_scan(*args, **kwargs):
            result = original(*args, **kwargs)
            reader._pause(5.)
            return result

        reader.scan = slow_scan
        self.run_command(ACTION="DATA", PORT="1", LOOP="1", INTERVAL="3")
        reactor = self.config.printer.reactor
        reactor.run_next_timer()
        self.assertGreater(reactor.now, 5.)
        self.assertEqual(self.plugin.loop_timer.waketime, reactor.now + 3.)

    def test_loop_stop_selected_then_all_is_idempotent_without_io(self):
        self.run_command(ACTION="DATA", LOOP="1")
        self.run_command(PORT="1,3", LOOP="0")
        states = self.plugin.get_status(0)["ports"]
        self.assertEqual([states['port%d' % i]['loop'] for i in range(1, 5)],
                         [False, True, False, True])
        self.run_command(PORT="ALL", LOOP="0")
        self.run_command(PORT="ALL", LOOP="0")
        self.assertFalse(self.config.printer.reactor.run_next_timer())
        self.assertFalse(any(port.writes for port in self.ports))

    def test_loop_stop_during_scan_allows_cleanup_without_rescheduling(self):
        self.run_command(ACTION="DATA", PORT="1,2", LOOP="1")
        reactor = self.config.printer.reactor
        original = reactor.pause

        def stop_during_io(waketime):
            reactor.pause = original
            self.run_command(LOOP="0")
            original(waketime)

        reactor.pause = stop_during_io
        reactor.run_next_timer()
        self.assertEqual(self.ports[0].writes[-1],
                         module.make_frame(b"\x32\x01\x00"))
        self.assertFalse(self.ports[1].writes)
        self.assertFalse(reactor.run_next_timer())

    def test_loop_restart_during_scan_keeps_new_settings_without_extra_timer(self):
        self.run_command(ACTION="DATA", PORT="1", LOOP="1")
        reactor = self.config.printer.reactor
        original = reactor.pause

        def restart_during_io(waketime):
            reactor.pause = original
            self.run_command(ACTION="READ", PORT="1", LOOP="1", INTERVAL="5")
            original(waketime)

        reactor.pause = restart_during_io
        reactor.run_next_timer()
        self.assertLessEqual(self.plugin.loop_timer.waketime, reactor.now)
        reactor.run_next_timer()
        self.assertEqual(self.plugin.loop_timer.waketime, reactor.now + 5.)
        state = self.plugin.get_status(0)["ports"]["port1"]
        self.assertEqual((state['loop_action'], state['loop_interval']),
                         ('READ', 5.))
        self.assertEqual(len(reactor.timers), 1)

    def test_loop_failure_does_not_block_other_ports_and_recovers_next_period(self):
        self.ports[0].fail_opcode = 0x02
        self.set_card('{"spool_id":123}', port=1)
        self.run_command(ACTION="DATA", PORT="1,2", LOOP="1")
        reactor = self.config.printer.reactor
        with self.assertLogs(module.LOG, level='WARNING'):
            reactor.run_next_timer()
        self.assertEqual(len(self.ports[0].writes), 1)
        self.assertEqual(self.plugin.readers[1].last_data['spool_ids'], ['123'])
        self.assertFalse(self.plugin.readers[0].initialized)
        self.ports[0].fail_opcode = None
        reactor.run_next_timer()
        self.assertTrue(self.plugin.readers[0].initialized)
        self.assertEqual(self.ports[0].rx_gain_profile, 0x39)
        self.assertIn(module.make_frame(b"\x08\x63\x16\x39"),
                      self.ports[0].writes)

    def test_loop_timeout_and_one_shot_commands_coexist(self):
        self.ports[0].scan_timeout = True
        self.run_command(ACTION="READ", PORT="1", LOOP="1", TIMEOUT="0.2")
        reactor = self.config.printer.reactor
        reactor.run_next_timer()
        self.assertGreaterEqual(reactor.now, .2)
        self.assertEqual(self.plugin.readers[0].last_result, 'no tag')
        self.run_command(ACTION="VERSION", PORT="1")
        self.assertTrue(self.plugin.get_status(0)['ports']['port1']['loop'])
        reactor.run_next_timer()
        self.assertEqual(self.plugin.readers[0].last_result, 'no tag')

    def test_loop_status_does_not_read_or_modify_schedule(self):
        self.run_command(ACTION="DATA", PORT="1", LOOP="1", INTERVAL="4")
        before = self.plugin.loop_timer.waketime
        output = self.run_command(ACTION="STATUS", PORT="1,2")
        self.assertIn('loop=DATA | interval=4.0', output[0])
        self.assertIn('loop=off', output[1])
        self.assertEqual(self.plugin.loop_timer.waketime, before)
        self.assertFalse(any(port.writes for port in self.ports))

    def test_loop_invalid_arguments_do_not_start_or_send(self):
        for params in ({'LOOP': '-1'}, {'LOOP': '2'}, {'LOOP': '1'},
                       {'LOOP': '1', 'ACTION': 'INIT'},
                       {'LOOP': '1', 'ACTION': 'DATA', 'PORT': '5'},
                       {'LOOP': '1', 'ACTION': 'DATA', 'INTERVAL': '0'},
                       {'LOOP': '1', 'ACTION': 'DATA', 'INTERVAL': 'nan'},
                       {'LOOP': '1', 'ACTION': 'DATA', 'INTERVAL': 'inf'},
                       {'LOOP': '1', 'ACTION': 'DATA', 'TIMEOUT': 'nan'}):
            with self.subTest(params=params), self.assertRaises(ValueError):
                self.run_command(**params)
        self.assertFalse(self.config.printer.reactor.run_next_timer())
        self.assertFalse(any(port.writes for port in self.ports))

    def test_loop_shutdown_and_disconnect_cancel_all_pending_reads(self):
        for event in ('klippy:shutdown', 'klippy:disconnect'):
            with self.subTest(event=event):
                self.run_command(ACTION="DATA", LOOP="1")
                self.config.printer.events[event]()
                self.assertFalse(self.config.printer.reactor.run_next_timer())
                self.assertFalse(any(port.writes for port in self.ports))

    def test_loop_uses_native_gcode_parser_and_background_output(self):
        self.set_card('{"spool_id":123}')
        dispatch = gcode.GCodeDispatch(self.config.printer)
        self.config.printer.gcode = dispatch
        plugin = module.load_config(self.config)
        output = []
        dispatch.register_output_handler(output.append)
        dispatch._handle_ready()
        dispatch.run_script_from_command('NFC_UART_TEST ACTION=DATA PORT=1 LOOP=1')
        self.config.printer.reactor.run_next_timer()
        self.assertTrue(any('spool_id=123' in line for line in output))
        dispatch.run_script_from_command('NFC_UART_TEST PORT=1 LOOP=0')
        self.assertFalse(plugin.get_status(0)['ports']['port1']['loop'])
        self.assertFalse(self.config.printer.reactor.run_next_timer())

    def set_card(self, text, port=0, capacity=496):
        transport = self.ports[port]
        transport.tag = True
        transport.target_data = bytes.fromhex(
            "01 01 00 44 00 07 04 85 1f af 73 26 81")
        transport.memory[14] = capacity // 8
        payload = b"\x02en" + text.encode("utf-8")
        short = len(payload) < 256
        message = (bytes([0xd1 if short else 0xc1, 1])
                   + (bytes([len(payload)]) if short else
                      len(payload).to_bytes(4, "big")) + b"T" + payload)
        tlv = (b"\x03" + (bytes([len(message)]) if len(message) < 255 else
                          b"\xff" + len(message).to_bytes(2, "big"))
               + message + b"\xfe")
        transport.memory[16:16 + len(tlv)] = tlv
        return transport, message

    def test_data_reads_and_parses_json_before_releasing_card(self):
        port, message = self.set_card('{"max_temp":"240","spool_id":"123"}')
        output = self.run_command(ACTION="DATA", PORT="1", TIMEOUT="2")
        text = "\n".join(output)
        self.assertIn("UID 04:85:1F:AF:73:26:81", text)
        self.assertIn("spool_id=123", text)
        self.assertIn('"max_temp": "240"', text)
        self.assertEqual(port.read_pages, [3, 4, 8, 12])
        self.assertEqual(port.writes[-2:],
                         [module.make_frame(b"\x52\x01"),
                          module.make_frame(b"\x32\x01\x00")])
        data = self.plugin.get_status(0)["ports"]["port1"]["last_data"]
        self.assertEqual(data["capacity"], 496)
        self.assertEqual(bytes.fromhex(data["ndef_hex"]), message)
        self.assertEqual(data["spool_ids"], ["123"])
        self.assertEqual(data["records"][0]["json"]["max_temp"], "240")

    def test_data_extends_beyond_old_256_byte_window(self):
        text = json.dumps({"note": "x" * 305, "spool_id": 123})
        port, message = self.set_card(text)
        output = self.run_command(ACTION="DATA", PORT="1")
        self.assertIn("spool_id=123", "\n".join(output))
        self.assertGreater(port.read_pages[-1], 67)
        self.assertEqual(self.plugin.readers[0].last_data["ndef_hex"],
                         message.hex())

    def set_raw_card(self, content, offset=144):
        port, _ = self.set_card('{}')
        port.memory[16:512] = bytes(496)
        # Exact first block captured from the user's card over I2C and UART.
        port.memory[16:32] = bytes.fromhex(
            "5b f5 92 64 ff ff ff ff 95 4b 68 ff 8e 38 d3 60")
        port.memory[16 + offset:16 + offset + len(content)] = content
        return port

    def test_data_raw_header_reads_full_capacity_and_decodes_complete_json(self):
        port = self.set_raw_card(b'{"max_temp":"240","spool_id":"123"}\xfe')
        output = self.run_command(ACTION="DATA", PORT="1")
        text = '\n'.join(output)
        self.assertIn('format=raw_json', text)
        self.assertIn('spool_id=123 (display only)', text)
        self.assertIn('"max_temp": "240"', text)
        data = self.plugin.readers[0].last_data
        self.assertEqual(data['format'], 'raw_json')
        self.assertEqual(data['json_offset'], 144)
        self.assertEqual(len(bytes.fromhex(data['raw_hex'])), 496)
        self.assertEqual(port.read_pages, [3] + list(range(4, 128, 4)))
        self.assertEqual(data['spool_ids'], ['123'])
        self.assertFalse(port.target_selected)

    def test_data_raw_json_tail_is_not_claimed_as_complete_json(self):
        self.set_raw_card(b'"max_temp":"240",\n"spool_id":"123"\n}\xfe')
        output = self.run_command(ACTION="DATA", PORT="1")
        text = '\n'.join(output)
        self.assertIn('format=raw', text)
        self.assertIn('candidate spool_id=123', text)
        self.assertIn('unverified', text)
        self.assertNotIn('JSON:\n', text)
        data = self.plugin.readers[0].last_data
        self.assertEqual(data['spool_ids'], [])
        self.assertEqual(data['candidate_spool_ids'], ['123'])
        self.assertEqual(data['records'], [])
        self.assertTrue(self.plugin.readers[0].initialized)

    def test_data_raw_final_page_failure_does_not_publish_early_json(self):
        port = self.set_raw_card(b'{"spool_id":123}', offset=32)
        port.fail_page = 124
        with self.assertLogs(module.LOG, level='WARNING'):
            output = self.run_command(ACTION='DATA', PORT='1')
        self.assertIn('page 124', output[0])
        self.assertNotIn('spool_id=123', '\n'.join(output))
        self.assertIsNone(self.plugin.readers[0].last_data)
        self.assertFalse(port.target_selected)

    def test_data_malformed_standard_ndef_does_not_use_raw_json_fallback(self):
        port, _ = self.set_card('{"spool_id":123}')
        # A standard NDEF TLV exists, but its message-begin bit is invalid.
        port.memory[18] &= ~0x80
        with self.assertLogs(module.LOG, level='WARNING'):
            output = self.run_command(ACTION='DATA', PORT='1')
        self.assertIn('message-begin', output[0])
        self.assertIsNone(self.plugin.readers[0].last_data)
        self.assertLess(port.read_pages[-1], 124)

    def test_data_no_tag_does_not_read_pages_or_keep_old_content(self):
        port, _ = self.set_card('{"spool_id":123}')
        self.run_command(ACTION="DATA", PORT="1")
        port.tag = False
        port.read_pages.clear()
        output = self.run_command(ACTION="DATA", PORT="1")
        self.assertIn("no tag", output[0])
        self.assertFalse(port.read_pages)
        self.assertIsNone(self.plugin.readers[0].last_data)

    def test_data_rejects_non_type2_card_and_releases_it(self):
        self.ports[0].tag = True  # Default fake has MIFARE Classic SAK 08.
        with self.assertLogs(module.LOG, level="WARNING"):
            output = self.run_command(ACTION="DATA", PORT="1")
        self.assertIn("Type 2", output[0])
        self.assertFalse(self.ports[0].read_pages)
        self.assertFalse(self.ports[0].target_selected)
        self.assertTrue(self.plugin.readers[0].initialized)

    def test_data_page_status_and_short_reads_do_not_publish_partial_json(self):
        for attribute in ("fail_page", "short_page"):
            with self.subTest(attribute=attribute):
                port, _ = self.set_card('{"spool_id":123}')
                setattr(port, attribute, 8)
                with self.assertLogs(module.LOG, level="WARNING"):
                    output = self.run_command(ACTION="DATA", PORT="1")
                self.assertIn("DATA failed", output[0])
                self.assertIn("page 8", output[0])
                self.assertNotIn("spool_id=", "\n".join(output))
                self.assertIsNone(self.plugin.readers[0].last_data)
                self.assertFalse(self.plugin.readers[0].initialized)
                self.assertFalse(port.target_selected)
                self.assertEqual(port.writes[-1],
                                 module.make_frame(b"\x32\x01\x00"))
                setattr(port, attribute, None)

    def test_data_bad_cc_and_oversize_tlv_keep_reader_ready(self):
        for invalid in ("cc", "length"):
            with self.subTest(invalid=invalid):
                port, _ = self.set_card('{"spool_id":123}')
                if invalid == "cc":
                    port.memory[12] = 0
                else:
                    port.memory[16:20] = bytes.fromhex("03 ff 04 00")
                with self.assertLogs(module.LOG, level="WARNING"):
                    output = self.run_command(ACTION="DATA", PORT="1")
                self.assertIn("DATA failed", output[0])
                self.assertTrue(self.plugin.readers[0].initialized)
                self.assertIsNone(self.plugin.readers[0].last_data)
                self.assertFalse(port.target_selected)

    def test_data_cleanup_failure_does_not_publish_result(self):
        port, _ = self.set_card('{"spool_id":123}')
        self.run_command(ACTION="INIT", PORT="1")
        port.fail_opcode = 0x52
        with self.assertLogs(module.LOG, level="WARNING"):
            output = self.run_command(ACTION="DATA", PORT="1")
        self.assertIn("InRelease", output[0])
        self.assertIsNone(self.plugin.readers[0].last_data)
        self.assertEqual(port.writes[-1],
                         module.make_frame(b"\x32\x01\x00"))

    def test_data_page_response_timeout_aborts_before_cleanup(self):
        port, _ = self.set_card('{"spool_id":123}')
        port.timeout_page = 8
        with self.assertLogs(module.LOG, level="WARNING"):
            output = self.run_command(ACTION="DATA", PORT="1")
        self.assertIn("InDataExchange(page 8)", output[0])
        self.assertIn("info timeout", output[0])
        self.assertEqual(port.writes[-3:], [
            module.ACK, module.make_frame(b"\x52\x01"),
            module.make_frame(b"\x32\x01\x00")])
        self.assertIsNone(self.plugin.readers[0].last_data)

    def test_data_read_overlapping_last_block_stays_inside_cc_capacity(self):
        # A large record fills NTAG216's 872-byte CC data area. Its final
        # eight bytes require an overlapping READ, not a read into config.
        text = json.dumps({"pad": "x" * 827, "spool_id": 123})
        port, _ = self.set_card(text, capacity=872)
        output = self.run_command(ACTION="DATA", PORT="1")
        self.assertIn("spool_id=123", "\n".join(output))
        self.assertEqual(port.read_pages[-1], 218)
        self.assertTrue(all(page == 3 or 16 <= page * 4 <= 16 + 872 - 16
                            for page in port.read_pages))

    def test_data_total_time_is_bounded_and_no_partial_record_is_published(self):
        self.set_card(json.dumps({"pad": "x" * 305, "spool_id": 123}))
        reader = self.plugin.readers[0]
        original = reader._read_type2_block

        def slow_read(*args):
            block = original(*args)
            reader._pause(2.)
            return block

        reader._read_type2_block = slow_read
        with self.assertLogs(module.LOG, level="WARNING"):
            output = self.run_command(ACTION="DATA", PORT="1")
        self.assertIn("exceeded 10 seconds", output[0])
        self.assertIsNone(reader.last_data)
        self.assertFalse(self.ports[0].target_selected)

    def test_data_command_runs_through_native_klipper_gcode_parser(self):
        self.set_card('{"spool_id":123}')
        dispatch = gcode.GCodeDispatch(self.config.printer)
        self.config.printer.gcode = dispatch
        plugin = module.load_config(self.config)
        output = []
        dispatch.register_output_handler(output.append)
        dispatch._handle_ready()
        dispatch.run_script_from_command(
            "NFC_UART_TEST ACTION=DATA PORT=1 TIMEOUT=2")
        self.assertTrue(any("spool_id=123" in line for line in output))
        self.assertEqual(plugin.readers[0].last_data["spool_ids"], ["123"])

    def test_data_all_continues_after_failed_reader(self):
        self.ports[0].fail_opcode = 0x02
        self.set_card('{"spool_id":123}', port=1)
        with self.assertLogs(module.LOG, level="WARNING"):
            output = self.run_command(ACTION="DATA", PORT="ALL")
        text = "\n".join(output)
        self.assertIn("port 1 [port1] | DATA failed", text)
        self.assertIn("port 2 [port2] | UID", text)
        self.assertIn("spool_id=123", text)
        self.assertIn("port 4 [port4] | no tag", text)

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
            module.make_frame(b"\x32\x05\xff\x01\xff"),
            module.make_frame(bytes.fromhex(
                "32 0a 39 f4 3f 11 4d 85 61 6f 26 62 87")),
            module.make_frame(b"\x08\x63\x16\x39"),
            module.make_frame(b"\x06\x63\x16"),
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
            module.make_frame(b"\x32\x01\x01"),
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
        output = self.run_command()
        self.assertEqual(len(output), 4)
        self.assertIn("rx_gain=23 | last=not initialized", output[0])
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
        with self.assertNoLogs(module.LOG, level="WARNING"):
            output = self.run_command(ACTION="READ", PORT="1")
        self.assertIn("no tag", output[0])
        self.assertTrue(self.plugin.readers[0].initialized)
        self.assertIn(module.ACK, self.ports[0].writes)
        self.assertEqual(self.ports[0].writes[-1],
                         module.make_frame(b"\x32\x01\x00"))

    def test_read_timeout_is_configurable_and_keeps_reader_ready(self):
        self.ports[0].scan_timeout = True
        before = self.config.printer.reactor.now
        output = self.run_command(ACTION="READ", PORT="1", TIMEOUT="2")
        elapsed = self.config.printer.reactor.now - before
        self.assertIn("no tag", output[0])
        self.assertGreaterEqual(elapsed, 2.)
        self.assertLess(elapsed, 2.2)
        self.assertTrue(self.plugin.readers[0].initialized)
        self.assertEqual(self.plugin.readers[0].last_error, "")

    def test_missing_scan_ack_remains_a_communication_warning(self):
        self.ports[0].scan_ack_timeout = True
        with self.assertLogs(module.LOG, level="WARNING"):
            output = self.run_command(ACTION="READ", PORT="1")
        self.assertIn("InListPassiveTarget (0x4A): PN532 ack timeout",
                      output[0])
        self.assertFalse(self.plugin.readers[0].initialized)
        self.assertIn(module.ACK, self.ports[0].writes)
        self.assertEqual(self.ports[0].writes[-1],
                         module.make_frame(b"\x32\x01\x00"))

    def test_default_rx_gain_applies_23_db_to_all_readers(self):
        self.run_command(ACTION="INIT", PORT="ALL")
        self.assertTrue(all(port.rx_gain_register == 0x39
                            for port in self.ports))
        self.assertTrue(all(port.rx_gain_profile == 0x39 for port in self.ports))
        self.assertEqual(self.plugin.get_status(0)["ports"]["port1"]["rx_gain"],
                         23)

    def test_per_port_gain_overrides_default_without_affecting_other_ports(self):
        config = FakeConfig()
        for name, value in (("port1", 18), ("port2", 0), ("port3", 48)):
            config.file.set("pn532_uart " + name, "rx_gain", str(value))
        plugin = module.load_config(config)
        self.assertEqual([reader.rx_gain for reader in plugin.readers],
                         [18, 0, 48, 23])
        for reader in plugin.readers:
            reader.init()
        self.assertEqual([port.rx_gain_register for port in
                          config.printer.ports.values()], [0x29, None, 0x79, 0x39])
        self.assertTrue(all(("pn532_uart " + name, "rx_gain")
                            in config.access_tracking
                            for name in ("port1", "port2", "port3", "port4")))

    def test_per_port_gain_takes_priority_over_existing_global_setting(self):
        config = FakeConfig()
        config.file.set("pn532_uart_test", "rx_gain", "38")
        config.file.set("pn532_uart port1", "rx_gain", "23")
        config.file.set("pn532_uart port2", "rx_gain", "0")
        plugin = module.load_config(config)
        self.assertEqual([reader.rx_gain for reader in plugin.readers],
                         [23, 0, 38, 38])

    def test_per_port_gain_works_with_real_klipper_config_access_tracking(self):
        config = FakeConfig()
        config.file.set("pn532_uart port1", "rx_gain", "33")
        wrapped = config.getsection("pn532_uart_test")
        plugin = module.load_config(wrapped)
        self.assertEqual(plugin.readers[0].rx_gain, 33)
        self.assertEqual(config.access_tracking[("pn532_uart port1", "rx_gain")],
                         33)
        self.assertFalse(any(port.writes for port in config.printer.ports.values()))

    def test_invalid_per_port_gain_is_rejected_before_initializing_hardware(self):
        for value in ("25", "-1", "bad"):
            config = FakeConfig()
            config.file.set("pn532_uart port2", "rx_gain", value)
            with self.subTest(value=value), self.assertRaises(configparser.Error):
                module.load_config(config)
            self.assertFalse(any(port.writes
                                 for port in config.printer.ports.values()))

    def test_explicit_zero_rx_gain_does_not_configure_hardware(self):
        config = FakeConfig()
        config.file.set("pn532_uart_test", "rx_gain", "0")
        plugin = module.load_config(config)
        for reader in plugin.readers:
            reader.init()
            reader.scan(timeout=.05)
            port = config.printer.ports["pn532_uart " + reader.name]
            self.assertIsNone(port.rx_gain_profile)
            self.assertEqual(reader.rx_gain, 0)

    def test_data_auto_initialization_writes_default_gain_before_scanning(self):
        port, _ = self.set_card('{"spool_id":123}')
        output = self.run_command(ACTION="DATA", PORT="1")
        self.assertIn("spool_id=123", "\n".join(output))
        gain = module.make_frame(bytes.fromhex(
            "32 0a 39 f4 3f 11 4d 85 61 6f 26 62 87"))
        scan = module.make_frame(b"\x4a\x01\x00")
        self.assertLess(port.writes.index(gain), port.writes.index(scan))
        self.assertEqual(port.rx_gain_register, 0x39)
        self.run_command(ACTION="DATA", PORT="1")
        self.assertEqual(port.writes.count(gain), 1)
        self.assertEqual(port.rx_gain_register, 0x39)

    def test_live_override_survives_automatic_recovery_but_restart_uses_default(self):
        self.run_command(ACTION="GAIN", PORT="1", RX_GAIN="48")
        port = self.ports[0]
        port.fail_opcode = 0x4a
        with self.assertLogs(module.LOG, level="WARNING"):
            self.run_command(ACTION="READ", PORT="1")
        self.assertFalse(self.plugin.readers[0].initialized)
        port.fail_opcode = None
        self.run_command(ACTION="READ", PORT="1")
        self.assertEqual(self.plugin.readers[0].rx_gain, 48)
        self.assertIn(module.make_frame(b"\x08\x63\x16\x79"), port.writes)
        self.assertEqual(port.rx_gain_register, 0x79)
        restarted = module.load_config(self.config)
        restarted.readers[0].scan(timeout=.05)
        self.assertEqual(restarted.readers[0].rx_gain, 23)
        self.assertEqual(port.rx_gain_register, 0x39)

    def test_configured_rx_gain_matches_happy_hare_encodings(self):
        for db, code in ((18, 2), (23, 3), (33, 4),
                         (38, 5), (43, 6), (48, 7)):
            config = FakeConfig()
            config.file.set("pn532_uart_test", "rx_gain", str(db))
            plugin = module.load_config(config)
            reader = plugin.readers[0]
            reader.init()
            port = config.printer.ports["pn532_uart port1"]
            value = (code << 4) | 0x09
            self.assertEqual(port.rx_gain_register, value)
            self.assertEqual(port.rx_gain_profile, value)
            self.assertIn(module.make_frame(
                b"\x08\x63\x16" + bytes([value])), port.writes)
            reader.scan(timeout=.05)
            self.assertEqual(port.rx_gain_register, value)
            self.assertEqual(reader.rx_gain, db)
            self.assertTrue(reader.initialized)

    def test_live_rx_gain_only_changes_selected_reader(self):
        self.run_command(ACTION="INIT", PORT="ALL")
        output = self.run_command(ACTION="GAIN", PORT="2", RX_GAIN="48")
        self.assertIn("48 dB", output[0])
        self.assertEqual(self.ports[1].rx_gain_register, 0x79)
        self.assertTrue(all(port.rx_gain_register == 0x39
                            for i, port in enumerate(self.ports) if i != 1))
        # A later INIT reapplies this reader's selected gain.
        self.ports[1].rx_gain_register = None
        self.run_command(ACTION="INIT", PORT="2")
        self.assertEqual(self.ports[1].rx_gain_register, 0x79)

    def test_real_seven_byte_ntag_uid_and_release(self):
        port = self.ports[0]
        port.tag = True
        # Payload captured from the user's card through standard HSU polling.
        port.target_data = bytes.fromhex(
            "01 01 00 44 00 07 04 85 1f af 73 26 81")
        output = self.run_command(ACTION="READ", PORT="1", TIMEOUT="2")
        self.assertIn("UID 04:85:1F:AF:73:26:81 | ATQA 0044 | SAK 00",
                      output[0])
        self.assertEqual(port.writes[-2:],
                         [module.make_frame(b"\x52\x01"),
                          module.make_frame(b"\x32\x01\x00")])

    def test_receive_gain_survives_passive_activation_profile_load(self):
        self.run_command(ACTION="GAIN", PORT="1", RX_GAIN="48")
        self.run_command(ACTION="READ", PORT="1", TIMEOUT="0.1")
        self.assertEqual(self.ports[0].rx_gain_register & 0x70, 0x70)

    def test_gain_updates_scan_profile_and_current_register(self):
        self.run_command(ACTION="GAIN", PORT="1", RX_GAIN="48")
        port = self.ports[0]
        profile = module.make_frame(bytes.fromhex(
            "32 0a 79 f4 3f 11 4d 85 61 6f 26 62 87"))
        register = module.make_frame(b"\x08\x63\x16\x79")
        self.assertEqual(port.writes[-3:],
                         [profile, register, module.make_frame(b"\x06\x63\x16")])
        self.assertEqual(port.rx_gain_profile, 0x79)
        self.assertEqual(port.rx_gain_register, 0x79)

    def test_gain_query_reads_hardware_without_reconfiguring_it(self):
        self.run_command(ACTION="INIT", PORT="1")
        self.ports[0].rx_gain_register = 0x59
        before = len(self.ports[0].writes)
        output = self.run_command(ACTION="GAIN", PORT="1")
        self.assertEqual(self.ports[0].writes[before:],
                         [module.make_frame(b"\x06\x63\x16")])
        self.assertIn("CIU_RFCfg=0x59", output[0])
        self.assertIn("actual_rx_gain=38 dB", output[0])
        self.assertIn("selected_rx_gain=23", output[0])
        self.assertEqual(self.plugin.readers[0].rx_gain, 23)

    def test_gain_query_does_not_initialize_or_change_an_unready_reader(self):
        with self.assertLogs(module.LOG, level="WARNING"):
            output = self.run_command(ACTION="GAIN", PORT="1")
        self.assertIn("run ACTION=INIT first", output[0])
        self.assertFalse(self.ports[0].writes)

    def test_configured_gain_replaces_old_profile_before_scan(self):
        # Model a profile already retained from an earlier firmware/plugin
        # run: restarting Klipper does not power-cycle the PN532.
        self.ports[0].rx_gain_profile = 0x59
        self.run_command(ACTION="GAIN", PORT="1", RX_GAIN="48")
        self.assertIn("actual_rx_gain=48 dB",
                      self.run_command(ACTION="GAIN", PORT="1")[0])
        self.run_command(ACTION="READ", PORT="1", TIMEOUT="0.1")
        output = self.run_command(ACTION="GAIN", PORT="1")
        self.assertIn("CIU_RFCfg=0x79", output[0])
        self.assertIn("actual_rx_gain=48 dB", output[0])
        self.assertIn("selected_rx_gain=48", output[0])

    def test_gain_query_failure_marks_reader_unready(self):
        self.run_command(ACTION="INIT", PORT="1")
        self.ports[0].fail_opcode = 0x06
        with self.assertLogs(module.LOG, level="WARNING"):
            output = self.run_command(ACTION="GAIN", PORT="1")
        self.assertIn("ReadRegister(rx_gain)", output[0])
        self.assertFalse(self.plugin.readers[0].initialized)
        self.assertEqual(self.plugin.readers[0].rx_gain, 23)

    def test_gain_and_read_use_native_klipper_gcode_parameters(self):
        dispatch = gcode.GCodeDispatch(self.config.printer)
        self.config.printer.gcode = dispatch
        plugin = module.load_config(self.config)
        output = []
        dispatch.register_output_handler(output.append)
        dispatch._handle_ready()
        dispatch.run_script_from_command(
            "NFC_UART_TEST ACTION=GAIN PORT=1 RX_GAIN=48")
        dispatch.run_script_from_command(
            "NFC_UART_TEST ACTION=READ PORT=1 TIMEOUT=0.1")
        dispatch.run_script_from_command("NFC_UART_TEST ACTION=GAIN PORT=1")
        dispatch.run_script_from_command(
            "NFC_UART_TEST ACTION=STATUS PORT=1")
        self.assertEqual(plugin.readers[0].rx_gain, 48)
        self.assertTrue(any("actual_rx_gain=48 dB | selected_rx_gain=48" in line
                            for line in output))
        self.assertTrue(any("rx_gain=48 | last=CIU_RFCfg=0x79" in line
                            for line in output))

    def test_failed_gain_write_invalidates_readiness_without_saving_gain(self):
        self.run_command(ACTION="INIT", PORT="1")
        self.ports[0].fail_opcode = 0x08
        with self.assertLogs(module.LOG, level="WARNING"):
            output = self.run_command(ACTION="GAIN", PORT="1", RX_GAIN="48")
        self.assertIn("WriteRegister(rx_gain)", output[0])
        self.assertFalse(self.plugin.readers[0].initialized)
        self.assertEqual(self.plugin.readers[0].rx_gain, 23)

    def test_failed_profile_update_keeps_previous_selection(self):
        self.run_command(ACTION="INIT", PORT="1")
        port = self.ports[0]
        before = len(port.writes)
        port.fail_config = 0x0a
        with self.assertLogs(module.LOG, level="WARNING"):
            output = self.run_command(ACTION="GAIN", PORT="1", RX_GAIN="48")
        self.assertIn("RFConfiguration(rx_gain)", output[0])
        self.assertEqual(len(port.writes), before + 1)
        self.assertFalse(self.plugin.readers[0].initialized)
        self.assertEqual(self.plugin.readers[0].rx_gain, 23)
        self.assertEqual(port.rx_gain_profile, 0x39)
        self.assertEqual(port.rx_gain_register, 0x39)

    def test_gain_readback_mismatch_is_not_reported_as_success(self):
        self.run_command(ACTION="INIT", PORT="1")
        port = self.ports[0]
        port.ignore_gain_write = True
        with self.assertLogs(module.LOG, level="WARNING"):
            output = self.run_command(ACTION="GAIN", PORT="1", RX_GAIN="48")
        self.assertIn("verification failed", output[0])
        self.assertFalse(self.plugin.readers[0].initialized)
        self.assertEqual(self.plugin.readers[0].rx_gain, 23)
        port.ignore_gain_write = False
        self.run_command(ACTION="READ", PORT="1", TIMEOUT="0.1")
        self.assertTrue(self.plugin.readers[0].initialized)
        self.assertEqual(port.rx_gain_profile, 0x39)
        self.assertEqual(port.rx_gain_register, 0x39)

    def test_loop_auto_init_synchronizes_old_profile_once(self):
        port = self.ports[0]
        port.rx_gain_profile = port.rx_gain_register = 0x59
        self.run_command(ACTION="READ", PORT="1", LOOP="1", TIMEOUT="0.1")
        reactor = self.config.printer.reactor
        profile = module.make_frame(bytes.fromhex(
            "32 0a 39 f4 3f 11 4d 85 61 6f 26 62 87"))
        for _ in range(3):
            reactor.run_next_timer()
            self.assertTrue(self.plugin.readers[0].initialized)
            self.assertEqual(port.rx_gain_register, 0x39)
            self.assertEqual(port.rx_gain_profile, 0x39)
        self.assertEqual(port.writes.count(profile), 1)

    def test_zero_gain_keeps_current_hardware_setting(self):
        self.run_command(ACTION="GAIN", PORT="1", RX_GAIN="43")
        self.run_command(ACTION="READ", PORT="1")
        before = len(self.ports[0].writes)
        output = self.run_command(ACTION="GAIN", PORT="1", RX_GAIN="0")
        self.assertIn("unchanged", output[0])
        self.assertEqual(len(self.ports[0].writes), before)
        self.assertEqual(self.ports[0].rx_gain_profile, 0x69)
        self.assertEqual(self.ports[0].rx_gain_register, 0x69)
        self.assertEqual(self.plugin.readers[0].rx_gain, 0)

    def test_invalid_gain_or_timeout_is_rejected_before_io(self):
        for params in ({"ACTION": "GAIN", "RX_GAIN": "25"},
                       {"ACTION": "READ", "TIMEOUT": "0"},
                       {"ACTION": "READ", "TIMEOUT": "11"},
                       {"ACTION": "READ", "TIMEOUT": "nan"},
                       {"ACTION": "READ", "TIMEOUT": "inf"}):
            with self.assertRaises(ValueError):
                self.run_command(**params)
        self.assertTrue(all(not port.writes for port in self.ports))
        config = FakeConfig()
        config.file.set("pn532_uart_test", "rx_gain", "25")
        with self.assertRaises(ValueError):
            module.load_config(config)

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
