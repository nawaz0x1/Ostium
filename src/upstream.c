#define _GNU_SOURCE
#include "upstream.h"
#include "util.h"
#include "version.h"

#include <ctype.h>
#include <dlfcn.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/* libcurl ABI constants (stable across curl 7.x / 8.x) */
#define CURLOPT_WRITEDATA 10001
#define CURLOPT_URL 10002
#define CURLOPT_WRITEFUNCTION 20011
#define CURLOPT_TIMEOUT 13
#define CURLOPT_POSTFIELDS 10015
#define CURLOPT_USERAGENT 10018
#define CURLOPT_LOW_SPEED_LIMIT 19
#define CURLOPT_LOW_SPEED_TIME 20
#define CURLOPT_HTTPHEADER 10023
#define CURLOPT_HEADERDATA 10029
#define CURLOPT_CUSTOMREQUEST 10036
#define CURLOPT_POST 47
#define CURLOPT_FOLLOWLOCATION 52
#define CURLOPT_POSTFIELDSIZE 60
#define CURLOPT_SSL_VERIFYPEER 64
#define CURLOPT_MAXREDIRS 68
#define CURLOPT_CONNECTTIMEOUT 78
#define CURLOPT_HEADERFUNCTION 20079
#define CURLOPT_HTTPGET 80
#define CURLOPT_SSL_VERIFYHOST 81
#define CURLOPT_NOSIGNAL 99
#define CURLOPT_ACCEPT_ENCODING 10102
#define CURLOPT_TCP_KEEPALIVE 213

#define CURLINFO_RESPONSE_CODE 0x200002
#define CURLINFO_TOTAL_TIME 0x300003
#define CURL_GLOBAL_DEFAULT 3
#define CURLE_OK 0
#define CURLE_WRITE_ERROR 23

typedef void CURL;
typedef struct curl_slist CURL_slist;

typedef struct {
    int (*global_init)(long);
    CURL *(*easy_init)(void);
    int (*easy_setopt)(CURL *, int, ...);
    int (*easy_perform)(CURL *);
    int (*easy_getinfo)(CURL *, int, ...);
    void (*easy_cleanup)(CURL *);
    const char *(*easy_strerror)(int);
    CURL_slist *(*slist_append)(CURL_slist *, const char *);
    void (*slist_free_all)(CURL_slist *);
} curl_api;

static curl_api C;
static int curl_ok = 0;
static pthread_once_t curl_once = PTHREAD_ONCE_INIT;

static void curl_init_once(void) {
    void *h = dlopen("libcurl.so.4", RTLD_NOW | RTLD_GLOBAL);
    if (!h) h = dlopen("libcurl-gnutls.so.4", RTLD_NOW | RTLD_GLOBAL);
    if (!h) h = dlopen("libcurl.so", RTLD_NOW | RTLD_GLOBAL);
    if (!h) {
        fprintf(stderr, "upstream: cannot load libcurl: %s\n", dlerror());
        return;
    }
#define LOAD(field, sym)                                              \
    do {                                                              \
        *(void **)(&C.field) = dlsym(h, sym);                         \
        if (!C.field) {                                               \
            fprintf(stderr, "upstream: missing symbol %s\n", sym);    \
            return;                                                   \
        }                                                             \
    } while (0)
    LOAD(global_init, "curl_global_init");
    LOAD(easy_init, "curl_easy_init");
    LOAD(easy_setopt, "curl_easy_setopt");
    LOAD(easy_perform, "curl_easy_perform");
    LOAD(easy_getinfo, "curl_easy_getinfo");
    LOAD(easy_cleanup, "curl_easy_cleanup");
    LOAD(easy_strerror, "curl_easy_strerror");
    LOAD(slist_append, "curl_slist_append");
    LOAD(slist_free_all, "curl_slist_free_all");
#undef LOAD
    C.global_init(CURL_GLOBAL_DEFAULT);
    curl_ok = 1;
}

typedef struct {
    upstream_result *res;
    up_headers_cb hcb;
    up_data_cb dcb;
    void *ud;
    long status;
    int decided;
    int header_first_line;
    sb body;
    sb ctype;
} call_ctx;

static size_t header_cb(char *buffer, size_t size, size_t nitems, void *userdata) {
    call_ctx *x = userdata;
    size_t n = size * nitems;
    if (n >= 5 && (strncmp(buffer, "HTTP/", 5) == 0)) {
        /* new response block (handles 100-continue) */
        x->header_first_line = 1;
        sb_clear(&x->ctype);
        const char *p = buffer + 5;
        while (p < buffer + n && *p != ' ') p++;
        while (p < buffer + n && *p == ' ') p++;
        long st = 0;
        while (p < buffer + n && isdigit((unsigned char)*p)) {
            st = st * 10 + (*p - '0');
            p++;
        }
        if (st > 0) x->status = st;
        return n;
    }
    if (x->header_first_line) {
        /* Content-Type: ... */
        size_t i = 0;
        while (i < n && buffer[i] != ':' && buffer[i] != '\r' && buffer[i] != '\n') i++;
        if (i < n && buffer[i] == ':') {
            size_t klen = i;
            char *name = xstrndup(buffer, klen);
            /* trim */
            char *t = str_trim(name);
            if (str_ieq(t, "Content-Type")) {
                size_t v = i + 1;
                while (v < n && (buffer[v] == ' ' || buffer[v] == '\t')) v++;
                size_t e = n;
                while (e > v && (buffer[e - 1] == '\r' || buffer[e - 1] == '\n' || buffer[e - 1] == ' ' || buffer[e - 1] == '\t')) e--;
                sb_clear(&x->ctype);
                sb_append(&x->ctype, buffer + v, e - v);
            }
            free(name);
        }
        return n;
    }
    if (n <= 2) x->header_first_line = 0; /* end of header block */
    return n;
}

static size_t write_cb(char *ptr, size_t size, size_t nmemb, void *userdata) {
    call_ctx *x = userdata;
    size_t n = size * nmemb;
    if (n == 0) return 0;
    if (!x->decided) {
        x->decided = 1;
        if (x->hcb) {
            const char *ct = x->ctype.data ? x->ctype.data : "";
            if (x->hcb(x->ud, x->status, ct)) {
                x->res->streamed = 1;
                if (ct[0]) x->res->content_type = xstrdup(ct);
            }
        }
    }
    if (x->res->streamed) {
        x->res->status = x->status;
        if (x->dcb && x->dcb(x->ud, ptr, n) != 0) {
            x->res->aborted = 1;
            return 0; /* abort */
        }
        return n;
    }
    if (x->res->body_len + n > 32 * 1024 * 1024) {
        x->res->aborted = 1;
        return 0;
    }
    sb_append(&x->body, ptr, n);
    return n;
}

int upstream_call(const char *method, const char *url,
                  const char *bearer, const char *body, size_t body_len,
                  const char *accept,
                  up_headers_cb hcb, up_data_cb dcb, void *ud,
                  int timeout_sec, upstream_result *res) {
    memset(res, 0, sizeof(*res));
    pthread_once(&curl_once, curl_init_once);
    if (!curl_ok) {
        res->error = xstrdup("libcurl is not available");
        return -1;
    }
    CURL *curl = C.easy_init();
    if (!curl) {
        res->error = xstrdup("curl_easy_init failed");
        return -1;
    }
    call_ctx x;
    memset(&x, 0, sizeof(x));
    x.res = res;
    x.hcb = hcb;
    x.dcb = dcb;
    x.ud = ud;
    x.header_first_line = 1;
    x.decided = 0;
    sb_init(&x.body);
    sb_init(&x.ctype);

    CURL_slist *hdrs = NULL;
    char *h_auth = NULL;
    if (bearer && bearer[0]) {
        h_auth = xasprintf("Authorization: Bearer %s", bearer);
        hdrs = C.slist_append(hdrs, h_auth);
    }
    hdrs = C.slist_append(hdrs, "Content-Type: application/json");
    char *h_accept = NULL;
    if (accept && accept[0]) {
        h_accept = xasprintf("Accept: %s", accept);
        hdrs = C.slist_append(hdrs, h_accept);
    }
    hdrs = C.slist_append(hdrs, "Expect:"); /* disable 100-continue */

    C.easy_setopt(curl, CURLOPT_URL, url);
    C.easy_setopt(curl, CURLOPT_NOSIGNAL, 1L);
    C.easy_setopt(curl, CURLOPT_CONNECTTIMEOUT, 15L);
    C.easy_setopt(curl, CURLOPT_TIMEOUT, (long)(timeout_sec > 0 ? timeout_sec : 180));
    C.easy_setopt(curl, CURLOPT_FOLLOWLOCATION, 0L);
    C.easy_setopt(curl, CURLOPT_SSL_VERIFYPEER, 1L);
    C.easy_setopt(curl, CURLOPT_SSL_VERIFYHOST, 2L);
    C.easy_setopt(curl, CURLOPT_ACCEPT_ENCODING, "");
    C.easy_setopt(curl, CURLOPT_USERAGENT, "ostium/" OSTIUM_VERSION);
    C.easy_setopt(curl, CURLOPT_HTTPHEADER, hdrs);
    C.easy_setopt(curl, CURLOPT_WRITEFUNCTION, write_cb);
    C.easy_setopt(curl, CURLOPT_WRITEDATA, &x);
    C.easy_setopt(curl, CURLOPT_HEADERFUNCTION, header_cb);
    C.easy_setopt(curl, CURLOPT_HEADERDATA, &x);
    C.easy_setopt(curl, CURLOPT_TCP_KEEPALIVE, 1L);

    if (strcmp(method, "GET") == 0) {
        C.easy_setopt(curl, CURLOPT_HTTPGET, 1L);
    } else if (strcmp(method, "POST") == 0) {
        C.easy_setopt(curl, CURLOPT_POST, 1L);
        C.easy_setopt(curl, CURLOPT_POSTFIELDS, body ? body : "");
        C.easy_setopt(curl, CURLOPT_POSTFIELDSIZE, (long)body_len);
    } else {
        C.easy_setopt(curl, CURLOPT_CUSTOMREQUEST, method);
        if (body && body_len > 0) {
            C.easy_setopt(curl, CURLOPT_POSTFIELDS, body);
            C.easy_setopt(curl, CURLOPT_POSTFIELDSIZE, (long)body_len);
        }
    }

    int code = C.easy_perform(curl);
    long http_code = 0;
    double total_time = 0;
    C.easy_getinfo(curl, CURLINFO_RESPONSE_CODE, &http_code);
    C.easy_getinfo(curl, CURLINFO_TOTAL_TIME, &total_time);
    res->status = x.status ? x.status : http_code;
    res->total_time = total_time;
    res->body = sb_detach(&x.body, &res->body_len);
    if (!res->content_type && x.ctype.data && x.ctype.data[0]) res->content_type = xstrdup(x.ctype.data);

    int rc = 0;
    if (code != CURLE_OK) {
        if (res->aborted && code == CURLE_WRITE_ERROR) {
            /* client aborted or body limit reached: not a transport failure */
            res->transport_ok = 1;
        } else {
            res->transport_ok = 0;
            res->error = xasprintf("%s", C.easy_strerror(code));
            rc = -1;
        }
    } else {
        res->transport_ok = 1;
    }

    C.easy_cleanup(curl);
    if (hdrs) C.slist_free_all(hdrs);
    free(h_auth);
    free(h_accept);
    sb_free(&x.body);
    sb_free(&x.ctype);
    return rc;
}

void upstream_result_free(upstream_result *res) {
    if (!res) return;
    free(res->body);
    free(res->content_type);
    free(res->error);
    memset(res, 0, sizeof(*res));
}
