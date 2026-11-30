"""Exercise the STM32 UART driver against simulated peripheral registers."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


REPO = Path(__file__).resolve().parents[1]

# Replace platform headers, leaving the driver and bridge header unchanged.
HARDWARE = r'''
#include <assert.h>
#include <stdint.h>
#include <stdlib.h>
typedef struct { uint32_t ISR, ICR, RDR, TDR, CR1, CR3, BRR, RQR; } USART_TypeDef;
static USART_TypeDef peripherals[4];
#define USART1 (&peripherals[0])
#define USART2 (&peripherals[1])
#define USART3 (&peripherals[2])
#define USART4 (&peripherals[3])
#define USART_ISR_ORE (1u << 0)
#define USART_ISR_FE (1u << 1)
#define USART_ISR_NE (1u << 2)
#define USART_ISR_PE (1u << 3)
#define USART_ISR_RXNE_RXFNE (1u << 4)
#define USART_ISR_TXE_TXFNF (1u << 5)
#define USART_CR1_TXEIE_TXFNFIE (1u << 6)
#define USART_CR1_UE (1u << 7)
#define USART_CR1_TE (1u << 8)
#define USART_CR1_RE (1u << 9)
#define USART_CR1_RXNEIE_RXFNEIE (1u << 10)
#define USART_CR3_EIE 1
#define USART_RQR_RXFRQ 1
#define USART_ICR_ORECF USART_ISR_ORE
#define USART_ICR_FECF USART_ISR_FE
#define USART_ICR_NECF USART_ISR_NE
#define USART_ICR_PECF USART_ISR_PE
#define USART1_IRQn 1
#define USART2_LPUART2_IRQn 2
#define USART3_4_5_6_LPUART1_IRQn 3
#define GPIO(bank, pin) (((bank) - 'A') * 16 + (pin))
#define GPIO_FUNCTION(af) (af)
#define DIV_ROUND_CLOSEST(n, d) (((n) + (d) / 2) / (d))
#define DECL_CONSTANT_STR(name, value)
#define DECL_INIT(func)
#define DECL_SHUTDOWN(func)
typedef uint32_t irqstatus_t;
static irqstatus_t irq_save(void) { return 0; }
static void irq_restore(irqstatus_t flag) {}
static void enable_pclock(uint32_t clock) {}
static uint32_t get_pclock_frequency(uint32_t clock) { return 64000000; }
static void (*handlers[4])(void);
static void armcm_enable_irq(void (*handler)(void), int irq, int priority)
{ handlers[irq] = handler; }
static uint8_t configured_pins[8], configured_af[8], pin_count;
static void gpio_peripheral(uint8_t pin, uint8_t af, uint8_t pullup)
{ configured_pins[pin_count] = pin; configured_af[pin_count++] = af; }
#ifndef TEST_BRIDGE
void pn532_uart_rx_wake(void) {}
#endif
'''

HARNESS = r'''
int main(int argc, char **argv)
{
    // Physical connectors 1..4: USART1, USART3, USART2, USART4.
    USART_TypeDef *ports[] = {USART1, USART3, USART2, USART4};
    const uint8_t irqs[] = {1, 3, 2, 3};
    const uint8_t pins[] = {22, 23, 26, 27, 2, 3, 0, 1};
    const uint8_t af[] = {0, 0, 4, 4, 1, 1, 4, 4};
    pn532_uart_irq_init();
    for (uint8_t channel = 0; channel < 4; channel++)
        pn532_uart_init(channel);
    int mode = atoi(argv[1]);
    if (mode == 0) {
        assert(pin_count == 8);
        for (uint8_t i = 0; i < 8; i++) {
            assert(configured_pins[i] == pins[i]);
            assert(configured_af[i] == af[i]);
        }
        return 0;
    }
    for (uint8_t channel = 0; channel < 4; channel++) {
        uint8_t byte = 0x80 + channel;
        if (mode == 1) {
            ports[channel]->RDR = byte;
            ports[channel]->ISR = USART_ISR_RXNE_RXFNE;
        } else {
            assert(pn532_uart_write(channel, &byte, 1));
            ports[channel]->ISR = USART_ISR_TXE_TXFNF;
        }
        // Fire only this peripheral's vector; another IRQ must not rescue it.
        handlers[irqs[channel]]();
        if (mode == 1) {
            uint8_t byte, status;
            assert(pn532_uart_read(channel, &byte, 1, &status) == 1);
            assert(byte == 0x80 + channel && status == 0);
            assert(pn532_uart_read(channel, &byte, 1, &status) == 0);
        } else {
            assert(ports[channel]->TDR == 0x80 + channel);
        }
        ports[channel]->ISR = 0;
    }
    if (mode == 1) {
        USART3->RDR = 0xa1;
        USART4->RDR = 0xa3;
        USART3->ISR = USART4->ISR = USART_ISR_RXNE_RXFNE;
        handlers[3]();
        for (uint8_t channel = 1; channel < 4; channel += 2) {
            uint8_t byte, status;
            assert(pn532_uart_read(channel, &byte, 1, &status) == 1);
            assert(byte == 0xa0 + channel && status == 0);
        }
    }
    return 0;
}
'''


class Pn532UartMappingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        compile_driver(cls, (REPO / 'src/stm32/pn532_uart.c').read_text(),
                       HARNESS)

    def check_driver(self, mode):
        result = subprocess.run([str(self.binary), str(mode)],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_connector_pin_and_alternate_function_order(self):
        self.check_driver(0)

    def test_received_bytes_follow_connectors_across_shared_irq(self):
        self.check_driver(1)

    def test_transmitted_bytes_follow_connectors_across_shared_irq(self):
        self.check_driver(2)


def compile_driver(cls, driver, harness, hardware=HARDWARE, headers=()):
    compiler = shutil.which('cc') or shutil.which('gcc')
    if compiler is None:
        raise unittest.SkipTest('UART register tests require a native C compiler')
    workspace = tempfile.TemporaryDirectory()
    cls.addClassCleanup(workspace.cleanup)
    root = Path(workspace.name)
    for header in ('board/armcm_boot.h', 'board/irq.h', 'command.h',
                   'compiler.h', 'sched.h') + headers:
        path = root / header
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('')
    (root / 'internal.h').write_text(hardware)
    source = root / 'driver_test.c'
    source.write_text(driver + harness)
    cls.binary = root / 'driver_test.exe'
    result = subprocess.run(
        [compiler, '-std=gnu11', '-Wno-pointer-to-int-cast',
         '-I', str(root), '-I', str(REPO / 'src'), str(source),
         '-o', str(cls.binary)], capture_output=True, text=True)
    if result.returncode:
        raise AssertionError(result.stdout + result.stderr)
