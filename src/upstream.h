#ifndef UPSTREAM_H
#define UPSTREAM_H

#include <stddef.h>

typedef struct {
    long status;
    int transport_ok;
    int streamed;
    int aborted;
    char *body;
    size_t body_len;
    char *content_type;
    char *error;
    double total_time;
} upstream_result;

/* Called when response headers are available and the first body byte arrives.
 * Return 1 to accept a streaming response (subsequent data goes to data_cb),
 * return 0 to buffer the whole body in res->body. */
typedef int (*up_headers_cb)(void *ud, long status, const char *content_type);
/* Return 0 to continue, non-zero to abort the transfer. */
typedef int (*up_data_cb)(void *ud, const char *data, size_t len);

/* Performs an HTTP(S) request using libcurl (loaded dynamically).
 * Returns 0 on transport success, -1 on transport failure (see res->error). */
int upstream_call(const char *method, const char *url,
                  const char *bearer, const char *body, size_t body_len,
                  const char *accept,
                  up_headers_cb hcb, up_data_cb dcb, void *ud,
                  int timeout_sec, upstream_result *res);

void upstream_result_free(upstream_result *res);

#endif
