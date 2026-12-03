#ifndef VIEWER_SOEM_PDO_TRACE_H
#define VIEWER_SOEM_PDO_TRACE_H

#include <stddef.h>
#include <stdint.h>

/* C ABI for the optional Windows SOEM observation record. Zero-initialize once
 * per plain PDO exchange before binding it to the owner thread's ecx_portt. */
enum {
    SOEM_PDO_TRACE_ACTIVE = 1u,
    SOEM_PDO_TRACE_TX_OVERFLOW = 2u,
    SOEM_PDO_TRACE_LAST_MATCH_BUFFERED = 4u,
    SOEM_PDO_TRACE_RX_TRUNCATED = 8u,
    SOEM_PDO_TRACE_RX_LENGTH_MISMATCH = 16u,
    SOEM_PDO_TRACE_RX_BAD_ENVELOPE = 32u,
    SOEM_PDO_TRACE_TX_CAPACITY = 16
};

typedef struct {
    uint64_t last_match_qpc;
    uint64_t last_wait_begin_qpc;
    uint64_t last_wait_end_qpc;
    uint64_t max_timeout_elapsed_qpc;
    uint32_t flags;
    uint32_t tx_count;
    uint32_t rx_zero;
    uint32_t rx_negative;
    uint32_t rx_positive;
    uint32_t rx_wrong_index;
    uint32_t rx_wrong_ethertype;
    uint32_t rx_bad_length;
    uint32_t rx_wrong_cmd;
    uint32_t rx_pcap_errors;
    int32_t rx_last_negative;
    uint16_t rx_match;
    uint16_t rx_timeout;
    int32_t tx_result[SOEM_PDO_TRACE_TX_CAPACITY];
    uint8_t tx_index[SOEM_PDO_TRACE_TX_CAPACITY];
} soem_pdo_trace_t;

#ifdef __cplusplus
static_assert(sizeof(soem_pdo_trace_t) == 160);
static_assert(offsetof(soem_pdo_trace_t, tx_result) == 80);
static_assert(offsetof(soem_pdo_trace_t, tx_index) == 144);
#else
_Static_assert(sizeof(soem_pdo_trace_t) == 160, "SOEM PDO trace size");
_Static_assert(offsetof(soem_pdo_trace_t, tx_result) == 80, "SOEM PDO trace results offset");
_Static_assert(offsetof(soem_pdo_trace_t, tx_index) == 144, "SOEM PDO trace index offset");
#endif

#endif
