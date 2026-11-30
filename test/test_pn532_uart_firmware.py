"""Compile the real UART and bridge C code with a simulated Klipper scheduler."""
from pathlib import Path
import subprocess
import unittest

from test_pn532_uart_mapping import HARDWARE, compile_driver


REPO = Path(__file__).resolve().parents[1]
SCHEDULER = r'''
#include <stdarg.h>
#include <stdio.h>
#include <string.h>
#define DECL_CONSTANT(name, value)
#define DECL_COMMAND(func, format)
#define DECL_TASK(func)
struct timer { uint32_t waketime; uint_fast8_t (*func)(struct timer *); };
struct task_wake { uint8_t wake; };
enum { SF_DONE, SF_RESCHEDULE };
static struct timer *scheduled;
static uint32_t now;
static uint8_t stopped;
static uint32_t timer_read_time(void) { return now; }
static uint32_t timer_from_us(uint32_t us) { return us; }
static void sched_wake_task(struct task_wake *w) { w->wake = 1; }
static uint8_t sched_check_wake(struct task_wake *w)
{ uint8_t pending = w->wake; w->wake = 0; return pending; }
static uint8_t sched_is_shutdown(void) { return stopped; }
static void sched_add_timer(struct timer *t)
{ assert(!scheduled); scheduled = t; }
static void sched_del_timer(struct timer *t)
{ if (scheduled == t) scheduled = NULL; }
static void *objects[256];
static void *test_oid_alloc(uint8_t oid, size_t size)
{ assert(!objects[oid]); return objects[oid] = calloc(1, size); }
#define oid_alloc(oid, type, size) test_oid_alloc(oid, size)
#define oid_lookup(oid, type) objects[oid]
#define shutdown(message) assert(!message)
static const uint8_t *tx_data;
#define command_decode_ptr(value) tx_data
static struct report {
    uint32_t epoch, sequence, clock;
    uint8_t oid, status, count, data[40];
} reports[128];
static unsigned int report_count, confirmations;
static uint8_t last_status;
static void sendf(const char *format, ...)
{
    va_list ap;
    va_start(ap, format);
    uint8_t oid = va_arg(ap, int);
    if (!strncmp(format, "pn532_uart_rx ", 14)) {
        assert(report_count < 128);
        struct report *r = &reports[report_count++];
        r->oid = oid;
        r->epoch = va_arg(ap, unsigned int);
        r->sequence = va_arg(ap, unsigned int);
        r->status = va_arg(ap, int);
        r->count = va_arg(ap, int);
        const uint8_t *data = va_arg(ap, const uint8_t *);
        assert(r->count <= sizeof(r->data));
        memcpy(r->data, data, r->count);
        r->clock = now;
    } else {
        assert(!strncmp(format, "pn532_uart_result ", 18));
        va_arg(ap, unsigned int);
        last_status = va_arg(ap, int);
        assert(va_arg(ap, int) == 0);
        confirmations++;
    }
    va_end(ap);
}
'''

HARNESS = r'''
static USART_TypeDef *physical[] = {USART1, USART3, USART2, USART4};
static const uint8_t vectors[] = {1, 3, 2, 3};
static void receive(uint8_t channel, uint8_t byte, uint32_t status)
{
    USART_TypeDef *p = physical[channel];
    p->RDR = byte;
    p->ISR = status;
    handlers[vectors[channel]]();
    p->ISR = 0;
    // The IRQ only buffers data; it must never emit host messages.
    pn532_uart_rx_task();
}
static void fire_timer(void)
{
    assert(scheduled);
    struct timer *t = scheduled;
    scheduled = NULL;
    now = t->waketime;
    assert(t->func(t) == SF_DONE);
    pn532_uart_rx_task();
}
static void request(uint32_t sequence, uint8_t operation, uint8_t len)
{
    uint32_t args[] = {10, sequence, operation, len, 0};
    command_pn532_uart_query(args);
}
int main(int argc, char **argv)
{
    pn532_uart_irq_init();
    for (uint8_t channel = 0; channel < 4; channel++) {
        uint32_t args[] = {10 + channel, channel};
        command_config_pn532_uart(args);
    }
    int mode = atoi(argv[1]);
    pn532_uart_rx_task();
    assert(!scheduled && !report_count);
    if (mode == 0) {
        for (uint8_t i = 0; i < 10; i++)
            receive(0, i, USART_ISR_RXNE_RXFNE);
        assert(!report_count && scheduled && scheduled->waketime == 2000);
        fire_timer();
        assert(report_count == 1 && !scheduled);
        assert(reports[0].count == 10 && reports[0].sequence == 0);
        for (uint8_t i = 0; i < 10; i++)
            assert(reports[0].data[i] == i);
    } else if (mode == 1) {
        for (uint8_t channel = 0; channel < 4; channel++)
            for (uint8_t i = 0; i < 100; i++)
                receive(channel, channel * 32 + i, USART_ISR_RXNE_RXFNE);
        while (scheduled) fire_timer();
        assert(report_count == 12);
        for (uint8_t i = 0; i < 12; i++) {
            struct report *r = &reports[i];
            assert(r->oid == 10 + i % 4);
            assert(r->sequence == i / 4);
            assert(r->count == (i < 8 ? 40 : 20));
            assert(r->clock == (i + 1) * 2000);
            for (uint8_t j = 0; j < r->count; j++)
                assert(r->data[j] == (uint8_t)((i % 4) * 32 + (i / 4) * 40 + j));
        }
    } else if (mode == 2) {
        request(100, UART_CLEAR_RX, 0);
        for (uint8_t i = 0; i < 60; i++)
            receive(0, i, USART_ISR_RXNE_RXFNE);
        fire_timer();
        assert(reports[0].epoch == 100 && reports[0].count == 40);
        request(101, UART_CLEAR_RX, 0);
        receive(0, 0xee, USART_ISR_RXNE_RXFNE);
        fire_timer();
        assert(report_count == 2 && !scheduled && confirmations == 2);
        assert(reports[1].epoch == 101 && reports[1].sequence == 0);
        assert(reports[1].count == 1 && reports[1].data[0] == 0xee);
    } else if (mode == 3) {
        receive(2, 0, USART_ISR_FE);
        fire_timer();
        assert(report_count == 1 && !scheduled);
        assert(reports[0].oid == 12 && reports[0].count == 0);
        assert(reports[0].status == PN532_UART_FRAMING);
        assert(!pn532_uart_rx_pending(2));
        pn532_uart_rx_task();
        assert(!scheduled && report_count == 1);
    } else if (mode == 4) {
        for (unsigned int i = 0; i < 512; i++)
            receive(0, i, USART_ISR_RXNE_RXFNE);
        fire_timer();
        assert(reports[0].status & PN532_UART_RX_OVERFLOW);
        request(200, UART_CLEAR_RX, 0);
        receive(0, 0x99, USART_ISR_RXNE_RXFNE);
        fire_timer();
        assert(reports[1].epoch == 200 && reports[1].status == 0);
        assert(reports[1].count == 1 && reports[1].data[0] == 0x99);
    } else if (mode == 5) {
        static const uint8_t data[40] = {1};
        tx_data = data;
        for (uint8_t i = 0; i < 12; i++) request(i, UART_WRITE, 40);
        request(12, UART_WRITE, 31);
        assert(last_status == 0);
        request(13, UART_WRITE, 1);
        assert(last_status == PN532_UART_TX_FULL);
        request(14, UART_READ, 0);
        assert(last_status == PN532_UART_INVALID_REQUEST);
        request(15, UART_WRITE, 41);
        assert(last_status == PN532_UART_INVALID_REQUEST);
    } else if (mode == 6) {
        receive(0, 0x22, USART_ISR_RXNE_RXFNE);
        stopped = 1;
        pn532_uart_shutdown();
        pn532_uart_rx_shutdown();
        assert(!scheduled);
        receive(0, 0x33, USART_ISR_RXNE_RXFNE);
        assert(!scheduled && !report_count);
    }
    return 0;
}
'''


class Pn532UartFirmwareTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        driver = '#define TEST_BRIDGE\n' + (
            REPO / 'src/stm32/pn532_uart.c').read_text()
        driver += '\n' + (REPO / 'src/pn532_uart.c').read_text()
        compile_driver(cls, driver, HARNESS, HARDWARE + SCHEDULER,
                       ('basecmd.h', 'board/misc.h'))

    def check_firmware(self, mode):
        result = subprocess.run([str(self.binary), str(mode)],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_idle_and_batched_receive(self):
        self.check_firmware(0)

    def test_four_ports_are_fair_and_reports_are_rate_bounded(self):
        self.check_firmware(1)

    def test_clear_discards_mcu_bytes_and_changes_report_generation(self):
        self.check_firmware(2)

    def test_uart_error_without_bytes_is_reported_once(self):
        self.check_firmware(3)

    def test_mcu_overflow_is_reported_and_clear_recovers(self):
        self.check_firmware(4)

    def test_tx_full_and_invalid_requests_are_recoverable(self):
        self.check_firmware(5)

    def test_shutdown_cancels_pending_report_and_does_not_rearm(self):
        self.check_firmware(6)
