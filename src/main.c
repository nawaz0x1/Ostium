#define _GNU_SOURCE
#include "gateway.h"
#include "server.h"
#include "state.h"
#include "util.h"
#include "version.h"

#include <pthread.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static volatile sig_atomic_t g_stop = 0;

static void on_signal(int sig) {
    (void)sig;
    g_stop = 1;
    server_stop();
}

typedef struct {
    gateway *g;
} saver_arg;

static void *saver_thread(void *arg) {
    saver_arg *sa = arg;
    gateway *g = sa->g;
    while (!g_stop) {
        for (int i = 0; i < 8 && !g_stop; i++) usleep(500 * 1000);
        if (g_stop) break;
        gw_flush(g);
    }
    return NULL;
}

static void usage(const char *argv0) {
    fprintf(stderr,
            "Ostium %s\n"
            "Usage: %s [options]\n"
            "  -p, --port N      listen port (default: $PORT or 8080)\n"
            "  -d, --data DIR    data directory (default: $DATA_DIR or ./data)\n"
            "  -v, --version     print version and exit\n"
            "  -h, --help        show this help\n"
            "\n"
            "Environment:\n"
            "  PORT, DATA_DIR, GATEWAY_ADMIN_TOKEN (first run only), RELACE_API_KEY (first run only)\n",
            OSTIUM_VERSION, argv0);
}

int main(int argc, char **argv) {
    int port = 8080;
    const char *envp = getenv("PORT");
    if (envp && atoi(envp) > 0) port = atoi(envp);
    const char *data_dir = getenv("DATA_DIR");
    if (!data_dir || !data_dir[0]) data_dir = "data";

    for (int i = 1; i < argc; i++) {
        if ((strcmp(argv[i], "-p") == 0 || strcmp(argv[i], "--port") == 0) && i + 1 < argc) {
            port = atoi(argv[++i]);
        } else if ((strcmp(argv[i], "-d") == 0 || strcmp(argv[i], "--data") == 0) && i + 1 < argc) {
            data_dir = argv[++i];
        } else if (strcmp(argv[i], "-v") == 0 || strcmp(argv[i], "--version") == 0) {
            printf("ostium %s\n", OSTIUM_VERSION);
            return 0;
        } else if (strcmp(argv[i], "-h") == 0 || strcmp(argv[i], "--help") == 0) {
            usage(argv[0]);
            return 0;
        } else {
            fprintf(stderr, "unknown argument: %s\n", argv[i]);
            usage(argv[0]);
            return 2;
        }
    }
    if (port <= 0 || port > 65535) {
        fprintf(stderr, "invalid port\n");
        return 2;
    }

    gateway *g = xcalloc(1, sizeof(gateway));
    gw_init(g, data_dir, port);

    struct sigaction sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_handler = on_signal;
    sigemptyset(&sa.sa_mask);
    sigaction(SIGINT, &sa, NULL);
    sigaction(SIGTERM, &sa, NULL);
    signal(SIGPIPE, SIG_IGN);

    printf("\n");
    printf("  OSTIUM v%s is running\n", OSTIUM_VERSION);
    printf("  ------------------------------------------------\n");
    printf("  Web UI      : http://localhost:%d/\n", port);
    printf("  Admin token : %s\n", g->admin_token);
    printf("  OpenAI base : http://localhost:%d/v1\n", port);
    printf("  Data dir    : %s\n", g->data_dir);
    printf("  Providers   : %d   API keys: %d\n", g->n_providers, g->n_keys);
    printf("  ------------------------------------------------\n\n");
    fflush(stdout);

    saver_arg sa_arg = { g };
    pthread_t saver;
    int have_saver = (pthread_create(&saver, NULL, saver_thread, &sa_arg) == 0);

    server_run(g, port, dispatch_request);

    g_stop = 1;
    if (have_saver) pthread_join(saver, NULL);
    gw_destroy(g);
    printf("\n[gateway] shut down cleanly\n");
    free(g->providers);
    free(g->keys);
    for (int i = 0; i < g->n_cache; i++) free(g->cache[i].body);
    free(g->cache);
    free(g);
    return 0;
}
