#define _GNU_SOURCE
#include "admin.h"
#include "anthropic.h"
#include "gateway.h"
#include "json.h"
#include "server.h"
#include "sha256.h"
#include "state.h"
#include "upstream.h"
#include "util.h"
#include "web_assets.h"

#include <ctype.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/* ------------------------------------------------------------ small helpers */

static void send_gateway_error(conn *c, int status, const char *type, const char *code, const char *message) {
    sb b;
    sb_init(&b);
    sb_puts(&b, "{\"error\":{\"message\":");
    json_escape_into(&b, message ? message : "");
    sb_puts(&b, ",\"type\":");
    json_escape_into(&b, type ? type : "gateway_error");
    sb_puts(&b, ",\"code\":");
    json_escape_into(&b, code ? code : "error");
    sb_puts(&b, "}}");
    http_respond(c, status, "application/json", b.data, b.len, NULL);
    sb_free(&b);
}

static const char *get_bearer(const request *rq) {
    const char *auth = req_header(rq, "Authorization");
    if (!auth) return NULL;
    if (str_istarts(auth, "bearer ")) {
        const char *p = auth + 7;
        while (*p == ' ' || *p == '\t') p++;
        return p;
    }
    return NULL;
}

static int header_truthy(const char *v) {
    if (!v) return 0;
    return (str_ieq(v, "1") || str_ieq(v, "true") || str_ieq(v, "yes") || str_ieq(v, "on"));
}

static void hdr_safe(char *dst, size_t sz, const char *src) {
    if (sz == 0) return;
    size_t j = 0;
    if (src) {
        for (const unsigned char *p = (const unsigned char *)src; *p && j + 1 < sz; p++) {
            if (*p == '\r' || *p == '\n' || *p < 0x20 || *p == 0x7f) continue;
            dst[j++] = (char)*p;
        }
    }
    dst[j] = '\0';
}

static void make_request_id(char *out, size_t sz) {
    unsigned char b[8];
    rand_bytes(b, sizeof(b));
    char h[17];
    hex_encode(b, sizeof(b), h);
    snprintf(out, sz, "req_%s", h);
}

/* ------------------------------------------------------------ streaming context */

typedef struct {
    conn *c;
    int headers_sent;
    int client_alive;
    int up_status;
    char extra[1024];
    sb linebuf;
    unsigned long long pt, ct, tt;
    int have_usage;
    unsigned long long content_bytes;
    unsigned long long raw_bytes;
} stream_ctx;

static void feed_sse_line(stream_ctx *x, const char *line, size_t len) {
    while (len > 0 && (line[len - 1] == '\r' || line[len - 1] == '\n')) len--;
    if (len < 5 || strncmp(line, "data:", 5) != 0) return;
    const char *p = line + 5;
    size_t n = len - 5;
    while (n > 0 && (*p == ' ' || *p == '\t')) { p++; n--; }
    if (n == 0 || (n == 6 && strncmp(p, "[DONE]", 6) == 0)) return;
    char *err = NULL;
    json *j = json_parse(p, n, &err);
    free(err);
    if (!j || j->type != J_OBJ) {
        json_free(j);
        return;
    }
    json *usage = json_obj_get(j, "usage");
    if (usage && usage->type == J_OBJ) {
        long long pt = json_get_ll(usage, "prompt_tokens", -1);
        long long ct = json_get_ll(usage, "completion_tokens", -1);
        long long tt = json_get_ll(usage, "total_tokens", -1);
        if (pt >= 0 || ct >= 0 || tt >= 0) {
            if (pt < 0) pt = 0;
            if (ct < 0) ct = 0;
            if (tt <= 0) tt = pt + ct;
            if (pt + ct + tt > 0) {
                x->pt = (unsigned long long)pt;
                x->ct = (unsigned long long)ct;
                x->tt = (unsigned long long)tt;
                x->have_usage = 1;
            }
        }
    }
    json *choices = json_obj_get(j, "choices");
    if (choices && choices->type == J_ARR && choices->u.arr.len > 0) {
        json *ch = choices->u.arr.items[0];
        if (ch && ch->type == J_OBJ) {
            json *delta = json_obj_get(ch, "delta");
            if (delta && delta->type == J_OBJ) {
                const char *c1 = json_get_str(delta, "content");
                const char *c2 = json_get_str(delta, "reasoning_content");
                if (c1) x->content_bytes += strlen(c1);
                if (c2) x->content_bytes += strlen(c2);
                json *tc = json_obj_get(delta, "tool_calls");
                if (tc && tc->type == J_ARR) {
                    sb tb;
                    sb_init(&tb);
                    json_serialize(tc, &tb);
                    x->content_bytes += tb.len / 2;
                    sb_free(&tb);
                }
            }
        }
    }
    json_free(j);
}

static void feed_sse_data(stream_ctx *x, const char *data, size_t len) {
    x->raw_bytes += len;
    sb_append(&x->linebuf, data, len);
    size_t start = 0;
    for (size_t i = 0; i < x->linebuf.len; i++) {
        if (x->linebuf.data[i] == '\n') {
            feed_sse_line(x, x->linebuf.data + start, i - start);
            start = i + 1;
        }
    }
    if (start > 0) {
        memmove(x->linebuf.data, x->linebuf.data + start, x->linebuf.len - start);
        x->linebuf.len -= start;
        x->linebuf.data[x->linebuf.len] = '\0';
    }
    if (x->linebuf.len > 1024 * 1024) sb_clear(&x->linebuf);
}

static int stream_headers_cb(void *ud, long status, const char *content_type) {
    stream_ctx *x = ud;
    x->up_status = (int)status;
    (void)content_type;
    return status >= 200 && status < 300;
}

static int stream_data_cb(void *ud, const char *data, size_t len) {
    stream_ctx *x = ud;
    if (!x->headers_sent) {
        http_stream_begin(x->c, 200, "text/event-stream", x->extra);
        x->headers_sent = 1;
    }
    if (x->client_alive) {
        if (http_stream_write(x->c, data, len) != 0) x->client_alive = 0;
    }
    feed_sse_data(x, data, len);
    return x->client_alive ? 0 : 1;
}

/* ------------------------------------------------------------ usage helpers */

static unsigned long long est_tokens(size_t bytes) {
    return (unsigned long long)((bytes + 3) / 4);
}

static void extract_usage(const char *body, size_t len, unsigned long long *pt, unsigned long long *ct,
                          unsigned long long *tt, int *estimated, unsigned long long *content_bytes_out) {
    *pt = *ct = *tt = 0;
    *estimated = 0;
    unsigned long long content_bytes = 0;
    int have = 0;
    char *err = NULL;
    json *j = json_parse(body, len, &err);
    free(err);
    if (j && j->type == J_OBJ) {
        json *u = json_obj_get(j, "usage");
        if (u && u->type == J_OBJ) {
            long long a = json_get_ll(u, "prompt_tokens", -1);
            long long b = json_get_ll(u, "completion_tokens", -1);
            long long c = json_get_ll(u, "total_tokens", -1);
            if (a >= 0 || b >= 0 || c >= 0) {
                if (a < 0) a = 0;
                if (b < 0) b = 0;
                if (c <= 0) c = a + b;
                if (a + b + c > 0) {
                    *pt = (unsigned long long)a;
                    *ct = (unsigned long long)b;
                    *tt = (unsigned long long)c;
                    have = 1;
                }
            }
        }
        json *choices = json_obj_get(j, "choices");
        if (choices && choices->type == J_ARR) {
            for (size_t i = 0; i < choices->u.arr.len; i++) {
                json *ch = choices->u.arr.items[i];
                if (!ch || ch->type != J_OBJ) continue;
                json *msg = json_obj_get(ch, "message");
                if (msg && msg->type == J_OBJ) {
                    const char *c1 = json_get_str(msg, "content");
                    const char *c2 = json_get_str(msg, "reasoning_content");
                    if (c1) content_bytes += strlen(c1);
                    if (c2) content_bytes += strlen(c2);
                    json *tc = json_obj_get(msg, "tool_calls");
                    if (tc && tc->type == J_ARR) {
                        sb tb;
                        sb_init(&tb);
                        json_serialize(tc, &tb);
                        content_bytes += tb.len / 2;
                        sb_free(&tb);
                    }
                }
                const char *txt = json_get_str(ch, "text");
                if (txt) content_bytes += strlen(txt);
            }
        }
        json *data = json_obj_get(j, "data");
        if (data && data->type == J_ARR) {
            sb db;
            sb_init(&db);
            json_serialize(data, &db);
            content_bytes += db.len / 2;
            sb_free(&db);
        }
    }
    json_free(j);
    if (content_bytes_out) *content_bytes_out = content_bytes;
    if (!have) {
        *estimated = 1;
        *pt = est_tokens(len);
        *ct = content_bytes > 0 ? est_tokens(content_bytes) : 0;
        *tt = *pt + *ct;
    }
}

static int retryable_status(long status) {
    if (status == 401 || status == 402 || status == 403 || status == 404 || status == 408 ||
        status == 409 || status == 425 || status == 429)
        return 1;
    if (status >= 500 && status <= 599) return 1;
    return 0;
}

/* ------------------------------------------------------------ /v1/models */

static void handle_models(gateway *g, request *rq, conn *c) {
    (void)g;
    if (strcmp(rq->method, "OPTIONS") == 0) {
        http_respond(c, 204, "text/plain", "", 0, NULL);
        return;
    }
    int need_key = gw_require_api_key(g);
    const char *bearer = get_bearer(rq);
    char key_id[32] = "";
    if (need_key || (bearer && bearer[0])) {
        if (!gw_auth_key(g, bearer, key_id, sizeof(key_id), NULL, 0)) {
            if (need_key) {
                gw_account_unauthenticated(g);
                send_gateway_error(c, 401, "authentication_error", "invalid_api_key",
                                   "Invalid or missing API key. Pass 'Authorization: Bearer sk-gw-...'.");
                return;
            }
        }
    }
    if (strcmp(rq->method, "GET") != 0) {
        send_gateway_error(c, 405, "invalid_request_error", "method_not_allowed", "Use GET /v1/models");
        return;
    }
    char *mj = gw_admin_models_json(g);
    char *err = NULL;
    json *parsed = json_parse(mj, strlen(mj), &err);
    free(mj);
    free(err);
    json *out = json_new_obj();
    json_obj_set(out, "object", json_new_str("list"));
    json *data = json_new_arr();
    if (parsed) {
        json *models = json_obj_get(parsed, "models");
        if (models && models->type == J_ARR) {
            for (size_t i = 0; i < models->u.arr.len; i++) {
                const char *id = models->u.arr.items[i]->u.str;
                json *mo = json_new_obj();
                json_obj_set(mo, "id", json_new_str(id));
                json_obj_set(mo, "object", json_new_str("model"));
                json_obj_set(mo, "created", json_new_num(0));
                json_obj_set(mo, "owned_by", json_new_str("gateway"));
                json_arr_push(data, mo);
            }
        }
    }
    json_free(parsed);
    json_obj_set(out, "data", data);
    sb b;
    sb_init(&b);
    json_serialize(out, &b);
    json_free(out);
    http_respond(c, 200, "application/json", b.data, b.len, NULL);
    sb_free(&b);
}

/* ------------------------------------------------------------ /v1 proxy */

static void handle_v1(gateway *g, request *rq, conn *c) {
    if (strcmp(rq->method, "OPTIONS") == 0) {
        http_respond(c, 204, "text/plain", "", 0, NULL);
        return;
    }
    if (strcmp(rq->path, "/v1/models") == 0) {
        handle_models(g, rq, c);
        return;
    }
    if (strcmp(rq->method, "POST") != 0) {
        send_gateway_error(c, 404, "invalid_request_error", "not_found", "Unknown endpoint. POST to an OpenAI-compatible path such as /v1/chat/completions.");
        return;
    }

    uint64_t t_start = mono_ms();
    size_t bytes_in = rq->body_len;

    /* ---- authenticate client key ---- */
    const char *bearer = get_bearer(rq);
    char key_id[32] = "";
    int need_key = gw_require_api_key(g);
    if (need_key || (bearer && bearer[0])) {
        if (!gw_auth_key(g, bearer, key_id, sizeof(key_id), NULL, 0)) {
            if (need_key) {
                gw_account_unauthenticated(g);
                send_gateway_error(c, 401, "authentication_error", "invalid_api_key",
                                   "Invalid or missing API key. Pass 'Authorization: Bearer sk-gw-...'.");
                return;
            }
        }
    }

    /* ---- parse body ---- */
    char *perr = NULL;
    json *body = json_parse(rq->body ? rq->body : "", rq->body_len, &perr);
    if (!body || body->type != J_OBJ) {
        char msg[256];
        snprintf(msg, sizeof(msg), "Request body must be a valid JSON object%s%s",
                 perr ? ": " : "", perr ? perr : "");
        free(perr);
        json_free(body);
        gw_account_error(g, key_id, NULL, "", mono_ms() - t_start, bytes_in, 0);
        send_gateway_error(c, 400, "invalid_request_error", "invalid_json", msg);
        return;
    }
    free(perr);
    const char *model = json_get_str(body, "model");
    if (!model || !model[0]) {
        json_free(body);
        gw_account_error(g, key_id, NULL, "", mono_ms() - t_start, bytes_in, 0);
        send_gateway_error(c, 400, "invalid_request_error", "model_required", "The 'model' field is required.");
        return;
    }
    char model_copy[128];
    snprintf(model_copy, sizeof(model_copy), "%s", model);
    model = model_copy;
    int stream = json_get_bool(body, "stream", 0);

    /* ---- settings snapshot ---- */
    pthread_mutex_lock(&g->mu);
    int cache_enabled = g->cache_enabled;
    int timeout_sec = g->upstream_timeout_sec;
    int max_retries = g->max_retries;
    int max_body = g->cache_max_body_bytes;
    pthread_mutex_unlock(&g->mu);

    int no_cache = header_truthy(req_header(rq, "X-No-Cache")) || header_truthy(req_header(rq, "X-Gateway-No-Cache"));
    int cache_candidate = cache_enabled && !stream && !no_cache;
    char cache_hash[65] = "";
    if (cache_candidate) {
        sb canon;
        sb_init(&canon);
        sb_puts(&canon, rq->path);
        sb_putc(&canon, '\n');
        json_serialize_canonical(body, &canon, 1);
        sha256_hex(canon.data, canon.len, cache_hash);
        sb_free(&canon);

        char *cbody = NULL;
        size_t clen = 0;
        char cpid[32] = "";
        unsigned long long cpt = 0, cct = 0, ctt = 0;
        if (gw_cache_lookup(g, cache_hash, &cbody, &clen, cpid, sizeof(cpid), NULL, 0, &cpt, &cct, &ctt)) {
            json_free(body);
            char rid[40];
            make_request_id(rid, sizeof(rid));
            char extra[512];
            char spid[64];
            hdr_safe(spid, sizeof(spid), cpid);
            snprintf(extra, sizeof(extra),
                     "X-Gateway-Cache: HIT\r\n"
                     "X-Gateway-Provider: %s\r\n"
                     "X-Gateway-Request-Id: %s\r\n"
                     "X-Gateway-Latency-Ms: %llu\r\n",
                     spid, rid, (unsigned long long)(mono_ms() - t_start));
            http_respond(c, 200, "application/json", cbody, clen, extra);
            gw_account_success(g, key_id, cpid, model, 1, cpt, cct, ctt, 0, mono_ms() - t_start, bytes_in, clen);
            free(cbody);
            return;
        }
        free(cbody);
    }

    /* ---- route + upstream attempts ---- */
    const char *suffix = rq->path + 3; /* skip "/v1" */
    if (suffix[0] == '\0') suffix = "/";
    int max_attempts = 1 + (max_retries < 0 ? 0 : (max_retries > GW_MAX_TRIES - 1 ? GW_MAX_TRIES - 1 : max_retries));
    char tried[GW_MAX_TRIES][32];
    int n_tried = 0, attempts = 0;
    provider_snap snap;
    memset(&snap, 0, sizeof(snap));
    upstream_result res;
    memset(&res, 0, sizeof(res));
    int have_final = 0;
    int success = 0;
    int last_was_transport_err = 0;
    char last_err[256] = "";
    stream_ctx sx;
    memset(&sx, 0, sizeof(sx));

    while (attempts < max_attempts) {
        provider_snap cand;
        if (!gw_pick_provider(g, model, tried, n_tried, &cand)) break;
        snap = cand;
        snprintf(tried[n_tried], sizeof(tried[n_tried]), "%s", snap.id);
        n_tried++;
        attempts++;

        char *url = NULL;
        size_t blen = strlen(snap.base_url);
        if (blen > 0 && snap.base_url[blen - 1] == '/') url = xasprintf("%s%s", snap.base_url, suffix[0] == '/' ? suffix + 1 : suffix);
        else url = xasprintf("%s%s", snap.base_url, suffix);

        char rid[40];
        make_request_id(rid, sizeof(rid));
        if (stream) {
            pthread_mutex_lock(&g->mu);
            g->st.upstream_requests++;
            pthread_mutex_unlock(&g->mu);
            memset(&sx, 0, sizeof(sx));
            sb_init(&sx.linebuf);
            sx.c = c;
            sx.client_alive = 1;
            snprintf(sx.extra, sizeof(sx.extra),
                     "X-Gateway-Cache: BYPASS\r\n"
                     "X-Gateway-Provider: %s\r\n"
                     "X-Gateway-Request-Id: %s\r\n",
                     snap.id, rid);
            int rc = upstream_call("POST", url, snap.api_key, rq->body, rq->body_len, "text/event-stream",
                                   stream_headers_cb, stream_data_cb, &sx, timeout_sec, &res);
            free(url);
            if (rc != 0 || !res.transport_ok) {
                /* transport failure before any streaming */
                const char *emsg = res.error ? res.error : "upstream connection failed";
                snprintf(last_err, sizeof(last_err), "%s", emsg);
                last_was_transport_err = 1;
                provider_snap dummy;
                int more = (attempts < max_attempts) && gw_pick_provider(g, model, tried, n_tried, &dummy);
                gw_account_upstream_error(g, snap.id, emsg, more);
                sb_free(&sx.linebuf);
                upstream_result_free(&res);
                memset(&res, 0, sizeof(res));
                have_final = 0;
                if (!more) break;
                continue;
            }
            if (res.status >= 200 && res.status < 300) {
                /* streamed (or empty 2xx body) */
                if (sx.headers_sent) {
                    if (sx.client_alive) http_stream_end(c);
                    sx.headers_sent = 1;
                }
                have_final = 1;
                success = 1;
                break;
            }
            /* non-2xx: body was buffered, possibly fail over */
            last_was_transport_err = 0;
            char emsg[64];
            snprintf(emsg, sizeof(emsg), "HTTP %ld", res.status);
            snprintf(last_err, sizeof(last_err), "%s", emsg);
            provider_snap dummy;
            int more = retryable_status(res.status) && (attempts < max_attempts) &&
                       gw_pick_provider(g, model, tried, n_tried, &dummy);
            gw_account_upstream_error(g, snap.id, emsg, more);
            sb_free(&sx.linebuf);
            if (more) {
                upstream_result_free(&res);
                memset(&res, 0, sizeof(res));
                have_final = 0;
                continue;
            }
            have_final = 1;
            break;
        } else {
            pthread_mutex_lock(&g->mu);
            g->st.upstream_requests++;
            pthread_mutex_unlock(&g->mu);
            int rc = upstream_call("POST", url, snap.api_key, rq->body, rq->body_len, "application/json",
                                   NULL, NULL, NULL, timeout_sec, &res);
            free(url);
            if (rc != 0 || !res.transport_ok) {
                const char *emsg = res.error ? res.error : "upstream connection failed";
                snprintf(last_err, sizeof(last_err), "%s", emsg);
                last_was_transport_err = 1;
                provider_snap dummy;
                int more = (attempts < max_attempts) && gw_pick_provider(g, model, tried, n_tried, &dummy);
                gw_account_upstream_error(g, snap.id, emsg, more);
                upstream_result_free(&res);
                memset(&res, 0, sizeof(res));
                have_final = 0;
                if (!more) break;
                continue;
            }
            if (res.status >= 200 && res.status < 300) {
                have_final = 1;
                success = 1;
                break;
            }
            last_was_transport_err = 0;
            char emsg[64];
            snprintf(emsg, sizeof(emsg), "HTTP %ld", res.status);
            snprintf(last_err, sizeof(last_err), "%s", emsg);
            provider_snap dummy;
            int more = retryable_status(res.status) && (attempts < max_attempts) &&
                       gw_pick_provider(g, model, tried, n_tried, &dummy);
            gw_account_upstream_error(g, snap.id, emsg, more);
            if (more) {
                upstream_result_free(&res);
                memset(&res, 0, sizeof(res));
                have_final = 0;
                continue;
            }
            have_final = 1;
            break;
        }
    }

    if (n_tried == 0) {
        json_free(body);
        char msg[256];
        snprintf(msg, sizeof(msg), "No enabled provider supports model '%s'.", model);
        gw_account_error(g, key_id, NULL, model, mono_ms() - t_start, bytes_in, 0);
        send_gateway_error(c, 503, "gateway_error", "no_provider", msg);
        return;
    }

    if (!success) {
        json_free(body);
        uint64_t lat = mono_ms() - t_start;
        if (stream) sb_free(&sx.linebuf);
        if (!have_final || (!res.body && !last_was_transport_err && res.streamed == 0 && res.status == 0)) {
            char msg[512];
            snprintf(msg, sizeof(msg), "All upstream attempts failed: %s", last_err[0] ? last_err : "unknown error");
            gw_account_error(g, key_id, snap.id, model, lat, bytes_in, 0);
            upstream_result_free(&res);
            send_gateway_error(c, 502, "gateway_error", "upstream_unavailable", msg);
            return;
        }
        if (last_was_transport_err || res.status == 0) {
            char msg[512];
            snprintf(msg, sizeof(msg), "Upstream request failed: %s", last_err[0] ? last_err : "transport error");
            gw_account_error(g, key_id, snap.id, model, lat, bytes_in, 0);
            upstream_result_free(&res);
            send_gateway_error(c, 502, "gateway_error", "upstream_unavailable", msg);
            return;
        }
        /* relay upstream error response */
        long st = res.status;
        if (st < 400 || st > 599) st = 502;
        char rid[40];
        make_request_id(rid, sizeof(rid));
        char extra[256];
        snprintf(extra, sizeof(extra), "X-Gateway-Provider: %s\r\nX-Gateway-Request-Id: %s\r\n", snap.id, rid);
        const char *ctype = res.content_type ? res.content_type : "application/json";
        http_respond(c, (int)st, ctype, res.body ? res.body : "", res.body_len, extra);
        gw_account_error(g, key_id, snap.id, model, lat, bytes_in, res.body_len);
        upstream_result_free(&res);
        return;
    }

    /* ---- success ---- */
    json_free(body);
    if (stream) {
        if (!sx.headers_sent) {
            /* upstream returned 2xx but never sent a body */
            http_stream_begin(c, 200, "text/event-stream", sx.extra);
            http_stream_end(c);
            sx.headers_sent = 1;
        }
        unsigned long long pt = sx.pt, ct = sx.ct, tt = sx.tt;
        int estimated = 0;
        if (!sx.have_usage) {
            estimated = 1;
            pt = est_tokens(bytes_in);
            ct = sx.content_bytes > 0 ? est_tokens(sx.content_bytes) : 0;
            tt = pt + ct;
        } else if (tt == 0) {
            tt = pt + ct;
        }
        sb_free(&sx.linebuf);
        uint64_t lat = mono_ms() - t_start;
        gw_account_success(g, key_id, snap.id, model, 0, pt, ct, tt, estimated, lat, bytes_in, sx.raw_bytes);
        upstream_result_free(&res);
        return;
    }

    /* non-stream */
    unsigned long long pt = 0, ct = 0, tt = 0;
    int estimated = 0;
    extract_usage(res.body ? res.body : "", res.body_len, &pt, &ct, &tt, &estimated, NULL);
    int cache_status = cache_candidate ? 2 : 0;
    if (cache_candidate && res.body && res.body_len > 0 && (int)res.body_len <= max_body) {
        gw_cache_store(g, cache_hash, res.body, res.body_len, snap.id, model, pt, ct, tt);
    }
    char rid[40];
    make_request_id(rid, sizeof(rid));
    char extra[512];
    snprintf(extra, sizeof(extra),
             "X-Gateway-Cache: %s\r\n"
             "X-Gateway-Provider: %s\r\n"
             "X-Gateway-Request-Id: %s\r\n"
             "X-Gateway-Latency-Ms: %llu\r\n"
             "X-Gateway-Usage-Estimated: %s\r\n",
             cache_candidate ? "MISS" : "BYPASS", snap.id, rid, (unsigned long long)(mono_ms() - t_start),
             estimated ? "true" : "false");
    const char *ctype = res.content_type ? res.content_type : "application/json";
    http_respond(c, (int)res.status, ctype, res.body ? res.body : "", res.body_len, extra);
    gw_account_success(g, key_id, snap.id, model, cache_status, pt, ct, tt, estimated, mono_ms() - t_start,
                       bytes_in, res.body_len);
    upstream_result_free(&res);
}

/* ------------------------------------------------------------ dispatcher */

static void handle_static(request *rq, conn *c) {
    if (strcmp(rq->method, "GET") != 0 && strcmp(rq->method, "HEAD") != 0) {
        send_gateway_error(c, 405, "invalid_request_error", "method_not_allowed", "Method not allowed");
        return;
    }
    http_respond(c, 200, "text/html; charset=utf-8", (const char *)web_index_html, web_index_html_len, NULL);
}

void dispatch_request(gateway *g, request *rq, conn *c) {
    const char *p = rq->path;
    if (strcmp(rq->method, "OPTIONS") == 0) {
        http_respond(c, 204, "text/plain", "", 0, NULL);
        return;
    }
    if (strcmp(p, "/health") == 0 || strcmp(p, "/healthz") == 0) {
        http_respond(c, 200, "application/json", "{\"status\":\"ok\"}", 15, NULL);
        return;
    }
    if (strcmp(p, "/favicon.ico") == 0) {
        http_respond(c, 204, "image/x-icon", "", 0, NULL);
        return;
    }
    if (strcmp(p, "/admin/api") == 0 || strncmp(p, "/admin/api/", 11) == 0) {
        handle_admin(g, rq, c);
        return;
    }
    if (strcmp(p, "/v1/messages") == 0 || strcmp(p, "/v1/messages/count_tokens") == 0) {
        handle_anthropic(g, rq, c);
        return;
    }
    if (strcmp(p, "/v1") == 0 || strncmp(p, "/v1/", 4) == 0) {
        handle_v1(g, rq, c);
        return;
    }
    if (strcmp(p, "/") == 0 || strcmp(p, "/index.html") == 0) {
        handle_static(rq, c);
        return;
    }
    send_gateway_error(c, 404, "invalid_request_error", "not_found", "Not found");
}
