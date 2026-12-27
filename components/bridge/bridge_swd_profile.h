/*
 * SPDX-FileCopyrightText: 2026 Dbb
 * SPDX-License-Identifier: Apache-2.0
 */

#pragma once

#if BRIDGE_SWD_PROFILE
#include <inttypes.h>

/* Each log is owned by one worker. Capture a bounded window and print once idle. */
typedef struct {
    uint32_t seq;
    uint8_t command;
    int64_t first_us;
    int64_t second_us;
    int64_t third_us;
} bridge_swd_sample_t;

typedef struct {
    size_t count;
    bool reported;
    bridge_swd_sample_t samples[128];
} bridge_swd_profile_t;

static inline void bridge_swd_profile_add(bridge_swd_profile_t *profile,
                                          bridge_swd_sample_t sample)
{
    if (!profile->reported && profile->count < sizeof(profile->samples) / sizeof(profile->samples[0])) {
        profile->samples[profile->count++] = sample;
    }
}

static inline void bridge_swd_profile_report(bridge_swd_profile_t *profile, const char *role)
{
    if (profile->reported || profile->count < sizeof(profile->samples) / sizeof(profile->samples[0])) {
        return;
    }
    profile->reported = true;
    for (size_t i = 0; i < profile->count; ++i) {
        const bridge_swd_sample_t *s = &profile->samples[i];
        ESP_LOGI("swd_profile", "%s seq=%" PRIu32 " cmd=%u us=%" PRId64 ",%" PRId64 ",%" PRId64,
                 role, s->seq, s->command, s->first_us, s->second_us, s->third_us);
    }
}
#endif
