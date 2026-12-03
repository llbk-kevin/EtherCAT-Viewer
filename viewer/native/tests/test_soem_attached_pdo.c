/* Run the pinned SOEM frame builder, reassembly stack and Windows receiver
 * against an in-memory capture device. No system adapter is opened. */
#include <winsock2.h>
#include "ethercat.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

enum change { intact, short_tail, short_primary, bad_command, bad_index, bad_station,
              bad_register, bad_length, missing_successor, bad_declaration, bad_dc, drop_first, echo_dc };
struct packet { struct pcap_pkthdr header; uint8_t data[EC_BUFSIZE]; int consumed; };
static struct packet packets[EC_MAXBUF];
static struct {
    enum change change;
    int frames, polls, attachments, reverse, primary_wkc, aux_wkc, dc_wkc;
} sim;
static int dummy_socket;

static void expect(int value, const char *why)
{
    if (!value) { fprintf(stderr,"%s\n",why); exit(1); }
}
static void put16(uint8_t *p, unsigned value) { p[0]=(uint8_t)value; p[1]=(uint8_t)(value>>8); }
pcap_t *pcap_open(const char *name,int snaplen,int flags,int timeout,struct pcap_rmtauth *auth,char *error)
{
    (void)snaplen; (void)flags; (void)timeout; (void)auth; (void)error;
    expect(strcmp(name,"in-memory")==0,"unexpected capture device");
    return (pcap_t *)&dummy_socket;
}
void pcap_close(pcap_t *p) { expect(p==(pcap_t *)&dummy_socket,"unknown capture handle"); }

int pcap_sendpacket(pcap_t *p, const u_char *data, int length)
{
    struct packet *out;
    uint8_t *rx;
    int off=2, count=0;
    expect(p==(pcap_t *)&dummy_socket && sim.frames<EC_MAXBUF && length<=(EC_MAXECATFRAME-4),"invalid outgoing frame size/count");
    out=&packets[sim.frames++];
    memcpy(out->data,data,length);
    out->header.len=out->header.caplen=length;
    rx=out->data+ETH_HEADERSIZE;
    expect((ecv_le16(rx)&0x07ff)+2==length-ETH_HEADERSIZE,"outgoing declaration differs from actual frame");
    for (;;) {
        const uint16_t word=ecv_le16(rx+off+6);
        const int size=word&0x07ff, next=off+10+size+2, cmd=rx[off];
        expect(++count<=3 && next<=length-(int)ETH_HEADERSIZE && rx[off+1]==rx[3],"invalid outgoing chain");
        if (cmd==EC_CMD_FRMW) {
            uint64_t dc=123456;
            expect(size==8 && ecv_le16(rx+off+4)==ECT_REG_DCSYSTIME,"invalid DC layout");
            if (sim.change!=echo_dc) memcpy(rx+off+10,&dc,8);
            put16(rx+next-2,sim.dc_wkc);
            if (sim.change==bad_dc) rx[off+4]^=1;
        } else if (cmd==EC_CMD_FPRD) {
            expect(ecv_le16(rx+off+2)==0x1003 && ecv_le16(rx+off+4)==0x0130 && size==6,
                   "wrong fixed-position read in outgoing frame");
            ++sim.attachments;
            rx[off+10]=8;
            put16(rx+next-2,sim.aux_wkc);
            switch (sim.change) {
            case short_tail: out->header.caplen=length-1; break;
            case short_primary: out->header.caplen=ETH_HEADERSIZE+EC_HEADERSIZE; break;
            case bad_command: rx[off]=EC_CMD_FPRW; break;
            case bad_index: rx[off+1]^=1; break;
            case bad_station: rx[off+2]^=1; break;
            case bad_register: rx[off+4]^=1; break;
            case bad_length: rx[off+6]^=1; break;
            case missing_successor: rx[9]&=0x7f; break;
            case bad_declaration: put16(rx,ecv_le16(rx)-1); break;
            default: break;
            }
        } else {
            expect(cmd==EC_CMD_LRD || cmd==EC_CMD_LWR || cmd==EC_CMD_LRW,"unexpected wire command");
            memset(rx+off+10,0x37,size);
            put16(rx+next-2,sim.primary_wkc);
        }
        if (!(word&EC_DATAGRAMFOLLOWS)) {
            expect(next==length-(int)ETH_HEADERSIZE,"unannounced trailing datagram");
            break;
        }
        off=next;
    }
    if (sim.change==drop_first && sim.frames==1) out->consumed=1;
    return 0;
}
int pcap_next_ex(pcap_t *p,struct pcap_pkthdr **header,const u_char **data)
{
    expect(p==(pcap_t *)&dummy_socket,"unknown polling handle");
    for (int n=0;n<sim.frames;++n) {
        const int i=sim.reverse ? sim.frames-1-n : n;
        if (!packets[i].consumed) {
            packets[i].consumed=1; ++sim.polls;
            *header=&packets[i].header; *data=packets[i].data; return 1;
        }
    }
    return 0;
}

struct options {
    int attach, block, dc, first_bytes, second_bytes, primary_wkc, aux_wkc, dc_wkc, reverse;
    enum change change;
    int segments, reject, occupied, malformed, overlap;
};
struct result {
    int wkc, frames, polls, attachments, dc_present;
    int64_t dc;
    ecv_pdo_esc_read_t esc;
};
static struct result run(struct options o)
{
    ecx_contextt ctx={0}; ecx_portt port={0}; ec_groupt group={0}; ec_slavet slaves[2]={0}; ec_idxstackT stack={0};
    uint8_t image[EC_BUFSIZE*2]={0}; int64_t dc=-77;
    struct result result={0};
    ecv_pdo_esc_read_t *esc=&result.esc;
    memset(packets,0,sizeof(packets)); memset(&sim,0,sizeof(sim));
    sim.change=o.change; sim.primary_wkc=o.primary_wkc; sim.aux_wkc=o.aux_wkc; sim.dc_wkc=o.dc_wkc; sim.reverse=o.reverse;
    ctx.port=&port; ctx.grouplist=&group; ctx.slavelist=slaves; ctx.idxstack=&stack; ctx.DCtime=&dc;
    group.outputs=image; group.inputs=image+(o.block ? 4 : o.first_bytes+o.second_bytes);
    group.Obytes=o.block ? 4 : o.first_bytes+o.second_bytes; group.Ibytes=o.block ? 4 : 0;
    group.blockLRW=(uint8)o.block; group.IOsegment[0]=o.first_bytes;
    group.IOsegment[1]=o.second_bytes; group.nsegments=o.second_bytes ? 2 : 1;
    group.Ioffset=o.block ? 4 : 0; group.hasdc=(boolean)o.dc; group.DCnext=1; slaves[1].configadr=0x1002;
    if (o.segments) {
        group.nsegments=(uint16)o.segments;
        for (int i=0;i<o.segments;++i) group.IOsegment[i]=8;
        group.Obytes=o.block ? 4 : 8*o.segments;
        group.Ibytes=o.block ? 8*o.segments-4 : 0;
        group.inputs=image+group.Obytes;
    }
    if (o.malformed==1) group.IOsegment[0]=EC_MAXLRWDATA+1;
    if (o.malformed==2) ++group.Obytes;
    if (o.malformed==3) group.Ioffset=99;
    if (o.malformed==4) group.Isegment=group.nsegments;
    if (o.malformed==5) group.outputs=NULL;
    if (o.malformed==6) group.IOsegment[0]=0;
    expect(ecx_setupnic(&port,"in-memory",0)==1,"in-memory port failed");
    esc->station=0x1003; esc->address=0x0130; esc->size=6; esc->deadline_qpc=UINT64_MAX;
    if (o.attach) port.pdo_esc_read=esc;
    if (o.occupied) port.rxbufstat[3]=EC_BUF_TX;
    const int sent=o.overlap ? ecx_send_overlap_processdata(&ctx) : ecx_send_processdata(&ctx);
    if (o.reject) {
        expect(sent==0 && sim.frames==0 && stack.pushed==0 && port.lastidx==0 &&
               (!o.occupied || port.rxbufstat[3]==EC_BUF_TX),"invalid cycle emitted a partial frame or consumed a slot");
        ecx_closenic(&port);
        return result;
    }
    expect(sent==1,"outer SOEM send result changed");
    result.wkc=ecx_receive_processdata(&ctx,1000);
    result.frames=sim.frames; result.polls=sim.polls; result.attachments=sim.attachments;
    result.dc_present=port.pdo_dc_valid; result.dc=dc;
    port.pdo_esc_read=NULL;
    ecx_closenic(&port);
    return result;
}
int main(void)
{
    for (int block=0;block<=1;++block) for (int dc=0;dc<=1;++dc) {
        struct options o={0,block,dc,8,0,3,1,2,1,intact};
        const struct result plain=run(o);
        o.attach=1;
        const struct result joint=run(o);
        expect(joint.frames==plain.frames && joint.frames==(block?2:1) && joint.polls==joint.frames &&
               joint.wkc==plain.wkc && joint.wkc==(block?9:3) && joint.attachments==1 && plain.attachments==0 &&
               joint.esc.state==ECV_ESC_RECEIVED && joint.esc.wkc==1 && joint.esc.data[0]==8 &&
               joint.esc.receive_qpc>=joint.esc.send_qpc && joint.esc.send_qpc>0 &&
               joint.dc_present==dc && joint.dc==(dc?123456:-77),"LRW/LRD/LWR, cached ordering or DC equivalence failed");
    }
    struct options o={1,0,0,EC_MAXLRWDATA,0,8,2,1,0,intact};
    struct result r=run(o);
    expect(r.wkc==8 && r.frames==1 && !r.attachments && r.esc.state==ECV_ESC_PENDING,"full MTU created another frame");
    o.second_bytes=4; o.reverse=1; r=run(o);
    expect(r.wkc==16 && r.frames==2 && r.polls==2 && r.attachments==1 && r.esc.wkc==2,
           "later segment with free space or cached independent WKC was lost");
    o.second_bytes=0; o.first_bytes=EC_MAXLRWDATA-18; o.primary_wkc=0; o.aux_wkc=1; r=run(o);
    expect(r.wkc==0 && r.attachments==1 && r.esc.wkc==1,"exact MTU fit or zero primary WKC was conflated");
    o.first_bytes=8; o.primary_wkc=8; o.aux_wkc=0;
    r=run(o); expect(r.wkc==8 && r.esc.state==ECV_ESC_RECEIVED && r.esc.wkc==0,"attached zero WKC replaced PDO WKC");
    for (enum change c=short_tail;c<=bad_declaration;++c) {
        o.change=c; r=run(o);
        if (c==short_primary || c==missing_successor)
            expect(r.wkc==EC_NOFRAME && r.esc.state==ECV_ESC_APPENDED,"unverifiable PDO prefix was accepted");
        else expect(r.wkc==8 && r.esc.state==ECV_ESC_INVALID,"bad tail changed valid prefix or yielded attached data");
    }
    o.dc=1; o.change=bad_dc; r=run(o);
    expect(r.wkc==8 && !r.dc_present && r.dc==-77 && r.esc.state==ECV_ESC_INVALID,
           "malformed DC chain contaminated PDO, DC or trailing read");
    o.change=intact; o.dc_wkc=0; r=run(o);
    expect(r.wkc==8 && !r.dc_present && r.esc.state==ECV_ESC_RECEIVED,"missing DC receipt hid an independent read");
    o.change=echo_dc; o.dc_wkc=2; r=run(o);
    expect(r.wkc==8 && !r.dc_present && r.dc==-77 && r.esc.state==ECV_ESC_RECEIVED,
           "positive FRMW WKC with unchanged seed supplied a fictitious reference read");
    o.second_bytes=4; o.change=drop_first; r=run(o);
    expect(r.wkc==8 && !r.dc_present && r.esc.state==ECV_ESC_APPENDED,"lost DC segment borrowed another segment receipt");
    struct options boundary={1,0,0,8,0,1,1,1,1,intact};
    boundary.segments=EC_MAXBUF;
    r=run(boundary);
    expect(r.frames==EC_MAXBUF && r.polls==EC_MAXBUF && r.wkc==EC_MAXBUF && r.attachments==1,
           "exactly 16 retained segments were not received in reverse order");
    boundary.reject=1; boundary.occupied=1; run(boundary);
    boundary.occupied=0; ++boundary.segments; run(boundary);
    boundary.overlap=1; run(boundary);
    boundary.overlap=0; boundary.block=1; boundary.segments=EC_MAXBUF; run(boundary);
    --boundary.segments; boundary.reject=0; r=run(boundary);
    expect(r.frames==EC_MAXBUF && r.wkc==EC_MAXBUF+1,"shared input/output segment did not count as two frames");
    boundary.segments=1; boundary.reject=1;
    for (int malformed=1;malformed<=6;++malformed) { boundary.malformed=malformed; run(boundary); }
    struct options dc_full={1,0,1,EC_MAXLRWDATA,0,1,1,1,0,intact};
    dc_full.reject=1; run(dc_full);
    struct { ec_groupt g; uint32_t guard[2]; } mapping={0}, original;
    mapping.guard[0]=0xa5514321; mapping.guard[1]=0x91b401b2;
    expect(ecv_store_segment_tail(&mapping.g,EC_MAXIOSEGMENTS-1,77) && mapping.g.nsegments==EC_MAXIOSEGMENTS,
           "mapper rejected the final valid segment");
    original=mapping; original.g.nsegments=0;
    expect(!ecv_store_segment_tail(&mapping.g,EC_MAXIOSEGMENTS,78) && !memcmp(&mapping,&original,sizeof(mapping)),
           "mapper wrote index 64 into or beyond its segment table");
    puts("SOEM attached ESC ordinary-PDO model passed");
    return 0;
}
