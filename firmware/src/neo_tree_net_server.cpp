#include "neo_tree_net_server.hpp"
#include "neotree/effect.hpp"
#include "neotree/geometry.hpp"
#include "neotree/modes.hpp"

#include <stdio.h>
#include <cstring>

#include "pico/cyw43_arch.h"
#include "pico/rand.h"
#include "lwip/tcp.h"
#include "lwip/udp.h"
#include "lwip/ip_addr.h"
#include "lwip/apps/mdns.h"
#include "lwip/memp.h"
#include "lwip/stats.h"

#include "neo_tree_command_queue.hpp"
#include "neo_tree_engine.hpp"
#include "neo_tree_protocol.hpp"
#include "neo_tree_status.hpp"
#include "neo_tree_event_log.hpp"

// Everything below except net_server_start()/net_server_poll() runs as lwIP
// callbacks, which in threadsafe_background mode execute in a low-priority
// IRQ on core1. No printf from there - it could block on the stdio mutex held
// by core1's own loop - so connection events go through event_log and are
// printed by net_server_poll() instead.

// Dead clients (a phone that went to sleep or left WiFi) are detected by TCP
// keepalive: first probe after 10s idle, then every 2s, dropped after 3
// unanswered - ~16s worst case.
static const u32_t keepalive_idle_ms = 10'000;
static const u32_t keepalive_interval_ms = 2'000;
static const u32_t keepalive_count = 3;

// Room for ~25 queued ACKs - far more than a client waiting on each reply can
// ever have outstanding.
static const size_t pending_max = 128;

// SUBSCRIBE flags, and the least time between pushes (a slider drag changes
// the scene every frame; phones need a few updates a second at most).
static const uint8_t subscribe_scene = 0x01;
static const uint8_t subscribe_library = 0x02;
static const uint8_t subscribe_positions = 0x04;   // only on change: HELLO carries the fingerprint
static const uint64_t push_interval_us = 200'000;

struct client_slot
{
    struct tcp_pcb *pcb;  // nullptr = free
    uint8_t header[2];    // length prefix being assembled
    uint8_t header_have;
    uint16_t msg_len;
    uint16_t msg_have;
    bool discarding;      // skipping an oversized message's payload
    uint64_t last_rx_us;
    uint8_t msg[command_max_len];
    // Replies lwIP couldn't take yet (tcp_write ERR_MEM), in order, retried
    // from the sent/poll callbacks. A dropped reply would desync the client -
    // it pairs each ACK with its command - so they're never dropped: if this
    // overflows the client isn't reading, and the connection is closed.
    uint8_t pending[pending_max];
    uint16_t pending_len;
    bool overflowed;
    // SUBSCRIBE: what this client is pushed, what it was last sent, and
    // what it must be sent regardless (just subscribed).
    uint8_t subscribed;
    uint8_t push_now;
    uint32_t scene_rev_sent;
    uint32_t library_rev_sent;
    uint32_t positions_crc_sent;   // the fingerprint this client last heard (HELLO or a push)
    // The UDP stream: this connection's token (from its HELLO) and the
    // newest sequence number seen.
    uint32_t stream_token;
    uint16_t stream_seq;
    bool stream_seen;
    // FRAMES: this client's stream (0 = not streaming; one client at a
    // time), when the next frame is due, and the last frame number sent.
    uint32_t frames_interval_us;
    uint64_t frames_due_us;
    uint32_t frames_sent;
};

static client_slot clients[net_server_max_clients];
static struct tcp_pcb *listen_pcb = nullptr;
static struct udp_pcb *stream_pcb = nullptr;
static volatile bool push_requested = false;   // a client just subscribed
static volatile bool frames_streaming = false;  // some client's frames_interval_us != 0
static volatile uint32_t commands_received = 0;
static volatile net_server_diag_t diag = {};

// ---- event log: single producer (lwIP IRQ) / single consumer (core1 loop),
// both on core1, so volatile indices are enough ----

enum class net_event_type : uint8_t
{
    CONNECTED,
    DISCONNECTED,
    EVICTED,   // slot taken over by a new client because all were in use
    ERRORED,   // connection reset / keepalive timeout
    OVERFLOWED,   // closed: its reply backlog overflowed (client not reading)
};

struct net_event
{
    net_event_type type;
    uint8_t slot;
    ip_addr_t addr;
    u16_t port;
};

static const uint32_t event_log_size = 16;
static net_event event_log[event_log_size];
static volatile uint32_t event_head = 0;  // written by IRQ
static volatile uint32_t event_tail = 0;  // written by loop

static void log_event(net_event_type type, uint8_t slot, const ip_addr_t *addr, u16_t port)
{
    uint32_t next = (event_head + 1) % event_log_size;
    if (next == event_tail)
    {
        return;  // full - drop rather than block in IRQ context
    }
    event_log[event_head].type = type;
    event_log[event_head].slot = slot;
    ip_addr_copy(event_log[event_head].addr, *addr);
    event_log[event_head].port = port;
    event_head = next;
}

// ---- helpers ----

static uint8_t slot_index(const client_slot *c)
{
    return static_cast<uint8_t>(c - clients);
}

// Hands the client's pending bytes to lwIP. tcp_write is all-or-nothing, so
// on ERR_MEM they simply stay pending for the next attempt.
static void write_pending(client_slot *c)
{
    if (c->pending_len == 0)
    {
        return;
    }
    err_t err = tcp_write(c->pcb, c->pending, c->pending_len, TCP_WRITE_FLAG_COPY);
    if (err == ERR_OK)
    {
        c->pending_len = 0;
    }
    else if (err != ERR_MEM)
    {
        diag.write_failures = diag.write_failures + 1;
        diag.last_write_error = err;
    }
}

static void flush(struct tcp_pcb *pcb)
{
    if (tcp_output(pcb) != ERR_OK)
    {
        diag.output_failures = diag.output_failures + 1;
    }
}

static void send_frame(client_slot *c, const uint8_t *payload, uint16_t len)
{
    uint8_t frame[2 + 16];
    frame[0] = len & 0xFF;
    frame[1] = len >> 8;
    memcpy(frame + 2, payload, len);
    // Straight to lwIP unless earlier replies are still waiting (order must
    // be kept) or lwIP is out of memory; then queue it for write_pending().
    if (c->pending_len == 0)
    {
        err_t err = tcp_write(c->pcb, frame, 2 + len, TCP_WRITE_FLAG_COPY);
        if (err == ERR_OK)
        {
            return;
        }
        if (err != ERR_MEM)
        {
            diag.write_failures = diag.write_failures + 1;
            diag.last_write_error = err;
            return;
        }
    }
    diag.writes_deferred = diag.writes_deferred + 1;
    if (c->pending_len + 2 + len > pending_max)
    {
        c->overflowed = true;   // closed by the next callback that can safely do it
        return;
    }
    memcpy(c->pending + c->pending_len, frame, 2 + len);
    c->pending_len += 2 + len;
}

static void send_ack(client_slot *c, uint8_t cmd_type, net_status status)
{
    uint8_t ack[3] = {static_cast<uint8_t>(net_reply_type::ACK), cmd_type, static_cast<uint8_t>(status)};
    send_frame(c, ack, sizeof(ack));
}

// A connection that's ending: what it owned in the engine goes (direct
// control), queued after its own commands so none of them outlive it.
static void release_client(client_slot *c)
{
    const uint8_t client_id = slot_index(c) + 1;
    engine_host_forget_owner(engine_host_owner_network(client_id));
    const uint8_t kill_all[2] = {static_cast<uint8_t>(serial_msg_type::ENTITY_KILL), 0xFF};
    command_queue_push(command_source::network, client_id, kill_all, sizeof(kill_all));
}

static void reset_slot(client_slot *c)
{
    c->pcb = nullptr;
    c->header_have = 0;
    c->msg_len = 0;
    c->msg_have = 0;
    c->discarding = false;
    c->pending_len = 0;
    c->overflowed = false;
    c->subscribed = 0;
    c->push_now = 0;
    c->stream_token = 0;
    c->stream_seen = false;
    if (c->frames_interval_us != 0)
    {
        c->frames_interval_us = 0;
        frames_streaming = false;
    }
}

static void detach_callbacks(struct tcp_pcb *pcb)
{
    tcp_arg(pcb, nullptr);
    tcp_recv(pcb, nullptr);
    tcp_err(pcb, nullptr);
    tcp_sent(pcb, nullptr);
    tcp_poll(pcb, nullptr, 0);
}

// Detaches callbacks and closes. Returns ERR_ABRT if it had to abort, which
// the caller must propagate if it's inside one of that pcb's callbacks.
static err_t close_client(client_slot *c)
{
    struct tcp_pcb *pcb = c->pcb;
    release_client(c);
    reset_slot(c);
    detach_callbacks(pcb);
    if (tcp_close(pcb) != ERR_OK)
    {
        tcp_abort(pcb);
        return ERR_ABRT;
    }
    return ERR_OK;
}

// A client whose reply backlog overflowed isn't reading - drop it (it can
// reconnect) rather than silently lose replies it would pair with commands.
// Call only from one of its pcb's callbacks; returns ERR_ABRT for them to
// propagate.
static err_t drop_overflowed_client(client_slot *c)
{
    diag.overflow_closes = diag.overflow_closes + 1;
    log_event(net_event_type::OVERFLOWED, slot_index(c), &c->pcb->remote_ip, c->pcb->remote_port);
    struct tcp_pcb *pcb = c->pcb;
    release_client(c);
    reset_slot(c);
    detach_callbacks(pcb);
    tcp_abort(pcb);
    return ERR_ABRT;
}

// Builds a JSON frame ([len][type][JSON]) of the given reply type into frame
// (3 + net_reply_json_max bytes) and sends it in one all-or-nothing tcp_write,
// so a partial frame can never corrupt the stream. Not while ACKs are
// backlogged, so it can't starve them. Returns false if it couldn't go now.
static bool send_json(client_slot *c, net_reply_type type, uint8_t *frame, uint16_t arg = 0)
{
    char *json = reinterpret_cast<char *>(frame + 3);
    size_t json_len = 0;
    if (c->pending_len != 0)
    {
        return false;   // before building: FX takes its reply
    }
    switch (type)
    {
    case net_reply_type::STATUS: json_len = status_build_json(json, status_json_max); break;
    // The built-in modes: static data, safe to read from core1.
    case net_reply_type::DESCRIBE: json_len = neotree::describe_modes(json, net_reply_json_max); break;
    // Snapshots core0 publishes.
    case net_reply_type::SCENE: json_len = engine_host_scene_json(json, status_json_max); break;
    case net_reply_type::LIBRARY: json_len = engine_host_library_json(json, status_json_max); break;
    case net_reply_type::SCHEDULE: json_len = engine_host_schedule_json(json, net_reply_json_max); break;
    // The effect schema: static data. arg = the section.
    case net_reply_type::FX_SCHEMA:
        json_len = neotree::effect_schema_json(static_cast<neotree::EffectSection>(arg), json, net_reply_json_max);
        break;
    // The reply core0 built for this client (FX_GET).
    case net_reply_type::FX: json_len = engine_host_take_fx_reply(json, net_reply_json_max); break;
    // Binary, not JSON: a page of LED positions from LED arg on.
    case net_reply_type::POSITIONS: json_len = engine_host_positions(frame + 3, net_reply_json_max, arg); break;
    default: return false;
    }
    size_t payload_len = 1 + json_len;
    frame[0] = payload_len & 0xFF;
    frame[1] = payload_len >> 8;
    frame[2] = static_cast<uint8_t>(type);
    return c->pending_len == 0 && tcp_write(c->pcb, frame, 2 + payload_len, TCP_WRITE_FLAG_COPY) == ERR_OK;
}

// Answers STATUS_REQUEST, DESCRIBE, LIBRARY, POSITIONS ... right here on core1 - they
// don't touch core0's state machine, so they aren't queued. If the reply
// can't go now it's dropped (the client asks again).
static void send_reply(client_slot *c, net_reply_type type, uint16_t arg = 0)
{
    static uint8_t frame[3 + net_reply_json_max];   // static: IRQ context, one core
    if (!send_json(c, type, frame, arg))
    {
        diag.status_dropped = diag.status_dropped + 1;
    }
}

static net_status handle_command(client_slot *c)
{
    uint8_t type = c->msg[0];
    if (type >= serial_msg_type_count)
    {
        return net_status::UNKNOWN_TYPE;
    }
    if (type == static_cast<uint8_t>(serial_msg_type::WIFI_CRED_CHUNK) ||
        type == static_cast<uint8_t>(serial_msg_type::WIFI_CRED_COMMIT))
    {
        return net_status::NOT_ALLOWED;
    }
    if (!protocol_msg_len_ok(c->msg, c->msg_len))
    {
        return net_status::BAD_LENGTH;
    }
    if (type == static_cast<uint8_t>(serial_msg_type::STATUS_REQUEST))
    {
        send_reply(c, net_reply_type::STATUS);   // then the usual ACK, so every command still gets one
        return net_status::QUEUED;
    }
    if (type == static_cast<uint8_t>(serial_msg_type::DESCRIBE))
    {
        send_reply(c, net_reply_type::DESCRIBE);
        return net_status::QUEUED;
    }
    if (type == static_cast<uint8_t>(serial_msg_type::LIBRARY))
    {
        send_reply(c, net_reply_type::LIBRARY);
        send_reply(c, net_reply_type::SCHEDULE);
        return net_status::QUEUED;
    }
    if (type == static_cast<uint8_t>(serial_msg_type::SCHEDULE))
    {
        send_reply(c, net_reply_type::SCHEDULE);
        return net_status::QUEUED;
    }
    if (type == static_cast<uint8_t>(serial_msg_type::FX_SCHEMA))
    {
        send_reply(c, net_reply_type::FX_SCHEMA, c->msg[1]);
        return net_status::QUEUED;
    }
    if (type == static_cast<uint8_t>(serial_msg_type::POSITIONS))
    {
        send_reply(c, net_reply_type::POSITIONS, static_cast<uint16_t>(c->msg[1] | (c->msg[2] << 8)));
        return net_status::QUEUED;
    }
    if (type == static_cast<uint8_t>(serial_msg_type::FRAMES))
    {
        // One stream at a time: this client takes it over.
        const uint8_t fps = c->msg[1] < frames_fps_max ? c->msg[1] : frames_fps_max;
        for (auto &other : clients)
        {
            other.frames_interval_us = 0;
        }
        if (fps != 0)
        {
            c->frames_interval_us = 1'000'000u / fps;
            c->frames_due_us = time_us_64();
            c->frames_sent = 0;
        }
        frames_streaming = fps != 0;
        return net_status::QUEUED;
    }
    if (type == static_cast<uint8_t>(serial_msg_type::SUBSCRIBE))
    {
        // Pushed from core1's loop (net_server_poll), starting with both now.
        c->subscribed = c->msg[1] & (subscribe_scene | subscribe_library | subscribe_positions);
        c->push_now = c->subscribed & ~subscribe_positions;
        push_requested = true;
        return net_status::QUEUED;
    }
    if (!command_queue_push(command_source::network, slot_index(c) + 1, c->msg, c->msg_len))
    {
        return net_status::QUEUE_FULL;
    }
    return net_status::QUEUED;
}

// Feeds received bytes through the length-prefix framing state machine.
static void consume_bytes(client_slot *c, const uint8_t *data, size_t len)
{
    for (size_t i = 0; i < len; i++)
    {
        if (c->header_have < 2)
        {
            c->header[c->header_have++] = data[i];
            if (c->header_have == 2)
            {
                c->msg_len = c->header[0] | (c->header[1] << 8);
                c->msg_have = 0;
                c->discarding = (c->msg_len == 0 || c->msg_len > command_max_len);
                if (c->msg_len == 0)
                {
                    send_ack(c, 0xFF, net_status::BAD_LENGTH);
                    c->header_have = 0;
                }
            }
            continue;
        }
        if (!c->discarding)
        {
            c->msg[c->msg_have] = data[i];
        }
        c->msg_have++;
        if (c->msg_have == c->msg_len)
        {
            if (c->discarding)
            {
                // Can't trust byte 0 of a message we didn't keep - report 0xFF.
                send_ack(c, 0xFF, net_status::BAD_LENGTH);
            }
            else
            {
                commands_received = commands_received + 1;
                send_ack(c, c->msg[0], handle_command(c));
            }
            c->header_have = 0;
        }
    }
}

// ---- lwIP callbacks ----

static void on_err(void *arg, err_t err)
{
    // lwIP has already freed the pcb.
    client_slot *c = static_cast<client_slot *>(arg);
    if (c != nullptr)
    {
        log_event(net_event_type::ERRORED, slot_index(c), IP_ADDR_ANY, 0);
        release_client(c);
        reset_slot(c);
    }
}

static err_t on_recv(void *arg, struct tcp_pcb *pcb, struct pbuf *p, err_t err)
{
    client_slot *c = static_cast<client_slot *>(arg);
    if (p == nullptr)
    {
        // Remote closed.
        log_event(net_event_type::DISCONNECTED, slot_index(c), &pcb->remote_ip, pcb->remote_port);
        return close_client(c);
    }
    if (err != ERR_OK)
    {
        pbuf_free(p);
        return err;
    }
    c->last_rx_us = time_us_64();
    for (struct pbuf *q = p; q != nullptr; q = q->next)
    {
        consume_bytes(c, static_cast<const uint8_t *>(q->payload), q->len);
    }
    tcp_recved(pcb, p->tot_len);
    pbuf_free(p);
    if (c->overflowed)
    {
        return drop_overflowed_client(c);
    }
    flush(pcb);
    return ERR_OK;
}

// Retries replies deferred by ERR_MEM: on_sent fires as the client
// acknowledges data (freeing lwIP memory), on_poll every second as a backstop.
static err_t retry_pending(void *arg, struct tcp_pcb *pcb)
{
    client_slot *c = static_cast<client_slot *>(arg);
    if (c == nullptr)
    {
        return ERR_OK;
    }
    if (c->overflowed)
    {
        return drop_overflowed_client(c);
    }
    if (c->pending_len > 0)
    {
        write_pending(c);
        flush(pcb);
    }
    return ERR_OK;
}

static err_t on_sent(void *arg, struct tcp_pcb *pcb, u16_t len)
{
    return retry_pending(arg, pcb);
}

static err_t on_poll(void *arg, struct tcp_pcb *pcb)
{
    return retry_pending(arg, pcb);
}

static err_t on_accept(void *arg, struct tcp_pcb *newpcb, err_t err)
{
    if (err != ERR_OK || newpcb == nullptr)
    {
        diag.accept_errors = diag.accept_errors + 1;
        return ERR_VAL;
    }
    diag.accepts = diag.accepts + 1;
    client_slot *c = nullptr;
    for (auto &slot : clients)
    {
        if (slot.pcb == nullptr)
        {
            c = &slot;
            break;
        }
    }
    if (c == nullptr)
    {
        // All slots busy: most likely some are phones that went to sleep
        // and haven't timed out yet. Evict the one idle longest so a phone
        // that just woke up is never locked out.
        c = &clients[0];
        for (auto &slot : clients)
        {
            if (slot.last_rx_us < c->last_rx_us)
            {
                c = &slot;
            }
        }
        log_event(net_event_type::EVICTED, slot_index(c), &c->pcb->remote_ip, c->pcb->remote_port);
        struct tcp_pcb *old = c->pcb;
        release_client(c);
        reset_slot(c);
        detach_callbacks(old);
        tcp_abort(old);
    }

    reset_slot(c);
    c->pcb = newpcb;
    c->last_rx_us = time_us_64();
    tcp_arg(newpcb, c);
    tcp_recv(newpcb, on_recv);
    tcp_err(newpcb, on_err);
    tcp_sent(newpcb, on_sent);
    tcp_poll(newpcb, on_poll, 2);   // interval in 500ms ticks
    // Commands are tiny and latency matters more than packet count.
    tcp_nagle_disable(newpcb);
    newpcb->so_options |= SOF_KEEPALIVE;
    newpcb->keep_idle = keepalive_idle_ms;
    newpcb->keep_intvl = keepalive_interval_ms;
    newpcb->keep_cnt = keepalive_count;

    c->stream_token = get_rand_32() | 1u;   // never 0: 0 marks a free slot
    const uint32_t token = c->stream_token;
    const uint32_t crc = engine_host_positions_crc();
    c->positions_crc_sent = crc;
    uint8_t hello[11] = {static_cast<uint8_t>(net_reply_type::HELLO), net_protocol_version,
                         static_cast<uint8_t>(tree_output_enabled ? hello_flag_output_on : 0),
                         static_cast<uint8_t>(token), static_cast<uint8_t>(token >> 8),
                         static_cast<uint8_t>(token >> 16), static_cast<uint8_t>(token >> 24),
                         static_cast<uint8_t>(crc), static_cast<uint8_t>(crc >> 8),
                         static_cast<uint8_t>(crc >> 16), static_cast<uint8_t>(crc >> 24)};
    send_frame(c, hello, sizeof(hello));
    flush(newpcb);
    log_event(net_event_type::CONNECTED, slot_index(c), &newpcb->remote_ip, newpcb->remote_port);
    return ERR_OK;
}

// The stream channel (see neo_tree_net_server.hpp): a datagram is
// ['N'][1][token u32][seq u16][BRUSH message]. lwIP IRQ context on core1.
static void on_stream(void *arg, struct udp_pcb *pcb, struct pbuf *p, const ip_addr_t *addr, u16_t port)
{
    constexpr size_t header = 8;
    uint8_t d[header + brush_len];
    const size_t n = pbuf_copy_partial(p, d, sizeof(d), 0);
    const size_t total = p->tot_len;
    pbuf_free(p);
    if (n != total || n != sizeof(d) || d[0] != 'N' || d[1] != 1 ||
        d[header] != static_cast<uint8_t>(serial_msg_type::BRUSH))
    {
        diag.stream_bad = diag.stream_bad + 1;
        return;
    }
    const uint32_t token = d[2] | (d[3] << 8) | (d[4] << 16) | (static_cast<uint32_t>(d[5]) << 24);
    const uint16_t seq = static_cast<uint16_t>(d[6] | (d[7] << 8));
    for (auto &c : clients)
    {
        if (c.pcb == nullptr || c.stream_token != token)
        {
            continue;
        }
        // Newest wins: anything not after the newest seen is stale (wraps at 16 bits).
        if (c.stream_seen && static_cast<int16_t>(seq - c.stream_seq) <= 0)
        {
            diag.stream_old = diag.stream_old + 1;
            return;
        }
        c.stream_seq = seq;
        c.stream_seen = true;
        diag.stream_rx = diag.stream_rx + 1;
        engine_host_stream_brush(engine_host_owner_network(slot_index(&c) + 1), d + header);
        return;
    }
    diag.stream_bad = diag.stream_bad + 1;
}

// TXT record: lets a client check the protocol version before connecting.
static void mdns_txt(struct mdns_service *service, void *txt_userdata)
{
    char txt[16];
    int n = snprintf(txt, sizeof(txt), "proto=%u", net_protocol_version);
    mdns_resp_add_service_txtitem(service, txt, static_cast<u8_t>(n));
}

// ---- public ----

bool net_server_start()
{
    for (auto &slot : clients)
    {
        reset_slot(&slot);
    }
    cyw43_arch_lwip_begin();
    struct tcp_pcb *pcb = tcp_new_ip_type(IPADDR_TYPE_ANY);
    bool ok = pcb != nullptr && tcp_bind(pcb, IP_ANY_TYPE, net_server_port) == ERR_OK;
    if (ok)
    {
        listen_pcb = tcp_listen_with_backlog(pcb, net_server_max_clients);
        ok = listen_pcb != nullptr;
        if (ok)
        {
            tcp_accept(listen_pcb, on_accept);
        }
    }
    else if (pcb != nullptr)
    {
        tcp_close(pcb);
    }
    if (ok)
    {
        stream_pcb = udp_new_ip_type(IPADDR_TYPE_ANY);
        if (stream_pcb != nullptr && udp_bind(stream_pcb, IP_ANY_TYPE, net_stream_port) == ERR_OK)
        {
            udp_recv(stream_pcb, on_stream, nullptr);
        }
        else
        {
            printf("net: stream channel FAILED to start on UDP port %u\n", net_stream_port);
        }
    }
    // Discovery: <hostname>.local plus a _neotree._tcp service record that
    // points at the command port. Announces automatically each time the link
    // comes up (MDNS_RESP_USENETIF_EXTCALLBACK).
    bool mdns_ok = false;
    if (ok)
    {
        struct netif *sta = &cyw43_state.netif[CYW43_ITF_STA];
        mdns_resp_init();
        mdns_ok = mdns_resp_add_netif(sta, CYW43_HOST_NAME) == ERR_OK &&
                  mdns_resp_add_service(sta, "neotree", "_neotree", DNSSD_PROTO_TCP, net_server_port,
                                        mdns_txt, nullptr) >= 0;
    }
    cyw43_arch_lwip_end();
    printf("net: command server %s on port %u, mDNS %s (%s.local, _neotree._tcp)\n",
           ok ? "listening" : "FAILED to start", net_server_port, mdns_ok ? "on" : "FAILED", CYW43_HOST_NAME);
    return ok;
}

// Pushes the scene and library to subscribed clients when they change.
// core1 loop context, so it takes the lwIP lock; a push that can't go now
// (lwIP out of memory, ACKs backlogged) is retried on a later poll.
// Frames sent from core1's loop (pushes, FX replies) - static: keep it off
// core1's stack.
static uint8_t loop_frame[3 + net_reply_json_max];

static void push_changes()
{
    static uint64_t last_push_us = 0;
    static uint32_t last_scene_rev = 0;
    static uint32_t last_library_rev = 0;
    static uint32_t last_positions_crc = 0;
    uint8_t *frame = loop_frame;
    const uint64_t now = time_us_64();
    const uint32_t scene_rev = engine_host_scene_revision();
    const uint32_t library_rev = engine_host_library_revision();
    const uint32_t positions_crc = engine_host_positions_crc();
    const bool changed = scene_rev != last_scene_rev || library_rev != last_library_rev ||
                         positions_crc != last_positions_crc || push_requested;
    if (!changed || now - last_push_us < push_interval_us)
    {
        return;
    }
    push_requested = false;
    bool retry = false;
    cyw43_arch_lwip_begin();
    for (auto &c : clients)
    {
        if (c.pcb == nullptr || c.subscribed == 0)
        {
            continue;
        }
        bool wrote = false;
        if ((c.subscribed & subscribe_scene) && ((c.push_now & subscribe_scene) || c.scene_rev_sent != scene_rev))
        {
            if (send_json(&c, net_reply_type::SCENE, frame))
            {
                c.scene_rev_sent = scene_rev;
                c.push_now &= ~subscribe_scene;
                wrote = true;
            }
            else
            {
                retry = true;
            }
        }
        if ((c.subscribed & subscribe_library) &&
            ((c.push_now & subscribe_library) || c.library_rev_sent != library_rev))
        {
            if (send_json(&c, net_reply_type::LIBRARY, frame) && send_json(&c, net_reply_type::SCHEDULE, frame))
            {
                c.library_rev_sent = library_rev;
                c.push_now &= ~subscribe_library;
                wrote = true;
            }
            else
            {
                retry = true;
            }
        }
        if ((c.subscribed & subscribe_positions) && c.positions_crc_sent != positions_crc &&
            c.pending_len == 0)
        {
            const uint8_t note[5] = {static_cast<uint8_t>(net_reply_type::POSITIONS_CHANGED),
                                     static_cast<uint8_t>(positions_crc), static_cast<uint8_t>(positions_crc >> 8),
                                     static_cast<uint8_t>(positions_crc >> 16),
                                     static_cast<uint8_t>(positions_crc >> 24)};
            send_frame(&c, note, sizeof(note));
            c.positions_crc_sent = positions_crc;
            wrote = true;
        }
        else if ((c.subscribed & subscribe_positions) && c.positions_crc_sent != positions_crc)
        {
            retry = true;
        }
        if (wrote)
        {
            flush(c.pcb);
        }
    }
    cyw43_arch_lwip_end();
    last_push_us = now;
    if (!retry)
    {
        last_scene_rev = scene_rev;
        last_library_rev = library_rev;
        last_positions_crc = positions_crc;
    }
}

// FRAMES: the newest frame to the streaming client when it's due. Never
// queued and never behind replies: held back while the client's replies are
// backlogged or its previous frame is still unacknowledged (so at most two
// frames' worth of lwIP memory), and the next attempt sends whatever is
// newest then. A slow link gets fewer frames, not later ones.
static void push_frame()
{
    if (!frames_streaming)
    {
        return;
    }
    const uint64_t now = time_us_64();
    cyw43_arch_lwip_begin();
    for (auto &c : clients)
    {
        if (c.pcb == nullptr || c.frames_interval_us == 0 || now < c.frames_due_us)
        {
            continue;
        }
        const size_t frame_max = 3 + engine_frame_header + 3u * neotree::LedGeometry::max_leds;
        const size_t in_flight = TCP_SND_BUF - tcp_sndbuf(c.pcb);
        size_t len = 0;
        if (c.pending_len == 0 && in_flight <= frame_max)
        {
            len = engine_host_take_frame(loop_frame + 3, sizeof(loop_frame) - 3, c.frames_sent);
        }
        if (len == 0)
        {
            // Held back, or nothing newer yet (the engine renders at its own
            // rate): look again shortly.
            if (c.pending_len != 0 || in_flight > frame_max)
            {
                diag.frames_held = diag.frames_held + 1;
                c.frames_due_us = now + 5'000;
            }
            else
            {
                c.frames_due_us = now + 2'000;
            }
            continue;
        }
        const size_t payload = 1 + len;
        loop_frame[0] = payload & 0xFF;
        loop_frame[1] = payload >> 8;
        loop_frame[2] = static_cast<uint8_t>(net_reply_type::FRAME);
        if (tcp_write(c.pcb, loop_frame, 2 + payload, TCP_WRITE_FLAG_COPY) == ERR_OK)
        {
            flush(c.pcb);
            c.frames_sent = loop_frame[3] | (loop_frame[4] << 8) | (loop_frame[5] << 16) |
                            (static_cast<uint32_t>(loop_frame[6]) << 24);
            diag.frames_sent = diag.frames_sent + 1;
            // From the ideal time, so the rate doesn't drift - but no burst
            // to catch up after a hold.
            c.frames_due_us += c.frames_interval_us;
            if (c.frames_due_us < now)
            {
                c.frames_due_us = now;
            }
        }
        else
        {
            diag.frames_held = diag.frames_held + 1;
            c.frames_due_us = now + 5'000;
        }
    }
    cyw43_arch_lwip_end();
}

// An FX_GET reply core0 built: to the client that asked, or dropped if it's
// gone. If it can't go yet it waits (and core0 builds no other).
static void send_fx_reply()
{
    const uint8_t owner = engine_host_fx_reply_owner();
    if (owner == 0)
    {
        return;
    }
    cyw43_arch_lwip_begin();
    client_slot *c = owner <= net_server_max_clients ? &clients[owner - 1] : nullptr;
    if (c == nullptr || c->pcb == nullptr)
    {
        engine_host_take_fx_reply(reinterpret_cast<char *>(loop_frame), sizeof(loop_frame));
    }
    else if (send_json(c, net_reply_type::FX, loop_frame))
    {
        flush(c->pcb);
    }
    cyw43_arch_lwip_end();
}

void net_server_poll()
{
    push_changes();
    send_fx_reply();
    push_frame();
    while (event_tail != event_head)
    {
        const net_event &e = event_log[event_tail];
        const char *what = "?";
        switch (e.type)
        {
        case net_event_type::CONNECTED: what = "connected"; break;
        case net_event_type::DISCONNECTED: what = "disconnected"; break;
        case net_event_type::EVICTED: what = "evicted (all slots busy, idle longest)"; break;
        case net_event_type::ERRORED: what = "dropped (reset or keepalive timeout)"; break;
        case net_event_type::OVERFLOWED: what = "closed (not reading replies - backlog overflowed)"; break;
        }
        if (e.type == net_event_type::ERRORED)
        {
            event_logf("net: client slot %u %s", e.slot, what);
        }
        else
        {
            event_logf("net: client %s:%u slot %u %s", ipaddr_ntoa(&e.addr), e.port, e.slot, what);
        }
        event_tail = (event_tail + 1) % event_log_size;
    }
}

uint32_t net_server_client_count()
{
    uint32_t n = 0;
    for (auto &slot : clients)
    {
        n += (slot.pcb != nullptr);
    }
    return n;
}

uint32_t net_server_commands_received()
{
    return commands_received;
}

net_server_diag_t net_server_diag()
{
    net_server_diag_t d;
    d.accepts = diag.accepts;
    d.accept_errors = diag.accept_errors;
    d.write_failures = diag.write_failures;
    d.output_failures = diag.output_failures;
    d.last_write_error = diag.last_write_error;
    d.writes_deferred = diag.writes_deferred;
    d.overflow_closes = diag.overflow_closes;
    d.status_dropped = diag.status_dropped;
    d.stream_rx = diag.stream_rx;
    d.stream_old = diag.stream_old;
    d.stream_bad = diag.stream_bad;
    d.frames_sent = diag.frames_sent;
    d.frames_held = diag.frames_held;
    return d;
}

void net_server_print_lwip_stats()
{
    // Read without the lwIP lock: a slightly torn snapshot is fine for a
    // diagnostic line, and it keeps the heartbeat from stalling the stack.
    const struct stats_mem &heap = lwip_stats.mem;
    const struct stats_mem *seg = lwip_stats.memp[MEMP_TCP_SEG];
    const struct stats_mem *pcb = lwip_stats.memp[MEMP_TCP_PCB];
    const struct stats_mem *pool = lwip_stats.memp[MEMP_PBUF_POOL];
    printf("lwip: heap used %u max %u of %u err %u | tcp_seg used %u max %u of %u err %u | "
           "tcp_pcb max %u of %u err %u | pbuf_pool max %u of %u err %u\n",
           (unsigned)heap.used, (unsigned)heap.max, (unsigned)heap.avail, (unsigned)heap.err,
           (unsigned)seg->used, (unsigned)seg->max, (unsigned)seg->avail, (unsigned)seg->err,
           (unsigned)pcb->max, (unsigned)pcb->avail, (unsigned)pcb->err,
           (unsigned)pool->max, (unsigned)pool->avail, (unsigned)pool->err);
}
