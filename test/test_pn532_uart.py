# Tests for the PN532 UART bridge host transport.
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import contextlib
import unittest
from unittest.mock import Mock, call

from klippy.extras import pn532_uart
from klippy import gcode


class TestPn532Uart(unittest.TestCase):
    def setUp(self):
        config = Mock()
        config.get_name.return_value = 'pn532_uart lane0'
        config.get.return_value = 'rfid'
        config.getint.return_value = 0
        self.printer = config.get_printer()
        self.printer.lookup_objects.return_value = []
        self.mcu = self.printer.lookup_object.return_value
        self.mcu.is_fileoutput.return_value = False
        self.mcu.create_oid.return_value = 3
        self.mcu.get_constants.return_value = {
            'PN532_UART_BRIDGE_VERSION': 1,
            'PN532_UART_BRIDGE_RX_PUSH': 1,
            'PN532_UART_BRIDGE_FRAGMENT': 40,
        }
        self.reactor = self.printer.get_reactor()
        self.reactor.monotonic.return_value = 10.
        self.reactor.mutex.return_value = contextlib.nullcontext()
        self.port = pn532_uart.load_config_prefix(config)
        self.port._build_config()
        self.cmd = self.mcu.lookup_command.return_value
        self.completion = self.reactor.completion.return_value
        self.completion.wait.return_value = {'status': 0, 'data': b''}

    def push(self, data=b'', port=None, epoch=None, sequence=None, status=0):
        port = self.port if port is None else port
        port._handle_rx({
            'epoch': port._rx_epoch if epoch is None else epoch,
            'sequence': port._rx_sequence if sequence is None else sequence,
            'status': status, 'data': data})

    def synchronize(self):
        self.port.clear_rx()
        self.cmd.reset_mock()
        self.completion.reset_mock()

    def test_config_and_both_response_registrations(self):
        self.mcu.add_config_cmd.assert_called_once_with(
            'config_pn532_uart oid=3 channel=0')
        self.assertEqual(self.mcu.register_serial_response.call_args_list, [
            call(self.port._handle_result, pn532_uart.RESULT, 3),
            call(self.port._handle_rx, pn532_uart.RX_DATA, 3)])

    def test_legacy_klipper_and_kalico_register_both_message_names(self):
        self.mcu.reset_mock()
        del self.mcu.register_serial_response
        self.port._build_config()
        self.assertEqual(self.mcu.register_response.call_args_list, [
            call(self.port._handle_result, 'pn532_uart_result', 3),
            call(self.port._handle_rx, 'pn532_uart_rx', 3)])

    def test_modern_response_api_takes_precedence(self):
        self.mcu.register_response.assert_not_called()
        self.assertEqual(self.mcu.register_serial_response.call_count, 2)

    def test_legacy_confirmation_still_filters_late_request_sequences(self):
        self.mcu.reset_mock()
        del self.mcu.register_serial_response
        self.port._build_config()
        callback = self.mcu.register_response.call_args_list[0].args[0]
        self.port._sequence = 300

        def send(values):
            callback({'sequence': values[1] - 1, 'status': 0, 'data': b''})
            self.reactor.async_complete.assert_not_called()
            callback({'sequence': values[1], 'status': 0, 'data': b''})

        self.cmd.send.side_effect = send
        self.port.write(b'x')
        self.reactor.async_complete.assert_called_once_with(
            self.completion, {'sequence': 301, 'status': 0, 'data': b''})

    def test_capability_rejects_old_firmware_without_changing_version(self):
        constants = self.mcu.get_constants.return_value
        self.port._config_error = ValueError
        for key, value in (('PN532_UART_BRIDGE_VERSION', 99),
                           ('PN532_UART_BRIDGE_RX_PUSH', None),
                           ('PN532_UART_BRIDGE_FRAGMENT', 46)):
            with self.subTest(key=key):
                previous = constants[key]
                constants[key] = value
                with self.assertRaisesRegex(ValueError, 'RX push support'):
                    self.port._build_config()
                constants[key] = previous
        self.assertEqual(pn532_uart.BRIDGE_VERSION, 1)

    def test_write_fragments(self):
        data = bytes(range(93))
        self.port._sequence = 100
        self.port.write(data)
        requests = [entry.args[0] for entry in self.cmd.send.call_args_list]
        self.assertEqual(requests, [
            [3, 101, pn532_uart.WRITE, data[:40]],
            [3, 102, pn532_uart.WRITE, data[40:80]],
            [3, 103, pn532_uart.WRITE, data[80:]]])

    def test_timeout_has_no_retry(self):
        self.completion.wait.return_value = None
        with self.assertRaisesRegex(pn532_uart.Pn532UartError,
                                    'channel 0 write: MCU response timed out'):
            self.port.write(b'\x55')
        self.cmd.send.assert_called_once()
        self.completion.wait.assert_called_once_with(10.250)
        self.assertIsNone(self.port._pending)

    def test_write_status_is_reported(self):
        self.completion.wait.return_value = {'status': 32, 'data': b''}
        with self.assertRaisesRegex(pn532_uart.Pn532UartError, 'TX buffer full'):
            self.port.write(b'x')

    def test_read_empty_or_partial_cache_never_sends_or_waits(self):
        self.synchronize()
        self.assertEqual(self.port.read(), b'')
        self.push(b'abc')
        self.push(b'def')
        self.assertEqual(self.port.read(2), b'ab')
        self.assertEqual(self.port.read(0), b'')
        self.assertEqual(self.port.read(), b'cdef')
        self.assertEqual(self.port.read(), b'')
        self.cmd.send.assert_not_called()
        self.completion.wait.assert_not_called()
        with self.assertRaises(ValueError):
            self.port.read(-1)

    def test_uninitialized_rx_requires_a_clear_barrier(self):
        self.push(b'noise', epoch=0, sequence=0)
        self.assertEqual(len(self.port._rx_buffer), 0)
        with self.assertRaisesRegex(pn532_uart.Pn532UartError, 'clear RX first'):
            self.port.read()

    def test_old_generation_is_ignored_after_clear(self):
        self.synchronize()
        old_epoch = self.port._rx_epoch
        self.push(b'old buffered')
        self.port.clear_rx()
        self.push(b'old in flight', epoch=old_epoch, sequence=1)
        self.push(b'new')
        self.assertEqual(self.port.read(), b'new')

    def test_new_reports_before_clear_confirmation_are_retained(self):
        self.synchronize()
        old_epoch = self.port._rx_epoch

        def send(values):
            self.push(b'late', epoch=old_epoch, sequence=7)
            self.push(b'new', epoch=values[1], sequence=0)

        self.cmd.send.side_effect = send
        self.port.clear_rx()
        self.assertEqual(self.port.read(), b'new')

    def test_failed_clear_disables_rx_until_another_successful_clear(self):
        self.synchronize()
        self.completion.wait.return_value = None
        with self.assertRaises(pn532_uart.Pn532UartError):
            self.port.clear_rx()
        self.assertIsNone(self.port._rx_epoch)
        self.push(b'unconfirmed', epoch=self.port._sequence, sequence=0)
        with self.assertRaisesRegex(pn532_uart.Pn532UartError, 'not synchronized'):
            self.port.read()
        self.completion.wait.return_value = {'status': 0, 'data': b''}
        self.port.clear_rx()
        self.push(b'recovered')
        self.assertEqual(self.port.read(), b'recovered')

    def test_uart_error_remains_latched_until_clear(self):
        self.synchronize()
        self.push(b'bad', status=5)
        for _ in range(2):
            with self.assertRaisesRegex(
                    pn532_uart.Pn532UartError,
                    'RX buffer overflow, UART framing error'):
                self.port.read()
        self.push(b'ignored')
        self.assertEqual(len(self.port._rx_buffer), 0)
        self.port.clear_rx()
        self.push(b'ok')
        self.assertEqual(self.port.read(), b'ok')

    def test_dropped_duplicate_and_reordered_reports_fail_closed(self):
        for sequence in (0, 2, 0xffffffff):
            with self.subTest(sequence=sequence):
                self.port.clear_rx()
                self.push(b'first', sequence=0)
                self.push(b'wrong', sequence=sequence)
                with self.assertRaisesRegex(pn532_uart.Pn532UartError,
                                            'RX report sequence mismatch'):
                    self.port.read()
                self.assertEqual(len(self.port._rx_buffer), 0)

    def test_report_and_clear_sequence_wraparound(self):
        self.port._sequence = 0xffffffff
        self.port.clear_rx()
        self.assertEqual(self.port._rx_epoch, 0)
        self.port._rx_sequence = 0xffffffff
        self.push(b'a', sequence=0xffffffff)
        self.push(b'b', sequence=0)
        self.assertEqual(self.port.read(), b'ab')

    def test_oversized_report_is_rejected(self):
        self.synchronize()
        self.push(bytes(41))
        with self.assertRaisesRegex(pn532_uart.Pn532UartError, 'fragment limit'):
            self.port.read()

    def test_host_buffer_is_bounded_and_overflow_requires_clear(self):
        self.synchronize()
        remaining = pn532_uart.RX_BUFFER_SIZE
        while remaining:
            count = min(40, remaining)
            self.push(bytes(count))
            remaining -= count
        self.assertEqual(len(self.port._rx_buffer), pn532_uart.RX_BUFFER_SIZE)
        self.push(b'x')
        with self.assertRaisesRegex(pn532_uart.Pn532UartError,
                                    'host RX buffer overflow'):
            self.port.read()
        self.assertEqual(len(self.port._rx_buffer), 0)
        self.port.clear_rx()
        self.push(b'ok')
        self.assertEqual(self.port.read(), b'ok')

    def test_different_ports_and_mcus_have_independent_buffers(self):
        self.synchronize()
        ports = [self.port]
        for i, channel in enumerate((1, 0)):
            config = Mock()
            config.get_name.return_value = 'pn532_uart other%d' % i
            config.get.return_value = 'rfid%d' % i
            config.getint.return_value = channel
            printer = config.get_printer()
            printer.lookup_objects.return_value = []
            printer.get_reactor.return_value = self.reactor
            mcu = self.mcu if channel == 1 else Mock()
            printer.lookup_object.return_value = mcu
            mcu.is_fileoutput.return_value = False
            mcu.get_constants.return_value = self.mcu.get_constants.return_value
            mcu.create_oid.return_value = 4 + i
            mcu.lookup_command.return_value = self.cmd
            port = pn532_uart.load_config_prefix(config)
            port._build_config()
            port.clear_rx()
            ports.append(port)
        for i, port in enumerate(ports):
            self.push(bytes([i]), port=port)
        ports[1].clear_rx()
        self.assertEqual([port.read() for port in ports], [b'\x00', b'', b'\x02'])

    def test_duplicate_endpoint_is_rejected_at_configuration(self):
        config = Mock()
        config.get_name.return_value = 'pn532_uart duplicate'
        config.get.return_value = 'rfid'
        config.getint.return_value = 0
        config.error = ValueError
        config.get_printer.return_value = self.printer
        self.printer.lookup_objects.return_value = [
            ('pn532_uart lane0', self.port)]
        with self.assertRaisesRegex(ValueError, 'same UART channel'):
            pn532_uart.load_config_prefix(config)

    def test_shutdown_discards_rx_and_releases_a_pending_request(self):
        self.synchronize()
        self.push(b'buffered')
        self.port._pending = (8, self.completion)
        epoch = self.port._rx_epoch
        self.port._shutdown()
        self.reactor.async_complete.assert_called_once_with(self.completion, None)
        self.push(b'late', epoch=epoch, sequence=1)
        self.assertEqual(len(self.port._rx_buffer), 0)
        with self.assertRaisesRegex(pn532_uart.Pn532UartError, 'unavailable'):
            self.port.read()
        with self.assertRaisesRegex(pn532_uart.Pn532UartError, 'unavailable'):
            self.port.write(b'x')

    def test_disconnect_during_request_finishes_without_waiting_for_timeout(self):
        self.cmd.send.side_effect = lambda values: self.port._shutdown()
        self.completion.wait.return_value = None
        with self.assertRaisesRegex(pn532_uart.Pn532UartError, 'unavailable'):
            self.port.write(b'x')
        self.reactor.async_complete.assert_called_once_with(self.completion, None)

    def test_cached_status_has_no_io(self):
        self.synchronize()
        self.push(b'abc')
        status = self.port.get_status(0.)
        self.assertEqual(status['rx_buffered'], 3)
        self.assertEqual(status['rx_bytes'], 3)
        self.assertEqual(status['rx_reports'], 1)
        self.assertTrue(status['rx_synchronized'])
        self.cmd.send.assert_not_called()

    def loopback_echo(self, values):
        if values[2] == pn532_uart.WRITE:
            self.push(values[3])

    def test_loopback_runs_through_native_gcode_parser_with_push_rx(self):
        printer = Mock()
        printer.get_start_args.return_value = {}
        dispatch = gcode.GCodeDispatch(printer)
        registration = self.printer.lookup_object().register_mux_command.call_args
        dispatch.register_mux_command(*registration.args, **registration.kwargs)
        output = []
        dispatch.register_output_handler(output.append)
        dispatch._handle_ready()
        self.cmd.send.side_effect = self.loopback_echo
        dispatch.run_script_from_command('NFC_UART_LOOPBACK PORT=lane0 COUNT=1')
        self.assertTrue(any('loopback passed' in line for line in output))

    def test_loopback_preserves_byte_order_across_push_fragments(self):
        gcmd = Mock()
        gcmd.get_int.return_value = 47
        self.cmd.send.side_effect = self.loopback_echo
        self.port.cmd_NFC_UART_LOOPBACK(gcmd)
        gcmd.respond_info.assert_called_once_with(
            '[pn532_uart lane0] UART loopback passed (47 bytes)')
        operations = [entry.args[0][2] for entry in self.cmd.send.call_args_list]
        self.assertEqual(operations, [pn532_uart.CLEAR_RX,
                                      pn532_uart.WRITE, pn532_uart.WRITE])

    def test_real_reader_reads_uid_and_full_raw_json_without_rx_queries(self):
        from test_pn532_uart_test import FakeTransport
        from klippy.extras.pn532_uart_test import Reader
        chip = FakeTransport()
        chip.tag = True
        chip.target_data = bytes.fromhex('01 01 00 44 00 07 04 85 1f af 73 26 81')
        chip.memory[16:20] = b'\x5b\xf5\x92\x64'
        content = b'{"spool_id":"123","material":"PLA"}'
        chip.memory[220:220 + len(content)] = content

        def send(values):
            if values[2] == pn532_uart.CLEAR_RX:
                chip.clear_rx()
            elif values[2] == pn532_uart.WRITE:
                chip.write(values[3])
                while chip.buffer:
                    self.push(chip.read())
            else:
                self.fail('Diagnostic reader issued an MCU RX query')

        self.cmd.send.side_effect = send
        reader = Reader(self.port, self.reactor, 'lane0')
        result = reader.scan(read_data=True)
        data = reader.last_data
        self.assertIn('UID 04:85:1F:AF:73:26:81', result)
        self.assertEqual(data['format'], 'raw_json')
        self.assertEqual(len(bytes.fromhex(data['raw_hex'])), 496)
        self.assertIn('123', str(data['spool_ids']))
        self.assertEqual(chip.rx_gain_profile, 0x39)
        self.assertEqual(chip.rx_gain_register, 0x39)
        self.assertFalse(chip.target_selected)

    def test_largest_rx_report_fits_one_klipper_message(self):
        from klippy import msgproto
        message = msgproto.MessageFormat([0xff, 0x7f], pn532_uart.RX_DATA)
        encoded = message.encode([255, 0xffffffff, 0xffffffff, 255,
                                  bytes(pn532_uart.MAX_FRAGMENT)])
        self.assertLessEqual(len(encoded) + msgproto.MESSAGE_MIN,
                             msgproto.MESSAGE_MAX)


if __name__ == '__main__':
    unittest.main()
