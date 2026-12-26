#define _GNU_SOURCE
#include "server.h"
#include "util.h"

#include <arpa/inet.h>
#include <ctype.h>
#include <errno.h>
#include <netinet/in.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <sys/types.h>
#include <unistd.h>

#define MAX_HEADER_BYTES (128 * 1024)
#define MAX_BODY_BYTES (64 * 1024 * 1024)

static volatile sig_atomic_t g_srv_stop = 0;

void server_stop(void) { g_srv_stop = 1; }

const char *http_status_text(int code) {
    switch (code) {
        case 200: return "OK";
        case 201: return "Created";
        case 202: return "Accepted";
        case 204: return "No Content";
        case 400: return "Bad Request";
        case 401: return "Unauthorized";
        case 403: return "Forbidden";
        case 404: return "Not Found";
        case 405: return "Method Not Allowed";
        case 408: return "Request Timeout";
        case 409: return "Conflict";
        case 413: return "Payload Too Large";
        case 415: return "Unsupported Media Type";
        case 422: return "Unprocessable Entity";
        case 429: return "Too Many Requests";
        case 500: return "Internal Server Error";
        case 501: return "Not Implemented";
        case 502: return "Bad Gateway";
        case 503: return "Service Unavailable";
        case 504: return "Gateway Timeout";
        default: return code >= 200 && code < 300 ? "OK" : "Error";
    }
}

int conn_send_all(conn *c, const void *buf, size_t len) {
    const char *p = buf;
    size_t off = 0;
    while (off < len) {
        ssize_t w = send(c->fd, p + off, len - off, MSG_NOSIGNAL);
        if (w < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        if (w == 0) return -1;
        off += (size_t)w;
    }
    return 0;
}

static const char *COMMON_HEADERS =
    "Access-Control-Allow-Origin: *\r\n"
    "Access-Control-Allow-Headers: Content-Type, Authorization, X-Admin-Token, X-No-Cache, x-api-key, anthropic-version, anthropic-beta\r\n"
    "Access-Control-Allow-Methods: GET, POST, PUT, DELETE, OPTIONS\r\n"
    "Cache-Control: no-store\r\n";

static void safe_header_value(char *dst, size_t sz, const char *src, const char *fallback) {
    if (sz == 0) return;
    size_t j = 0;
    if (src) {
        for (const unsigned char *p = (const unsigned char *)src; *p && j + 1 < sz; p++) {
            if (*p == '\r' || *p == '\n' || *p < 0x20 || *p == 0x7f) continue;
            dst[j++] = (char)*p;
        }
    }
    if (j == 0 && fallback) {
        snprintf(dst, sz, "%s", fallback);
    } else {
        dst[j] = '\0';
    }
}

void http_respond(conn *c, int status, const char *ctype, const char *body, size_t len, const char *extra_headers) {
    sb h;
    sb_init(&h);
    char safe_ct[128];
    safe_header_value(safe_ct, sizeof(safe_ct), ctype, "application/json");
    sb_printf(&h, "HTTP/1.1 %d %s\r\n", status, http_status_text(status));
    sb_printf(&h, "Content-Type: %s\r\n", safe_ct);
    sb_printf(&h, "Content-Length: %zu\r\n", len);
    sb_puts(&h, COMMON_HEADERS);
    if (extra_headers) sb_puts(&h, extra_headers);
    sb_puts(&h, "Connection: close\r\n\r\n");
    if (conn_send_all(c, h.data, h.len) == 0 && body && len > 0) conn_send_all(c, body, len);
    sb_free(&h);
}

void http_stream_begin(conn *c, int status, const char *ctype, const char *extra_headers) {
    sb h;
    sb_init(&h);
    sb_printf(&h, "HTTP/1.1 %d %s\r\n", status, http_status_text(status));
    sb_printf(&h, "Content-Type: %s\r\n", ctype && ctype[0] ? ctype : "text/event-stream");
    sb_puts(&h, "Transfer-Encoding: chunked\r\n");
    sb_puts(&h, "X-Accel-Buffering: no\r\n");
    sb_puts(&h, COMMON_HEADERS);
    if (extra_headers) sb_puts(&h, extra_headers);
    sb_puts(&h, "Connection: close\r\n\r\n");
    conn_send_all(c, h.data, h.len);
    sb_free(&h);
}

int http_stream_write(conn *c, const char *data, size_t len) {
    if (len == 0) return 0;
    char head[32];
    int n = snprintf(head, sizeof(head), "%zx\r\n", len);
    if (conn_send_all(c, head, (size_t)n) != 0) return -1;
    if (conn_send_all(c, data, len) != 0) return -1;
    if (conn_send_all(c, "\r\n", 2) != 0) return -1;
    return 0;
}

void http_stream_end(conn *c) {
    conn_send_all(c, "0\r\n\r\n", 5);
}

const char *req_header(const request *rq, const char *name) {
    for (int i = 0; i < rq->n_headers; i++) {
        if (str_ieq(rq->headers[i].name, name)) return rq->headers[i].value;
    }
    return NULL;
}

void req_free(request *rq) {
    for (int i = 0; i < rq->n_headers; i++) {
        free(rq->headers[i].name);
        free(rq->headers[i].value);
    }
    free(rq->body);
    memset(rq, 0, sizeof(*rq));
}

/* ------------------------------------------------------------ request parsing */

static char *find_header_end(char *buf, size_t len) {
    if (len < 4) return NULL;
    for (size_t i = 0; i + 3 < len; i++) {
        if (buf[i] == '\r' && buf[i + 1] == '\n' && buf[i + 2] == '\r' && buf[i + 3] == '\n') return buf + i;
    }
    return NULL;
}

/* Returns 1 if request parsed, 0 if connection closed / bad request (response already sent). */
static int read_request(conn *c, request *rq) {
    memset(rq, 0, sizeof(*rq));
    sb raw;
    sb_init(&raw);
    char tmp[8192];
    char *hend = NULL;
    while (!(hend = find_header_end(raw.data ? raw.data : "", raw.len))) {
        if (raw.len > MAX_HEADER_BYTES) {
            http_respond(c, 431, "application/json", "{\"error\":\"request headers too large\"}", 36, NULL);
            sb_free(&raw);
            return 0;
        }
        ssize_t r = recv(c->fd, tmp, sizeof(tmp), 0);
        if (r < 0) {
            if (errno == EINTR) continue;
            sb_free(&raw);
            return 0;
        }
        if (r == 0) {
            sb_free(&raw);
            return 0;
        }
        sb_append(&raw, tmp, (size_t)r);
    }
    size_t header_len = (size_t)(hend - raw.data) + 4;
    size_t leftover = raw.len - header_len;

    /* copy header block and parse lines */
    char *hdr = xstrndup(raw.data, (size_t)(hend - raw.data));
    char *save = NULL;
    char *line = strtok_r(hdr, "\r\n", &save);
    if (!line) {
        free(hdr);
        sb_free(&raw);
        http_respond(c, 400, "application/json", "{\"error\":\"bad request\"}", 23, NULL);
        return 0;
    }
    {
        char method[16] = "", target[2048] = "";
        if (sscanf(line, "%15s %2047s", method, target) != 2) {
            free(hdr);
            sb_free(&raw);
            http_respond(c, 400, "application/json", "{\"error\":\"bad request line\"}", 29, NULL);
            return 0;
        }
        snprintf(rq->method, sizeof(rq->method), "%s", method);
        char *q = strchr(target, '?');
        if (q) {
            snprintf(rq->query, sizeof(rq->query), "%s", q + 1);
            *q = '\0';
        }
        char *decoded = url_decode(target, strlen(target));
        snprintf(rq->path, sizeof(rq->path), "%s", decoded);
        free(decoded);
    }
    while ((line = strtok_r(NULL, "\r\n", &save)) != NULL) {
        if (rq->n_headers >= 100) break;
        char *colon = strchr(line, ':');
        if (!colon) continue;
        *colon = '\0';
        char *name = str_trim(line);
        char *value = str_trim(colon + 1);
        rq->headers[rq->n_headers].name = xstrdup(name);
        rq->headers[rq->n_headers].value = xstrdup(value);
        rq->n_headers++;
    }
    free(hdr);

    size_t content_length = 0;
    const char *cl = req_header(rq, "Content-Length");
    if (cl) {
        char *end = NULL;
        unsigned long long v = strtoull(cl, &end, 10);
        if (end == cl) {
            sb_free(&raw);
            http_respond(c, 400, "application/json", "{\"error\":\"invalid Content-Length\"}", 35, NULL);
            return 0;
        }
        if (v > MAX_BODY_BYTES) {
            sb_free(&raw);
            http_respond(c, 413, "application/json", "{\"error\":\"request body too large\"}", 36, NULL);
            return 0;
        }
        content_length = (size_t)v;
    }
    const char *te = req_header(rq, "Transfer-Encoding");
    if (te && str_istarts(te, "chunked")) {
        sb_free(&raw);
        http_respond(c, 411, "application/json", "{\"error\":\"chunked request bodies are not supported; send Content-Length\"}", 78, NULL);
        return 0;
    }
    const char *expect = req_header(rq, "Expect");
    if (expect && str_ieq(expect, "100-continue")) {
        const char *cont = "HTTP/1.1 100 Continue\r\n\r\n";
        conn_send_all(c, cont, strlen(cont));
    }

    rq->body = xmalloc(content_length + 1);
    size_t have = leftover < content_length ? leftover : content_length;
    if (have > 0) memcpy(rq->body, raw.data + header_len, have);
    rq->body_len = have;
    rq->body[have] = '\0';
    sb_free(&raw);

    while (rq->body_len < content_length) {
        ssize_t r = recv(c->fd, rq->body + rq->body_len, content_length - rq->body_len, 0);
        if (r < 0) {
            if (errno == EINTR) continue;
            req_free(rq);
            return 0;
        }
        if (r == 0) {
            req_free(rq);
            http_respond(c, 400, "application/json", "{\"error\":\"incomplete request body\"}", 36, NULL);
            return 0;
        }
        rq->body_len += (size_t)r;
    }
    rq->body[rq->body_len] = '\0';
    return 1;
}

typedef struct {
    conn c;
    gateway *g;
    void (*dispatch)(gateway *, request *, conn *);
} thread_arg;

static void *conn_thread(void *arg) {
    thread_arg *ta = arg;
    conn c = ta->c;
    gateway *g = ta->g;
    void (*dispatch)(gateway *, request *, conn *) = ta->dispatch;
    free(ta);

    struct timeval rtv = { 120, 0 };
    struct timeval stv = { 300, 0 };
    setsockopt(c.fd, SOL_SOCKET, SO_RCVTIMEO, &rtv, sizeof(rtv));
    setsockopt(c.fd, SOL_SOCKET, SO_SNDTIMEO, &stv, sizeof(stv));

    request rq;
    if (read_request(&c, &rq)) {
        dispatch(g, &rq, &c);
        req_free(&rq);
    }
    close(c.fd);
    return NULL;
}

void server_run(gateway *g, int port, void (*dispatch)(gateway *, request *, conn *)) {
    signal(SIGPIPE, SIG_IGN);
    int lfd = socket(AF_INET6, SOCK_STREAM, 0);
    int v6 = 1;
    if (lfd >= 0) {
        int off = 0;
        setsockopt(lfd, IPPROTO_IPV6, IPV6_V6ONLY, &off, sizeof(off));
        setsockopt(lfd, SOL_SOCKET, SO_REUSEADDR, &v6, sizeof(v6));
        struct sockaddr_in6 a6;
        memset(&a6, 0, sizeof(a6));
        a6.sin6_family = AF_INET6;
        a6.sin6_addr = in6addr_any;
        a6.sin6_port = htons((uint16_t)port);
        if (bind(lfd, (struct sockaddr *)&a6, sizeof(a6)) != 0 || listen(lfd, 1024) != 0) {
            fprintf(stderr, "server: cannot bind port %d: %s\n", port, strerror(errno));
            close(lfd);
            exit(1);
        }
    } else {
        lfd = socket(AF_INET, SOCK_STREAM, 0);
        if (lfd < 0) {
            fprintf(stderr, "server: socket failed: %s\n", strerror(errno));
            exit(1);
        }
        setsockopt(lfd, SOL_SOCKET, SO_REUSEADDR, &v6, sizeof(v6));
        struct sockaddr_in a4;
        memset(&a4, 0, sizeof(a4));
        a4.sin_family = AF_INET;
        a4.sin_addr.s_addr = htonl(INADDR_ANY);
        a4.sin_port = htons((uint16_t)port);
        if (bind(lfd, (struct sockaddr *)&a4, sizeof(a4)) != 0 || listen(lfd, 1024) != 0) {
            fprintf(stderr, "server: cannot bind port %d: %s\n", port, strerror(errno));
            close(lfd);
            exit(1);
        }
    }

    pthread_attr_t attr;
    pthread_attr_init(&attr);
    pthread_attr_setdetachstate(&attr, PTHREAD_CREATE_DETACHED);
    pthread_attr_setstacksize(&attr, 1024 * 1024);

    while (!g_srv_stop) {
        struct pollfd pfd = { lfd, POLLIN, 0 };
        int pr = poll(&pfd, 1, 400);
        if (pr <= 0) continue;
        struct sockaddr_storage ss;
        socklen_t slen = sizeof(ss);
        int cfd = accept(lfd, (struct sockaddr *)&ss, &slen);
        if (cfd < 0) {
            if (errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK) continue;
            if (g_srv_stop) break;
            continue;
        }
        thread_arg *ta = xcalloc(1, sizeof(thread_arg));
        ta->c.fd = cfd;
        ta->c.client_ip[0] = '\0';
        if (ss.ss_family == AF_INET) {
            struct sockaddr_in *a = (struct sockaddr_in *)&ss;
            inet_ntop(AF_INET, &a->sin_addr, ta->c.client_ip, sizeof(ta->c.client_ip));
        } else if (ss.ss_family == AF_INET6) {
            struct sockaddr_in6 *a = (struct sockaddr_in6 *)&ss;
            inet_ntop(AF_INET6, &a->sin6_addr, ta->c.client_ip, sizeof(ta->c.client_ip));
        }
        ta->g = g;
        ta->dispatch = dispatch;
        pthread_t th;
        if (pthread_create(&th, &attr, conn_thread, ta) != 0) {
            close(cfd);
            free(ta);
        }
    }
    pthread_attr_destroy(&attr);
    close(lfd);
}
