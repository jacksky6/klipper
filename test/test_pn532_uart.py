# Tests for the PN532 UART bridge host transport.
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import contextlib
import unittest
from unittest.mock import Mock

from klippy.extras import pn532_uart
from klippy import gcode


class TestPn532Uart(unittest.TestCase):
    def setUp(self):
        config = Mock()
        config.get_name.return_value = "pn532_uart lane0"
        config.get.return_value = "rfid"
        config.getint.return_value = 0
        printer = config.get_printer()
        printer.lookup_objects.return_value = []
        self.mcu = printer.lookup_object.return_value
        self.mcu.is_fileoutput.return_value = False
        self.mcu.create_oid.return_value = 3
        self.mcu.get_constants.return_value = {
            "PN532_UART_BRIDGE_VERSION": 1,
            "PN532_UART_BRIDGE_FRAGMENT": 46,
        }
        self.reactor = printer.get_reactor()
        self.reactor.monotonic.return_value = 10.
        self.reactor.mutex.return_value = contextlib.nullcontext()
        self.port = pn532_uart.load_config_prefix(config)
        self.port._build_config()
        self.cmd = self.mcu.lookup_command.return_value
        self.completion = self.reactor.completion.return_value
        self.completion.wait.return_value = {'status': 0, 'data': b''}

    def test_config_and_response_registration(self):
        self.mcu.add_config_cmd.assert_called_once_with(
            "config_pn532_uart oid=3 channel=0")
        self.mcu.register_serial_response.assert_called_once_with(
            self.port._handle_result, pn532_uart.RESULT, 3)

    def test_legacy_klipper_and_kalico_register_response_by_message_name(self):
        self.mcu.reset_mock()
        del self.mcu.register_serial_response
        self.port._build_config()
        self.mcu.register_response.assert_called_once_with(
            self.port._handle_result, 'pn532_uart_result', 3)
        self.mcu.add_config_cmd.assert_called_once_with(
            'config_pn532_uart oid=3 channel=0')

    def test_modern_response_api_takes_precedence_when_both_exist(self):
        self.mcu.register_response.assert_not_called()
        self.mcu.register_serial_response.assert_called_once()

    def test_legacy_response_completes_request_with_sequence_filtering(self):
        self.mcu.reset_mock()
        del self.mcu.register_serial_response
        self.port._build_config()
        callback = self.mcu.register_response.call_args.args[0]
        self.port._sequence = 300

        def send(values):
            callback({'sequence': values[1] - 1, 'status': 0, 'data': b'old'})
            self.reactor.async_complete.assert_not_called()
            callback({'sequence': values[1], 'status': 0, 'data': b'new'})

        self.cmd.send.side_effect = send
        self.completion.wait.return_value = {
            'sequence': 301, 'status': 0, 'data': b'new'}
        self.assertEqual(self.port.read(), b'new')
        self.reactor.async_complete.assert_called_once_with(
            self.completion,
            {'sequence': 301, 'status': 0, 'data': b'new'})

    def test_legacy_api_keeps_firmware_protocol_validation(self):
        self.mcu.reset_mock()
        del self.mcu.register_serial_response
        self.mcu.get_constants.return_value['PN532_UART_BRIDGE_VERSION'] = 2
        self.port._config_error = ValueError
        with self.assertRaisesRegex(ValueError, 'requires PN532 UART bridge'):
            self.port._build_config()
        self.mcu.register_response.assert_not_called()

    def test_loopback_runs_through_klipper_gcode_parser(self):
        printer = Mock()
        printer.get_start_args.return_value = {}
        dispatch = gcode.GCodeDispatch(printer)
        registration = self.mcu.register_mux_command.call_args
        name = registration.args[0]
        dispatch.register_mux_command(*registration.args, **registration.kwargs)
        output = []
        dispatch.register_output_handler(output.append)
        dispatch._handle_ready()
        self.completion.wait.side_effect = [
            {'status': 0, 'data': b''},
            {'status': 0, 'data': b''},
            {'status': 0, 'data': b'\x00'},
        ]
        dispatch.run_script_from_command(name + " PORT=lane0 COUNT=1")
        self.assertTrue(any("loopback passed" in line for line in output))

    def test_write_fragments(self):
        data = bytes(range(93))
        self.port._sequence = 100
        self.port.write(data)
        requests = [call.args[0] for call in self.cmd.send.call_args_list]
        self.assertEqual(requests, [
            [3, 101, pn532_uart.WRITE, data[:46]],
            [3, 102, pn532_uart.WRITE, data[46:92]],
            [3, 103, pn532_uart.WRITE, data[92:]],
        ])

    def test_timeout_has_no_retry(self):
        self.completion.wait.return_value = None
        with self.assertRaisesRegex(pn532_uart.Pn532UartError,
                                    "channel 0 write: MCU response timed out"):
            self.port.write(b'\x55')
        self.cmd.send.assert_called_once()
        self.completion.wait.assert_called_once_with(10.250)
        self.assertIsNone(self.port._pending)

    def test_old_reply_cannot_complete_current_request(self):
        self.port._sequence = 200

        def send(values):
            self.port._handle_result({'sequence': values[1] - 1})
            self.reactor.async_complete.assert_not_called()
            self.port._handle_result({'sequence': values[1]})

        self.cmd.send.side_effect = send
        self.port.read()
        self.reactor.async_complete.assert_called_once_with(
            self.completion, {'sequence': 201})

    def test_uart_status_is_recoverable(self):
        self.completion.wait.return_value = {'status': 5, 'data': b''}
        with self.assertRaisesRegex(
                pn532_uart.Pn532UartError,
                "RX buffer overflow, UART framing error"):
            self.port.read()
        self.completion.wait.return_value = {'status': 0, 'data': b'\x00'}
        self.assertEqual(self.port.read(), b'\x00')

    def test_loopback_checks_byte_order_across_fragments(self):
        gcmd = Mock()
        gcmd.get_int.return_value = 47
        data = bytes(range(47))
        self.completion.wait.side_effect = [
            {'status': 0, 'data': b''},  # Clear RX
            {'status': 0, 'data': b''},  # First write
            {'status': 0, 'data': b''},  # Second write
            {'status': 0, 'data': data[:46]},
            {'status': 0, 'data': data[46:]},
        ]
        self.port.cmd_NFC_UART_LOOPBACK(gcmd)
        gcmd.respond_info.assert_called_once_with(
            "[pn532_uart lane0] UART loopback passed (47 bytes)")


if __name__ == '__main__':
    unittest.main()
