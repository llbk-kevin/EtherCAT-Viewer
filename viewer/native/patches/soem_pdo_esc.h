#ifndef VIEWER_SOEM_PDO_ESC_H
#define VIEWER_SOEM_PDO_ESC_H

#include <stdint.h>
#include <string.h>

/* One ephemeral, owner-thread FPRD in an existing ordinary process-data frame.
 * QPC timestamps are raw ticks at the selected send and first accepted arrival. */
enum { ECV_ESC_PENDING, ECV_ESC_APPENDED, ECV_ESC_INVALID, ECV_ESC_RECEIVED, ECV_ESC_LATE };
typedef struct {
    uint16_t station, address, size, data_offset;
    uint8_t index, state;
    uint16_t wkc, captured, declared;
    uint32_t caplen, wirelen;
    uint64_t deadline_qpc, send_qpc, receive_qpc;
    uint8_t data[16];
} ecv_pdo_esc_read_t;

static inline uint16_t ecv_le16(const uint8_t *data)
{
    return (uint16_t)(data[0] | ((uint16_t)data[1] << 8));
}

/* Indices are offsets from the EtherCAT header, after stripping Ethernet.
 * Check command, index, ADP, ADO, payload size and successor bit. The IRQ
 * field and the circulating bit can be updated by slaves. */
static inline int ecv_matching_datagram(const uint8_t *rx, int available, const uint8_t *tx,
                                       int sent, int command_offset, int size)
{
    if (command_offset < 2 || size < 0 || command_offset + 10 + size + 2 > available ||
        command_offset + 10 + size + 2 > sent) return 0;
    return memcmp(rx + command_offset, tx + command_offset, 6) == 0 &&
           (ecv_le16(tx + command_offset + 6) & 0x07ff) == size &&
           ((ecv_le16(rx + command_offset + 6) ^ ecv_le16(tx + command_offset + 6)) & 0x87ff) == 0;
}

/* Limit every subsequent read by both the returned capture and declared size.
 * Windows Npcap supplies ordinary Ethernet frames without VLAN insertion here. */
static inline int ecv_visible(const uint8_t *rx, int captured)
{
    if (captured < 2 || (ecv_le16(rx) & 0xf800) != 0x1000) return 0;
    const int declared = (ecv_le16(rx) & 0x07ff) + 2;
    return declared < captured ? declared : captured;
}
#endif
