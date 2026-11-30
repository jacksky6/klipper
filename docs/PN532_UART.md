# PN532 UART bridge diagnostics

This branch adds four hardware UART channels on the STM32G0B1 bridge
board. The MCU transports bytes; the host diagnostic module implements
PN532 HSU commands. It does not move motors or integrate with Happy Hare.

## Files and installation

The diagnostic plugin is now tracked in this repository so a branch update
can deliver the same source that was tested:

* `klippy/extras/pn532_uart.py`: host transport and `NFC_UART_LOOPBACK`.
* `klippy/extras/pn532_uart_test.py`: `NFC_UART_TEST` and PN532 frame handling.
* `config/sample-pn532-uart-test.cfg`: example MCU and four-port configuration.
* `test/test_pn532_uart.py`: host transport tests.
* `test/test_pn532_uart_test.py`: diagnostic plugin regression tests.

On printer 140, the build checkout and running Klipper checkout are
different. After updating the build checkout, copy both modules:

```sh
cd ~/pn532-uart-klipper/klipper
git pull --ff-only
cp klippy/extras/pn532_uart.py ~/klipper/klippy/extras/pn532_uart.py
cp klippy/extras/pn532_uart_test.py ~/klipper/klippy/extras/pn532_uart_test.py
```

For a first installation, adapt the sample configuration with the board's
CAN UUID and include it from `printer.cfg`. When upgrading, retain the
existing configuration and UUID. The commands and configuration names
have not changed.

Klipper loads the copied Python modules on its next restart. Copying files
does not update an already running process.

The 2026-11-30 initialization fix changes only the diagnostic Python module.
It does not change MCU code or bridge protocol version 1, and does not
require rebuilding or flashing MCU firmware.

## Commands

```text
NFC_UART_TEST ACTION=VERSION PORT=1
NFC_UART_TEST ACTION=INIT PORT=1
NFC_UART_TEST ACTION=READ PORT=1
NFC_UART_TEST ACTION=STATUS PORT=ALL
```

`PORT=1` selects the first name in the configured `ports` list. A comma
separated list or `ALL` selects multiple readers. There is no PN532 I/O
while loading the configuration. An unsuccessful operation reports a
warning, invalidates that reader's software readiness, and does not retry
the same operation automatically.

## 2026-11-30: initialization wake framing

The failure was reproduced on printer 140 using a CP2102 USB/TTL adapter,
115200 baud, 8N1, and a PN532 reporting firmware 1.6. This test bypassed
CAN and the custom MCU firmware. Power was not cycled by the test; the
rows below describe the state before and after SAM was sent in that run,
not a controlled cold-start comparison.

| Test | Result |
| --- | --- |
| Before SAM: separate wake, 20 ms wait, version query | 0/3 responses |
| Before SAM: contiguous wake and version query | 3/3 valid responses |
| Bare SAM after a successful version query | No response |
| Contiguous wake and SAM, parameters `01 00 00` | ACK and `D5 15` |
| After SAM: separate wake, 20 ms wait, version query | 3/3 valid responses |
| After SAM: bare version query | Valid response |

A successful version query alone did not make a subsequent bare SAM
command work. Consequently, both GetFirmwareVersion and SAMConfiguration
now include the wake prefix in the same transport write as their complete
command frame. The existing command order and SAM parameters are retained.

The wake prefix is `55 55` followed by fourteen zero bytes. The complete
writes are 25 bytes for GetFirmwareVersion and 28 bytes for SAMConfiguration.
Both fit within the existing 46-byte bridge request. The host therefore
does not split either prefix from its command, and the MCU enqueues each
request in one operation.

There is no RX clear or intentional delay between the prefix and command.
Ordinary commands after SAM retain their original framing. A reader is
marked initialized only after SAM, retry configuration, and field-off
configuration all complete successfully.

This fixes a reproduced initialization framing problem. It does not, by
itself, establish that the physical CAN-board UART path works. Validate
that path after reconnecting the PN532. A controlled cold power-up and
actual tag-read test remain separate hardware checks.

The fixed Reader class was also executed in an isolated Python process on
printer 140 through a USB/TTL transport adapter. Three complete initializations
and three subsequent version queries passed. A scan returned a valid no-tag
response and completed field-off cleanup. This exercised the actual fixed
frame parser and command code, without restarting the running Klipper.

## Regression tests

From the repository root:

```sh
python3 -m unittest discover -s test -p 'test_pn532_uart*.py' -v
```

The diagnostic fake reproduces the observed pre-SAM behavior by ignoring
unprefixed commands until SAM succeeds. The regression checks verify both
initialization writes, the single-request size limit, failure/recovery,
ordinary scan framing, and the existing multi-reader/error handling.
