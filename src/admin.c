#define _GNU_SOURCE
#include "admin.h"
#include "json.h"
#include "state.h"
#include "upstream.h"
#include "util.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static void admin_json(conn *c, int status, json *j) {
    sb b;
    sb_init(&b);
    json_serialize(j, &b);
    http_respond(c, status, "application/json", b.data ? b.data : "{}", b.len, NULL);
    sb_free(&b);
    json_free(j);
}

static void admin_text(conn *c, int status, const char *json_text) {
    http_respond(c, status, "application/json", json_text, strlen(json_text), NULL);
}

static void admin_error(conn *c, int status, const char *msg) {
    json *o = json_new_obj();
    json_obj_set(o, "error", json_new_str(msg ? msg : "error"));
    admin_json(c, status, o);
}

static const char *bearer_token(const request *rq) {
    const char *auth = req_header(rq, "Authorization");
    if (!auth) return NULL;
    if (str_istarts(auth, "bearer ")) {
        const char *p = auth + 7;
        while (*p == ' ' || *p == '\t') p++;
        return p;
    }
    return NULL;
}

static const char *admin_token_from_request(const request *rq) {
    const char *t = req_header(rq, "X-Admin-Token");
    if (t && t[0]) return t;
    return bearer_token(rq);
}

static json *parse_body(request *rq, conn *c, int allow_empty, int *ok) {
    *ok = 0;
    if (rq->body_len == 0) {
        if (allow_empty) {
            *ok = 1;
            return json_new_obj();
        }
        admin_error(c, 400, "request body is required");
        return NULL;
    }
    char *err = NULL;
    json *j = json_parse(rq->body, rq->body_len, &err);
    if (!j || j->type != J_OBJ) {
        char msg[256];
        snprintf(msg, sizeof(msg), "invalid JSON body%s%s", err ? ": " : "", err ? err : "");
        free(err);
        json_free(j);
        admin_error(c, 400, msg);
        return NULL;
    }
    free(err);
    *ok = 1;
    return j;
}

/* splits the tail after a collection prefix into id and optional sub-path.
 * e.g. "/abc/test" -> id="abc", sub="test"; "/abc" -> id="abc", sub=""; "" -> id="" */
static void split_id_sub(const char *rest, char *id, size_t id_sz, char *sub, size_t sub_sz) {
    id[0] = sub[0] = '\0';
    if (!rest) return;
    while (*rest == '/') rest++;
    const char *slash = strchr(rest, '/');
    if (slash) {
        size_t n = (size_t)(slash - rest);
        if (n >= id_sz) n = id_sz - 1;
        memcpy(id, rest, n);
        id[n] = '\0';
        rest = slash + 1;
        while (*rest == '/') rest++;
        snprintf(sub, sub_sz, "%s", rest);
    } else {
        snprintf(id, id_sz, "%s", rest);
    }
}

/* ------------------------------------------------------------ provider test */

static void handle_provider_test(gateway *g, const char *id, conn *c) {
    char base_url[256] = "", api_key[256] = "";
    int found = 0;
    pthread_mutex_lock(&g->mu);
    for (int i = 0; i < g->n_providers; i++) {
        provider *p = &g->providers[i];
        if (strcmp(p->id, id) == 0) {
            snprintf(base_url, sizeof(base_url), "%s", p->base_url);
            snprintf(api_key, sizeof(api_key), "%s", p->api_key);
            found = 1;
            break;
        }
    }
    pthread_mutex_unlock(&g->mu);
    if (!found) {
        admin_error(c, 404, "provider not found");
        return;
    }
    char *url = xasprintf("%s/models", base_url);
    uint64_t t0 = mono_ms();
    upstream_result res;
    memset(&res, 0, sizeof(res));
    upstream_call("GET", url, api_key, NULL, 0, "application/json", NULL, NULL, NULL, 25, &res);
    free(url);
    double ms = (double)(mono_ms() - t0);
    int ok = res.transport_ok && res.status >= 200 && res.status < 300;
    json *out = json_new_obj();
    json_obj_set(out, "ok", json_new_bool(ok));
    json_obj_set(out, "status", json_new_num((double)res.status));
    json_obj_set(out, "latency_ms", json_new_num(ms));
    json *models = json_new_arr();
    char msg[200] = "";
    if (ok) {
        char *perr = NULL;
        json *j = json_parse(res.body ? res.body : "", res.body_len, &perr);
        free(perr);
        json *data = j ? json_obj_get(j, "data") : NULL;
        if (data && data->type == J_ARR) {
            for (size_t i = 0; i < data->u.arr.len; i++) {
                json *m = data->u.arr.items[i];
                const char *mid = m && m->type == J_OBJ ? json_get_str(m, "id") : NULL;
                if (mid) json_arr_push(models, json_new_str(mid));
            }
            snprintf(msg, sizeof(msg), "Connected: %zu models available", models->u.arr.len);
        } else if (j) {
            snprintf(msg, sizeof(msg), "Connected (HTTP %ld)", res.status);
        } else {
            snprintf(msg, sizeof(msg), "Connected (HTTP %ld), response was not valid JSON", res.status);
        }
        json_free(j);
    } else if (!res.transport_ok) {
        snprintf(msg, sizeof(msg), "Connection failed: %s", res.error ? res.error : "transport error");
    } else {
        snprintf(msg, sizeof(msg), "Upstream returned HTTP %ld", res.status);
    }
    json_obj_set(out, "models", models);
    json_obj_set(out, "message", json_new_str(msg));
    json_obj_set(out, "error", res.transport_ok ? json_new_null() : json_new_str(res.error ? res.error : "transport error"));
    gw_note_provider_test(g, id, ok, res.status, ms, msg);
    upstream_result_free(&res);
    admin_json(c, 200, out);
}

/* ------------------------------------------------------------ login */

static void handle_login(gateway *g, request *rq, conn *c) {
    if (strcmp(rq->method, "POST") != 0) {
        admin_error(c, 405, "use POST");
        return;
    }
    int ok = 0;
    json *body = parse_body(rq, c, 0, &ok);
    if (!body) return;
    const char *token = json_get_str(body, "token");
    int valid = gw_check_admin(g, token);
    json_free(body);
    if (!valid) {
        admin_error(c, 401, "invalid admin token");
        return;
    }
    admin_text(c, 200, "{\"ok\":true}");
}

/* ------------------------------------------------------------ providers collection */

static void handle_providers(gateway *g, request *rq, conn *c) {
    char id[64], sub[64];
    split_id_sub(rq->path + strlen("/admin/api/providers"), id, sizeof(id), sub, sizeof(sub));

    if (id[0] == '\0') {
        if (strcmp(rq->method, "GET") == 0) {
            char *s = gw_admin_providers_json(g);
            http_respond(c, 200, "application/json", s, strlen(s), NULL);
            free(s);
            return;
        }
        if (strcmp(rq->method, "POST") == 0) {
            int ok = 0;
            json *body = parse_body(rq, c, 0, &ok);
            if (!body) return;
            char *out = NULL, err[256] = "";
            int rc = gw_add_provider(g, body, &out, err, sizeof(err));
            json_free(body);
            if (rc != 0) {
                admin_error(c, 400, err);
                return;
            }
            gw_flush(g);
            http_respond(c, 201, "application/json", out, strlen(out), NULL);
            free(out);
            return;
        }
        admin_error(c, 405, "method not allowed");
        return;
    }

    if (strcmp(sub, "test") == 0) {
        if (strcmp(rq->method, "POST") != 0) {
            admin_error(c, 405, "use POST");
            return;
        }
        handle_provider_test(g, id, c);
        return;
    }
    if (sub[0] != '\0') {
        admin_error(c, 404, "not found");
        return;
    }
    if (strcmp(rq->method, "PUT") == 0 || strcmp(rq->method, "PATCH") == 0) {
        int ok = 0;
        json *body = parse_body(rq, c, 0, &ok);
        if (!body) return;
        char *out = NULL, err[256] = "";
        int rc = gw_update_provider(g, id, body, &out, err, sizeof(err));
        json_free(body);
        if (rc != 0) {
            admin_error(c, 404, err);
            return;
        }
        gw_flush(g);
        http_respond(c, 200, "application/json", out, strlen(out), NULL);
        free(out);
        return;
    }
    if (strcmp(rq->method, "DELETE") == 0) {
        char err[256] = "";
        if (gw_delete_provider(g, id, err, sizeof(err)) != 0) {
            admin_error(c, 404, err);
            return;
        }
        gw_flush(g);
        admin_text(c, 200, "{\"ok\":true}");
        return;
    }
    if (strcmp(rq->method, "GET") == 0) {
        char *s = gw_admin_providers_json(g);
        http_respond(c, 200, "application/json", s, strlen(s), NULL);
        free(s);
        return;
    }
    admin_error(c, 405, "method not allowed");
}

/* ------------------------------------------------------------ keys collection */

static void handle_keys(gateway *g, request *rq, conn *c) {
    char id[64], sub[64];
    split_id_sub(rq->path + strlen("/admin/api/keys"), id, sizeof(id), sub, sizeof(sub));
    if (sub[0]) {
        admin_error(c, 404, "not found");
        return;
    }
    if (id[0] == '\0') {
        if (strcmp(rq->method, "GET") == 0) {
            char *s = gw_admin_keys_json(g);
            http_respond(c, 200, "application/json", s, strlen(s), NULL);
            free(s);
            return;
        }
        if (strcmp(rq->method, "POST") == 0) {
            int ok = 0;
            json *body = parse_body(rq, c, 1, &ok);
            if (!body) return;
            char *out = NULL, err[256] = "";
            int rc = gw_add_key(g, body, &out, err, sizeof(err));
            json_free(body);
            if (rc != 0) {
                admin_error(c, 400, err);
                return;
            }
            gw_flush(g);
            http_respond(c, 201, "application/json", out, strlen(out), NULL);
            free(out);
            return;
        }
        admin_error(c, 405, "method not allowed");
        return;
    }
    if (strcmp(rq->method, "PUT") == 0 || strcmp(rq->method, "PATCH") == 0) {
        int ok = 0;
        json *body = parse_body(rq, c, 0, &ok);
        if (!body) return;
        char err[256] = "";
        int rc = gw_update_key(g, id, body, err, sizeof(err));
        json_free(body);
        if (rc != 0) {
            admin_error(c, 404, err);
            return;
        }
        gw_flush(g);
        admin_text(c, 200, "{\"ok\":true}");
        return;
    }
    if (strcmp(rq->method, "DELETE") == 0) {
        char err[256] = "";
        if (gw_delete_key(g, id, err, sizeof(err)) != 0) {
            admin_error(c, 404, err);
            return;
        }
        gw_flush(g);
        admin_text(c, 200, "{\"ok\":true}");
        return;
    }
    admin_error(c, 405, "method not allowed");
}

/* ------------------------------------------------------------ cache */

static void handle_cache(gateway *g, request *rq, conn *c) {
    const char *rest = rq->path + strlen("/admin/api/cache");
    while (*rest == '/') rest++;
    char hash[80];
    snprintf(hash, sizeof(hash), "%s", rest);
    if (hash[0] == '\0') {
        if (strcmp(rq->method, "GET") == 0) {
            char *s = gw_admin_cache_json(g);
            http_respond(c, 200, "application/json", s, strlen(s), NULL);
            free(s);
            return;
        }
        if (strcmp(rq->method, "DELETE") == 0) {
            gw_clear_cache(g);
            gw_flush(g);
            admin_text(c, 200, "{\"ok\":true}");
            return;
        }
        admin_error(c, 405, "method not allowed");
        return;
    }
    if (strcmp(rq->method, "DELETE") == 0) {
        char err[256] = "";
        if (gw_delete_cache_entry(g, hash, err, sizeof(err)) != 0) {
            admin_error(c, 404, err);
            return;
        }
        gw_flush(g);
        admin_text(c, 200, "{\"ok\":true}");
        return;
    }
    admin_error(c, 405, "method not allowed");
}

/* ------------------------------------------------------------ settings */

static void handle_settings(gateway *g, request *rq, conn *c) {
    if (strcmp(rq->method, "GET") == 0) {
        char *s = gw_admin_settings_json(g);
        http_respond(c, 200, "application/json", s, strlen(s), NULL);
        free(s);
        return;
    }
    if (strcmp(rq->method, "PUT") == 0 || strcmp(rq->method, "PATCH") == 0) {
        int ok = 0;
        json *body = parse_body(rq, c, 0, &ok);
        if (!body) return;
        char err[256] = "";
        int rc = gw_update_settings(g, body, err, sizeof(err));
        json_free(body);
        if (rc != 0) {
            admin_error(c, 400, err);
            return;
        }
        gw_flush(g);
        char *s = gw_admin_settings_json(g);
        http_respond(c, 200, "application/json", s, strlen(s), NULL);
        free(s);
        return;
    }
    admin_error(c, 405, "method not allowed");
}

/* ------------------------------------------------------------ entry */

void handle_admin(gateway *g, request *rq, conn *c) {
    gw_account_admin(g);
    const char *p = rq->path;

    if (strcmp(p, "/admin/api/login") == 0) {
        handle_login(g, rq, c);
        return;
    }
    const char *tok = admin_token_from_request(rq);
    if (!gw_check_admin(g, tok)) {
        admin_error(c, 401, "unauthorized: missing or invalid admin token");
        return;
    }

    if (strcmp(p, "/admin/api/overview") == 0) {
        char *s = gw_admin_overview_json(g);
        http_respond(c, 200, "application/json", s, strlen(s), NULL);
        free(s);
        return;
    }
    if (strcmp(p, "/admin/api/stats") == 0) {
        char *s = gw_admin_stats_json(g);
        http_respond(c, 200, "application/json", s, strlen(s), NULL);
        free(s);
        return;
    }
    if (strcmp(p, "/admin/api/stats/reset") == 0) {
        if (strcmp(rq->method, "POST") != 0) {
            admin_error(c, 405, "use POST");
            return;
        }
        gw_reset_stats(g);
        gw_flush(g);
        admin_text(c, 200, "{\"ok\":true}");
        return;
    }
    if (strcmp(p, "/admin/api/models") == 0) {
        char *s = gw_admin_models_json(g);
        http_respond(c, 200, "application/json", s, strlen(s), NULL);
        free(s);
        return;
    }
    if (strcmp(p, "/admin/api/providers") == 0 || strncmp(p, "/admin/api/providers/", 21) == 0) {
        handle_providers(g, rq, c);
        return;
    }
    if (strcmp(p, "/admin/api/keys") == 0 || strncmp(p, "/admin/api/keys/", 16) == 0) {
        handle_keys(g, rq, c);
        return;
    }
    if (strcmp(p, "/admin/api/cache") == 0 || strncmp(p, "/admin/api/cache/", 17) == 0) {
        handle_cache(g, rq, c);
        return;
    }
    if (strcmp(p, "/admin/api/settings") == 0) {
        handle_settings(g, rq, c);
        return;
    }
    admin_error(c, 404, "not found");
}
