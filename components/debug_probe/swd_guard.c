/* SPDX-License-Identifier: Apache-2.0 */

#include "sdkconfig.h"

#if CONFIG_DEBUG_PROBE_IFACE_SWD

#include <string.h>
#include "debug_probe.h"
#include "DAP_config.h"
#include "DAP.h"

/* DAP_ProcessCommand trusts every embedded length. Walk the entire command
 * before it can change state, including transfers following a possible WAIT.
 * Accept trailing bytes for transports that pad packets to the endpoint size. */
static bool command_fits(const uint8_t *req, size_t len, size_t capacity)
{
    size_t in = 1;
    size_t out = 2;  // Command ID and status
    switch (req[0]) {
    case ID_DAP_HostStatus:
    case ID_DAP_Delay:
        in = 3;
        break;
    case ID_DAP_Connect:
    case ID_DAP_SWD_Configure:
        in = 2;
        break;
    case ID_DAP_Disconnect:
        break;
    case ID_DAP_ResetTarget:
        out = 3;
        break;
    case ID_DAP_SWJ_Clock:
        in = 5;
        break;
    case ID_DAP_SWJ_Pins:
        in = 7;
        break;
    case ID_DAP_TransferConfigure:
    case ID_DAP_WriteABORT:
        in = 6;
        break;
    case ID_DAP_SWJ_Sequence:
        if (len < 2) {
            return false;
        }
        in = 2 + (req[1] ? (req[1] + 7U) / 8U : 32U);  // 0 means 256 bits
        break;
    case ID_DAP_SWD_Sequence:
        if (len < 2 || !req[1]) {
            return false;
        }
        in = 2;
        for (unsigned i = 0; i < req[1]; ++i) {
            if (in >= len) {
                return false;
            }
            uint8_t info = req[in++];
            if (info & ~(SWD_SEQUENCE_CLK | SWD_SEQUENCE_DIN)) {
                return false;
            }
            unsigned bits = info & SWD_SEQUENCE_CLK;
            size_t bytes = bits ? (bits + 7U) / 8U : 8U;
            if (info & SWD_SEQUENCE_DIN) {
                out += bytes;
            } else {
                in += bytes;
            }
        }
        break;
    case ID_DAP_TransferBlock: {
        if (len < 5 || (req[4] & 0xf0U)) {
            return false;
        }
        size_t count = req[2] | (req[3] << 8);
        if (!count) {
            return false;
        }
        in = 5;
        out = 4;
        if (req[4] & DAP_TRANSFER_RnW) {
            out += 4 * count;
        } else {
            in += 4 * count;
        }
        break;
    }
    case ID_DAP_Transfer:
        if (len < 3 || !req[2]) {
            return false;
        }
        in = out = 3;
        for (unsigned i = 0; i < req[2]; ++i) {
            if (in >= len) {
                return false;
            }
            uint8_t flags = req[in++];
            bool read = flags & DAP_TRANSFER_RnW;
            // No timestamp support. Match values are reads, masks are writes.
            if ((flags & (0x40U | DAP_TRANSFER_TIMESTAMP)) ||
                (flags & (read ? DAP_TRANSFER_MATCH_MASK : DAP_TRANSFER_MATCH_VALUE))) {
                return false;
            }
            if (read && !(flags & DAP_TRANSFER_MATCH_VALUE)) {
                out += 4;
            } else {
                in += 4;
            }
        }
        break;
    default:
        // This transport does not run JTAG, atomic or vendor commands.
        return false;
    }
    return in <= len && out <= capacity && out <= DAP_PACKET_SIZE;
}

size_t debug_probe_swd_execute(const uint8_t *request, size_t request_len,
                               uint8_t *response, size_t capacity)
{
    if (!request || !response || !request_len || request_len > DAP_PACKET_SIZE || capacity < 2) {
        return 0;
    }
    if (request[0] == ID_DAP_Info) {
        if (request_len < 2) {
            return 0;
        }
        // Info has no target side effects. Let the configured string getters
        // determine its exact size without duplicating their length tables.
    } else if (!command_fits(request, request_len, capacity)) {
        return 0;
    }
    // Raw pin operations bypass the DAP engine's transfer port check.
    if ((request[0] == ID_DAP_SWJ_Pins || request[0] == ID_DAP_SWJ_Sequence ||
         request[0] == ID_DAP_SWD_Sequence) && DAP_Data.debug_port != DAP_PORT_SWD) {
        return 0;
    }

    uint8_t reply[DAP_PACKET_SIZE];
    size_t used = DAP_ProcessCommand(request, reply) & 0xffffU;
    if (used > capacity || used > sizeof(reply)) {
        return 0;
    }
    memcpy(response, reply, used);
    return used;
}

#endif
