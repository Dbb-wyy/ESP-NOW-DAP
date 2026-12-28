/* p01 USART1 fixture. Host sends type 1. Target streams type 2 and echoes type 3. */
#include "main.h"
#include "usart.h"
#include <string.h>

enum { FRAME_SIZE = 32, PERIOD_MS = 10 };
volatile uint32_t stress_stats[6]; /* up, valid down, lost down, CRC, UART error, echoes */
static uint8_t incoming[FRAME_SIZE], outgoing[FRAME_SIZE];
static unsigned used, sent = FRAME_SIZE;
static uint32_t expected;
static uint32_t echo_sequence;
static int echo_pending;

static uint16_t crc(const uint8_t *bytes)
{
    uint16_t value = 0xffff;
    for (unsigned i = 0; i < FRAME_SIZE - 2; ++i) {
        value ^= (uint16_t)bytes[i] << 8;
        for (unsigned bit = 0; bit < 8; ++bit)
            value = (uint16_t)((value << 1) ^ ((value & 0x8000) ? 0x1021 : 0));
    }
    return value;
}

static void frame(uint8_t kind, uint32_t sequence)
{
    memset(outgoing, kind ^ 0x25, sizeof outgoing);
    outgoing[0] = 0xa5;
    outgoing[1] = 0x5a;
    outgoing[2] = kind;
    memcpy(outgoing + 3, &sequence, sizeof sequence);
    uint16_t value = crc(outgoing);
    memcpy(outgoing + FRAME_SIZE - 2, &value, sizeof value);
    sent = 0;
}

static void receive(uint8_t byte)
{
    if (!used && byte != 0xa5) return;
    if (used == 1 && byte != 0x5a) {
        used = byte == 0xa5;
        return;
    }
    incoming[used++] = byte;
    if (used != FRAME_SIZE) return;
    uint16_t sum;
    memcpy(&sum, incoming + FRAME_SIZE - 2, sizeof sum);
    if (incoming[2] == 1 && sum == crc(incoming)) {
        uint32_t sequence;
        memcpy(&sequence, incoming + 3, sizeof sequence);
        if (sequence >= expected) {
            stress_stats[2] += sequence - expected;
            expected = sequence + 1;
        }
        ++stress_stats[1];
        echo_sequence = sequence;
        echo_pending = 1;
        used = 0;
        return;
    }
    ++stress_stats[3];
    unsigned start = 1;
    while (start + 1 < FRAME_SIZE &&
           (incoming[start] != 0xa5 || incoming[start+1] != 0x5a)) ++start;
    if (incoming[start] == 0xa5) {
        used = FRAME_SIZE - start;
        memmove(incoming, incoming + start, used);
    } else {
        used = 0;
    }
}

void stress_run(void)
{
    uint32_t next = HAL_GetTick();
    for (;;) {
        uint32_t status = USART1->SR;
        if (status & (USART_SR_RXNE | USART_SR_ORE | USART_SR_FE | USART_SR_NE)) {
            uint8_t byte = USART1->DR;
            if (status & (USART_SR_ORE | USART_SR_FE | USART_SR_NE)) ++stress_stats[4];
            if (status & USART_SR_RXNE) receive(byte);
        }
        if (sent == FRAME_SIZE) {
            if (echo_pending) {
                frame(3, echo_sequence);
                echo_pending = 0;
                ++stress_stats[5];
            } else if ((int32_t)(HAL_GetTick() - next) >= 0) {
                next = HAL_GetTick() + PERIOD_MS;
                frame(2, stress_stats[0]++);
            }
        }
        if (sent < FRAME_SIZE && (USART1->SR & USART_SR_TXE)) USART1->DR = outgoing[sent++];
    }
}
