#ifndef SERVER_H
#define SERVER_H

#include <stddef.h>
#include "state.h"

typedef struct {
    int fd;
    char client_ip[64];
} conn;

typedef struct {
    char *name;
    char *value;
} header;

typedef struct {
    char method[16];
    char path[1024];
    char query[1024];
    header headers[100];
    int n_headers;
    char *body;
    size_t body_len;
} request;

const char *req_header(const request *rq, const char *name);
void req_free(request *rq);

int conn_send_all(conn *c, const void *buf, size_t len);
const char *http_status_text(int code);
void http_respond(conn *c, int status, const char *ctype, const char *body, size_t len, const char *extra_headers);
void http_stream_begin(conn *c, int status, const char *ctype, const char *extra_headers);
int http_stream_write(conn *c, const char *data, size_t len);
void http_stream_end(conn *c);

/* Runs the HTTP server; returns when server_stop() is called. */
void server_run(gateway *g, int port, void (*dispatch)(gateway *, request *, conn *));
void server_stop(void);

#endif
