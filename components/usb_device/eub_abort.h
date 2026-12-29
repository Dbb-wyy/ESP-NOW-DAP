/*
 * SPDX-FileCopyrightText: 2020-2025 Espressif Systems (Shanghai) CO LTD
 *
 * SPDX-License-Identifier: Apache-2.0
 */

#pragma once

/*
 * Fatal error handling for the USB and serial bridges.
 *
 * USB task callers log the fault first. A running status LED can show the
 * fault briefly before aborting. Never call from an interrupt.
 */

#define GET_BYTE(n, b)  (((n) >> ((b) * 8)) & 0xFF)

void __attribute__((noreturn)) eub_abort(void);
