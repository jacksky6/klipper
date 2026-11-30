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
NFC_UART_TEST ACTION=READ PORT=1 TIMEOUT=2
NFC_UART_TEST ACTION=GAIN PORT=1 RX_GAIN=48
NFC_UART_TEST ACTION=STATUS PORT=ALL
```

`PORT=1` selects the first name in the configured `ports` list. A comma
separated list or `ALL` selects multiple readers. There is no PN532 I/O
while loading the configuration. An unsuccessful operation reports a
warning, invalidates that reader's software readiness, and does not retry
the same operation automatically.

## Bounded reads and receiver gain

`READ` allows one second for the card response by default. `TIMEOUT` selects
a response window from 0.05 to 10 seconds per reader. The PN532 is configured
to keep passive activation running during this window, following the
standard HSU polling model, rather than ending after one activation attempt.
Each scan explicitly enables RF and allows 10 ms to settle. On a response
timeout after a valid ACK, the host sends the PN532 ACK/abort frame, drains
the response stream, and turns RF off before returning `no tag`.

An ACK timeout, UART error, malformed response, or failed cleanup still
reports a warning and invalidates readiness. A normal no-tag timeout does
not. Successful scans release the target and turn RF off. Waiting continues
to yield through the Klipper reactor; this is a bounded diagnostic command,
not a background polling service.

The optional `rx_gain` setting in `[pn532_uart_test]` applies to the listed
test readers at initialization. It uses exactly the Happy Hare PN532 dB
values: `0, 18, 23, 33, 38, 43, 48`. The default is zero. A nonzero selection
uses the same gain codes as HH's `rx_gain.py`. The value is installed through
the PN532 Type A 106 kbps analog profile (`RFConfiguration`, CfgItem `0x0A`).
Only the RxGain bits of the documented profile are changed; the remaining
analog values retain the defaults used by NXP and nfcpy.

A direct write to CIU_RFCfg at `0x6316` was verified to be overwritten when
passive activation reloads the protocol profile. The profile mechanism is
therefore required to keep the selection active during the actual scan.
Changing only the idle register does not provide that guarantee.

`ACTION=GAIN RX_GAIN=48` changes only the selected reader(s) without editing
the configuration. The selected value is reapplied by a later `INIT` in the
same Klipper session. `STATUS` reports this software selection. Restarting
Klipper returns the selection to the configuration value.

Zero means **do not write the gain register**. It does not restore a previous
or power-on gain. For a comparison after setting 48 dB, explicitly select
the desired baseline, for example the documented Type A default `RX_GAIN=38`,
rather than assuming zero
will undo the register write. Receiver gain is not transmitter power.

The updated reader passed 33 transport/diagnostic tests, including the
real seven-byte UID payload captured over USB. On printer 140, an isolated
run first showed that an idle register write to `0x78` became `0x59` after
scanning. The final profile implementation was then verified after scans:
48 dB read back as `0x79`, 33 dB as `0x49`, and 38 dB as `0x59`; one of these
scans returned the real seven-byte UID. Defaults were restored afterward.
Normal no-tag timeout cleanup also passed. Physical CAN-board tag reads remain a
separate validation after reconnecting the module.

A subsequent 40-second USB/TTL loop ran this same updated Reader without
actively changing receive gain. It completed 90 scans, with 76 valid reads
of UID `04:85:1F:AF:73:26:81`, ATQA `0044`, SAK `00`; other scans returned
normal no-tag timeouts. This establishes actual tag reads by the updated
protocol code. The card position was not controlled, so these counts are
not a measured detection rate or a comparison with the standard library.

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
The fake also models the PN532's analog profile reload during passive
activation, so an idle-only gain register write fails the regression.
