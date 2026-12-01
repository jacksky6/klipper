# PN532 UART bridge diagnostics

This branch adds four hardware UART channels on the STM32G0B1 bridge
board. The MCU transports bytes; the host diagnostic module implements
PN532 HSU commands. The MCU connection can use CAN on PB8/PB9 or native
Klipper USB on PA11/PA12. It does not move motors or integrate with Happy Hare.

The 2026-12-01 receive update requires matching MCU firmware and
`pn532_uart.py`. Update both before restarting the diagnostic. The product
name and bridge version remain unchanged during this private testing stage;
compatibility is checked using `PN532_UART_BRIDGE_RX_PUSH=1` and the new
40-byte fragment limit. Older pull-only builds are rejected.

## Files and installation

The diagnostic plugin is now tracked in this repository so a branch update
can deliver the same source that was tested:

* `klippy/extras/pn532_uart.py`: host transport and `NFC_UART_LOOPBACK`.
* `klippy/extras/pn532_uart_test.py`: `NFC_UART_TEST` and PN532 frame handling.
* `klippy/extras/pn532_ndef.py`: Type 2 TLV and NDEF content decoding.
* `config/sample-pn532-uart-test.cfg`: example MCU and four-port configuration.
* `test/test_pn532_uart.py`: host transport tests.
* `test/test_pn532_uart_test.py`: diagnostic plugin regression tests.
* `test/test_pn532_ndef.py`: transport-independent content parser tests.
* `test/test_pn532_kconfig.py`: supported MCU transport selection tests.
* `test/test_pn532_uart_mapping.py`: connector mapping and UART IRQ tests.
* `test/test_pn532_uart_firmware.py`: pushed RX, scheduler and clear tests.
* `test/configs/stm32g0b1-pn532-uart-usb.config`: native USB compile profile.

On printer 140, the build checkout and running Klipper checkout are
different. After updating the build checkout, copy all three modules:

```sh
cd ~/pn532-uart-klipper/klipper
git pull --ff-only
cp klippy/extras/pn532_uart.py ~/klipper/klippy/extras/pn532_uart.py
cp klippy/extras/pn532_uart_test.py ~/klipper/klippy/extras/pn532_uart_test.py
cp klippy/extras/pn532_ndef.py ~/klipper/klippy/extras/pn532_ndef.py
```

For a first installation, adapt the sample configuration with the board's
CAN UUID or USB serial device and include it from `printer.cfg`. When
upgrading without changing transport, retain the existing configuration
and MCU address. The commands and configuration names have not changed.

Klipper loads the copied Python modules on its next restart. Copying files
does not update an already running process.

The 2026-11-30 initialization fix changes only the diagnostic Python module.
It does not change MCU code or bridge protocol version 1, and does not
require rebuilding or flashing MCU firmware.

## UART connector mapping

`uart_channel` is zero-based and follows physical connector order. The
STM32 peripheral number is internal to the firmware:

| Connector | `uart_channel` | Peripheral | MCU TX | MCU RX |
| --- | --- | --- | --- | --- |
| TX1/RX1 | 0 | USART1 | PB6 | PB7 |
| TX2/RX2 | 1 | USART3 | PB10 | PB11 |
| TX3/RX3 | 2 | USART2 | PA2 | PA3 |
| TX4/RX4 | 3 | USART4 | PA0 | PA1 |

The second and third channels were exchanged on 2026-11-30 to match PCB
routing. Both the pin table and interrupt dispatch use this mapping, for
CAN and USB builds. Applying it requires rebuilding and flashing the MCU;
updating Python files alone does not change the mapping. Protocol version 1
and the sample configuration's ordered channels `0, 1, 2, 3` are retained.
If an earlier test configuration manually swapped channels 1 and 2,
restore their normal order when flashing the new firmware.

## Pushed UART receive

The MCU receives bytes into its existing independent 512-byte UART rings
(511 usable bytes each). An RX interrupt only saves data and wakes a task.
The first data arms a 2 ms batching timer. Normal task context sends at most
one 40-byte fragment per timer event across all four ports, rotating ports
with pending data. Idle ports do not arm periodic timers or send empty
reports. Normal Klipper clock/status traffic is unaffected.

The new report is:

```text
pn532_uart_rx oid=%c epoch=%u sequence=%u status=%c data=%*s
```

Each configured endpoint has its own Python receive buffer, bounded to
4096 bytes. The MCU response callback updates it under a short thread lock;
it does not enqueue an unbounded stream of reactor callbacks. `read()`
consumes cached bytes immediately and returns empty when none are available.
It sends no MCU query and waits for no reply. PN532 command handling still
yields through the existing reader waits until complete ACK/response frames
are available. The public diagnostic commands and three-second loop default
are unchanged.

Writes and clears retain their bounded command confirmations. `clear_rx()`
discards the local cache and clears the MCU ring. The clear request sequence
becomes the new report `epoch`; old in-flight reports are ignored. New-epoch
reports arriving before the clear confirmation are retained. A failed clear
disables RX until another clear succeeds. This barrier separates MCU reports;
it does not cancel a PN532 command or remove bytes still on its UART wire.
The existing PN532 abort/quiet-time cleanup remains necessary.

Report sequence gaps, duplicates, UART faults, oversized fragments and host
buffer overflow latch a per-port error and discard incomplete buffered data.
The next read reports the error until explicitly cleared. Other ports retain
their own data and state. Shutdown/disconnect discards caches, ends pending
waits and disables RX; there is no automatic MCU hotplug recovery.

The old READ operation is no longer used and is rejected by this firmware.
The MCU's ordinary transmit path can drop reports under congestion; report
sequence checking detects a gap when a later report arrives, while missing
terminal data is detected by the reader's ACK/response timeout. This is not
an unlimited-throughput stream or an additional retransmission protocol.

Each `pn532_uart <name>` object exposes cached `rx_buffered`,
`rx_buffer_size`, `rx_reports`, `rx_bytes`, `rx_error` and
`rx_synchronized` status for inspection. Reading status performs no I/O.

## Native USB connection

Enable extra low-level options in `make menuconfig`, select STM32G0B1,
choose `USB (on PA11/PA12)`, and enable `PN532 four-port UART bridge`.
Keep the clock reference and bootloader offset matched to the actual board.
The USB connector must route its data pins to the MCU's native USB pins;
a power-only connector cannot provide this connection.

Changing a CAN application to USB requires rebuilding and flashing MCU
firmware. The existing Python modules, bridge protocol version 1, 40-byte
fragments, UART pin mapping and `NFC_UART_TEST` commands are unchanged.
Host transport goes through the standard Klipper MCU object, not a CAN
API inside the PN532 driver.

After flashing, find the application's actual device path with:

```sh
ls /dev/serial/by-id/
```

Use that path in place of **both** CAN options in `[mcu rfid]`:

```ini
[mcu rfid]
serial: /dev/serial/by-id/REPLACE_WITH_USB_DEVICE
```

Keep `uart_mcu: rfid`, channels 0..3 and the test reader list unchanged.
Restart Klipper after updating the MCU connection, then run the same
initialization and card-read tests for each of the four ports. This is a
single Klipper USB MCU with four internal reader channels.

`test/configs/stm32g0b1-pn532-uart-usb.config` is a **compile-test** profile
using the internal clock and no bootloader; it is not a ready-to-flash
configuration for a board with an installed bootloader. For compile checks,
copy it to a disposable config and build with `KCONFIG_CONFIG` and `OUT`
pointing to separate paths. Check that the resulting dictionary includes
`RESERVE_PINS_USB=PA11,PA12`, the eight PN532 UART pins, bridge version 1,
`PN532_UART_BRIDGE_RX_PUSH=1`, the 40-byte fragment constant, and the
`config_pn532_uart`, `pn532_uart_query`, `pn532_uart_result`, and
`pn532_uart_rx` messages.

The original CAN compile profile is retained. Regression tests check that
both supported transports enable the bridge and that UART host transports,
other CAN pin mappings and other MCUs cannot accidentally enable it.

## Firmware identity

Bridge builds report `RFID-UART-HUB V1.0-<git-commit>` as the MCU version
shown in Fluidd. `V1.0` identifies the board revision; the suffix is the
compiled source's Git commit, abbreviated to at least eight characters.
Tags do not replace the commit identifier. Modified tracked source appends
`-dirty`. Source archives use `klippy/.version` when present, or `?` when
the source revision is unknown. Compiler/binutils information remains
available separately in the MCU build metadata.

This identity is enabled by the bridge's `FIRMWARE_NAME` constant. Builds
without that constant retain Klipper's original version format. CAN UUIDs,
the standard `Application: Klipper` discovery response, and bridge protocol
version 1 remain unchanged. Updating the name on a physical board requires
flashing a newly built firmware image.

## Host compatibility

The bridge transport detects the MCU response-registration API, following
the approach in Cartographer3D's platform adapters (reviewed at commit
`7900fafb`). New Klipper uses `register_serial_response(callback, format,
oid)`; older Klipper and Kalico use `register_response(callback, name,
oid)`. Command confirmations pass results into the reactor with
`async_complete()` and retain request sequence filtering. RX callbacks
append bounded per-port data under a thread lock.

The plugin does not require matching host and firmware Git revisions.
It requires bridge protocol version 1, RX-push capability, 40-byte fragments,
the four bridge commands/responses, and compatible host APIs. Stock Klipper firmware on
the hub cannot supply those custom commands. A normal printer motherboard
can keep its existing Klipper/Kalico firmware while the hub runs the
dedicated image. No main Klipper/Kalico Python files need patching.

The response-registration paths cover current Klipper, Klipper v0.12.0 /
v0.13.0 and Kalico's legacy API. This is not a guarantee for every host
release, vendor fork or future protocol change. Kalico's optional
non-critical MCU disconnect/reconnect mode has not been implemented or
validated for this diagnostic; use a normal MCU configuration. Probe homing
and trigger-dispatch compatibility from Cartographer are not needed here.

Reference: [Cartographer3D platform adapters](https://github.com/Cartographer3D/cartographer3d-plugin/tree/7900fafb2b555273e718a6cce920b5269e84a0ae/src/cartographer/adapters).

The full PN532 suite now has 128 tests, including pushed RX isolation,
clear/report ordering, bounded buffers, UART errors, report sequence checks,
shutdown, full raw-JSON reads, native C scheduler tests, legacy response
registration, modern-API precedence, capability rejection and firmware identity.
The complete suite passed in an isolated snapshot on printer 140 with
Python 3.10.12 and native GCC 11.2. A separate check used its real Klipper
reactor with simulated MCU callbacks from worker threads, receiving data
before command confirmations and completing a 496-byte raw-JSON read.
CAN and USB images also compiled with ARM GCC 10.3.1. These checks do not
replace flashing and physical four-port stability tests.
Additional checks executed the actual `register_response()` methods from
Klipper v0.12.0, v0.13.0 and Kalico main against the plugin's registration
path. These are software compatibility checks; hardware tests on each host
remain necessary before advertising a fully tested release matrix.

## Commands

```text
NFC_UART_TEST ACTION=VERSION PORT=1
NFC_UART_TEST ACTION=INIT PORT=1
NFC_UART_TEST ACTION=READ PORT=1
NFC_UART_TEST ACTION=READ PORT=1 TIMEOUT=2
NFC_UART_TEST ACTION=DATA PORT=1 TIMEOUT=2
NFC_UART_TEST ACTION=GAIN PORT=1 RX_GAIN=48
NFC_UART_TEST ACTION=STATUS PORT=ALL
```

`PORT=1` selects the first name in the configured `ports` list. A comma
separated list or `ALL` selects multiple readers. There is no PN532 I/O
while loading the configuration. An unsuccessful operation reports a
warning, invalidates that reader's software readiness, and does not retry
the same operation automatically.

## Read and decode card contents

### Periodic reading

Use `LOOP=1` to start background reading and `LOOP=0` to stop it:

```text
NFC_UART_TEST ACTION=DATA PORT=1 LOOP=1
NFC_UART_TEST ACTION=READ PORT=2 LOOP=1 INTERVAL=5
NFC_UART_TEST ACTION=DATA PORT=1 LOOP=0
NFC_UART_TEST ACTION=DATA PORT=ALL LOOP=0
NFC_UART_TEST ACTION=STATUS PORT=ALL
```

Starting a loop requires an explicit `ACTION=DATA` (contents and decoding)
or `ACTION=READ` (UID only). Omitting `LOOP` preserves the one-shot commands.
`INTERVAL` defaults to **3 seconds**, measured from the end of each read,
including RF cleanup. It accepts finite values of at least 0.1 seconds.
`TIMEOUT` keeps its existing meaning as the card-search response window;
it does not set the loop interval.

The start command returns immediately and schedules the first read without
an extra interval delay. Each port has its own settings; starting again
updates those settings without adding a second loop. `PORT=ALL` or a list
enables several readers, serviced sequentially with RF off between scans.
Results, including repeated reads of a card left in place, appear in the
Fluidd terminal and log. No-tag responses and read errors leave the loop
enabled; a communication failure is retried at the next scheduled read,
with automatic initialization when needed.

Stopping affects the selected ports regardless of their loop action. A read
already in progress finishes its bounded operation and target/RF cleanup;
no later read is scheduled for that stopped loop. Status reports each port's
loop action and interval. Shutdown, disconnect, or restart clears all loops;
they do not start from configuration. Stop loops before UART loopback tests.

### Single read

`READ` remains a UID-only scan. `DATA` selects one tag and reads its NDEF
content before releasing that same target and turning RF off:

```text
NFC_UART_TEST ACTION=DATA PORT=1 TIMEOUT=2
NFC_UART_TEST ACTION=DATA PORT=1,3
NFC_UART_TEST ACTION=DATA PORT=ALL
```

This initial implementation supports unencrypted NTAG213/215/216-style
Type 2 NDEF tags (SAK `00`) in the first memory sector. It reads the
Capability Container (CC) on page 3, checks the mapping version and read
access, and bounds every subsequent read by the advertised data area
(at most 872 bytes). The NDEF TLV's declared length determines when to
stop; a payload containing `FE` is not mistaken for a Terminator TLV.
An overlapping final sixteen-byte READ avoids crossing the data-area end.

The decoder supports UTF-8 / UTF-16 NDEF Text records, `text/plain`, and
`application/json`. JSON is displayed with its original fields. A positive
integer `spool_id`, `spool`, or `filament` value in a JSON object, including
nested objects/lists, is displayed as `spool_id=... (display only)`.
Unknown record payloads are displayed as hex. This diagnostic does not
write to tags or dispatch Happy Hare / Spoolman commands. It does not
implement MIFARE Classic authentication, encrypted tags, sector selection,
chunked NDEF records, or proprietary binary filament formats.

`TIMEOUT` controls only the initial card-search response window, as for
`READ`. The subsequent content phase has a separate ten-second budget and
a bounded response timeout per block. Each page command is attempted once;
there is no hidden page retry or switching to another card mid-read.
Failed exchanges are aborted before target release and RF-off cleanup.

Malformed/truncated NDEF data and unsupported cards produce a warning
without treating an otherwise responsive PN532 as uninitialized. UART,
PN532 exchange, and cleanup errors invalidate readiness. Partial content
is never published as a completed card read. `last_data` is cleared before
each scan, initialization, and shutdown; a successful `DATA` exposes the
UID, CC, capacity, raw bytes, NDEF records and spool IDs through
`printer["pn532_uart_test"].ports.<name>.last_data` in object status.
Per-block data and the successful decoded result are recorded in
`klippy.log`; `debug: True` additionally records the complete UART frames.

Reference: the NTAG READ / InDataExchange sequence and nested spool-ID
lookup were compared with the user's standalone I2C `pn532.py`. That
module's I2C transport, blocking sleeps, automatic polling, permissive
byte decoding and automatic `MMU_GATE_MAP` dispatch are not reused here.
The content parser is separate from the UART transport, which remains
unchanged; no MCU rebuild or flash is required for this feature.

### Non-NDEF user data

Some existing cards have a binary prefix instead of a standard Type 2 TLV
sequence. For example, the user's card returned the same first block over
I2C and CAN/UART: `5B F5 92 64 FF FF FF FF 95 4B 68 FF 8E 38 D3 60`.
The original strict decoder stopped with `Unsupported Type 2 TLV 0x5B`.

`DATA` now handles an unknown TLV type by reading the **entire** CC-bounded
user area before interpreting its contents, retaining the existing time
budget and cleanup rules. `FE` and zero bytes in this raw area do not stop
the read. Complete raw bytes are logged and saved in `last_data.raw_hex`.
A failed block, even after readable JSON was found earlier, still rejects
the read; partial transport data is not published.

If exactly one complete UTF-8 JSON object is found, `format=raw_json`
identifies this compatibility path, `json_offset` gives its byte offset
relative to page 4, and the existing JSON/spool-ID display is reused.
Balanced objects respect quoted strings, escapes and nested arrays.
Incomplete outer objects are not repaired by accepting a nested object,
and multiple complete objects are not silently resolved to one choice.

If no unambiguous complete JSON object is available, `format=raw` reports
a successful raw read with a parsing warning and escaped text. Closed
fields containing positive whole-number spool IDs may be shown as
`candidate spool_id=123 (unverified raw field; display only)`. These are
diagnostic hints, stored in `candidate_spool_ids`, never the verified
`spool_ids` list. No tag write or Happy Hare command is issued.

This fallback is only for an unknown TLV layout. A recognized standard
NDEF TLV with an invalid length or malformed NDEF record remains an error;
it does not silently switch to scanning raw bytes for JSON.

The raw-layout regression uses the exact first block above and reproduces
the original `0x5B` warning before the fix. The PN532 suite now has 68 tests,
including raw-capacity reads, JSON tails, ambiguous objects, strict UTF-8,
unverified candidates and a failure in the last block. The full physical
card dump and layout still need a hardware `DATA` run after reloading the
updated host modules; the unit fixture's later bytes are synthetic.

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

Set the optional `rx_gain` in each `[pn532_uart <name>]` section to choose
that reader's gain independently. The default is **23 dB**, selected after
the board owner's close-contact card tests. This is a project default,
not a claim that 23 dB is best for every antenna or mounting position.

```ini
[pn532_uart port1]
uart_mcu: rfid
uart_channel: 0
# rx_gain: 23
```

Omitting the setting selects 23 dB. To choose a different gain, uncomment
the line and change its value. Supported values match Happy Hare's PN532
choices: `0, 18, 23, 33, 38, 43, 48`. The earlier global setting in
`[pn532_uart_test]` remains supported as a fallback for existing users:
an explicit per-reader setting takes priority, then the global setting,
then the 23 dB default. Explicit zero is respected at either level.

Every initialization, including the automatic initialization before a
first `READ` / `DATA` and after a communication failure, applies that
reader's selected gain. A nonzero selection updates the PN532 Type A
106 kbps analog profile through `RFConfiguration` item `0x0A`, synchronizes
the live CIU_RFCfg register at `0x6316`, and reads it back before reporting
success. Only the RxGain bits differ from the documented Type A defaults.
Profile, register-write or readback failures leave the reader uninitialized;
the next initialization reapplies its saved selection.

Passive activation reloads the analog profile, which now contains the
configured gain. Normal reads do not repeatedly rewrite the configuration.
A temporary `ACTION=GAIN RX_GAIN=...` updates both layers in the same way.
Starting a loop without manual initialization uses this same synchronization
before its first scan. Explicit zero continues to mean no gain write.

The earlier `ecf2caf2` comparison matched HH's direct-register write and
reproduced a scan overwriting the selected gain. That diagnostic experiment
is superseded by this fix; the existing configuration and dB choices remain
compatible with HH, while actual scan gain must follow the configured value.

`ACTION=GAIN RX_GAIN=48` changes only the selected reader(s) without editing
the configuration. The selected value is reapplied by a later `INIT` in the
same Klipper session. `STATUS` reports this software selection. Restarting
Klipper returns the selection to the per-reader/global configuration value,
or 23 dB when neither was specified.

After initialization, omit `RX_GAIN` to read the actual register without
changing it or automatically initializing the reader:

```text
NFC_UART_TEST ACTION=GAIN PORT=1
```

The response reports `CIU_RFCfg`, `actual_rx_gain` decoded from bits 6:4,
and `selected_rx_gain` retained by the software. Query before and after
`ACTION=READ` or `ACTION=DATA` to compare them. An uninitialized reader is
reported as an error; run `ACTION=INIT` explicitly before querying it.

Zero means **do not write the gain register**. It does not restore a previous
or power-on gain. For a comparison after setting 48 dB, explicitly select
the desired baseline, for example the documented Type A default `RX_GAIN=38`,
rather than assuming zero
will undo the register write. Receiver gain is not transmitter power.

The earlier profile-based reader passed 33 transport/diagnostic tests, including the
real seven-byte UID payload captured over USB. On printer 140, an isolated
run first showed that an idle register write to `0x78` became `0x59` after
scanning. That profile implementation was then verified after scans:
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
Both fit within the current 40-byte bridge request. The host therefore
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
python3 -m unittest discover -s test -p 'test_pn532*.py' -v
```

The UART mapping tests compile the actual STM32 driver with simulated
peripheral registers using a native `cc` or `gcc`. They check pin/alternate
function selection, each port's RX/TX through its registered interrupt
handler, and simultaneous USART3/4 reception. They are skipped
when no native C compiler is available; hardware reads remain a separate
validation after flashing.

The diagnostic fake reproduces the observed pre-SAM behavior by ignoring
unprefixed commands until SAM succeeds. The regression checks verify both
initialization writes, the single-request size limit, failure/recovery,
ordinary scan framing, and the existing multi-reader/error handling.
The fake also models the PN532's analog profile reload during passive
activation. The gain-retention regression is now a normal passing test;
three regressions failed on the direct-register implementation before the fix.

Gain tests cover profile/current-register synchronization, all dB encodings,
per-reader/global precedence including explicit zero, actual Klipper
option-access tracking, read-only register queries, replacing retained older
profiles, write/readback failures, loop auto-initialization without per-cycle
rewrites, and temporary selections being reapplied on initialization.

Periodic reading adds twelve cases, bringing the suite to **92 tests**.
They cover explicit read actions, the default three-second delay, per-port
intervals and selection, completion-based scheduling, repeated card reads,
stop/restart during suspended I/O, failure recovery, one-shot coexistence,
status, invalid input, shutdown/disconnect, and native G-code output.
Separate checks on printer 140 used its real Klipper reactor/greenlets
with simulated UART to verify stop during a scan and serialization with a
one-shot command. These checks do not constitute hardware loop testing.

The content-read addition brings the suite to 56 tests. New coverage
includes the native Klipper G-code parser, target lifetime across page
reads, extended NDEF lengths beyond 256 bytes, the NTAG216 capacity end,
strict text decoding, JSON/spool-ID parsing, partial failures, bounded
content time and abort-before-cleanup on an exchange timeout. These are
software regressions; actual content from the CAN-connected card still
needs the `DATA` hardware test after reloading the updated modules.
