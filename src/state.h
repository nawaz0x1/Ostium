#ifndef STATE_H
#define STATE_H

#include <pthread.h>
#include <stddef.h>
#include <stdint.h>

#include "json.h"

#define GW_MAX_MODELS 64
#define GW_MAX_MODEL_STATS 96
#define GW_MINUTE_BUCKETS 120
#define GW_MAX_TRIES 8

typedef struct {
    char id[32];
    char name[64];
    char base_url[256];
    char api_key[256];
    char *models[GW_MAX_MODELS];
    int n_models;
    double weight;
    int enabled;
    uint64_t created_at;

    /* counters */
    unsigned long long requests, success, errors, cache_hits, upstream_calls, failovers;
    unsigned long long prompt_tokens, completion_tokens, total_tokens;
    unsigned long long bytes_in, bytes_out;
    double total_latency_ms;
    uint64_t last_used, last_error;
    char last_error_msg[200];

    /* last connection test */
    uint64_t last_test_at;
    int last_test_ok;
    long last_test_status;
    double last_test_ms;
    char last_test_msg[200];
} provider;

typedef struct {
    char id[32];
    char name[64];
    char key[96];
    int enabled;
    uint64_t created_at, last_used;
    unsigned long long requests, success, errors, cache_hits;
    unsigned long long prompt_tokens, completion_tokens, total_tokens;
    unsigned long long bytes_in, bytes_out;
    double total_latency_ms;
} apikey;

typedef struct {
    char model[128];
    unsigned long long requests, errors, cache_hits;
    unsigned long long prompt_tokens, completion_tokens, total_tokens;
    double total_latency_ms;
} model_stat;

typedef struct {
    unsigned long long ts_sec; /* minute start (epoch seconds), 0 = empty */
    unsigned long long requests, errors, cache_hits;
    unsigned long long prompt_tokens, completion_tokens;
} minute_bucket;

typedef struct {
    uint64_t started_at;
    unsigned long long requests_total, requests_ok, requests_err, unauthorized;
    unsigned long long cache_hits, cache_misses, cache_bypass, cache_stores, cache_evictions, cache_expired;
    unsigned long long prompt_tokens, completion_tokens, total_tokens;
    unsigned long long estimated_usage;
    unsigned long long cached_tokens_saved;
    unsigned long long bytes_in, bytes_out;
    unsigned long long upstream_requests, upstream_errors, failovers;
    unsigned long long admin_requests;
    double total_latency_ms;
    model_stat models[GW_MAX_MODEL_STATS];
    int n_models;
    minute_bucket minutes[GW_MINUTE_BUCKETS];
} stats;

typedef struct {
    char hash[65];
    char provider_id[32];
    char model[128];
    char *body;
    size_t body_len;
    uint64_t created_at, expires_at, last_hit_at;
    unsigned long long hits;
    unsigned long long prompt_tokens, completion_tokens, total_tokens;
} cache_entry;

typedef struct {
    pthread_mutex_t mu;
    pthread_mutex_t save_mu;
    char data_dir[512];
    char admin_token[96];
    int port;

    /* settings */
    int cache_enabled;
    int cache_ttl_sec; /* 0 = never expire */
    int cache_max_entries;
    int cache_max_body_bytes;
    int upstream_timeout_sec;
    int max_retries;
    int require_api_key;

    provider *providers;
    int n_providers, cap_providers;
    apikey *keys;
    int n_keys, cap_keys;
    cache_entry *cache;
    int n_cache, cap_cache;

    stats st;
    int dirty_state, dirty_cache;
    uint64_t last_state_save_ms;
} gateway;

void gw_init(gateway *g, const char *data_dir, int port);
void gw_destroy(gateway *g);
void gw_flush(gateway *g);

/* auth helpers (copy results into caller buffers) */
int gw_check_admin(gateway *g, const char *token);
int gw_auth_key(gateway *g, const char *key, char *id_out, size_t id_sz, char *name_out, size_t name_sz);
int gw_require_api_key(gateway *g);

/* admin snapshots: caller frees returned string */
char *gw_admin_overview_json(gateway *g);
char *gw_admin_providers_json(gateway *g);
char *gw_admin_keys_json(gateway *g);
char *gw_admin_stats_json(gateway *g);
char *gw_admin_cache_json(gateway *g);
char *gw_admin_models_json(gateway *g);
char *gw_admin_settings_json(gateway *g);

/* mutations: return 0 on success, -1 on error (err filled) */
int gw_add_provider(gateway *g, const json *body, char **out_json, char *err, size_t errsz);
int gw_update_provider(gateway *g, const char *id, const json *body, char **out_json, char *err, size_t errsz);
int gw_delete_provider(gateway *g, const char *id, char *err, size_t errsz);
void gw_note_provider_test(gateway *g, const char *id, int ok, long status, double ms, const char *msg);

int gw_add_key(gateway *g, const json *body, char **out_json, char *err, size_t errsz);
int gw_update_key(gateway *g, const char *id, const json *body, char *err, size_t errsz);
int gw_delete_key(gateway *g, const char *id, char *err, size_t errsz);

int gw_update_settings(gateway *g, const json *body, char *err, size_t errsz);
int gw_clear_cache(gateway *g);
int gw_delete_cache_entry(gateway *g, const char *hash, char *err, size_t errsz);
void gw_reset_stats(gateway *g);

/* request path helpers */
typedef struct {
    char id[32];
    char name[64];
    char base_url[256];
    char api_key[256];
} provider_snap;

int gw_pick_provider(gateway *g, const char *model, char tried[][32], int n_tried, provider_snap *out);
int gw_cache_lookup(gateway *g, const char *hash, char **body_out, size_t *len_out,
                    char *provider_id_out, size_t pid_sz, char *model_out, size_t model_sz,
                    unsigned long long *pt, unsigned long long *ct, unsigned long long *tt);
void gw_cache_store(gateway *g, const char *hash, const char *body, size_t len,
                    const char *provider_id, const char *model,
                    unsigned long long pt, unsigned long long ct, unsigned long long tt);

void gw_account_success(gateway *g, const char *key_id, const char *provider_id, const char *model,
                        int cache_status /* 0 bypass, 1 hit, 2 miss */,
                        unsigned long long pt, unsigned long long ct, unsigned long long tt,
                        int estimated, uint64_t latency_ms, size_t bytes_in, size_t bytes_out);
void gw_account_error(gateway *g, const char *key_id, const char *provider_id, const char *model,
                      uint64_t latency_ms, size_t bytes_in, size_t bytes_out);
void gw_account_upstream_error(gateway *g, const char *provider_id, const char *msg, int failover);
void gw_account_unauthenticated(gateway *g);
void gw_account_admin(gateway *g);

#endif
