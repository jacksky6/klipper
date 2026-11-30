// Klipper MCU commands for the PN532 UART bridge
//
// Copyright (C) 2026 jacksky6 <43677241+jacksky6@users.noreply.github.com>
//
// This file may be distributed under the terms of the GNU GPLv3 license.

#include "basecmd.h" // oid_alloc
#include "board/misc.h" // timer_read_time
#include "command.h" // DECL_COMMAND
#include "pn532_uart.h" // pn532_uart_write
#include "sched.h" // shutdown

// Limit each query and response to a single Klipper protocol message.
#define UART_FRAGMENT 40
// One report per 2 ms across all ports; idle ports arm no periodic timer.
#define UART_REPORT_US 2000
DECL_CONSTANT("PN532_UART_BRIDGE_VERSION", 1);
DECL_CONSTANT("PN532_UART_BRIDGE_RX_PUSH", 1);
DECL_CONSTANT("PN532_UART_BRIDGE_FRAGMENT", UART_FRAGMENT);
DECL_CONSTANT_STR("FIRMWARE_NAME", "RFID-UART-HUB V1.0");

enum { UART_READ, UART_WRITE, UART_CLEAR_RX };

struct pn532_uart {
    uint32_t epoch, rx_sequence;
    uint8_t channel, oid;
};

static struct pn532_uart *uart_ports[PN532_UART_CHANNELS];
static struct task_wake uart_rx_wake;
static struct timer uart_rx_timer;
static volatile uint8_t timer_active, report_ready;
static uint8_t next_channel;

// Called by the UART IRQ only when an empty buffer becomes pending.
void
pn532_uart_rx_wake(void)
{
    sched_wake_task(&uart_rx_wake);
}

static uint_fast8_t
uart_rx_event(struct timer *timer)
{
    timer_active = 0;
    report_ready = 1;
    sched_wake_task(&uart_rx_wake);
    return SF_DONE;
}

static void
arm_rx_timer(void)
{
    if (timer_active)
        return;
    timer_active = 1;
    uart_rx_timer.func = uart_rx_event;
    uart_rx_timer.waketime = timer_read_time() + timer_from_us(UART_REPORT_US);
    sched_add_timer(&uart_rx_timer);
}

void
pn532_uart_rx_task(void)
{
    if (!sched_check_wake(&uart_rx_wake))
        return;
    if (sched_is_shutdown())
        return;
    if (!report_ready) {
        arm_rx_timer();
        return;
    }
    report_ready = 0;
    // Send at most one fragment, rotating ports so a busy port cannot starve
    // another. Never send CAN/USB messages from the hardware UART interrupt.
    for (uint8_t i = 0; i < PN532_UART_CHANNELS; i++) {
        uint8_t channel = (next_channel + i) % PN532_UART_CHANNELS;
        struct pn532_uart *uart = uart_ports[channel];
        if (!uart || !pn532_uart_rx_pending(channel))
            continue;
        uint8_t status, data[UART_FRAGMENT];
        uint8_t count = pn532_uart_read(channel, data, sizeof(data), &status);
        sendf("pn532_uart_rx oid=%c epoch=%u sequence=%u status=%c data=%*s"
              , uart->oid, uart->epoch, uart->rx_sequence++, status, count, data);
        next_channel = (channel + 1) % PN532_UART_CHANNELS;
        break;
    }
    for (uint8_t channel = 0; channel < PN532_UART_CHANNELS; channel++) {
        if (uart_ports[channel] && pn532_uart_rx_pending(channel)) {
            arm_rx_timer();
            break;
        }
    }
}
DECL_TASK(pn532_uart_rx_task);

void
command_config_pn532_uart(uint32_t *args)
{
    uint8_t channel = args[1];
    if (channel >= PN532_UART_CHANNELS)
        shutdown("Invalid PN532 UART channel");
    if (uart_ports[channel])
        shutdown("PN532 UART channel already configured");
    struct pn532_uart *uart = oid_alloc(
        args[0], command_config_pn532_uart, sizeof(*uart));
    uart->channel = channel;
    uart->oid = args[0];
    uart_ports[channel] = uart;
    pn532_uart_init(channel);
}
DECL_COMMAND(command_config_pn532_uart, "config_pn532_uart oid=%c channel=%c");

void
command_pn532_uart_query(uint32_t *args)
{
    uint32_t sequence = args[1];
    uint8_t oid = args[0], operation = args[2], len = args[3];
    struct pn532_uart *uart = oid_lookup(oid, command_config_pn532_uart);
    uint8_t status = 0;
    if (operation == UART_WRITE && len && len <= UART_FRAGMENT) {
        const uint8_t *tx = command_decode_ptr(args[4]);
        if (!pn532_uart_write(uart->channel, tx, len))
            status = PN532_UART_TX_FULL;
    } else if (operation == UART_CLEAR_RX && !len) {
        pn532_uart_clear_rx(uart->channel);
        // The clear request is also a barrier for already queued reports.
        uart->epoch = sequence;
        uart->rx_sequence = 0;
    } else {
        status = PN532_UART_INVALID_REQUEST;
    }
    sendf("pn532_uart_result oid=%c sequence=%u status=%c data=%*s"
          , oid, sequence, status, 0, "");
}
DECL_COMMAND(command_pn532_uart_query,
             "pn532_uart_query oid=%c sequence=%u operation=%c data=%*s");

void
pn532_uart_rx_shutdown(void)
{
    sched_del_timer(&uart_rx_timer);
    timer_active = report_ready = 0;
    sched_check_wake(&uart_rx_wake);
}
DECL_SHUTDOWN(pn532_uart_rx_shutdown);
