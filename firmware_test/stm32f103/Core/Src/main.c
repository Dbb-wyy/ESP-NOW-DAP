/* p01 USART1 fixture. Host sends type 1. Target streams type 2 and echoes type 3. */
#include "stm32f1xx.h"
#include <stdbool.h>
#include <string.h>

static volatile uint32_t ticks;

enum { FRAME_SIZE = 32, PERIOD_MS = 10, RX_SIZE = 256, ECHO_SIZE = 16 };
enum {
    ST_UP_FRAMES, ST_DOWN_VALID, ST_DOWN_GAPS, ST_DOWN_INVALID,
    ST_UART_ERRORS, ST_ECHO_STARTED, /* Six-word prefix used by the old reader. */
    ST_UART_ORE, ST_UART_FE, ST_UART_NE, ST_RX_DROPPED, ST_ECHO_DROPPED,
    ST_COUNT
};
volatile uint32_t stress_stats[ST_COUNT];

static uint8_t rx_ring[RX_SIZE];
static volatile uint8_t rx_head, rx_tail;
static uint8_t incoming[FRAME_SIZE], outgoing[FRAME_SIZE];
static unsigned used, sent = FRAME_SIZE;
static uint32_t expected;
static uint32_t echo_ring[ECHO_SIZE];
static unsigned echo_head, echo_tail, echo_count;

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
    if (kind == 4) {
        uint32_t ms = ticks;
        uint32_t step = sequence % 120;
        uint16_t rpm = 600 + (step <= 60 ? step : 120 - step) * 40;
        memcpy(outgoing + 7, &ms, sizeof ms);
        memcpy(outgoing + 11, &rpm, sizeof rpm);
    }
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
        uint32_t gap = sequence - expected;
        if (gap < UINT32_C(0x80000000)) {
            stress_stats[ST_DOWN_GAPS] += gap;
            expected = sequence + 1;
        }
        ++stress_stats[ST_DOWN_VALID];
        if (echo_count < ECHO_SIZE) {
            echo_ring[echo_head] = sequence;
            echo_head = (echo_head + 1) % ECHO_SIZE;
            ++echo_count;
        } else {
            ++stress_stats[ST_ECHO_DROPPED];
        }
        used = 0;
        return;
    }
    ++stress_stats[ST_DOWN_INVALID];
    unsigned start = 1;
    while (start + 1 < FRAME_SIZE &&
           (incoming[start] != 0xa5 || incoming[start + 1] != 0x5a)) ++start;
    if (incoming[start] == 0xa5) {
        used = FRAME_SIZE - start;
        memmove(incoming, incoming + start, used);
    } else {
        used = 0;
    }
}

void USART1_IRQHandler(void)
{
    uint32_t status = USART1->SR;
    uint32_t errors = status & (USART_SR_ORE | USART_SR_FE | USART_SR_NE);
    if (!(status & USART_SR_RXNE) && !errors) return;

    /* A read of SR followed by DR clears RXNE and the receive error flags. */
    uint8_t byte = USART1->DR;
    if (errors) {
        ++stress_stats[ST_UART_ERRORS];
        if (errors & USART_SR_ORE) ++stress_stats[ST_UART_ORE];
        if (errors & USART_SR_FE) ++stress_stats[ST_UART_FE];
        if (errors & USART_SR_NE) ++stress_stats[ST_UART_NE];
    }
    if (!(status & USART_SR_RXNE)) return;

    uint8_t head = rx_head;
    uint8_t next_head = (uint8_t)(head + 1);
    if (next_head == rx_tail) {
        ++stress_stats[ST_RX_DROPPED];
        return;
    }
    rx_ring[head] = byte;
    __DMB();
    rx_head = next_head;
}


enum { IDLE, UART, SWD, MIXED, WAVE, MIXED_WAVE };
volatile uint32_t demo_mode;
volatile uint32_t demo_active;

void SysTick_Handler(void)
{
    ++ticks;
}

static void board_init(void)
{
    /* HSI / 2 x 16, APB2 64 MHz and APB1 32 MHz. SWD pins stay untouched. */
    FLASH->ACR = FLASH_ACR_PRFTBE | FLASH_ACR_LATENCY_2;
    RCC->CFGR = RCC_CFGR_PPRE1_DIV2 | RCC_CFGR_PLLMULL16;
    RCC->CR |= RCC_CR_PLLON;
    while (!(RCC->CR & RCC_CR_PLLRDY)) {}
    RCC->CFGR |= RCC_CFGR_SW_PLL;
    while ((RCC->CFGR & RCC_CFGR_SWS) != RCC_CFGR_SWS_PLL) {}
    SystemCoreClockUpdate();
    SysTick_Config(SystemCoreClock / 1000);
    RCC->APB2ENR |= RCC_APB2ENR_IOPAEN | RCC_APB2ENR_USART1EN;
    /* PA9 alternate push-pull, PA10 floating input. */
    GPIOA->CRH = (GPIOA->CRH & ~0xff0U) | 0x4b0U;
    USART1->BRR = (SystemCoreClock + 57600U) / 115200U;
    USART1->CR1 = USART_CR1_UE | USART_CR1_TE;
    NVIC_SetPriority(USART1_IRQn, 1);
    NVIC_EnableIRQ(USART1_IRQn);
}

static void switch_mode(uint32_t mode)
{
    __disable_irq();
    USART1->CR1 = USART_CR1_UE | USART_CR1_TE;
    USART1->CR3 = 0;
    (void)USART1->SR;
    (void)USART1->DR;
    NVIC_ClearPendingIRQ(USART1_IRQn);
    rx_head = rx_tail = 0;
    echo_head = echo_tail = echo_count = expected = used = 0;
    for (unsigned i = 0; i < ST_COUNT; ++i) stress_stats[i] = 0;
    if (mode == UART || mode == MIXED) {
        USART1->CR3 = USART_CR3_EIE;
        USART1->CR1 |= USART_CR1_RE | USART_CR1_RXNEIE;
    }
    __DMB();
    demo_active = mode;
    __enable_irq();
}

int main(void)
{
    board_init();
    uint32_t next = 0, phase = 0;
    for (;;) {
        uint32_t mode = demo_mode;
        if (mode > MIXED_WAVE) mode = IDLE;
        if (mode != demo_active && sent == FRAME_SIZE) {
            while (!(USART1->SR & USART_SR_TC)) {}
            switch_mode(mode);
            next = ticks;
            phase = 0;
        }
        mode = demo_active;
        if (mode == IDLE || mode == SWD) {
            /* Keep the debug bus awake for continuous SWD access. */
            continue;
        }
        uint8_t tail = rx_tail;
        if (tail != rx_head) {
            __DMB();
            uint8_t byte = rx_ring[tail];
            __DMB();
            rx_tail = (uint8_t)(tail + 1);
            receive(byte);
        }
        if (sent == FRAME_SIZE) {
            if (echo_count) {
                frame(3, echo_ring[echo_tail]);
                echo_tail = (echo_tail + 1) % ECHO_SIZE;
                --echo_count;
                ++stress_stats[ST_ECHO_STARTED];
            } else if ((int32_t)(ticks - next) >= 0) {
                bool wave = mode == WAVE || mode == MIXED_WAVE;
                frame(wave ? 4 : 2, stress_stats[ST_UP_FRAMES]++);
                /* 33, 33, 34 ms avoids accumulating drift at 30 Hz. */
                next += wave ? 33U : PERIOD_MS;
                if (wave && ++phase == 3) {
                    ++next;
                    phase = 0;
                }
            }
        }
        if (sent < FRAME_SIZE && (USART1->SR & USART_SR_TXE)) USART1->DR = outgoing[sent++];
    }
}
