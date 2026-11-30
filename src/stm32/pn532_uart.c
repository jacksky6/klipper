// Four hardware UARTs on the STM32G0B1 PN532 bridge board
//
// Copyright (C) 2026 jacksky6 <43677241+jacksky6@users.noreply.github.com>
//
// This file may be distributed under the terms of the GNU GPLv3 license.

#include "board/armcm_boot.h" // armcm_enable_irq
#include "board/irq.h" // irq_save
#include "command.h" // DECL_CONSTANT_STR
#include "compiler.h" // DIV_ROUND_CLOSEST
#include "internal.h" // gpio_peripheral
#include "pn532_uart.h" // pn532_uart_init
#include "sched.h" // DECL_INIT

DECL_CONSTANT_STR("RESERVE_PINS_pn532_uart",
                  "PB6,PB7,PB10,PB11,PA2,PA3,PA0,PA1");

#define UART_BAUD 115200
#define RX_SIZE 512
#define TX_SIZE 512

static const struct uart_pins {
    USART_TypeDef *regs;
    uint8_t tx, rx, af;
} uart_pins[PN532_UART_CHANNELS] = {
    // Logical channels follow PCB connector order, not USART numbering.
    { USART1, GPIO('B', 6), GPIO('B', 7), 0 },
    { USART3, GPIO('B', 10), GPIO('B', 11), 4 },
    { USART2, GPIO('A', 2), GPIO('A', 3), 1 },
    { USART4, GPIO('A', 0), GPIO('A', 1), 4 },
};

static struct uart_buffer {
    uint16_t rx_read, rx_write;
    uint16_t tx_read, tx_write;
    uint8_t rx_status;
    uint8_t active;
    uint8_t rx[RX_SIZE], tx[TX_SIZE];
} uart_buffers[PN532_UART_CHANNELS];

static void
uart_irq(uint8_t channel)
{
    struct uart_buffer *buf = &uart_buffers[channel];
    if (!buf->active)
        return;
    uint8_t was_pending = (buf->rx_read != buf->rx_write || buf->rx_status);
    USART_TypeDef *regs = uart_pins[channel].regs;
    uint32_t isr = regs->ISR;
    uint32_t errors = isr & (USART_ISR_ORE | USART_ISR_FE
                             | USART_ISR_NE | USART_ISR_PE);
    if (errors) {
        // ICR uses the same bit positions as ISR for these four errors.
        regs->ICR = errors;
        if (errors & USART_ISR_ORE)
            buf->rx_status |= PN532_UART_OVERRUN;
        if (errors & USART_ISR_FE)
            buf->rx_status |= PN532_UART_FRAMING;
        if (errors & USART_ISR_NE)
            buf->rx_status |= PN532_UART_NOISE;
        if (errors & USART_ISR_PE)
            buf->rx_status |= PN532_UART_PARITY;
    }
    if (isr & USART_ISR_RXNE_RXFNE) {
        uint8_t byte = regs->RDR;
        uint16_t next = (buf->rx_write + 1) % RX_SIZE;
        if (next == buf->rx_read) {
            buf->rx_status |= PN532_UART_RX_OVERFLOW;
        } else {
            // Always save the byte to the buffer, even if errors occurred.
            // Errors are separately flagged in rx_status for host diagnosis.
            buf->rx[buf->rx_write] = byte;
            buf->rx_write = next;
        }
    }
    if (!was_pending && (buf->rx_read != buf->rx_write || buf->rx_status))
        pn532_uart_rx_wake();
    if ((isr & USART_ISR_TXE_TXFNF)
        && (regs->CR1 & USART_CR1_TXEIE_TXFNFIE)) {
        if (buf->tx_read == buf->tx_write) {
            regs->CR1 &= ~USART_CR1_TXEIE_TXFNFIE;
        } else {
            regs->TDR = buf->tx[buf->tx_read];
            buf->tx_read = (buf->tx_read + 1) % TX_SIZE;
        }
    }
}

void
pn532_usart1_irq(void)
{
    uart_irq(0);
}

void
pn532_usart2_irq(void)
{
    uart_irq(2);
}

void
pn532_usart3_4_irq(void)
{
    uart_irq(1);
    uart_irq(3);
}

void
pn532_uart_irq_init(void)
{
    // Match Klipper's CAN IRQ priority and leave timers at higher priority.
    armcm_enable_irq(pn532_usart1_irq, USART1_IRQn, 1);
    armcm_enable_irq(pn532_usart2_irq, USART2_LPUART2_IRQn, 1);
    armcm_enable_irq(pn532_usart3_4_irq, USART3_4_5_6_LPUART1_IRQn, 1);
}
DECL_INIT(pn532_uart_irq_init);

void
pn532_uart_init(uint8_t channel)
{
    const struct uart_pins *pins = &uart_pins[channel];
    USART_TypeDef *regs = pins->regs;
    struct uart_buffer *buf = &uart_buffers[channel];
    irqstatus_t flag = irq_save();
    enable_pclock((uint32_t)regs);
    buf->rx_read = buf->rx_write = buf->tx_read = buf->tx_write = 0;
    buf->rx_status = 0;
    buf->active = 1;
    uint32_t clock = get_pclock_frequency((uint32_t)regs);
    regs->BRR = DIV_ROUND_CLOSEST(clock, UART_BAUD);
    regs->CR3 = USART_CR3_EIE;
    regs->CR1 = USART_CR1_UE | USART_CR1_TE | USART_CR1_RE
                | USART_CR1_RXNEIE_RXFNEIE;
    gpio_peripheral(pins->tx, GPIO_FUNCTION(pins->af), 0);
    gpio_peripheral(pins->rx, GPIO_FUNCTION(pins->af), 1);
    irq_restore(flag);
}

// Enqueue the entire fragment or leave the TX ring unchanged.
int
pn532_uart_write(uint8_t channel, const uint8_t *data, uint8_t len)
{
    struct uart_buffer *buf = &uart_buffers[channel];
    irqstatus_t flag = irq_save();
    unsigned int free = (buf->tx_read - buf->tx_write - 1) & (TX_SIZE - 1);
    if (len > free) {
        irq_restore(flag);
        return 0;
    }
    while (len--) {
        buf->tx[buf->tx_write] = *data++;
        buf->tx_write = (buf->tx_write + 1) % TX_SIZE;
    }
    uart_pins[channel].regs->CR1 |= USART_CR1_TXEIE_TXFNFIE;
    irq_restore(flag);
    return 1;
}

uint8_t
pn532_uart_read(uint8_t channel, uint8_t *data, uint8_t max_len,
                uint8_t *status)
{
    struct uart_buffer *buf = &uart_buffers[channel];
    irqstatus_t flag = irq_save();
    *status = buf->rx_status;
    buf->rx_status = 0;
    // Report errors once. The host latches them until an explicit clear.
    uint8_t len = 0;
    while (len < max_len && buf->rx_read != buf->rx_write) {
        data[len++] = buf->rx[buf->rx_read];
        buf->rx_read = (buf->rx_read + 1) % RX_SIZE;
    }
    irq_restore(flag);
    return len;
}

uint8_t
pn532_uart_rx_pending(uint8_t channel)
{
    struct uart_buffer *buf = &uart_buffers[channel];
    irqstatus_t flag = irq_save();
    uint8_t pending = (buf->rx_read != buf->rx_write || buf->rx_status);
    irq_restore(flag);
    return pending;
}

void
pn532_uart_clear_rx(uint8_t channel)
{
    struct uart_buffer *buf = &uart_buffers[channel];
    USART_TypeDef *regs = uart_pins[channel].regs;
    irqstatus_t flag = irq_save();
    buf->rx_read = buf->rx_write;
    buf->rx_status = 0;
    regs->RQR = USART_RQR_RXFRQ;
    regs->ICR = USART_ICR_ORECF | USART_ICR_FECF | USART_ICR_NECF
                | USART_ICR_PECF;
    irq_restore(flag);
}

void
pn532_uart_shutdown(void)
{
    for (uint8_t channel = 0; channel < PN532_UART_CHANNELS; channel++) {
        struct uart_buffer *buf = &uart_buffers[channel];
        if (!buf->active)
            continue;
        uart_pins[channel].regs->CR1 &= ~USART_CR1_TXEIE_TXFNFIE;
        buf->tx_read = buf->tx_write;
        pn532_uart_clear_rx(channel);
    }
}
DECL_SHUTDOWN(pn532_uart_shutdown);
