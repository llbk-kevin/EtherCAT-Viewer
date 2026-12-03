#include <winsock2.h>

#include "ethercattype.h"
#include "nicdrv.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

enum { fake_capacity = 8, packet_bytes = 64, requested_timeout_us = 400 };

struct fake_input {
    int result;
    struct pcap_pkthdr header;
    u_char packet[packet_bytes];
};

static struct fake_input inputs[fake_capacity];
static int capture_socket, input_count, poll_count, send_result, send_count;
static int timeout_checks, timeout_check_limit;

static void expect(int condition, const char *message)
{
    if (!condition) {
        fprintf(stderr, "%s\n", message);
        exit(1);
    }
}

pcap_t *pcap_open(const char *source, int snaplen, int flags, int timeout,
                  struct pcap_rmtauth *auth, char *error)
{
    (void)source;
    (void)snaplen;
    (void)flags;
    (void)timeout;
    (void)auth;
    (void)error;
    return (pcap_t *)&capture_socket;
}

void pcap_close(pcap_t *handle)
{
    expect(handle == (pcap_t *)&capture_socket, "closing an unknown fake handle");
}

int pcap_sendpacket(pcap_t *handle, const u_char *data, int length)
{
    expect(handle == (pcap_t *)&capture_socket && data && length > 0, "bad fake send input");
    ++send_count;
    return send_result;
}

int pcap_next_ex(pcap_t *handle, struct pcap_pkthdr **header, const u_char **packet)
{
    const int poll = poll_count++;
    expect(handle == (pcap_t *)&capture_socket, "polling an unknown fake handle");
    if (poll >= input_count) return 0;
    *header = &inputs[poll].header;
    *packet = inputs[poll].packet;
    return inputs[poll].result;
}

void osal_timer_start(osal_timert *timer, uint32 timeout_us)
{
    (void)timer;
    expect(timeout_us == requested_timeout_us, "observation changed the requested timeout");
    timeout_checks = 0;
}

boolean osal_timer_is_expired(osal_timert *timer)
{
    (void)timer;
    return ++timeout_checks >= timeout_check_limit;
}

static void reset_input(void)
{
    memset(inputs, 0, sizeof(inputs));
    input_count = poll_count = send_count = send_result = 0;
    timeout_checks = 0;
    timeout_check_limit = fake_capacity + 1;
}

static struct fake_input *append_input(int result)
{
    expect(input_count < fake_capacity, "fake input limit");
    inputs[input_count].result = result;
    return &inputs[input_count++];
}

static struct fake_input *append_frame(uint8 index, uint8 command, unsigned length, uint16 wkc)
{
    struct fake_input *input = append_input(1);
    const size_t packet_offset = ETH_HEADERSIZE;
    input->header.len = input->header.caplen = packet_bytes;
    input->packet[12] = 0x88;
    input->packet[13] = 0xa4;
    input->packet[packet_offset] = (uint8)length;
    input->packet[packet_offset + 1] = 0x10;
    input->packet[packet_offset + EC_CMDOFFSET] = command;
    input->packet[packet_offset + EC_CMDOFFSET + 1] = index;
    input->packet[packet_offset + length] = (uint8)wkc;
    input->packet[packet_offset + length + 1] = (uint8)(wkc >> 8);
    return input;
}

static uint8 reserve_tx(ecx_portt *port)
{
    const uint8 index = ecx_getindex(port);
    port->txbuflength[index] = ETH_HEADERSIZE + EC_HEADERSIZE + 2 + EC_WKCSIZE;
    port->txbuf[index][ETH_HEADERSIZE + EC_CMDOFFSET] = EC_CMD_LRW;
    return index;
}

static void compare_receive(soem_pdo_trace_t *trace)
{
    ecx_portt port = {0};
    uint8 requested, buffered;
    struct fake_input *input;
    reset_input();
    expect(ecx_setupnic(&port, "fake", 0) == 1 && port.pdo_trace == NULL,
           "the default NIC observer is not detached");
    port.pdo_trace = trace;
    requested = reserve_tx(&port);
    buffered = reserve_tx(&port);
    expect(ecx_outframe_red(&port, requested) == 0 && ecx_outframe_red(&port, buffered) == 0,
           "fake send acknowledgement changed");

    append_input(0);
    append_input(PCAP_ERROR);
    append_input(PCAP_ERROR_BREAK);
    append_frame(requested, EC_CMD_LRW, EC_HEADERSIZE + 2, 0)->packet[13] = 0;
    append_frame(buffered, EC_CMD_LRW, EC_HEADERSIZE + 2, 9);
    input = append_frame(requested, EC_CMD_BRD, EC_HEADERSIZE + 1, 10);
    // A short capture cannot supply the requested WKC, even if the backing
    // fixture happens to contain additional bytes. The following full reply can.
    input->header.caplen = ETH_HEADERSIZE + EC_HEADERSIZE + 1;
    append_frame(requested, EC_CMD_LRW, EC_HEADERSIZE + 2, 7);
    expect(ecx_waitinframe(&port, requested, requested_timeout_us) == 7 &&
           port.rxbufstat[requested] == EC_BUF_COMPLETE && port.rxbufstat[buffered] == EC_BUF_RCVD &&
           timeout_checks == 6 && poll_count == 7,
           "truncated capture supplied a WKC or valid following reply was lost");
    if (trace) {
        expect(trace->tx_count == 2 && trace->tx_index[0] == requested && trace->tx_index[1] == buffered &&
               trace->tx_result[0] == 0 && trace->tx_result[1] == 0,
               "per-frame raw send evidence is incomplete");
        expect(trace->rx_zero == 1 && trace->rx_negative == 2 && trace->rx_positive == 4 &&
               trace->rx_last_negative == PCAP_ERROR_BREAK && trace->rx_pcap_errors == 1 &&
               trace->rx_wrong_ethertype == 1 && trace->rx_wrong_index == 1 && trace->rx_wrong_cmd == 1 &&
               trace->rx_match == 1 && trace->rx_bad_length == 1 && trace->rx_timeout == 0,
               "pcap returns, transport mismatch counts or command evidence were conflated");
        expect(trace->flags == (SOEM_PDO_TRACE_ACTIVE | SOEM_PDO_TRACE_RX_TRUNCATED |
                    SOEM_PDO_TRACE_RX_LENGTH_MISMATCH | SOEM_PDO_TRACE_RX_BAD_ENVELOPE) &&
               trace->last_wait_begin_qpc > 0 && trace->last_match_qpc >= trace->last_wait_begin_qpc &&
               trace->last_wait_end_qpc >= trace->last_match_qpc,
               "matching QPC or distinct length flags are missing");
    }
    expect(ecx_waitinframe(&port, buffered, requested_timeout_us) == 9 && poll_count == 7 && timeout_checks == 0,
           "an already buffered reply started another pcap poll");
    if (trace)
        expect(trace->rx_match == 2 && (trace->flags & SOEM_PDO_TRACE_LAST_MATCH_BUFFERED) &&
               trace->last_match_qpc >= trace->last_wait_begin_qpc && trace->last_wait_end_qpc >= trace->last_match_qpc,
               "buffered reply acceptance evidence is missing");
    ecx_closenic(&port);
}

static void timeout_after_failed_send(void)
{
    ecx_portt port = {0};
    soem_pdo_trace_t trace = {0};
    uint8 index;
    reset_input();
    expect(ecx_setupnic(&port, "fake", 0) == 1, "fake NIC setup failed");
    port.pdo_trace = &trace;
    index = reserve_tx(&port);
    send_result = PCAP_ERROR;
    expect(ecx_outframe(&port, index, 0) == PCAP_ERROR && port.rxbufstat[index] == EC_BUF_EMPTY,
           "the observer changed a raw send failure or its slot release");
    timeout_check_limit = 3;
    expect(ecx_waitinframe(&port, index, requested_timeout_us) == EC_NOFRAME && poll_count == 3,
           "timeout gained or lost an original polling attempt");
    expect(trace.tx_count == 1 && trace.tx_index[0] == index && trace.tx_result[0] == PCAP_ERROR &&
           trace.rx_zero == 3 && trace.rx_positive == 0 && trace.rx_negative == 0 &&
           trace.rx_match == 0 && trace.last_match_qpc == 0 && trace.rx_timeout == 1 &&
           trace.last_wait_begin_qpc > 0 && trace.last_wait_end_qpc >= trace.last_wait_begin_qpc &&
           trace.max_timeout_elapsed_qpc == trace.last_wait_end_qpc - trace.last_wait_begin_qpc,
           "send failure was confused with a read error or wait expiration timing was lost");

    for (unsigned i = 0; i < SOEM_PDO_TRACE_TX_CAPACITY; ++i)
        expect(ecx_outframe(&port, index, 0) == PCAP_ERROR, "overflow changed a raw send result");
    expect(trace.tx_count == SOEM_PDO_TRACE_TX_CAPACITY + 1 &&
           trace.tx_result[SOEM_PDO_TRACE_TX_CAPACITY - 1] == PCAP_ERROR &&
           trace.tx_index[SOEM_PDO_TRACE_TX_CAPACITY - 1] == index &&
           (trace.flags & SOEM_PDO_TRACE_TX_OVERFLOW), "send trace overflow is not visible");

    port.pdo_trace = NULL;
    {
        const soem_pdo_trace_t saved = trace;
        expect(ecx_outframe(&port, index, 0) == PCAP_ERROR &&
               ecx_waitinframe(&port, index, requested_timeout_us) == EC_NOFRAME &&
               memcmp(&trace, &saved, sizeof(trace)) == 0,
               "a detached observer was written or changed the transport result");
    }
    ecx_closenic(&port);
}

int main(void)
{
    soem_pdo_trace_t trace = {0};
    compare_receive(NULL);
    compare_receive(&trace);
    timeout_after_failed_send();
    puts("SOEM Windows PDO observer model passed");
    return 0;
}
