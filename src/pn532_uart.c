// Klipper MCU commands for the PN532 UART bridge
//
// Copyright (C) 2026 jacksky6 <43677241+jacksky6@users.noreply.github.com>
//
// This file may be distributed under the terms of the GNU GPLv3 license.

#include "basecmd.h" // oid_alloc
#include "command.h" // DECL_COMMAND
#include "pn532_uart.h" // pn532_uart_write
#include "sched.h" // shutdown

// Limit each query and response to a single Klipper protocol message.
#define UART_FRAGMENT 46
DECL_CONSTANT("PN532_UART_BRIDGE_VERSION", 1);
DECL_CONSTANT("PN532_UART_BRIDGE_FRAGMENT", UART_FRAGMENT);

enum { UART_READ, UART_WRITE, UART_CLEAR_RX };

struct pn532_uart {
    uint8_t channel;
};

void
command_config_pn532_uart(uint32_t *args)
{
    uint8_t channel = args[1];
    if (channel >= PN532_UART_CHANNELS)
        shutdown("Invalid PN532 UART channel");
    uint8_t oid;
    struct pn532_uart *uart;
    foreach_oid(oid, uart, command_config_pn532_uart) {
        if (uart->channel == channel)
            shutdown("PN532 UART channel already configured");
    }
    uart = oid_alloc(args[0], command_config_pn532_uart, sizeof(*uart));
    uart->channel = channel;
    pn532_uart_init(channel);
}
DECL_COMMAND(command_config_pn532_uart, "config_pn532_uart oid=%c channel=%c");

void
command_pn532_uart_query(uint32_t *args)
{
    uint32_t sequence = args[1];
    uint8_t oid = args[0], operation = args[2], len = args[3];
    struct pn532_uart *uart = oid_lookup(oid, command_config_pn532_uart);
    uint8_t status = 0, count = 0, data[UART_FRAGMENT];
    if (operation == UART_READ && !len) {
        count = pn532_uart_read(uart->channel, data, sizeof(data), &status);
        // Debug: report any error status
        if (status) {
            output("pn532_debug channel=%u status=0x%02x count=%u",
                   uart->channel, status, count);
        }
    } else if (operation == UART_WRITE && len && len <= UART_FRAGMENT) {
        const uint8_t *tx = command_decode_ptr(args[4]);
        if (!pn532_uart_write(uart->channel, tx, len)) {
            status = PN532_UART_TX_FULL;
            output("pn532_debug channel=%u TX_FULL", uart->channel);
        }
    } else if (operation == UART_CLEAR_RX && !len) {
        pn532_uart_clear_rx(uart->channel);
    } else {
        status = PN532_UART_INVALID_REQUEST;
    }
    sendf("pn532_uart_result oid=%c sequence=%u status=%c data=%*s"
          , oid, sequence, status, count, data);
}
DECL_COMMAND(command_pn532_uart_query,
             "pn532_uart_query oid=%c sequence=%u operation=%c data=%*s");
