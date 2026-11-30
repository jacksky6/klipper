#ifndef __PN532_UART_H
#define __PN532_UART_H

#include <stdint.h>

#define PN532_UART_CHANNELS 4

enum {
    PN532_UART_RX_OVERFLOW = 1 << 0,
    PN532_UART_OVERRUN = 1 << 1,
    PN532_UART_FRAMING = 1 << 2,
    PN532_UART_NOISE = 1 << 3,
    PN532_UART_PARITY = 1 << 4,
    PN532_UART_TX_FULL = 1 << 5,
    PN532_UART_INVALID_REQUEST = 1 << 6,
};

void pn532_uart_init(uint8_t channel);
int pn532_uart_write(uint8_t channel, const uint8_t *data, uint8_t len);
uint8_t pn532_uart_read(uint8_t channel, uint8_t *data, uint8_t max_len,
                      uint8_t *status);
void pn532_uart_clear_rx(uint8_t channel);
uint8_t pn532_uart_rx_pending(uint8_t channel);
void pn532_uart_rx_wake(void);

#endif // pn532_uart.h
