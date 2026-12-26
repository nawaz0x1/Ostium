#define _GNU_SOURCE
#include "anthropic.h"
#include "json.h"
#include "state.h"
#include "upstream.h"
#include "util.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/* ============================================================ small helpers */

static const char *jstr(const json *o, const char *k) {
    json *v = json_obj_get(o, k);
    return (v && v->type == J_STR) ? v->u.str : NULL;
}

static double jnum(const json *o, const char *k, double def) {
    json *v = json_obj_get(o, k);
    return (v && v->type == J_NUM) ? v->u.num : def;
}

static void gen_id(char *out, size_t sz, const char *prefix) {
    unsigned char b[8];
    rand_bytes(b, sizeof(b));
    char h[17];
    hex_encode(b, sizeof(b), h);
    snprintf(out, sz, "%s%s", prefix, h);
}

static void anth_error(conn *c, int status, const char *type, const char *msg) {
    json *o = json_new_obj();
    json_obj_set(o, "type", json_new_str("error"));
    json *e = json_new_obj();
    json_obj_set(e, "type", json_new_str(type));
    json_obj_set(e, "message", json_new_str(msg ? msg : "error"));
    json_obj_set(o, "error", e);
    sb b;
    sb_init(&b);
    json_serialize(o, &b);
    json_free(o);
    http_respond(c, status, "application/json", b.data, b.len, NULL);
    sb_free(&b);
}

static const char *err_type_for_status(int status) {
    switch (status) {
        case 400: return "invalid_request_error";
        case 401: return "authentication_error";
        case 403: return "permission_error";
        case 404: return "not_found_error";
        case 413: return "request_too_large";
        case 429: return "rate_limit_error";
        case 529: return "overloaded_error";
        default: return status >= 500 ? "api_error" : "invalid_request_error";
    }
}

static const char *anth_client_key(const request *rq) {
    const char *k = req_header(rq, "x-api-key");
    if (k && k[0]) return k;
    const char *auth = req_header(rq, "Authorization");
    if (auth && str_istarts(auth, "bearer ")) {
        const char *p = auth + 7;
        while (*p == ' ' || *p == '\t') p++;
        if (*p) return p;
    }
    return NULL;
}

static const char *map_stop_reason(const char *fr) {
    if (!fr) return "end_turn";
    if (strcmp(fr, "length") == 0) return "max_tokens";
    if (strcmp(fr, "tool_calls") == 0 || strcmp(fr, "function_call") == 0) return "tool_use";
    if (strcmp(fr, "stop") == 0) return "end_turn";
    if (strcmp(fr, "content_filter") == 0) return "end_turn";
    return "end_turn";
}

/* Joins the text blocks of an Anthropic content value (string or block array). */
static void collect_text(const json *content, sb *out) {
    if (!content) return;
    if (content->type == J_STR) {
        sb_puts(out, content->u.str);
        return;
    }
    if (content->type != J_ARR) return;
    for (size_t i = 0; i < content->u.arr.len; i++) {
        json *b = content->u.arr.items[i];
        if (!b || b->type != J_OBJ) continue;
        const char *t = jstr(b, "type");
        const char *text = jstr(b, "text");
        if (t && strcmp(t, "text") == 0 && text) {
            if (out->len) sb_puts(out, "\n");
            sb_puts(out, text);
        }
    }
}

static json *image_part(const json *block) {
    json *src = json_obj_get(block, "source");
    if (!src || src->type != J_OBJ) return NULL;
    const char *st = jstr(src, "type");
    const char *url = NULL;
    char *tmp = NULL;
    if (st && strcmp(st, "base64") == 0) {
        const char *mt = jstr(src, "media_type");
        const char *data = jstr(src, "data");
        if (!data) return NULL;
        tmp = xasprintf("data:%s;base64,%s", (mt && mt[0]) ? mt : "image/png", data);
        url = tmp;
    } else if (st && strcmp(st, "url") == 0) {
        url = jstr(src, "url");
    }
    if (!url) {
        free(tmp);
        return NULL;
    }
    json *part = json_new_obj();
    json_obj_set(part, "type", json_new_str("image_url"));
    json *iu = json_new_obj();
    json_obj_set(iu, "url", json_new_str(url));
    json_obj_set(part, "image_url", iu);
    free(tmp);
    return part;
}

/* ============================================================ request translation
 * Anthropic Messages request -> OpenAI chat completions request.
 * Returns NULL and sets *err_out (malloc'd) on invalid input. */

static json *anth_to_openai(const json *req, const char *model, int stream, char **err_out) {
    *err_out = NULL;
    json *in = json_obj_get(req, "messages");
    if (!in || in->type != J_ARR) {
        *err_out = xstrdup("messages: field required and must be an array");
        return NULL;
    }
    json *out = json_new_obj();
    json_obj_set(out, "model", json_new_str(model));
    double mt = jnum(req, "max_tokens", 1024);
    if (mt <= 0) mt = 1024;
    if (mt > 1e7) mt = 1e7;
    json_obj_set(out, "max_tokens", json_new_num(mt));
    json *v;
    if ((v = json_obj_get(req, "temperature")) && v->type == J_NUM) json_obj_set(out, "temperature", json_new_num(v->u.num));
    if ((v = json_obj_get(req, "top_p")) && v->type == J_NUM) json_obj_set(out, "top_p", json_new_num(v->u.num));
    if ((v = json_obj_get(req, "stop_sequences")) && v->type == J_ARR) {
        json *st = json_new_arr();
        for (size_t i = 0; i < v->u.arr.len; i++) {
            json *it = v->u.arr.items[i];
            if (it && it->type == J_STR) json_arr_push(st, json_new_str(it->u.str));
        }
        if (st->u.arr.len) json_obj_set(out, "stop", st);
        else json_free(st);
    }
    if (stream) json_obj_set(out, "stream", json_new_bool(1));

    json *msgs = json_new_arr();
    json *sys = json_obj_get(req, "system");
    if (sys) {
        sb sb;
        sb_init(&sb);
        collect_text(sys, &sb);
        if (sb.len) {
            json *m = json_new_obj();
            json_obj_set(m, "role", json_new_str("system"));
            json_obj_set(m, "content", json_new_str(sb_cstr(&sb)));
            json_arr_push(msgs, m);
        }
        sb_free(&sb);
    }

    for (size_t i = 0; i < in->u.arr.len; i++) {
        json *m = in->u.arr.items[i];
        if (!m || m->type != J_OBJ) continue;
        const char *role = jstr(m, "role");
        if (!role) continue;
        json *content = json_obj_get(m, "content");
        if (strcmp(role, "assistant") == 0) {
            sb txt;
            sb_init(&txt);
            json *tcs = json_new_arr();
            if (content && content->type == J_STR) {
                sb_puts(&txt, content->u.str);
            } else if (content && content->type == J_ARR) {
                for (size_t k = 0; k < content->u.arr.len; k++) {
                    json *b = content->u.arr.items[k];
                    if (!b || b->type != J_OBJ) continue;
                    const char *bt = jstr(b, "type");
                    if (!bt) continue;
                    if (strcmp(bt, "text") == 0) {
                        const char *t = jstr(b, "text");
                        if (t) sb_puts(&txt, t);
                    } else if (strcmp(bt, "tool_use") == 0) {
                        const char *name = jstr(b, "name");
                        if (!name) continue;
                        json *tc = json_new_obj();
                        char tid[64];
                        const char *id = jstr(b, "id");
                        if (!id || !id[0]) { gen_id(tid, sizeof(tid), "toolu_"); id = tid; }
                        json_obj_set(tc, "id", json_new_str(id));
                        json_obj_set(tc, "type", json_new_str("function"));
                        json *fn = json_new_obj();
                        json_obj_set(fn, "name", json_new_str(name));
                        json *input = json_obj_get(b, "input");
                        sb args;
                        sb_init(&args);
                        if (input) json_serialize(input, &args);
                        if (args.len == 0) sb_puts(&args, "{}");
                        json_obj_set(fn, "arguments", json_new_str(args.data));
                        sb_free(&args);
                        json_obj_set(tc, "function", fn);
                        json_arr_push(tcs, tc);
                    }
                }
            }
            json *am = json_new_obj();
            json_obj_set(am, "role", json_new_str("assistant"));
            json_obj_set(am, "content", json_new_str(sb_cstr(&txt)));
            if (tcs->u.arr.len) json_obj_set(am, "tool_calls", tcs);
            else json_free(tcs);
            json_arr_push(msgs, am);
            sb_free(&txt);
        } else {
            /* user (or any non-assistant role): content may contain text, images and tool_result blocks */
            if (content && content->type == J_STR) {
                json *um = json_new_obj();
                json_obj_set(um, "role", json_new_str("user"));
                json_obj_set(um, "content", json_new_str(content->u.str));
                json_arr_push(msgs, um);
            } else if (content && content->type == J_ARR) {
                json *parts = json_new_arr();
                for (size_t k = 0; k < content->u.arr.len; k++) {
                    json *b = content->u.arr.items[k];
                    if (!b || b->type != J_OBJ) continue;
                    const char *bt = jstr(b, "type");
                    if (!bt) continue;
                    if (strcmp(bt, "text") == 0) {
                        const char *t = jstr(b, "text");
                        if (!t) continue;
                        json *p = json_new_obj();
                        json_obj_set(p, "type", json_new_str("text"));
                        json_obj_set(p, "text", json_new_str(t));
                        json_arr_push(parts, p);
                    } else if (strcmp(bt, "image") == 0) {
                        json *p = image_part(b);
                        if (p) json_arr_push(parts, p);
                    } else if (strcmp(bt, "tool_result") == 0) {
                        const char *tid = jstr(b, "tool_use_id");
                        if (!tid) tid = "";
                        sb tb;
                        sb_init(&tb);
                        collect_text(json_obj_get(b, "content"), &tb);
                        json *tm = json_new_obj();
                        json_obj_set(tm, "role", json_new_str("tool"));
                        json_obj_set(tm, "tool_call_id", json_new_str(tid));
                        json_obj_set(tm, "content", json_new_str(sb_cstr(&tb)));
                        json_arr_push(msgs, tm);
                        sb_free(&tb);
                    }
                }
                if (parts->u.arr.len == 1) {
                    json *only = parts->u.arr.items[0];
                    const char *pt = jstr(only, "type");
                    if (pt && strcmp(pt, "text") == 0) {
                        const char *t = jstr(only, "text");
                        json *um = json_new_obj();
                        json_obj_set(um, "role", json_new_str("user"));
                        json_obj_set(um, "content", json_new_str(t ? t : ""));
                        json_arr_push(msgs, um);
                        json_free(parts);
                    } else {
                        json *um = json_new_obj();
                        json_obj_set(um, "role", json_new_str("user"));
                        json_obj_set(um, "content", parts);
                        json_arr_push(msgs, um);
                    }
                } else if (parts->u.arr.len > 1) {
                    json *um = json_new_obj();
                    json_obj_set(um, "role", json_new_str("user"));
                    json_obj_set(um, "content", parts);
                    json_arr_push(msgs, um);
                } else {
                    json_free(parts);
                }
            }
        }
    }
    json_obj_set(out, "messages", msgs);

    json *tls = json_obj_get(req, "tools");
    if (tls && tls->type == J_ARR && tls->u.arr.len > 0) {
        json *ot = json_new_arr();
        for (size_t i = 0; i < tls->u.arr.len; i++) {
            json *t = tls->u.arr.items[i];
            if (!t || t->type != J_OBJ) continue;
            const char *name = jstr(t, "name");
            if (!name || !name[0]) continue;
            json *fn = json_new_obj();
            json_obj_set(fn, "name", json_new_str(name));
            const char *desc = jstr(t, "description");
            if (desc) json_obj_set(fn, "description", json_new_str(desc));
            json *schema = json_obj_get(t, "input_schema");
            if (schema) {
                sb sb;
                sb_init(&sb);
                json_serialize(schema, &sb);
                json *copy = json_parse(sb.data, sb.len, NULL); /* deep copy; frees with fn */
                sb_free(&sb);
                if (copy) json_obj_set(fn, "parameters", copy);
            }
            json *entry = json_new_obj();
            json_obj_set(entry, "type", json_new_str("function"));
            json_obj_set(entry, "function", fn);
            json_arr_push(ot, entry);
        }
        if (ot->u.arr.len) {
            json_obj_set(out, "tools", ot);
            json *tc = json_obj_get(req, "tool_choice");
            if (tc && tc->type == J_OBJ) {
                const char *tt = jstr(tc, "type");
                if (tt && strcmp(tt, "auto") == 0) json_obj_set(out, "tool_choice", json_new_str("auto"));
                else if (tt && strcmp(tt, "any") == 0) json_obj_set(out, "tool_choice", json_new_str("required"));
                else if (tt && strcmp(tt, "none") == 0) json_obj_set(out, "tool_choice", json_new_str("none"));
                else if (tt && strcmp(tt, "tool") == 0) {
                    const char *name = jstr(tc, "name");
                    if (name) {
                        json *c = json_new_obj();
                        json_obj_set(c, "type", json_new_str("function"));
                        json *f = json_new_obj();
                        json_obj_set(f, "name", json_new_str(name));
                        json_obj_set(c, "function", f);
                        json_obj_set(out, "tool_choice", c);
                    }
                }
            }
        } else {
            json_free(ot);
        }
    }
    return out;
}

/* ============================================================ response translation */

static json *oa_to_anth(const json *oa, const char *model, const char *mid) {
    json *out = json_new_obj();
    json_obj_set(out, "id", json_new_str(mid));
    json_obj_set(out, "type", json_new_str("message"));
    json_obj_set(out, "role", json_new_str("assistant"));
    json_obj_set(out, "model", json_new_str(model));
    json *content = json_new_arr();

    json *choices = json_obj_get(oa, "choices");
    json *first = (choices && choices->type == J_ARR && choices->u.arr.len > 0) ? choices->u.arr.items[0] : NULL;
    json *msg = (first && first->type == J_OBJ) ? json_obj_get(first, "message") : NULL;
    const char *txt = (msg && msg->type == J_OBJ) ? jstr(msg, "content") : NULL;
    json *tcs = (msg && msg->type == J_OBJ) ? json_obj_get(msg, "tool_calls") : NULL;
    int added = 0;
    if (txt && txt[0]) {
        json *tb = json_new_obj();
        json_obj_set(tb, "type", json_new_str("text"));
        json_obj_set(tb, "text", json_new_str(txt));
        json_arr_push(content, tb);
        added++;
    }
    if (tcs && tcs->type == J_ARR) {
        for (size_t i = 0; i < tcs->u.arr.len; i++) {
            json *tc = tcs->u.arr.items[i];
            if (!tc || tc->type != J_OBJ) continue;
            json *fn = json_obj_get(tc, "function");
            const char *name = (fn && fn->type == J_OBJ) ? jstr(fn, "name") : NULL;
            if (!name) name = "";
            const char *args = (fn && fn->type == J_OBJ) ? jstr(fn, "arguments") : NULL;
            json *input = NULL;
            if (args && args[0]) {
                char *e = NULL;
                input = json_parse(args, strlen(args), &e);
                free(e);
                if (!input || input->type != J_OBJ) {
                    json_free(input);
                    input = json_new_obj();
                }
            } else {
                input = json_new_obj();
            }
            json *blk = json_new_obj();
            char tid[64];
            const char *id = jstr(tc, "id");
            if (!id || !id[0]) { gen_id(tid, sizeof(tid), "toolu_"); id = tid; }
            json_obj_set(blk, "type", json_new_str("tool_use"));
            json_obj_set(blk, "id", json_new_str(id));
            json_obj_set(blk, "name", json_new_str(name));
            json_obj_set(blk, "input", input);
            json_arr_push(content, blk);
            added++;
        }
    }
    if (!added) {
        json *tb = json_new_obj();
        json_obj_set(tb, "type", json_new_str("text"));
        json_obj_set(tb, "text", json_new_str(""));
        json_arr_push(content, tb);
    }
    json_obj_set(out, "content", content);

    const char *fr = (first && first->type == J_OBJ) ? jstr(first, "finish_reason") : NULL;
    const char *sr = map_stop_reason(fr);
    if (tcs && tcs->type == J_ARR && tcs->u.arr.len > 0 && strcmp(sr, "max_tokens") != 0) sr = "tool_use";
    json_obj_set(out, "stop_reason", json_new_str(sr));
    json_obj_set(out, "stop_sequence", json_new_null());

    json *u = json_obj_get(oa, "usage");
    long long it = (u && u->type == J_OBJ) ? json_get_ll(u, "prompt_tokens", 0) : 0;
    long long ot = (u && u->type == J_OBJ) ? json_get_ll(u, "completion_tokens", 0) : 0;
    if (it < 0) it = 0;
    if (ot < 0) ot = 0;
    json *usage = json_new_obj();
    json_obj_set(usage, "input_tokens", json_new_num((double)it));
    json_obj_set(usage, "output_tokens", json_new_num((double)ot));
    json_obj_set(out, "usage", usage);
    return out;
}

static void relay_inner_error(conn *c, long status, const char *body, size_t len) {
    if (status < 400 || status > 599) status = 502;
    char msg[700] = "upstream request failed";
    char *e = NULL;
    json *j = json_parse(body ? body : "", len, &e);
    free(e);
    if (j && j->type == J_OBJ) {
        json *er = json_obj_get(j, "error");
        if (er) {
            const char *m = er->type == J_OBJ ? jstr(er, "message") : (er->type == J_STR ? er->u.str : NULL);
            if (m && m[0]) snprintf(msg, sizeof(msg), "%s", m);
        }
    }
    json_free(j);
    anth_error(c, (int)status, err_type_for_status((int)status), msg);
}

/* ============================================================ streaming translation
 * Inner OpenAI SSE chunks -> Anthropic SSE events written to the client. */

typedef struct {
    int oa_index;
    int block_index;
    int started;
    char id[80];
    char name[100];
} tool_slot;

typedef struct {
    conn *c;
    int headers_sent;
    int client_alive;
    char model[128];
    char msg_id[48];
    size_t openai_len;
    sb linebuf;
    int next_index;
    int text_index;
    int text_open;
    tool_slot tools[32];
    int n_tools;
    unsigned long long pt, ct;
    int have_usage;
    unsigned long long text_bytes, arg_bytes;
    char stop_reason[32];
} anth_stream;

static void anth_write_event(anth_stream *x, const char *event, json *data) {
    if (!x->client_alive) {
        json_free(data);
        return;
    }
    sb b;
    sb_init(&b);
    sb_printf(&b, "event: %s\ndata: ", event);
    json_serialize(data, &b);
    sb_puts(&b, "\n\n");
    if (http_stream_write(x->c, b.data, b.len) != 0) x->client_alive = 0;
    sb_free(&b);
    json_free(data);
}

static void anth_begin(anth_stream *x) {
    if (x->headers_sent) return;
    http_stream_begin(x->c, 200, "text/event-stream", "X-Ostium-Anthropic: messages\r\n");
    x->headers_sent = 1;
    json *d = json_new_obj();
    json_obj_set(d, "type", json_new_str("message_start"));
    json *m = json_new_obj();
    json_obj_set(m, "id", json_new_str(x->msg_id));
    json_obj_set(m, "type", json_new_str("message"));
    json_obj_set(m, "role", json_new_str("assistant"));
    json_obj_set(m, "model", json_new_str(x->model));
    json_obj_set(m, "content", json_new_arr());
    json_obj_set(m, "stop_reason", json_new_null());
    json_obj_set(m, "stop_sequence", json_new_null());
    json *u = json_new_obj();
    json_obj_set(u, "input_tokens", json_new_num((double)((x->openai_len + 3) / 4)));
    json_obj_set(u, "output_tokens", json_new_num(0));
    json_obj_set(m, "usage", u);
    json_obj_set(d, "message", m);
    anth_write_event(x, "message_start", d);
}

static void anth_close_text(anth_stream *x) {
    if (!x->text_open) return;
    json *d = json_new_obj();
    json_obj_set(d, "type", json_new_str("content_block_stop"));
    json_obj_set(d, "index", json_new_num(x->text_index));
    anth_write_event(x, "content_block_stop", d);
    x->text_open = 0;
}

static tool_slot *slot_for(anth_stream *x, int oa_index) {
    for (int i = 0; i < x->n_tools; i++)
        if (x->tools[i].oa_index == oa_index) return &x->tools[i];
    if (x->n_tools >= 32) return &x->tools[31];
    tool_slot *s = &x->tools[x->n_tools++];
    memset(s, 0, sizeof(*s));
    s->oa_index = oa_index;
    s->block_index = -1;
    return s;
}

static void anth_process_chunk(anth_stream *x, const json *j) {
    if (!x->client_alive) return;
    if (!x->headers_sent) anth_begin(x);
    json *u = json_obj_get(j, "usage");
    if (u && u->type == J_OBJ) {
        long long pt = json_get_ll(u, "prompt_tokens", -1);
        long long ct = json_get_ll(u, "completion_tokens", -1);
        if (pt >= 0 || ct >= 0) {
            if (pt < 0) pt = 0;
            if (ct < 0) ct = 0;
            if (pt + ct > 0) {
                x->pt = (unsigned long long)pt;
                x->ct = (unsigned long long)ct;
                x->have_usage = 1;
            }
        }
    }
    json *choices = json_obj_get(j, "choices");
    if (!choices || choices->type != J_ARR) return;
    for (size_t ci = 0; ci < choices->u.arr.len; ci++) {
        json *ch = choices->u.arr.items[ci];
        if (!ch || ch->type != J_OBJ) continue;
        json *delta = json_obj_get(ch, "delta");
        if (delta && delta->type == J_OBJ) {
            const char *content = jstr(delta, "content");
            if (content && content[0]) {
                if (!x->text_open) {
                    x->text_index = x->next_index++;
                    x->text_open = 1;
                    json *s = json_new_obj();
                    json_obj_set(s, "type", json_new_str("content_block_start"));
                    json_obj_set(s, "index", json_new_num(x->text_index));
                    json *cb = json_new_obj();
                    json_obj_set(cb, "type", json_new_str("text"));
                    json_obj_set(cb, "text", json_new_str(""));
                    json_obj_set(s, "content_block", cb);
                    anth_write_event(x, "content_block_start", s);
                }
                x->text_bytes += strlen(content);
                json *d = json_new_obj();
                json_obj_set(d, "type", json_new_str("content_block_delta"));
                json_obj_set(d, "index", json_new_num(x->text_index));
                json *dd = json_new_obj();
                json_obj_set(dd, "type", json_new_str("text_delta"));
                json_obj_set(dd, "text", json_new_str(content));
                json_obj_set(d, "delta", dd);
                anth_write_event(x, "content_block_delta", d);
            }
            json *tcs = json_obj_get(delta, "tool_calls");
            if (tcs && tcs->type == J_ARR) {
                for (size_t ti = 0; ti < tcs->u.arr.len; ti++) {
                    json *tc = tcs->u.arr.items[ti];
                    if (!tc || tc->type != J_OBJ) continue;
                    int oi = (int)jnum(tc, "index", 0);
                    if (oi < 0) oi = 0;
                    if (oi > 31) oi = 31;
                    tool_slot *s = slot_for(x, oi);
                    const char *id = jstr(tc, "id");
                    json *fn = json_obj_get(tc, "function");
                    const char *nm = (fn && fn->type == J_OBJ) ? jstr(fn, "name") : NULL;
                    const char *args = (fn && fn->type == J_OBJ) ? jstr(fn, "arguments") : NULL;
                    if (!s->started) {
                        if (id && id[0] && !s->id[0]) snprintf(s->id, sizeof(s->id), "%s", id);
                        if (nm && nm[0] && !s->name[0]) snprintf(s->name, sizeof(s->name), "%s", nm);
                        if (s->name[0] || s->id[0]) {
                            anth_close_text(x);
                            s->block_index = x->next_index++;
                            s->started = 1;
                            if (!s->id[0]) gen_id(s->id, sizeof(s->id), "toolu_");
                            json *st = json_new_obj();
                            json_obj_set(st, "type", json_new_str("content_block_start"));
                            json_obj_set(st, "index", json_new_num(s->block_index));
                            json *cb = json_new_obj();
                            json_obj_set(cb, "type", json_new_str("tool_use"));
                            json_obj_set(cb, "id", json_new_str(s->id));
                            json_obj_set(cb, "name", json_new_str(s->name));
                            json_obj_set(cb, "input", json_new_obj());
                            json_obj_set(st, "content_block", cb);
                            anth_write_event(x, "content_block_start", st);
                        }
                    }
                    if (s->started && args && args[0]) {
                        x->arg_bytes += strlen(args);
                        json *d = json_new_obj();
                        json_obj_set(d, "type", json_new_str("content_block_delta"));
                        json_obj_set(d, "index", json_new_num(s->block_index));
                        json *dd = json_new_obj();
                        json_obj_set(dd, "type", json_new_str("input_json_delta"));
                        json_obj_set(dd, "partial_json", json_new_str(args));
                        json_obj_set(d, "delta", dd);
                        anth_write_event(x, "content_block_delta", d);
                    }
                }
            }
        }
        const char *fr = jstr(ch, "finish_reason");
        if (fr && fr[0]) snprintf(x->stop_reason, sizeof(x->stop_reason), "%s", map_stop_reason(fr));
    }
}

static void anth_finalize(anth_stream *x) {
    if (!x->client_alive) return;
    if (!x->headers_sent) anth_begin(x);
    if (!x->client_alive) return;
    anth_close_text(x);
    int any_tool = 0;
    for (int i = 0; i < x->n_tools; i++) {
        if (!x->tools[i].started) continue;
        any_tool = 1;
        json *d = json_new_obj();
        json_obj_set(d, "type", json_new_str("content_block_stop"));
        json_obj_set(d, "index", json_new_num(x->tools[i].block_index));
        anth_write_event(x, "content_block_stop", d);
        x->tools[i].started = 0;
    }
    unsigned long long pt = x->pt, ct = x->ct;
    if (!x->have_usage) {
        pt = (unsigned long long)((x->openai_len + 3) / 4);
        unsigned long long outb = x->text_bytes + x->arg_bytes / 2;
        ct = (outb + 3) / 4;
    }
    if (ct == 0 && (x->text_bytes + x->arg_bytes) > 0) ct = 1;
    const char *sr = x->stop_reason[0] ? x->stop_reason : "end_turn";
    if (any_tool && strcmp(sr, "max_tokens") != 0) sr = "tool_use";
    json *d = json_new_obj();
    json_obj_set(d, "type", json_new_str("message_delta"));
    json *dl = json_new_obj();
    json_obj_set(dl, "stop_reason", json_new_str(sr));
    json_obj_set(dl, "stop_sequence", json_new_null());
    json_obj_set(d, "delta", dl);
    json *u = json_new_obj();
    json_obj_set(u, "input_tokens", json_new_num((double)pt));
    json_obj_set(u, "output_tokens", json_new_num((double)ct));
    json_obj_set(d, "usage", u);
    anth_write_event(x, "message_delta", d);
    json *st = json_new_obj();
    json_obj_set(st, "type", json_new_str("message_stop"));
    anth_write_event(x, "message_stop", st);
}

static int anth_hcb(void *ud, long status, const char *ct) {
    (void)ud;
    (void)ct;
    return status >= 200 && status < 300;
}

static int anth_dcb(void *ud, const char *data, size_t len) {
    anth_stream *x = ud;
    sb_append(&x->linebuf, data, len);
    size_t start = 0;
    for (size_t i = 0; i < x->linebuf.len; i++) {
        if (x->linebuf.data[i] != '\n') continue;
        char *line = x->linebuf.data + start;
        size_t n = i - start;
        while (n > 0 && line[n - 1] == '\r') n--;
        if (n > 5 && strncmp(line, "data:", 5) == 0) {
            const char *p = line + 5;
            size_t pn = n - 5;
            while (pn > 0 && (*p == ' ' || *p == '\t')) { p++; pn--; }
            if (pn > 0 && !(pn == 6 && strncmp(p, "[DONE]", 6) == 0)) {
                char *e = NULL;
                json *j = json_parse(p, pn, &e);
                free(e);
                if (j && j->type == J_OBJ) anth_process_chunk(x, j);
                json_free(j);
            }
        }
        start = i + 1;
        if (!x->client_alive) break;
    }
    if (start > 0) {
        memmove(x->linebuf.data, x->linebuf.data + start, x->linebuf.len - start);
        x->linebuf.len -= start;
        x->linebuf.data[x->linebuf.len] = '\0';
    }
    if (x->linebuf.len > 4 * 1024 * 1024) sb_clear(&x->linebuf);
    return x->client_alive ? 0 : 1;
}

/* ============================================================ entry point */

void handle_anthropic(gateway *g, request *rq, conn *c) {
    if (strcmp(rq->method, "POST") != 0) {
        anth_error(c, 405, "invalid_request_error", "method not allowed: use POST");
        return;
    }
    int is_count = (strcmp(rq->path, "/v1/messages/count_tokens") == 0);

    /* ---- authenticate (x-api-key or Authorization: Bearer) ---- */
    const char *key = anth_client_key(rq);
    char key_id[32] = "";
    int require = gw_require_api_key(g);
    int key_ok = gw_auth_key(g, key, key_id, sizeof(key_id), NULL, 0);
    if ((require || (key && key[0])) && !key_ok) {
        if (require) {
            gw_account_unauthenticated(g);
            anth_error(c, 401, "authentication_error", "invalid x-api-key");
            return;
        }
    }

    /* ---- parse + translate request ---- */
    char *perr = NULL;
    json *body = json_parse(rq->body ? rq->body : "", rq->body_len, &perr);
    if (!body || body->type != J_OBJ) {
        char msg[256];
        snprintf(msg, sizeof(msg), "invalid JSON body%s%s", perr ? ": " : "", perr ? perr : "");
        free(perr);
        json_free(body);
        anth_error(c, 400, "invalid_request_error", msg);
        return;
    }
    free(perr);
    const char *model = jstr(body, "model");
    if (!model || !model[0]) {
        json_free(body);
        anth_error(c, 400, "invalid_request_error", "model: field required");
        return;
    }
    char model_copy[128];
    snprintf(model_copy, sizeof(model_copy), "%s", model);

    if (is_count) {
        char *terr = NULL;
        json *oa = anth_to_openai(body, model_copy, 0, &terr);
        json_free(body);
        if (!oa) {
            anth_error(c, 400, "invalid_request_error", terr ? terr : "invalid request");
            free(terr);
            return;
        }
        sb ob;
        sb_init(&ob);
        json_serialize(oa, &ob);
        json_free(oa);
        long long input_tokens = (long long)(ob.len / 4) + 4;
        sb_free(&ob);
        json *resp = json_new_obj();
        json_obj_set(resp, "input_tokens", json_new_num((double)input_tokens));
        sb rb;
        sb_init(&rb);
        json_serialize(resp, &rb);
        json_free(resp);
        http_respond(c, 200, "application/json", rb.data, rb.len, NULL);
        sb_free(&rb);
        return;
    }

    int stream = json_get_bool(body, "stream", 0);
    char *terr = NULL;
    json *oa = anth_to_openai(body, model_copy, stream, &terr);
    json_free(body);
    if (!oa) {
        anth_error(c, 400, "invalid_request_error", terr ? terr : "invalid request");
        free(terr);
        return;
    }
    sb ob;
    sb_init(&ob);
    json_serialize(oa, &ob);
    json_free(oa);

    pthread_mutex_lock(&g->mu);
    int timeout = g->upstream_timeout_sec;
    pthread_mutex_unlock(&g->mu);
    int outer_timeout = timeout + 15;

    char url[128];
    snprintf(url, sizeof(url), "http://127.0.0.1:%d/v1/chat/completions", g->port);
    const char *bearer = key ? key : "";

    upstream_result res;
    memset(&res, 0, sizeof(res));

    if (stream) {
        anth_stream x;
        memset(&x, 0, sizeof(x));
        sb_init(&x.linebuf);
        x.c = c;
        x.client_alive = 1;
        snprintf(x.model, sizeof(x.model), "%s", model_copy);
        gen_id(x.msg_id, sizeof(x.msg_id), "msg_");
        x.openai_len = ob.len;
        x.text_index = -1;
        upstream_call("POST", url, bearer, ob.data, ob.len, "text/event-stream",
                      anth_hcb, anth_dcb, &x, outer_timeout, &res);
        if (res.streamed) {
            anth_finalize(&x);
            if (x.client_alive && x.headers_sent) http_stream_end(c);
        } else if (!res.transport_ok) {
            anth_error(c, 502, "api_error", res.error ? res.error : "upstream request failed");
        } else {
            relay_inner_error(c, res.status, res.body, res.body_len);
        }
        sb_free(&x.linebuf);
        upstream_result_free(&res);
        sb_free(&ob);
        return;
    }

    int rc = upstream_call("POST", url, bearer, ob.data, ob.len, "application/json",
                           NULL, NULL, NULL, outer_timeout, &res);
    sb_free(&ob);
    if (rc != 0 || !res.transport_ok) {
        char msg[400];
        snprintf(msg, sizeof(msg), "upstream request failed: %s", res.error ? res.error : "transport error");
        anth_error(c, 502, "api_error", msg);
        upstream_result_free(&res);
        return;
    }
    if (res.status < 200 || res.status >= 300) {
        relay_inner_error(c, res.status, res.body, res.body_len);
        upstream_result_free(&res);
        return;
    }
    char *ierr = NULL;
    json *inner = json_parse(res.body ? res.body : "", res.body_len, &ierr);
    free(ierr);
    if (!inner || inner->type != J_OBJ) {
        json_free(inner);
        upstream_result_free(&res);
        anth_error(c, 502, "api_error", "upstream returned an invalid response");
        return;
    }
    char mid[48];
    gen_id(mid, sizeof(mid), "msg_");
    json *out = oa_to_anth(inner, model_copy, mid);
    json_free(inner);
    upstream_result_free(&res);
    sb rb;
    sb_init(&rb);
    json_serialize(out, &rb);
    json_free(out);
    http_respond(c, 200, "application/json", rb.data, rb.len, NULL);
    sb_free(&rb);
}
