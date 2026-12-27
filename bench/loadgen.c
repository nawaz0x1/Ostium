/*
 * Tiny load generator used for the numbers in bench/README.md.
 *
 * Each of `concurrency` threads repeatedly opens a fresh HTTP/1.1 connection
 * (Connection: close), POSTs a fixed JSON body to /v1/chat/completions, reads
 * the full response and records the latency. A small trick keeps the client
 * from running out of ephemeral ports: sockets are closed with SO_LINGER 0 so
 * they don't pile up in TIME_WAIT.
 *
 * Build: cc -O2 -pthread -o bench/loadgen bench/loadgen.c
 * Usage: bench/loadgen PORT CONCURRENCY TOTAL TOKEN BODY_FILE NO_CACHE HOST
 */
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <time.h>
#include <unistd.h>

static int PORT, CONC, NO_CACHE;
static long TOTAL;
static char *REQ;
static size_t REQ_LEN;
static const char *HOST = "127.0.0.1";
static atomic_long ok_cnt = 0, fail_cnt = 0, next_slot = 0;
static double *lats;
static int TIMEOUT = 60;

static double now_s(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return ts.tv_sec + ts.tv_nsec / 1e9;
}

static int make_socket(void) {
    int fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) return -1;
    int one = 1;
    setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
    struct timeval tv = { TIMEOUT, 0 };
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));
    struct sockaddr_in a;
    memset(&a, 0, sizeof(a));
    a.sin_family = AF_INET;
    a.sin_port = htons((uint16_t)PORT);
    inet_pton(AF_INET, HOST, &a.sin_addr);
    if (connect(fd, (struct sockaddr *)&a, sizeof(a)) != 0) {
        close(fd);
        return -1;
    }
    return fd;
}

static void *worker(void *arg) {
    long id = (long)arg;
    long per = TOTAL / CONC;
    long extra = TOTAL % CONC;
    long n = per + (id < extra ? 1 : 0);
    char buf[16384];
    for (long i = 0; i < n; i++) {
        double t0 = now_s();
        int fd = make_socket();
        if (fd < 0) {
            atomic_fetch_add(&fail_cnt, 1);
            continue;
        }
        size_t off = 0;
        int bad = 0;
        while (off < REQ_LEN) {
            ssize_t w = send(fd, REQ + off, REQ_LEN - off, MSG_NOSIGNAL);
            if (w <= 0) { bad = 1; break; }
            off += (size_t)w;
        }
        int status = 0;
        if (!bad) {
            char firstline[64];
            int first = 1;
            for (;;) {
                ssize_t r = recv(fd, buf, sizeof(buf), 0);
                if (r <= 0) break;
                if (first) {
                    size_t copy = (size_t)r < sizeof(firstline) - 1 ? (size_t)r : sizeof(firstline) - 1;
                    memcpy(firstline, buf, copy);
                    firstline[copy] = 0;
                    char *sp = memchr(firstline, ' ', copy);
                    if (sp) status = atoi(sp + 1);
                    first = 0;
                }
            }
        }
        struct linger lg = { 1, 0 };
        setsockopt(fd, SOL_SOCKET, SO_LINGER, &lg, sizeof(lg));
        close(fd);
        double dt = now_s() - t0;
        if (!bad && status == 200) {
            long slot = atomic_fetch_add(&next_slot, 1);
            if (slot < TOTAL) lats[slot] = dt;
            atomic_fetch_add(&ok_cnt, 1);
        } else {
            atomic_fetch_add(&fail_cnt, 1);
        }
    }
    return NULL;
}

static int cmp_d(const void *a, const void *b) {
    double x = *(const double *)a, y = *(const double *)b;
    return (x > y) - (x < y);
}

int main(int argc, char **argv) {
    if (argc < 8) {
        fprintf(stderr, "usage: %s PORT CONCURRENCY TOTAL TOKEN BODY_FILE NO_CACHE HOST\n", argv[0]);
        return 2;
    }
    PORT = atoi(argv[1]);
    CONC = atoi(argv[2]);
    TOTAL = atol(argv[3]);
    const char *token = argv[4];
    const char *bodyfile = argv[5];
    NO_CACHE = atoi(argv[6]);
    if (argv[7][0]) HOST = argv[7];

    FILE *f = fopen(bodyfile, "rb");
    if (!f) { perror("body"); return 1; }
    fseek(f, 0, SEEK_END);
    long blen = ftell(f);
    fseek(f, 0, SEEK_SET);
    char *body = malloc((size_t)blen + 1);
    if (fread(body, 1, (size_t)blen, f) != (size_t)blen) { perror("read"); return 1; }
    fclose(f);

    char hdr[2048];
    int hlen = snprintf(hdr, sizeof(hdr),
        "POST /v1/chat/completions HTTP/1.1\r\nHost: %s:%d\r\nAuthorization: Bearer %s\r\n"
        "Content-Type: application/json\r\nContent-Length: %ld\r\nConnection: close\r\n%s\r\n",
        HOST, PORT, token, blen, NO_CACHE ? "X-No-Cache: 1\r\n" : "");
    REQ_LEN = (size_t)hlen + (size_t)blen;
    REQ = malloc(REQ_LEN);
    memcpy(REQ, hdr, (size_t)hlen);
    memcpy(REQ + hlen, body, (size_t)blen);
    lats = calloc((size_t)TOTAL, sizeof(double));

    pthread_t *ths = calloc((size_t)CONC, sizeof(pthread_t));
    double t0 = now_s();
    for (long i = 0; i < CONC; i++) pthread_create(&ths[i], NULL, worker, (void *)i);
    for (long i = 0; i < CONC; i++) pthread_join(ths[i], NULL);
    double elapsed = now_s() - t0;

    long ok = atomic_load(&ok_cnt), fail = atomic_load(&fail_cnt);
    long n = atomic_load(&next_slot);
    if (n > TOTAL) n = TOTAL;
    qsort(lats, (size_t)n, sizeof(double), cmp_d);
    double sum = 0;
    for (long i = 0; i < n; i++) sum += lats[i];
    printf("conc=%d total=%ld ok=%ld fail=%ld elapsed=%.2fs rps=%.0f", CONC, TOTAL, ok, fail, elapsed,
           elapsed > 0 ? ok / elapsed : 0);
    if (n > 0) {
        printf(" avg=%.1fms p50=%.1fms p95=%.1fms p99=%.1fms max=%.1fms",
               sum / n * 1000, lats[(long)(n * 0.50)] * 1000, lats[(long)(n * 0.95)] * 1000,
               lats[(long)(n * 0.99)] * 1000, lats[n - 1] * 1000);
    }
    printf("\n");
    return fail > 0 ? 1 : 0;
}
