#define _GNU_SOURCE
#include "state.h"
#include "util.h"

#include <errno.h>
#include <fcntl.h>
#include <fnmatch.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <unistd.h>

static const char *SEED_MODELS[] = {
    "deepseek-ai/DeepSeek-V4-Flash-0731",
    "deepseek-ai/DeepSeek-V4-Pro",
    "deepseek-ai/DeepSeek-V4.1-Flash",
    "deepseek-ai/DeepSeek-V4.1-Flash-1017",
    "deepseek-ai/DeepSeek-V4.1-Flash-1214",
    "moonshotai/kimi-k3.1-pro",
    "relace-apply-3",
    "relace-search",
    "z-ai/glm-5.3",
};
static const int N_SEED_MODELS = (int)(sizeof(SEED_MODELS) / sizeof(SEED_MODELS[0]));

/* ------------------------------------------------------------ small helpers */

static void rand_hex(char *out, size_t nbytes) {
    unsigned char *b = xmalloc(nbytes);
    rand_bytes(b, nbytes);
    hex_encode(b, nbytes, out);
    free(b);
}

static void make_id(char *out, size_t sz, const char *prefix) {
    char h[17];
    rand_hex(h, 8);
    snprintf(out, sz, "%s%s", prefix, h);
}

static void copy_str(char *dst, size_t sz, const char *src) {
    if (!dst || sz == 0) return;
    if (!src) src = "";
    snprintf(dst, sz, "%s", src);
}

static void mask_key(const char *key, char *out, size_t sz) {
    size_t n = key ? strlen(key) : 0;
    if (n == 0) {
        if (sz) out[0] = '\0';
    } else if (n <= 10) {
        snprintf(out, sz, "****");
    } else {
        snprintf(out, sz, "%.4s...%.4s", key, key + n - 4);
    }
}

static json *jnum_u64(unsigned long long v) { return json_new_num((double)v); }

static int model_matches(const provider *p, const char *model) {
    if (!model || !model[0]) return 0;
    if (p->n_models == 0) return 1;
    for (int i = 0; i < p->n_models; i++) {
        const char *pat = p->models[i];
        if (strcmp(pat, "*") == 0) return 1;
        if (fnmatch(pat, model, 0) == 0) return 1;
    }
    return 0;
}

int gw_require_api_key(gateway *g) {
    pthread_mutex_lock(&g->mu);
    int r = g->require_api_key;
    pthread_mutex_unlock(&g->mu);
    return r;
}

/* ------------------------------------------------------------ file helpers */

static void ensure_dir(const char *path) {
    char tmp[512];
    copy_str(tmp, sizeof(tmp), path);
    size_t n = strlen(tmp);
    while (n > 1 && tmp[n - 1] == '/') tmp[--n] = '\0';
    for (char *p = tmp + 1; *p; p++) {
        if (*p == '/') {
            *p = '\0';
            mkdir(tmp, 0755);
            *p = '/';
        }
    }
    mkdir(tmp, 0755);
}

static int write_file_atomic(const char *path, const char *data, size_t len) {
    char tmp[600];
    snprintf(tmp, sizeof(tmp), "%s.tmp.%d", path, (int)getpid());
    int fd = open(tmp, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0600);
    if (fd < 0) return -1;
    size_t off = 0;
    while (off < len) {
        ssize_t w = write(fd, data + off, len - off);
        if (w <= 0) {
            if (w < 0 && errno == EINTR) continue;
            close(fd);
            unlink(tmp);
            return -1;
        }
        off += (size_t)w;
    }
    fsync(fd);
    close(fd);
    if (rename(tmp, path) != 0) {
        unlink(tmp);
        return -1;
    }
    return 0;
}

static char *read_file(const char *path, size_t *len_out) {
    FILE *f = fopen(path, "rb");
    if (!f) return NULL;
    sb b;
    sb_init(&b);
    char buf[8192];
    size_t n;
    while ((n = fread(buf, 1, sizeof(buf), f)) > 0) sb_append(&b, buf, n);
    fclose(f);
    return sb_detach(&b, len_out);
}

/* ------------------------------------------------------------ stats json */

static json *model_stat_to_json(const model_stat *m) {
    json *o = json_new_obj();
    json_obj_set(o, "model", json_new_str(m->model));
    json_obj_set(o, "requests", jnum_u64(m->requests));
    json_obj_set(o, "errors", jnum_u64(m->errors));
    json_obj_set(o, "cache_hits", jnum_u64(m->cache_hits));
    json_obj_set(o, "prompt_tokens", jnum_u64(m->prompt_tokens));
    json_obj_set(o, "completion_tokens", jnum_u64(m->completion_tokens));
    json_obj_set(o, "total_tokens", jnum_u64(m->total_tokens));
    double avg = m->requests ? m->total_latency_ms / (double)m->requests : 0;
    json_obj_set(o, "avg_latency_ms", json_new_num(avg));
    json_obj_set(o, "total_latency_ms", json_new_num(m->total_latency_ms));
    return o;
}

static json *stats_to_json_locked(const gateway *g, int with_series) {
    const stats *s = &g->st;
    json *o = json_new_obj();
    uint64_t now = now_sec();
    if (s->requests_total) {
        json_obj_set(o, "avg_latency_ms", json_new_num(s->total_latency_ms / (double)s->requests_total));
    } else {
        json_obj_set(o, "avg_latency_ms", json_new_num(0));
    }
    json_obj_set(o, "started_at", jnum_u64(s->started_at));
    json_obj_set(o, "uptime_sec", jnum_u64(now > s->started_at ? now - s->started_at : 0));
    json_obj_set(o, "requests_total", jnum_u64(s->requests_total));
    json_obj_set(o, "requests_ok", jnum_u64(s->requests_ok));
    json_obj_set(o, "requests_err", jnum_u64(s->requests_err));
    json_obj_set(o, "unauthorized", jnum_u64(s->unauthorized));
    json_obj_set(o, "cache_hits", jnum_u64(s->cache_hits));
    json_obj_set(o, "cache_misses", jnum_u64(s->cache_misses));
    json_obj_set(o, "cache_bypass", jnum_u64(s->cache_bypass));
    json_obj_set(o, "cache_stores", jnum_u64(s->cache_stores));
    json_obj_set(o, "cache_evictions", jnum_u64(s->cache_evictions));
    json_obj_set(o, "cache_expired", jnum_u64(s->cache_expired));
    json_obj_set(o, "prompt_tokens", jnum_u64(s->prompt_tokens));
    json_obj_set(o, "completion_tokens", jnum_u64(s->completion_tokens));
    json_obj_set(o, "total_tokens", jnum_u64(s->total_tokens));
    json_obj_set(o, "estimated_usage", jnum_u64(s->estimated_usage));
    json_obj_set(o, "cached_tokens_saved", jnum_u64(s->cached_tokens_saved));
    json_obj_set(o, "tokens_saved", jnum_u64(s->cached_tokens_saved));
    json_obj_set(o, "bytes_in", jnum_u64(s->bytes_in));
    json_obj_set(o, "bytes_out", jnum_u64(s->bytes_out));
    json_obj_set(o, "upstream_requests", jnum_u64(s->upstream_requests));
    json_obj_set(o, "upstream_errors", jnum_u64(s->upstream_errors));
    json_obj_set(o, "failovers", jnum_u64(s->failovers));
    json_obj_set(o, "admin_requests", jnum_u64(s->admin_requests));
    json_obj_set(o, "total_latency_ms", json_new_num(s->total_latency_ms));

    int active_p = 0;
    for (int i = 0; i < g->n_providers; i++)
        if (g->providers[i].enabled && g->providers[i].weight > 0) active_p++;
    int active_k = 0;
    for (int i = 0; i < g->n_keys; i++)
        if (g->keys[i].enabled) active_k++;
    unsigned long long cache_bytes = 0;
    for (int i = 0; i < g->n_cache; i++) cache_bytes += g->cache[i].body_len;
    json_obj_set(o, "providers_active", json_new_num(active_p));
    json_obj_set(o, "providers_total", json_new_num(g->n_providers));
    json_obj_set(o, "keys_active", json_new_num(active_k));
    json_obj_set(o, "keys_total", json_new_num(g->n_keys));
    json_obj_set(o, "cache_entries", json_new_num(g->n_cache));
    json_obj_set(o, "cache_bytes", jnum_u64(cache_bytes));
    json *models = json_new_arr();
    for (int i = 0; i < s->n_models; i++) json_arr_push(models, model_stat_to_json(&s->models[i]));
    json_obj_set(o, "models", models);

    if (with_series) {
        json *series = json_new_arr();
        uint64_t cur_min = (now / 60) * 60;
        for (int k = 59; k >= 0; k--) {
            uint64_t t = cur_min - (uint64_t)k * 60;
            int idx = (int)((t / 60) % GW_MINUTE_BUCKETS);
            const minute_bucket *b = &s->minutes[idx];
            json *bo = json_new_obj();
            json_obj_set(bo, "t", jnum_u64(t));
            if (b->ts_sec == t) {
                json_obj_set(bo, "requests", jnum_u64(b->requests));
                json_obj_set(bo, "errors", jnum_u64(b->errors));
                json_obj_set(bo, "cache_hits", jnum_u64(b->cache_hits));
                json_obj_set(bo, "prompt_tokens", jnum_u64(b->prompt_tokens));
                json_obj_set(bo, "completion_tokens", jnum_u64(b->completion_tokens));
            } else {
                json_obj_set(bo, "requests", json_new_num(0));
                json_obj_set(bo, "errors", json_new_num(0));
                json_obj_set(bo, "cache_hits", json_new_num(0));
                json_obj_set(bo, "prompt_tokens", json_new_num(0));
                json_obj_set(bo, "completion_tokens", json_new_num(0));
            }
            json_arr_push(series, bo);
        }
        json_obj_set(o, "series", series);
    }
    return o;
}

static json *settings_to_json_locked(const gateway *g) {
    json *o = json_new_obj();
    json_obj_set(o, "cache_enabled", json_new_bool(g->cache_enabled));
    json_obj_set(o, "cache_ttl_sec", json_new_num(g->cache_ttl_sec));
    json_obj_set(o, "cache_max_entries", json_new_num(g->cache_max_entries));
    json_obj_set(o, "cache_max_body_bytes", json_new_num(g->cache_max_body_bytes));
    json_obj_set(o, "upstream_timeout_sec", json_new_num(g->upstream_timeout_sec));
    json_obj_set(o, "max_retries", json_new_num(g->max_retries));
    json_obj_set(o, "require_api_key", json_new_bool(g->require_api_key));
    return o;
}

/* ------------------------------------------------------------ provider / key json */

static double provider_share_locked(const gateway *g, const provider *p) {
    if (!p->enabled) return 0;
    double total = 0;
    for (int i = 0; i < g->n_providers; i++)
        if (g->providers[i].enabled) total += g->providers[i].weight;
    if (total <= 0) return 0;
    return p->weight / total * 100.0;
}

static json *provider_to_json_locked(const gateway *g, const provider *p) {
    json *o = json_new_obj();
    json_obj_set(o, "id", json_new_str(p->id));
    json_obj_set(o, "name", json_new_str(p->name));
    json_obj_set(o, "base_url", json_new_str(p->base_url));
    char masked[64];
    mask_key(p->api_key, masked, sizeof(masked));
    json_obj_set(o, "api_key_masked", json_new_str(masked));
    json_obj_set(o, "has_key", json_new_bool(p->api_key[0] != '\0'));
    json *models = json_new_arr();
    for (int i = 0; i < p->n_models; i++) json_arr_push(models, json_new_str(p->models[i]));
    json_obj_set(o, "models", models);
    json_obj_set(o, "weight", json_new_num(p->weight));
    json_obj_set(o, "enabled", json_new_bool(p->enabled));
    json_obj_set(o, "created_at", jnum_u64(p->created_at));
    json_obj_set(o, "share_pct", json_new_num(provider_share_locked(g, p)));

    json *st = json_new_obj();
    json_obj_set(st, "requests", jnum_u64(p->requests));
    json_obj_set(st, "success", jnum_u64(p->success));
    json_obj_set(st, "errors", jnum_u64(p->errors));
    json_obj_set(st, "cache_hits", jnum_u64(p->cache_hits));
    json_obj_set(st, "upstream_calls", jnum_u64(p->upstream_calls));
    json_obj_set(st, "failovers", jnum_u64(p->failovers));
    json_obj_set(st, "prompt_tokens", jnum_u64(p->prompt_tokens));
    json_obj_set(st, "completion_tokens", jnum_u64(p->completion_tokens));
    json_obj_set(st, "total_tokens", jnum_u64(p->total_tokens));
    json_obj_set(st, "bytes_in", jnum_u64(p->bytes_in));
    json_obj_set(st, "bytes_out", jnum_u64(p->bytes_out));
    double avg = p->requests ? p->total_latency_ms / (double)p->requests : 0;
    json_obj_set(st, "avg_latency_ms", json_new_num(avg));
    json_obj_set(st, "last_used", jnum_u64(p->last_used));
    json_obj_set(st, "last_error", jnum_u64(p->last_error));
    json_obj_set(st, "last_error_msg", json_new_str(p->last_error_msg));
    json_obj_set(o, "stats", st);

    json *test = json_new_obj();
    json_obj_set(test, "at", jnum_u64(p->last_test_at));
    json_obj_set(test, "ok", json_new_bool(p->last_test_ok));
    json_obj_set(test, "status", json_new_num((double)p->last_test_status));
    json_obj_set(test, "latency_ms", json_new_num(p->last_test_ms));
    json_obj_set(test, "message", json_new_str(p->last_test_msg));
    json_obj_set(o, "last_test", test);
    return o;
}

static json *key_to_json_locked(const apikey *k) {
    json *o = json_new_obj();
    json_obj_set(o, "id", json_new_str(k->id));
    json_obj_set(o, "name", json_new_str(k->name));
    json_obj_set(o, "key", json_new_str(k->key));
    json_obj_set(o, "enabled", json_new_bool(k->enabled));
    json_obj_set(o, "created_at", jnum_u64(k->created_at));
    json_obj_set(o, "last_used", jnum_u64(k->last_used));
    json *st = json_new_obj();
    json_obj_set(st, "requests", jnum_u64(k->requests));
    json_obj_set(st, "success", jnum_u64(k->success));
    json_obj_set(st, "errors", jnum_u64(k->errors));
    json_obj_set(st, "cache_hits", jnum_u64(k->cache_hits));
    json_obj_set(st, "prompt_tokens", jnum_u64(k->prompt_tokens));
    json_obj_set(st, "completion_tokens", jnum_u64(k->completion_tokens));
    json_obj_set(st, "total_tokens", jnum_u64(k->total_tokens));
    json_obj_set(st, "bytes_in", jnum_u64(k->bytes_in));
    json_obj_set(st, "bytes_out", jnum_u64(k->bytes_out));
    double avg = k->requests ? k->total_latency_ms / (double)k->requests : 0;
    json_obj_set(st, "avg_latency_ms", json_new_num(avg));
    json_obj_set(o, "stats", st);
    return o;
}

static json *cache_entry_to_json_locked(const cache_entry *e, int include_body) {
    json *o = json_new_obj();
    json_obj_set(o, "hash", json_new_str(e->hash));
    json_obj_set(o, "provider_id", json_new_str(e->provider_id));
    json_obj_set(o, "model", json_new_str(e->model));
    json_obj_set(o, "body_len", json_new_num((double)e->body_len));
    json_obj_set(o, "created_at", jnum_u64(e->created_at));
    json_obj_set(o, "expires_at", jnum_u64(e->expires_at));
    json_obj_set(o, "last_hit_at", jnum_u64(e->last_hit_at));
    json_obj_set(o, "hits", jnum_u64(e->hits));
    json_obj_set(o, "prompt_tokens", jnum_u64(e->prompt_tokens));
    json_obj_set(o, "completion_tokens", jnum_u64(e->completion_tokens));
    json_obj_set(o, "total_tokens", jnum_u64(e->total_tokens));
    if (include_body) json_obj_set(o, "body", json_new_str(e->body ? e->body : ""));
    return o;
}

static char *json_detach_str(json *j) {
    sb b;
    sb_init(&b);
    json_serialize(j, &b);
    json_free(j);
    return sb_detach(&b, NULL);
}

/* ------------------------------------------------------------ persistence: serialize */

static json *provider_persist_json(const provider *p) {
    json *o = json_new_obj();
    json_obj_set(o, "id", json_new_str(p->id));
    json_obj_set(o, "name", json_new_str(p->name));
    json_obj_set(o, "base_url", json_new_str(p->base_url));
    json_obj_set(o, "api_key", json_new_str(p->api_key));
    json *models = json_new_arr();
    for (int i = 0; i < p->n_models; i++) json_arr_push(models, json_new_str(p->models[i]));
    json_obj_set(o, "models", models);
    json_obj_set(o, "weight", json_new_num(p->weight));
    json_obj_set(o, "enabled", json_new_bool(p->enabled));
    json_obj_set(o, "created_at", jnum_u64(p->created_at));
    json *st = json_new_obj();
    json_obj_set(st, "requests", jnum_u64(p->requests));
    json_obj_set(st, "success", jnum_u64(p->success));
    json_obj_set(st, "errors", jnum_u64(p->errors));
    json_obj_set(st, "cache_hits", jnum_u64(p->cache_hits));
    json_obj_set(st, "upstream_calls", jnum_u64(p->upstream_calls));
    json_obj_set(st, "failovers", jnum_u64(p->failovers));
    json_obj_set(st, "prompt_tokens", jnum_u64(p->prompt_tokens));
    json_obj_set(st, "completion_tokens", jnum_u64(p->completion_tokens));
    json_obj_set(st, "total_tokens", jnum_u64(p->total_tokens));
    json_obj_set(st, "bytes_in", jnum_u64(p->bytes_in));
    json_obj_set(st, "bytes_out", jnum_u64(p->bytes_out));
    json_obj_set(st, "total_latency_ms", json_new_num(p->total_latency_ms));
    json_obj_set(st, "last_used", jnum_u64(p->last_used));
    json_obj_set(st, "last_error", jnum_u64(p->last_error));
    json_obj_set(st, "last_error_msg", json_new_str(p->last_error_msg));
    json_obj_set(o, "stats", st);
    json *test = json_new_obj();
    json_obj_set(test, "at", jnum_u64(p->last_test_at));
    json_obj_set(test, "ok", json_new_bool(p->last_test_ok));
    json_obj_set(test, "status", json_new_num((double)p->last_test_status));
    json_obj_set(test, "latency_ms", json_new_num(p->last_test_ms));
    json_obj_set(test, "message", json_new_str(p->last_test_msg));
    json_obj_set(o, "last_test", test);
    return o;
}

static json *key_persist_json(const apikey *k) {
    json *o = json_new_obj();
    json_obj_set(o, "id", json_new_str(k->id));
    json_obj_set(o, "name", json_new_str(k->name));
    json_obj_set(o, "key", json_new_str(k->key));
    json_obj_set(o, "enabled", json_new_bool(k->enabled));
    json_obj_set(o, "created_at", jnum_u64(k->created_at));
    json_obj_set(o, "last_used", jnum_u64(k->last_used));
    json *st = json_new_obj();
    json_obj_set(st, "requests", jnum_u64(k->requests));
    json_obj_set(st, "success", jnum_u64(k->success));
    json_obj_set(st, "errors", jnum_u64(k->errors));
    json_obj_set(st, "cache_hits", jnum_u64(k->cache_hits));
    json_obj_set(st, "prompt_tokens", jnum_u64(k->prompt_tokens));
    json_obj_set(st, "completion_tokens", jnum_u64(k->completion_tokens));
    json_obj_set(st, "total_tokens", jnum_u64(k->total_tokens));
    json_obj_set(st, "bytes_in", jnum_u64(k->bytes_in));
    json_obj_set(st, "bytes_out", jnum_u64(k->bytes_out));
    json_obj_set(st, "total_latency_ms", json_new_num(k->total_latency_ms));
    json_obj_set(o, "stats", st);
    return o;
}

static json *stats_persist_json_locked(const gateway *g) {
    const stats *s = &g->st;
    json *o = json_new_obj();
    json_obj_set(o, "started_at", jnum_u64(s->started_at));
    json_obj_set(o, "requests_total", jnum_u64(s->requests_total));
    json_obj_set(o, "requests_ok", jnum_u64(s->requests_ok));
    json_obj_set(o, "requests_err", jnum_u64(s->requests_err));
    json_obj_set(o, "unauthorized", jnum_u64(s->unauthorized));
    json_obj_set(o, "cache_hits", jnum_u64(s->cache_hits));
    json_obj_set(o, "cache_misses", jnum_u64(s->cache_misses));
    json_obj_set(o, "cache_bypass", jnum_u64(s->cache_bypass));
    json_obj_set(o, "cache_stores", jnum_u64(s->cache_stores));
    json_obj_set(o, "cache_evictions", jnum_u64(s->cache_evictions));
    json_obj_set(o, "cache_expired", jnum_u64(s->cache_expired));
    json_obj_set(o, "prompt_tokens", jnum_u64(s->prompt_tokens));
    json_obj_set(o, "completion_tokens", jnum_u64(s->completion_tokens));
    json_obj_set(o, "total_tokens", jnum_u64(s->total_tokens));
    json_obj_set(o, "estimated_usage", jnum_u64(s->estimated_usage));
    json_obj_set(o, "cached_tokens_saved", jnum_u64(s->cached_tokens_saved));
    json_obj_set(o, "bytes_in", jnum_u64(s->bytes_in));
    json_obj_set(o, "bytes_out", jnum_u64(s->bytes_out));
    json_obj_set(o, "upstream_requests", jnum_u64(s->upstream_requests));
    json_obj_set(o, "upstream_errors", jnum_u64(s->upstream_errors));
    json_obj_set(o, "failovers", jnum_u64(s->failovers));
    json_obj_set(o, "admin_requests", jnum_u64(s->admin_requests));
    json_obj_set(o, "total_latency_ms", json_new_num(s->total_latency_ms));
    json *models = json_new_arr();
    for (int i = 0; i < s->n_models; i++) {
        const model_stat *m = &s->models[i];
        json *mo = json_new_obj();
        json_obj_set(mo, "model", json_new_str(m->model));
        json_obj_set(mo, "requests", jnum_u64(m->requests));
        json_obj_set(mo, "errors", jnum_u64(m->errors));
        json_obj_set(mo, "cache_hits", jnum_u64(m->cache_hits));
        json_obj_set(mo, "prompt_tokens", jnum_u64(m->prompt_tokens));
        json_obj_set(mo, "completion_tokens", jnum_u64(m->completion_tokens));
        json_obj_set(mo, "total_tokens", jnum_u64(m->total_tokens));
        json_obj_set(mo, "total_latency_ms", json_new_num(m->total_latency_ms));
        json_arr_push(models, mo);
    }
    json_obj_set(o, "models", models);
    return o;
}

static char *state_serialize_locked(gateway *g) {
    json *root = json_new_obj();
    json_obj_set(root, "version", json_new_num(1));
    json_obj_set(root, "admin_token", json_new_str(g->admin_token));
    json_obj_set(root, "settings", settings_to_json_locked(g));
    json *provs = json_new_arr();
    for (int i = 0; i < g->n_providers; i++) json_arr_push(provs, provider_persist_json(&g->providers[i]));
    json_obj_set(root, "providers", provs);
    json *keys = json_new_arr();
    for (int i = 0; i < g->n_keys; i++) json_arr_push(keys, key_persist_json(&g->keys[i]));
    json_obj_set(root, "keys", keys);
    json_obj_set(root, "stats", stats_persist_json_locked(g));
    char *out = json_detach_str(root);
    g->dirty_state = 0;
    g->last_state_save_ms = now_ms();
    return out;
}

static char *cache_serialize_locked(gateway *g) {
    json *root = json_new_obj();
    json_obj_set(root, "version", json_new_num(1));
    json *arr = json_new_arr();
    for (int i = 0; i < g->n_cache; i++) json_arr_push(arr, cache_entry_to_json_locked(&g->cache[i], 1));
    json_obj_set(root, "entries", arr);
    char *out = json_detach_str(root);
    g->dirty_cache = 0;
    return out;
}

/* ------------------------------------------------------------ persistence: load */

static unsigned long long get_u64(const json *o, const char *k) {
    json *v = json_obj_get(o, k);
    if (!v || v->type != J_NUM || v->u.num < 0) return 0;
    return (unsigned long long)v->u.num;
}

static void provider_clear_models(provider *p) {
    for (int i = 0; i < p->n_models; i++) free(p->models[i]);
    p->n_models = 0;
}

static void provider_add_model(provider *p, const char *m) {
    if (p->n_models >= GW_MAX_MODELS) return;
    for (int i = 0; i < p->n_models; i++)
        if (strcmp(p->models[i], m) == 0) return;
    p->models[p->n_models++] = xstrdup(m);
}

static void load_provider_stats(provider *p, const json *st) {
    if (!st || st->type != J_OBJ) return;
    p->requests = get_u64(st, "requests");
    p->success = get_u64(st, "success");
    p->errors = get_u64(st, "errors");
    p->cache_hits = get_u64(st, "cache_hits");
    p->upstream_calls = get_u64(st, "upstream_calls");
    p->failovers = get_u64(st, "failovers");
    p->prompt_tokens = get_u64(st, "prompt_tokens");
    p->completion_tokens = get_u64(st, "completion_tokens");
    p->total_tokens = get_u64(st, "total_tokens");
    p->bytes_in = get_u64(st, "bytes_in");
    p->bytes_out = get_u64(st, "bytes_out");
    p->total_latency_ms = json_get_num(st, "total_latency_ms", 0);
    p->last_used = get_u64(st, "last_used");
    p->last_error = get_u64(st, "last_error");
    copy_str(p->last_error_msg, sizeof(p->last_error_msg), json_get_str(st, "last_error_msg"));
}

static void load_key_stats(apikey *k, const json *st) {
    if (!st || st->type != J_OBJ) return;
    k->requests = get_u64(st, "requests");
    k->success = get_u64(st, "success");
    k->errors = get_u64(st, "errors");
    k->cache_hits = get_u64(st, "cache_hits");
    k->prompt_tokens = get_u64(st, "prompt_tokens");
    k->completion_tokens = get_u64(st, "completion_tokens");
    k->total_tokens = get_u64(st, "total_tokens");
    k->bytes_in = get_u64(st, "bytes_in");
    k->bytes_out = get_u64(st, "bytes_out");
    k->total_latency_ms = json_get_num(st, "total_latency_ms", 0);
}

static void load_stats(gateway *g, const json *so) {
    stats *s = &g->st;
    if (!so || so->type != J_OBJ) return;
    s->started_at = get_u64(so, "started_at");
    s->requests_total = get_u64(so, "requests_total");
    s->requests_ok = get_u64(so, "requests_ok");
    s->requests_err = get_u64(so, "requests_err");
    s->unauthorized = get_u64(so, "unauthorized");
    s->cache_hits = get_u64(so, "cache_hits");
    s->cache_misses = get_u64(so, "cache_misses");
    s->cache_bypass = get_u64(so, "cache_bypass");
    s->cache_stores = get_u64(so, "cache_stores");
    s->cache_evictions = get_u64(so, "cache_evictions");
    s->cache_expired = get_u64(so, "cache_expired");
    s->prompt_tokens = get_u64(so, "prompt_tokens");
    s->completion_tokens = get_u64(so, "completion_tokens");
    s->total_tokens = get_u64(so, "total_tokens");
    s->estimated_usage = get_u64(so, "estimated_usage");
    s->cached_tokens_saved = get_u64(so, "cached_tokens_saved");
    s->bytes_in = get_u64(so, "bytes_in");
    s->bytes_out = get_u64(so, "bytes_out");
    s->upstream_requests = get_u64(so, "upstream_requests");
    s->upstream_errors = get_u64(so, "upstream_errors");
    s->failovers = get_u64(so, "failovers");
    s->admin_requests = get_u64(so, "admin_requests");
    s->total_latency_ms = json_get_num(so, "total_latency_ms", 0);
    s->n_models = 0;
    json *models = json_obj_get(so, "models");
    if (models && models->type == J_ARR) {
        for (size_t i = 0; i < models->u.arr.len && s->n_models < GW_MAX_MODEL_STATS; i++) {
            json *mo = models->u.arr.items[i];
            if (!mo || mo->type != J_OBJ) continue;
            model_stat *m = &s->models[s->n_models++];
            memset(m, 0, sizeof(*m));
            copy_str(m->model, sizeof(m->model), json_get_str(mo, "model"));
            m->requests = get_u64(mo, "requests");
            m->errors = get_u64(mo, "errors");
            m->cache_hits = get_u64(mo, "cache_hits");
            m->prompt_tokens = get_u64(mo, "prompt_tokens");
            m->completion_tokens = get_u64(mo, "completion_tokens");
            m->total_tokens = get_u64(mo, "total_tokens");
            m->total_latency_ms = json_get_num(mo, "total_latency_ms", 0);
        }
    }
    if (s->started_at == 0) s->started_at = now_sec();
}

static void apply_settings(gateway *g, const json *so) {
    if (!so || so->type != J_OBJ) return;
    if (json_obj_get(so, "cache_enabled")) g->cache_enabled = json_get_bool(so, "cache_enabled", g->cache_enabled);
    if (json_obj_get(so, "cache_ttl_sec")) g->cache_ttl_sec = (int)json_get_num(so, "cache_ttl_sec", g->cache_ttl_sec);
    if (json_obj_get(so, "cache_max_entries")) g->cache_max_entries = (int)json_get_num(so, "cache_max_entries", g->cache_max_entries);
    if (json_obj_get(so, "cache_max_body_bytes")) g->cache_max_body_bytes = (int)json_get_num(so, "cache_max_body_bytes", g->cache_max_body_bytes);
    if (json_obj_get(so, "upstream_timeout_sec")) g->upstream_timeout_sec = (int)json_get_num(so, "upstream_timeout_sec", g->upstream_timeout_sec);
    if (json_obj_get(so, "max_retries")) g->max_retries = (int)json_get_num(so, "max_retries", g->max_retries);
    if (json_obj_get(so, "require_api_key")) g->require_api_key = json_get_bool(so, "require_api_key", g->require_api_key);
}

static void provider_push(gateway *g, const provider *p) {
    if (g->n_providers == g->cap_providers) {
        int nc = g->cap_providers ? g->cap_providers * 2 : 8;
        g->providers = xrealloc(g->providers, (size_t)nc * sizeof(provider));
        g->cap_providers = nc;
    }
    g->providers[g->n_providers++] = *p;
}

static void key_push(gateway *g, const apikey *k) {
    if (g->n_keys == g->cap_keys) {
        int nc = g->cap_keys ? g->cap_keys * 2 : 8;
        g->keys = xrealloc(g->keys, (size_t)nc * sizeof(apikey));
        g->cap_keys = nc;
    }
    g->keys[g->n_keys++] = *k;
}

static int load_state_file(gateway *g, const char *path) {
    size_t len = 0;
    char *data = read_file(path, &len);
    if (!data) return 0;
    char *err = NULL;
    json *root = json_parse(data, len, &err);
    free(data);
    if (!root || root->type != J_OBJ) {
        fprintf(stderr, "state: ignoring corrupt %s (%s)\n", path, err ? err : "not an object");
        free(err);
        json_free(root);
        return 0;
    }
    const char *tok = json_get_str(root, "admin_token");
    if (tok && tok[0]) copy_str(g->admin_token, sizeof(g->admin_token), tok);
    apply_settings(g, json_obj_get(root, "settings"));

    json *provs = json_obj_get(root, "providers");
    if (provs && provs->type == J_ARR) {
        for (size_t i = 0; i < provs->u.arr.len; i++) {
            json *po = provs->u.arr.items[i];
            if (!po || po->type != J_OBJ) continue;
            provider p;
            memset(&p, 0, sizeof(p));
            copy_str(p.id, sizeof(p.id), json_get_str(po, "id"));
            if (!p.id[0]) make_id(p.id, sizeof(p.id), "p_");
            copy_str(p.name, sizeof(p.name), json_get_str(po, "name"));
            copy_str(p.base_url, sizeof(p.base_url), json_get_str(po, "base_url"));
            copy_str(p.api_key, sizeof(p.api_key), json_get_str(po, "api_key"));
            json *models = json_obj_get(po, "models");
            if (models && models->type == J_ARR) {
                for (size_t m = 0; m < models->u.arr.len && p.n_models < GW_MAX_MODELS; m++) {
                    json *mv = models->u.arr.items[m];
                    if (mv && mv->type == J_STR) provider_add_model(&p, mv->u.str);
                }
            }
            if (p.n_models == 0) provider_add_model(&p, "*");
            p.weight = json_get_num(po, "weight", 100);
            p.enabled = json_get_bool(po, "enabled", 1);
            p.created_at = get_u64(po, "created_at");
            load_provider_stats(&p, json_obj_get(po, "stats"));
            json *test = json_obj_get(po, "last_test");
            if (test && test->type == J_OBJ) {
                p.last_test_at = get_u64(test, "at");
                p.last_test_ok = json_get_bool(test, "ok", 0);
                p.last_test_status = (long)json_get_num(test, "status", 0);
                p.last_test_ms = json_get_num(test, "latency_ms", 0);
                copy_str(p.last_test_msg, sizeof(p.last_test_msg), json_get_str(test, "message"));
            }
            provider_push(g, &p);
        }
    }
    json *keys = json_obj_get(root, "keys");
    if (keys && keys->type == J_ARR) {
        for (size_t i = 0; i < keys->u.arr.len; i++) {
            json *ko = keys->u.arr.items[i];
            if (!ko || ko->type != J_OBJ) continue;
            apikey k;
            memset(&k, 0, sizeof(k));
            copy_str(k.id, sizeof(k.id), json_get_str(ko, "id"));
            if (!k.id[0]) make_id(k.id, sizeof(k.id), "k_");
            copy_str(k.name, sizeof(k.name), json_get_str(ko, "name"));
            copy_str(k.key, sizeof(k.key), json_get_str(ko, "key"));
            if (!k.key[0]) continue;
            k.enabled = json_get_bool(ko, "enabled", 1);
            k.created_at = get_u64(ko, "created_at");
            k.last_used = get_u64(ko, "last_used");
            load_key_stats(&k, json_obj_get(ko, "stats"));
            key_push(g, &k);
        }
    }
    load_stats(g, json_obj_get(root, "stats"));
    json_free(root);
    free(err);
    return 1;
}

static void load_cache_file(gateway *g, const char *path) {
    size_t len = 0;
    char *data = read_file(path, &len);
    if (!data) return;
    char *err = NULL;
    json *root = json_parse(data, len, &err);
    free(data);
    if (!root || root->type != J_OBJ) {
        fprintf(stderr, "state: ignoring corrupt cache file (%s)\n", err ? err : "bad format");
        free(err);
        json_free(root);
        return;
    }
    free(err);
    json *arr = json_obj_get(root, "entries");
    uint64_t now = now_sec();
    if (arr && arr->type == J_ARR) {
        for (size_t i = 0; i < arr->u.arr.len; i++) {
            json *eo = arr->u.arr.items[i];
            if (!eo || eo->type != J_OBJ) continue;
            const char *hash = json_get_str(eo, "hash");
            const char *body = json_get_str(eo, "body");
            if (!hash || !body) continue;
            cache_entry e;
            memset(&e, 0, sizeof(e));
            copy_str(e.hash, sizeof(e.hash), hash);
            copy_str(e.provider_id, sizeof(e.provider_id), json_get_str(eo, "provider_id"));
            copy_str(e.model, sizeof(e.model), json_get_str(eo, "model"));
            e.body = xstrdup(body);
            e.body_len = strlen(body);
            e.created_at = get_u64(eo, "created_at");
            e.expires_at = get_u64(eo, "expires_at");
            e.last_hit_at = get_u64(eo, "last_hit_at");
            e.hits = get_u64(eo, "hits");
            e.prompt_tokens = get_u64(eo, "prompt_tokens");
            e.completion_tokens = get_u64(eo, "completion_tokens");
            e.total_tokens = get_u64(eo, "total_tokens");
            if (e.expires_at != 0 && now >= e.expires_at) {
                free(e.body);
                continue;
            }
            if (g->n_cache == g->cap_cache) {
                int nc = g->cap_cache ? g->cap_cache * 2 : 32;
                g->cache = xrealloc(g->cache, (size_t)nc * sizeof(cache_entry));
                g->cap_cache = nc;
            }
            g->cache[g->n_cache++] = e;
        }
    }
    json_free(root);
}

/* ------------------------------------------------------------ seed */

static void seed_relace(gateway *g) {
    provider p;
    memset(&p, 0, sizeof(p));
    copy_str(p.id, sizeof(p.id), "relace");
    copy_str(p.name, sizeof(p.name), "Relace");
    copy_str(p.base_url, sizeof(p.base_url), "https://models.relace.ai/v1");
    /* The Relace API key is never baked into the source. Provide it through the
     * RELACE_API_KEY environment variable on first run, or add it later from the
     * web UI. Without a key the provider is seeded disabled with an empty key. */
    const char *env_key = getenv("RELACE_API_KEY");
    int have_key = env_key && env_key[0];
    copy_str(p.api_key, sizeof(p.api_key), have_key ? env_key : "");
    for (int i = 0; i < N_SEED_MODELS; i++) provider_add_model(&p, SEED_MODELS[i]);
    p.weight = 100;
    p.enabled = have_key ? 1 : 0;
    p.created_at = now_sec();
    provider_push(g, &p);
}

static void seed_key(gateway *g, char *key_out, size_t key_sz) {
    apikey k;
    memset(&k, 0, sizeof(k));
    make_id(k.id, sizeof(k.id), "k_");
    copy_str(k.name, sizeof(k.name), "default");
    char h[41];
    rand_hex(h, 20);
    snprintf(k.key, sizeof(k.key), "sk-gw-%s", h);
    k.enabled = 1;
    k.created_at = now_sec();
    key_push(g, &k);
    if (key_out && key_sz) copy_str(key_out, key_sz, k.key);
}

/* ------------------------------------------------------------ lifecycle */

static void default_settings(gateway *g) {
    g->cache_enabled = 1;
    g->cache_ttl_sec = 3600;
    g->cache_max_entries = 1000;
    g->cache_max_body_bytes = 512 * 1024;
    g->upstream_timeout_sec = 180;
    g->max_retries = 2;
    g->require_api_key = 1;
}

static void save_admin_token_file(gateway *g) {
    char path[600];
    snprintf(path, sizeof(path), "%s/admin_token", g->data_dir);
    char buf[128];
    snprintf(buf, sizeof(buf), "%s\n", g->admin_token);
    write_file_atomic(path, buf, strlen(buf));
}

void gw_init(gateway *g, const char *data_dir, int port) {
    memset(g, 0, sizeof(*g));
    pthread_mutex_init(&g->mu, NULL);
    pthread_mutex_init(&g->save_mu, NULL);
    copy_str(g->data_dir, sizeof(g->data_dir), data_dir && data_dir[0] ? data_dir : "data");
    ensure_dir(g->data_dir);
    g->port = port;
    default_settings(g);
    g->st.started_at = now_sec();

    char state_path[600], cache_path[600];
    snprintf(state_path, sizeof(state_path), "%s/state.json", g->data_dir);
    snprintf(cache_path, sizeof(cache_path), "%s/cache.json", g->data_dir);

    int loaded = load_state_file(g, state_path);
    int seeded = 0;
    if (!loaded) {
        const char *env_tok = getenv("GATEWAY_ADMIN_TOKEN");
        if (env_tok && env_tok[0]) {
            copy_str(g->admin_token, sizeof(g->admin_token), env_tok);
        } else {
            char h[49];
            rand_hex(h, 24);
            copy_str(g->admin_token, sizeof(g->admin_token), h);
        }
        seed_relace(g);
        char newkey[96] = "";
        seed_key(g, newkey, sizeof(newkey));
        seeded = 1;
        fprintf(stderr, "\n[gateway] first run: seeded Relace provider and default API key:\n");
        fprintf(stderr, "          API key: %s\n", newkey);
        if (!g->providers[0].enabled)
            fprintf(stderr, "          Relace is disabled (no RELACE_API_KEY env var). Add its key in the UI and enable it.\n");
        g->dirty_state = 1;
    }
    if (!g->admin_token[0]) {
        char h[49];
        rand_hex(h, 24);
        copy_str(g->admin_token, sizeof(g->admin_token), h);
    }
    save_admin_token_file(g);
    load_cache_file(g, cache_path);
    if (seeded) {
        pthread_mutex_lock(&g->mu);
        char *s = state_serialize_locked(g);
        pthread_mutex_unlock(&g->mu);
        write_file_atomic(state_path, s, strlen(s));
        free(s);
    }
}

void gw_flush(gateway *g) {
    char *state = NULL, *cache = NULL;
    pthread_mutex_lock(&g->mu);
    int want_state = g->dirty_state || (now_ms() - g->last_state_save_ms) > 10000;
    if (want_state) state = state_serialize_locked(g);
    if (g->dirty_cache) cache = cache_serialize_locked(g);
    pthread_mutex_unlock(&g->mu);

    pthread_mutex_lock(&g->save_mu);
    char path[600];
    if (state) {
        snprintf(path, sizeof(path), "%s/state.json", g->data_dir);
        if (write_file_atomic(path, state, strlen(state)) != 0)
            fprintf(stderr, "state: failed to write %s: %s\n", path, strerror(errno));
        free(state);
    }
    if (cache) {
        snprintf(path, sizeof(path), "%s/cache.json", g->data_dir);
        if (write_file_atomic(path, cache, strlen(cache)) != 0)
            fprintf(stderr, "state: failed to write %s: %s\n", path, strerror(errno));
        free(cache);
    }
    pthread_mutex_unlock(&g->save_mu);
}

void gw_destroy(gateway *g) {
    gw_flush(g);
    /* force a final flush even if nothing was marked dirty */
    pthread_mutex_lock(&g->mu);
    g->dirty_state = 1;
    pthread_mutex_unlock(&g->mu);
    gw_flush(g);
}

/* ------------------------------------------------------------ auth */

int gw_check_admin(gateway *g, const char *token) {
    if (!token) return 0;
    char copy[96];
    pthread_mutex_lock(&g->mu);
    copy_str(copy, sizeof(copy), g->admin_token);
    pthread_mutex_unlock(&g->mu);
    size_t a = strlen(copy), b = strlen(token);
    if (a != b) return 0;
    unsigned char diff = 0;
    for (size_t i = 0; i < a; i++) diff |= (unsigned char)(copy[i] ^ token[i]);
    return diff == 0;
}

int gw_auth_key(gateway *g, const char *key, char *id_out, size_t id_sz, char *name_out, size_t name_sz) {
    if (!key || !key[0]) return 0;
    int ok = 0;
    pthread_mutex_lock(&g->mu);
    for (int i = 0; i < g->n_keys; i++) {
        apikey *k = &g->keys[i];
        if (k->enabled && strcmp(k->key, key) == 0) {
            if (id_out) copy_str(id_out, id_sz, k->id);
            if (name_out) copy_str(name_out, name_sz, k->name);
            ok = 1;
            break;
        }
    }
    pthread_mutex_unlock(&g->mu);
    return ok;
}

/* ------------------------------------------------------------ admin snapshots */

static json *providers_json_locked(gateway *g) {
    json *arr = json_new_arr();
    for (int i = 0; i < g->n_providers; i++) json_arr_push(arr, provider_to_json_locked(g, &g->providers[i]));
    return arr;
}

static json *keys_json_locked(gateway *g) {
    json *arr = json_new_arr();
    for (int i = 0; i < g->n_keys; i++) json_arr_push(arr, key_to_json_locked(&g->keys[i]));
    return arr;
}

static json *cache_json_locked(gateway *g, int include_entries) {
    json *o = json_new_obj();
    json_obj_set(o, "enabled", json_new_bool(g->cache_enabled));
    json_obj_set(o, "ttl_sec", json_new_num(g->cache_ttl_sec));
    json_obj_set(o, "max_entries", json_new_num(g->cache_max_entries));
    json_obj_set(o, "max_body_bytes", json_new_num(g->cache_max_body_bytes));
    json_obj_set(o, "entries_count", json_new_num(g->n_cache));
    unsigned long long bytes = 0, hits = 0, saved = 0;
    for (int i = 0; i < g->n_cache; i++) {
        bytes += g->cache[i].body_len;
        hits += g->cache[i].hits;
        saved += g->cache[i].total_tokens * g->cache[i].hits;
    }
    json_obj_set(o, "entries_bytes", jnum_u64(bytes));
    json_obj_set(o, "entry_hits", jnum_u64(hits));
    json_obj_set(o, "entry_tokens_saved", jnum_u64(saved));
    if (include_entries) {
        json *arr = json_new_arr();
        for (int i = 0; i < g->n_cache; i++) json_arr_push(arr, cache_entry_to_json_locked(&g->cache[i], 0));
        json_obj_set(o, "entries", arr);
    }
    return o;
}

static json *overview_json_locked(gateway *g) {
    json *o = json_new_obj();
    json_obj_set(o, "stats", stats_to_json_locked(g, 1));
    json_obj_set(o, "providers", providers_json_locked(g));
    json_obj_set(o, "keys", keys_json_locked(g));
    json_obj_set(o, "settings", settings_to_json_locked(g));
    json_obj_set(o, "cache", cache_json_locked(g, 0));
    return o;
}

char *gw_admin_overview_json(gateway *g) {
    pthread_mutex_lock(&g->mu);
    json *o = overview_json_locked(g);
    pthread_mutex_unlock(&g->mu);
    return json_detach_str(o);
}

char *gw_admin_providers_json(gateway *g) {
    pthread_mutex_lock(&g->mu);
    json *o = json_new_obj();
    json_obj_set(o, "providers", providers_json_locked(g));
    pthread_mutex_unlock(&g->mu);
    return json_detach_str(o);
}

char *gw_admin_keys_json(gateway *g) {
    pthread_mutex_lock(&g->mu);
    json *o = json_new_obj();
    json_obj_set(o, "keys", keys_json_locked(g));
    pthread_mutex_unlock(&g->mu);
    return json_detach_str(o);
}

char *gw_admin_stats_json(gateway *g) {
    pthread_mutex_lock(&g->mu);
    json *o = stats_to_json_locked(g, 1);
    pthread_mutex_unlock(&g->mu);
    return json_detach_str(o);
}

char *gw_admin_cache_json(gateway *g) {
    pthread_mutex_lock(&g->mu);
    json *o = cache_json_locked(g, 1);
    pthread_mutex_unlock(&g->mu);
    return json_detach_str(o);
}

char *gw_admin_settings_json(gateway *g) {
    pthread_mutex_lock(&g->mu);
    json *o = settings_to_json_locked(g);
    pthread_mutex_unlock(&g->mu);
    return json_detach_str(o);
}

char *gw_admin_models_json(gateway *g) {
    pthread_mutex_lock(&g->mu);
    json *arr = json_new_arr();
    for (int i = 0; i < g->n_providers; i++) {
        const provider *p = &g->providers[i];
        if (!p->enabled) continue;
        for (int m = 0; m < p->n_models; m++) {
            int found = 0;
            for (size_t k = 0; k < arr->u.arr.len; k++)
                if (strcmp(arr->u.arr.items[k]->u.str, p->models[m]) == 0) found = 1;
            if (!found) json_arr_push(arr, json_new_str(p->models[m]));
        }
    }
    json *o = json_new_obj();
    json_obj_set(o, "models", arr);
    pthread_mutex_unlock(&g->mu);
    return json_detach_str(o);
}

/* ------------------------------------------------------------ mutations */

static void set_err(char *err, size_t errsz, const char *msg) {
    if (err && errsz) snprintf(err, errsz, "%s", msg);
}

static int valid_base_url(const char *u) {
    return (strncmp(u, "http://", 7) == 0 && strlen(u) > 7) || (strncmp(u, "https://", 8) == 0 && strlen(u) > 8);
}

static void clean_base_url(char *dst, size_t sz, const char *src) {
    copy_str(dst, sz, src);
    char *t = str_trim(dst);
    if (t != dst) memmove(dst, t, strlen(t) + 1);
    size_t n = strlen(dst);
    while (n > 0 && dst[n - 1] == '/') dst[--n] = '\0';
}

/* Parses a models field (array of strings or a comma/newline separated string)
 * into p. Always leaves at least one pattern ("*"). Returns 0 ok, -1 error. */
static int parse_models_into(const json *v, provider *p, char *err, size_t errsz) {
    provider_clear_models(p);
    if (!v) {
        provider_add_model(p, "*");
        return 0;
    }
    if (v->type == J_ARR) {
        for (size_t i = 0; i < v->u.arr.len && p->n_models < GW_MAX_MODELS; i++) {
            json *it = v->u.arr.items[i];
            if (!it || it->type != J_STR) continue;
            char *tmp = xstrdup(it->u.str);
            char *save = NULL;
            for (char *tok = strtok_r(tmp, ",\n\r", &save); tok; tok = strtok_r(NULL, ",\n\r", &save)) {
                char *t = str_trim(tok);
                if (*t) provider_add_model(p, t);
            }
            free(tmp);
        }
    } else if (v->type == J_STR) {
        char *tmp = xstrdup(v->u.str);
        char *save = NULL;
        for (char *tok = strtok_r(tmp, ",\n\r", &save); tok; tok = strtok_r(NULL, ",\n\r", &save)) {
            char *t = str_trim(tok);
            if (*t) provider_add_model(p, t);
        }
        free(tmp);
    } else if (v->type != J_NULL) {
        set_err(err, errsz, "models must be an array of strings or a comma-separated string");
        provider_add_model(p, "*");
        return -1;
    }
    if (p->n_models == 0) provider_add_model(p, "*");
    return 0;
}

int gw_add_provider(gateway *g, const json *body, char **out_json, char *err, size_t errsz) {
    if (!body || body->type != J_OBJ) {
        set_err(err, errsz, "request body must be a JSON object");
        return -1;
    }
    provider p;
    memset(&p, 0, sizeof(p));
    const char *name = json_get_str(body, "name");
    const char *base_url = json_get_str(body, "base_url");
    if (!name || !name[0]) {
        set_err(err, errsz, "name is required");
        return -1;
    }
    if (!base_url || !base_url[0]) {
        set_err(err, errsz, "base_url is required");
        return -1;
    }
    provider_add_model(&p, "*");
    if (parse_models_into(json_obj_get(body, "models"), &p, err, errsz) != 0) {
        provider_clear_models(&p);
        return -1;
    }
    clean_base_url(p.base_url, sizeof(p.base_url), base_url);
    if (!valid_base_url(p.base_url)) {
        set_err(err, errsz, "base_url must start with http:// or https://");
        return -1;
    }
    copy_str(p.name, sizeof(p.name), name);
    char *tname = str_trim(p.name);
    if (tname != p.name) memmove(p.name, tname, strlen(tname) + 1);
    const char *api_key = json_get_str(body, "api_key");
    copy_str(p.api_key, sizeof(p.api_key), api_key ? api_key : "");
    char *tk = str_trim(p.api_key);
    if (tk != p.api_key) memmove(p.api_key, tk, strlen(tk) + 1);
    p.weight = json_get_num(body, "weight", 100);
    if (p.weight < 0) p.weight = 0;
    if (p.weight > 100) p.weight = 100;
    p.enabled = json_get_bool(body, "enabled", 1);
    make_id(p.id, sizeof(p.id), "p_");
    p.created_at = now_sec();

    pthread_mutex_lock(&g->mu);
    provider_push(g, &p);
    json *out = provider_to_json_locked(g, &g->providers[g->n_providers - 1]);
    g->dirty_state = 1;
    pthread_mutex_unlock(&g->mu);
    if (out_json) *out_json = json_detach_str(out);
    else json_free(out);
    return 0;
}

static provider *find_provider_locked(gateway *g, const char *id) {
    for (int i = 0; i < g->n_providers; i++)
        if (strcmp(g->providers[i].id, id) == 0) return &g->providers[i];
    return NULL;
}

int gw_update_provider(gateway *g, const char *id, const json *body, char **out_json, char *err, size_t errsz) {
    if (!body || body->type != J_OBJ) {
        set_err(err, errsz, "request body must be a JSON object");
        return -1;
    }
    pthread_mutex_lock(&g->mu);
    provider *p = find_provider_locked(g, id);
    if (!p) {
        pthread_mutex_unlock(&g->mu);
        set_err(err, errsz, "provider not found");
        return -1;
    }
    /* validate on copies first where needed */
    json *models_v = json_obj_get(body, "models");
    if (models_v) {
        provider tmp;
        memset(&tmp, 0, sizeof(tmp));
        char terr[128] = "";
        if (parse_models_into(models_v, &tmp, terr, sizeof(terr)) != 0) {
            pthread_mutex_unlock(&g->mu);
            set_err(err, errsz, terr);
            return -1;
        }
        provider_clear_models(p);
        p->n_models = tmp.n_models;
        for (int i = 0; i < tmp.n_models; i++) p->models[i] = tmp.models[i];
    }
    const char *s;
    if ((s = json_get_str(body, "name")) != NULL) {
        char tmp[64];
        copy_str(tmp, sizeof(tmp), s);
        char *t = str_trim(tmp);
        if (*t) copy_str(p->name, sizeof(p->name), t);
    }
    if ((s = json_get_str(body, "base_url")) != NULL) {
        char tmp[256];
        clean_base_url(tmp, sizeof(tmp), s);
        if (!valid_base_url(tmp)) {
            pthread_mutex_unlock(&g->mu);
            set_err(err, errsz, "base_url must start with http:// or https://");
            return -1;
        }
        copy_str(p->base_url, sizeof(p->base_url), tmp);
    }
    if (json_obj_get(body, "api_key")) {
        s = json_get_str(body, "api_key");
        if (s) {
            char tmp[256];
            copy_str(tmp, sizeof(tmp), s);
            char *t = str_trim(tmp);
            copy_str(p->api_key, sizeof(p->api_key), t);
        }
    }
    if (json_obj_get(body, "weight")) {
        double w = json_get_num(body, "weight", p->weight);
        if (w < 0) w = 0;
        if (w > 100) w = 100;
        p->weight = w;
    }
    if (json_obj_get(body, "enabled")) p->enabled = json_get_bool(body, "enabled", p->enabled);
    json *out = provider_to_json_locked(g, p);
    g->dirty_state = 1;
    pthread_mutex_unlock(&g->mu);
    if (out_json) *out_json = json_detach_str(out);
    else json_free(out);
    return 0;
}

int gw_delete_provider(gateway *g, const char *id, char *err, size_t errsz) {
    pthread_mutex_lock(&g->mu);
    int idx = -1;
    for (int i = 0; i < g->n_providers; i++)
        if (strcmp(g->providers[i].id, id) == 0) { idx = i; break; }
    if (idx < 0) {
        pthread_mutex_unlock(&g->mu);
        set_err(err, errsz, "provider not found");
        return -1;
    }
    provider_clear_models(&g->providers[idx]);
    for (int i = idx; i < g->n_providers - 1; i++) g->providers[i] = g->providers[i + 1];
    g->n_providers--;
    g->dirty_state = 1;
    pthread_mutex_unlock(&g->mu);
    return 0;
}

void gw_note_provider_test(gateway *g, const char *id, int ok, long status, double ms, const char *msg) {
    pthread_mutex_lock(&g->mu);
    provider *p = find_provider_locked(g, id);
    if (p) {
        p->last_test_at = now_sec();
        p->last_test_ok = ok;
        p->last_test_status = status;
        p->last_test_ms = ms;
        copy_str(p->last_test_msg, sizeof(p->last_test_msg), msg ? msg : "");
        g->dirty_state = 1;
    }
    pthread_mutex_unlock(&g->mu);
}

int gw_add_key(gateway *g, const json *body, char **out_json, char *err, size_t errsz) {
    if (body && body->type != J_OBJ && body->type != J_NULL) {
        set_err(err, errsz, "request body must be a JSON object");
        return -1;
    }
    apikey k;
    memset(&k, 0, sizeof(k));
    make_id(k.id, sizeof(k.id), "k_");
    const char *name = body ? json_get_str(body, "name") : NULL;
    char tmp[64];
    copy_str(tmp, sizeof(tmp), (name && name[0]) ? name : "api-key");
    char *t = str_trim(tmp);
    copy_str(k.name, sizeof(k.name), t);
    char h[41];
    rand_hex(h, 20);
    snprintf(k.key, sizeof(k.key), "sk-gw-%s", h);
    k.enabled = body ? json_get_bool(body, "enabled", 1) : 1;
    k.created_at = now_sec();
    pthread_mutex_lock(&g->mu);
    key_push(g, &k);
    json *out = key_to_json_locked(&g->keys[g->n_keys - 1]);
    g->dirty_state = 1;
    pthread_mutex_unlock(&g->mu);
    if (out_json) *out_json = json_detach_str(out);
    else json_free(out);
    return 0;
}

static apikey *find_key_locked(gateway *g, const char *id) {
    for (int i = 0; i < g->n_keys; i++)
        if (strcmp(g->keys[i].id, id) == 0) return &g->keys[i];
    return NULL;
}

int gw_update_key(gateway *g, const char *id, const json *body, char *err, size_t errsz) {
    if (!body || body->type != J_OBJ) {
        set_err(err, errsz, "request body must be a JSON object");
        return -1;
    }
    pthread_mutex_lock(&g->mu);
    apikey *k = find_key_locked(g, id);
    if (!k) {
        pthread_mutex_unlock(&g->mu);
        set_err(err, errsz, "key not found");
        return -1;
    }
    const char *s;
    if ((s = json_get_str(body, "name")) != NULL) {
        char tmp[64];
        copy_str(tmp, sizeof(tmp), s);
        char *t = str_trim(tmp);
        if (*t) copy_str(k->name, sizeof(k->name), t);
    }
    if (json_obj_get(body, "enabled")) k->enabled = json_get_bool(body, "enabled", k->enabled);
    g->dirty_state = 1;
    pthread_mutex_unlock(&g->mu);
    return 0;
}

int gw_delete_key(gateway *g, const char *id, char *err, size_t errsz) {
    pthread_mutex_lock(&g->mu);
    int idx = -1;
    for (int i = 0; i < g->n_keys; i++)
        if (strcmp(g->keys[i].id, id) == 0) { idx = i; break; }
    if (idx < 0) {
        pthread_mutex_unlock(&g->mu);
        set_err(err, errsz, "key not found");
        return -1;
    }
    for (int i = idx; i < g->n_keys - 1; i++) g->keys[i] = g->keys[i + 1];
    g->n_keys--;
    g->dirty_state = 1;
    pthread_mutex_unlock(&g->mu);
    return 0;
}

int gw_update_settings(gateway *g, const json *body, char *err, size_t errsz) {
    if (!body || body->type != J_OBJ) {
        set_err(err, errsz, "request body must be a JSON object");
        return -1;
    }
    pthread_mutex_lock(&g->mu);
    if (json_obj_get(body, "cache_enabled")) g->cache_enabled = json_get_bool(body, "cache_enabled", g->cache_enabled) ? 1 : 0;
    if (json_obj_get(body, "require_api_key")) g->require_api_key = json_get_bool(body, "require_api_key", g->require_api_key) ? 1 : 0;
    if (json_obj_get(body, "cache_ttl_sec")) {
        long v = (long)json_get_num(body, "cache_ttl_sec", g->cache_ttl_sec);
        if (v < 0) v = 0;
        if (v > 30 * 24 * 3600) v = 30 * 24 * 3600;
        g->cache_ttl_sec = (int)v;
    }
    if (json_obj_get(body, "cache_max_entries")) {
        long v = (long)json_get_num(body, "cache_max_entries", g->cache_max_entries);
        if (v < 1) v = 1;
        if (v > 100000) v = 100000;
        g->cache_max_entries = (int)v;
    }
    if (json_obj_get(body, "cache_max_body_bytes")) {
        long v = (long)json_get_num(body, "cache_max_body_bytes", g->cache_max_body_bytes);
        if (v < 1024) v = 1024;
        if (v > 16 * 1024 * 1024) v = 16 * 1024 * 1024;
        g->cache_max_body_bytes = (int)v;
    }
    if (json_obj_get(body, "upstream_timeout_sec")) {
        long v = (long)json_get_num(body, "upstream_timeout_sec", g->upstream_timeout_sec);
        if (v < 5) v = 5;
        if (v > 1800) v = 1800;
        g->upstream_timeout_sec = (int)v;
    }
    if (json_obj_get(body, "max_retries")) {
        long v = (long)json_get_num(body, "max_retries", g->max_retries);
        if (v < 0) v = 0;
        if (v > GW_MAX_TRIES - 1) v = GW_MAX_TRIES - 1;
        g->max_retries = (int)v;
    }
    g->dirty_state = 1;
    pthread_mutex_unlock(&g->mu);
    return 0;
}

static void cache_remove_at_locked(gateway *g, int idx) {
    if (idx < 0 || idx >= g->n_cache) return;
    free(g->cache[idx].body);
    for (int i = idx; i < g->n_cache - 1; i++) g->cache[i] = g->cache[i + 1];
    g->n_cache--;
    g->dirty_cache = 1;
}

int gw_clear_cache(gateway *g) {
    pthread_mutex_lock(&g->mu);
    for (int i = 0; i < g->n_cache; i++) free(g->cache[i].body);
    g->n_cache = 0;
    g->dirty_cache = 1;
    pthread_mutex_unlock(&g->mu);
    return 0;
}

int gw_delete_cache_entry(gateway *g, const char *hash, char *err, size_t errsz) {
    pthread_mutex_lock(&g->mu);
    for (int i = 0; i < g->n_cache; i++) {
        if (strcmp(g->cache[i].hash, hash) == 0) {
            cache_remove_at_locked(g, i);
            pthread_mutex_unlock(&g->mu);
            return 0;
        }
    }
    pthread_mutex_unlock(&g->mu);
    set_err(err, errsz, "cache entry not found");
    return -1;
}

void gw_reset_stats(gateway *g) {
    pthread_mutex_lock(&g->mu);
    stats *s = &g->st;
    memset(s, 0, sizeof(*s));
    s->started_at = now_sec();
    for (int i = 0; i < g->n_providers; i++) {
        provider *p = &g->providers[i];
        p->requests = p->success = p->errors = p->cache_hits = p->upstream_calls = p->failovers = 0;
        p->prompt_tokens = p->completion_tokens = p->total_tokens = 0;
        p->bytes_in = p->bytes_out = 0;
        p->total_latency_ms = 0;
        p->last_used = p->last_error = 0;
        p->last_error_msg[0] = '\0';
    }
    for (int i = 0; i < g->n_keys; i++) {
        apikey *k = &g->keys[i];
        k->requests = k->success = k->errors = k->cache_hits = 0;
        k->prompt_tokens = k->completion_tokens = k->total_tokens = 0;
        k->bytes_in = k->bytes_out = 0;
        k->total_latency_ms = 0;
        k->last_used = 0;
    }
    g->dirty_state = 1;
    pthread_mutex_unlock(&g->mu);
}

/* ------------------------------------------------------------ request path */

int gw_pick_provider(gateway *g, const char *model, char tried[][32], int n_tried, provider_snap *out) {
    if (!model || !model[0]) return 0;
    pthread_mutex_lock(&g->mu);
    double total = 0;
    for (int i = 0; i < g->n_providers; i++) {
        provider *p = &g->providers[i];
        if (!p->enabled || p->weight <= 0) continue;
        if (!model_matches(p, model)) continue;
        int skip = 0;
        for (int t = 0; t < n_tried; t++)
            if (strcmp(tried[t], p->id) == 0) { skip = 1; break; }
        if (skip) continue;
        total += p->weight;
    }
    if (total <= 0) {
        pthread_mutex_unlock(&g->mu);
        return 0;
    }
    double r = (double)(rng_next() % 1000000ULL) / 1000000.0 * total;
    provider *chosen = NULL;
    for (int i = 0; i < g->n_providers; i++) {
        provider *p = &g->providers[i];
        if (!p->enabled || p->weight <= 0) continue;
        if (!model_matches(p, model)) continue;
        int skip = 0;
        for (int t = 0; t < n_tried; t++)
            if (strcmp(tried[t], p->id) == 0) { skip = 1; break; }
        if (skip) continue;
        r -= p->weight;
        if (r < 0) {
            chosen = p;
            break;
        }
    }
    if (!chosen) {
        /* floating point fallback: last eligible */
        for (int i = g->n_providers - 1; i >= 0; i--) {
            provider *p = &g->providers[i];
            if (!p->enabled || p->weight <= 0 || !model_matches(p, model)) continue;
            int skip = 0;
            for (int t = 0; t < n_tried; t++)
                if (strcmp(tried[t], p->id) == 0) { skip = 1; break; }
            if (!skip) { chosen = p; break; }
        }
    }
    int ok = 0;
    if (chosen) {
        memset(out, 0, sizeof(*out));
        copy_str(out->id, sizeof(out->id), chosen->id);
        copy_str(out->name, sizeof(out->name), chosen->name);
        copy_str(out->base_url, sizeof(out->base_url), chosen->base_url);
        copy_str(out->api_key, sizeof(out->api_key), chosen->api_key);
        ok = 1;
    }
    pthread_mutex_unlock(&g->mu);
    return ok;
}

int gw_cache_lookup(gateway *g, const char *hash, char **body_out, size_t *len_out,
                    char *provider_id_out, size_t pid_sz, char *model_out, size_t model_sz,
                    unsigned long long *pt, unsigned long long *ct, unsigned long long *tt) {
    uint64_t now = now_sec();
    int found = 0, expired_removed = 0;
    pthread_mutex_lock(&g->mu);
    for (int i = 0; i < g->n_cache; i++) {
        cache_entry *e = &g->cache[i];
        if (strcmp(e->hash, hash) != 0) continue;
        if (e->expires_at != 0 && now >= e->expires_at) {
            g->st.cache_expired++;
            cache_remove_at_locked(g, i);
            g->dirty_state = 1;
            expired_removed = 1;
            break;
        }
        e->hits++;
        e->last_hit_at = now;
        if (body_out) {
            *body_out = xmalloc(e->body_len + 1);
            memcpy(*body_out, e->body, e->body_len);
            (*body_out)[e->body_len] = '\0';
        }
        if (len_out) *len_out = e->body_len;
        if (provider_id_out) copy_str(provider_id_out, pid_sz, e->provider_id);
        if (model_out) copy_str(model_out, model_sz, e->model);
        if (pt) *pt = e->prompt_tokens;
        if (ct) *ct = e->completion_tokens;
        if (tt) *tt = e->total_tokens;
        g->dirty_cache = 1;
        found = 1;
        break;
    }
    pthread_mutex_unlock(&g->mu);
    (void)expired_removed;
    return found;
}

void gw_cache_store(gateway *g, const char *hash, const char *body, size_t len,
                    const char *provider_id, const char *model,
                    unsigned long long pt, unsigned long long ct, unsigned long long tt) {
    uint64_t now = now_sec();
    pthread_mutex_lock(&g->mu);
    if ((int)len > g->cache_max_body_bytes) {
        pthread_mutex_unlock(&g->mu);
        return;
    }
    /* replace existing entry with same hash */
    for (int i = 0; i < g->n_cache; i++) {
        if (strcmp(g->cache[i].hash, hash) == 0) {
            cache_entry *e = &g->cache[i];
            free(e->body);
            e->body = xmalloc(len + 1);
            memcpy(e->body, body, len);
            e->body[len] = '\0';
            e->body_len = len;
            copy_str(e->provider_id, sizeof(e->provider_id), provider_id);
            copy_str(e->model, sizeof(e->model), model);
            e->created_at = now;
            e->expires_at = g->cache_ttl_sec > 0 ? now + (uint64_t)g->cache_ttl_sec : 0;
            e->last_hit_at = now;
            e->hits = 0;
            e->prompt_tokens = pt;
            e->completion_tokens = ct;
            e->total_tokens = tt;
            g->st.cache_stores++;
            g->dirty_cache = 1;
            g->dirty_state = 1;
            pthread_mutex_unlock(&g->mu);
            return;
        }
    }
    /* evict least recently used entries if at capacity */
    while (g->n_cache >= g->cache_max_entries && g->n_cache > 0) {
        int victim = 0;
        for (int i = 1; i < g->n_cache; i++) {
            uint64_t ai = g->cache[i].last_hit_at ? g->cache[i].last_hit_at : g->cache[i].created_at;
            uint64_t av = g->cache[victim].last_hit_at ? g->cache[victim].last_hit_at : g->cache[victim].created_at;
            if (ai < av) victim = i;
        }
        cache_remove_at_locked(g, victim);
        g->st.cache_evictions++;
    }
    if (g->n_cache == g->cap_cache) {
        int nc = g->cap_cache ? g->cap_cache * 2 : 32;
        g->cache = xrealloc(g->cache, (size_t)nc * sizeof(cache_entry));
        g->cap_cache = nc;
    }
    cache_entry e;
    memset(&e, 0, sizeof(e));
    copy_str(e.hash, sizeof(e.hash), hash);
    copy_str(e.provider_id, sizeof(e.provider_id), provider_id);
    copy_str(e.model, sizeof(e.model), model);
    e.body = xmalloc(len + 1);
    memcpy(e.body, body, len);
    e.body[len] = '\0';
    e.body_len = len;
    e.created_at = now;
    e.last_hit_at = now;
    e.expires_at = g->cache_ttl_sec > 0 ? now + (uint64_t)g->cache_ttl_sec : 0;
    e.prompt_tokens = pt;
    e.completion_tokens = ct;
    e.total_tokens = tt;
    g->cache[g->n_cache++] = e;
    g->st.cache_stores++;
    g->dirty_cache = 1;
    g->dirty_state = 1;
    pthread_mutex_unlock(&g->mu);
}

static model_stat *model_stat_for_locked(stats *s, const char *model) {
    if (!model) model = "";
    for (int i = 0; i < s->n_models; i++)
        if (strcmp(s->models[i].model, model) == 0) return &s->models[i];
    if (s->n_models >= GW_MAX_MODEL_STATS) {
        /* fall back to last slot */
        return &s->models[GW_MAX_MODEL_STATS - 1];
    }
    model_stat *m = &s->models[s->n_models++];
    memset(m, 0, sizeof(*m));
    copy_str(m->model, sizeof(m->model), model);
    return m;
}

static minute_bucket *minute_for_locked(stats *s, uint64_t ts) {
    uint64_t m = (ts / 60) * 60;
    int idx = (int)((m / 60) % GW_MINUTE_BUCKETS);
    minute_bucket *b = &s->minutes[idx];
    if (b->ts_sec != m) {
        memset(b, 0, sizeof(*b));
        b->ts_sec = m;
    }
    return b;
}

void gw_account_success(gateway *g, const char *key_id, const char *provider_id, const char *model,
                        int cache_status, unsigned long long pt, unsigned long long ct, unsigned long long tt,
                        int estimated, uint64_t latency_ms, size_t bytes_in, size_t bytes_out) {
    if (pt + ct > 0 && tt == 0) tt = pt + ct;
    uint64_t now = now_sec();
    pthread_mutex_lock(&g->mu);
    stats *s = &g->st;
    int hit = (cache_status == 1);
    s->requests_total++;
    s->requests_ok++;
    s->bytes_in += bytes_in;
    s->bytes_out += bytes_out;
    s->total_latency_ms += (double)latency_ms;
    minute_bucket *mb = minute_for_locked(s, now);
    mb->requests++;
    if (hit) {
        s->cache_hits++;
        s->cached_tokens_saved += tt;
        mb->cache_hits++;
    } else {
        if (cache_status == 2) s->cache_misses++;
        else s->cache_bypass++;
        s->prompt_tokens += pt;
        s->completion_tokens += ct;
        s->total_tokens += tt;
        if (estimated) s->estimated_usage++;
        mb->prompt_tokens += pt;
        mb->completion_tokens += ct;
    }
    model_stat *ms = model_stat_for_locked(s, model);
    ms->requests++;
    ms->total_latency_ms += (double)latency_ms;
    if (hit) {
        ms->cache_hits++;
    } else {
        ms->prompt_tokens += pt;
        ms->completion_tokens += ct;
        ms->total_tokens += tt;
    }

    provider *p = NULL;
    if (provider_id && provider_id[0])
        for (int i = 0; i < g->n_providers; i++)
            if (strcmp(g->providers[i].id, provider_id) == 0) { p = &g->providers[i]; break; }
    if (p) {
        p->requests++;
        p->success++;
        p->bytes_in += bytes_in;
        p->bytes_out += bytes_out;
        p->total_latency_ms += (double)latency_ms;
        p->last_used = now;
        if (hit) {
            p->cache_hits++;
        } else {
            p->upstream_calls++;
            p->prompt_tokens += pt;
            p->completion_tokens += ct;
            p->total_tokens += tt;
        }
    }
    apikey *k = NULL;
    if (key_id && key_id[0])
        for (int i = 0; i < g->n_keys; i++)
            if (strcmp(g->keys[i].id, key_id) == 0) { k = &g->keys[i]; break; }
    if (k) {
        k->requests++;
        k->success++;
        k->bytes_in += bytes_in;
        k->bytes_out += bytes_out;
        k->total_latency_ms += (double)latency_ms;
        k->last_used = now;
        if (hit) k->cache_hits++;
        else {
            k->prompt_tokens += pt;
            k->completion_tokens += ct;
            k->total_tokens += tt;
        }
    }
    g->dirty_state = 1;
    pthread_mutex_unlock(&g->mu);
}

void gw_account_error(gateway *g, const char *key_id, const char *provider_id, const char *model,
                      uint64_t latency_ms, size_t bytes_in, size_t bytes_out) {
    (void)provider_id;
    uint64_t now = now_sec();
    pthread_mutex_lock(&g->mu);
    stats *s = &g->st;
    s->requests_total++;
    s->requests_err++;
    s->bytes_in += bytes_in;
    s->bytes_out += bytes_out;
    s->total_latency_ms += (double)latency_ms;
    minute_bucket *mb = minute_for_locked(s, now);
    mb->requests++;
    mb->errors++;
    model_stat *ms = model_stat_for_locked(s, model);
    ms->requests++;
    ms->errors++;
    ms->total_latency_ms += (double)latency_ms;
    if (key_id && key_id[0]) {
        for (int i = 0; i < g->n_keys; i++) {
            if (strcmp(g->keys[i].id, key_id) == 0) {
                g->keys[i].requests++;
                g->keys[i].errors++;
                g->keys[i].bytes_in += bytes_in;
                g->keys[i].bytes_out += bytes_out;
                g->keys[i].total_latency_ms += (double)latency_ms;
                g->keys[i].last_used = now;
                break;
            }
        }
    }
    g->dirty_state = 1;
    pthread_mutex_unlock(&g->mu);
}

void gw_account_upstream_error(gateway *g, const char *provider_id, const char *msg, int failover) {
    uint64_t now = now_sec();
    pthread_mutex_lock(&g->mu);
    g->st.upstream_errors++;
    if (failover) g->st.failovers++;
    if (provider_id && provider_id[0]) {
        for (int i = 0; i < g->n_providers; i++) {
            provider *p = &g->providers[i];
            if (strcmp(p->id, provider_id) == 0) {
                p->errors++;
                p->last_error = now;
                copy_str(p->last_error_msg, sizeof(p->last_error_msg), msg ? msg : "upstream error");
                if (failover) p->failovers++;
                break;
            }
        }
    }
    g->dirty_state = 1;
    pthread_mutex_unlock(&g->mu);
}

void gw_account_unauthenticated(gateway *g) {
    pthread_mutex_lock(&g->mu);
    g->st.unauthorized++;
    g->dirty_state = 1;
    pthread_mutex_unlock(&g->mu);
}

void gw_account_admin(gateway *g) {
    pthread_mutex_lock(&g->mu);
    g->st.admin_requests++;
    pthread_mutex_unlock(&g->mu);
}
