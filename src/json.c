#define _GNU_SOURCE
#include "json.h"

#include <ctype.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/* ------------------------------------------------------------ constructors */

json *json_new_null(void) {
    json *j = xcalloc(1, sizeof(json));
    j->type = J_NULL;
    return j;
}

json *json_new_bool(int b) {
    json *j = xcalloc(1, sizeof(json));
    j->type = J_BOOL;
    j->u.b = b ? 1 : 0;
    return j;
}

json *json_new_num(double n) {
    json *j = xcalloc(1, sizeof(json));
    j->type = J_NUM;
    j->u.num = n;
    return j;
}

json *json_new_str(const char *s) {
    json *j = xcalloc(1, sizeof(json));
    j->type = J_STR;
    j->u.str = xstrdup(s ? s : "");
    return j;
}

json *json_new_arr(void) {
    json *j = xcalloc(1, sizeof(json));
    j->type = J_ARR;
    return j;
}

json *json_new_obj(void) {
    json *j = xcalloc(1, sizeof(json));
    j->type = J_OBJ;
    return j;
}

void json_free(json *j) {
    if (!j) return;
    switch (j->type) {
        case J_STR:
            free(j->u.str);
            break;
        case J_ARR:
            for (size_t i = 0; i < j->u.arr.len; i++) json_free(j->u.arr.items[i]);
            free(j->u.arr.items);
            break;
        case J_OBJ:
            for (size_t i = 0; i < j->u.obj.len; i++) {
                free(j->u.obj.keys[i]);
                json_free(j->u.obj.vals[i]);
            }
            free(j->u.obj.keys);
            free(j->u.obj.vals);
            break;
        default:
            break;
    }
    free(j);
}

json *json_obj_get(const json *j, const char *key) {
    if (!j || j->type != J_OBJ) return NULL;
    for (size_t i = 0; i < j->u.obj.len; i++) {
        if (strcmp(j->u.obj.keys[i], key) == 0) return j->u.obj.vals[i];
    }
    return NULL;
}

const char *json_get_str(const json *j, const char *key) {
    json *v = json_obj_get(j, key);
    if (!v || v->type != J_STR) return NULL;
    return v->u.str;
}

double json_get_num(const json *j, const char *key, double def) {
    json *v = json_obj_get(j, key);
    if (!v || v->type != J_NUM) return def;
    return v->u.num;
}

int json_get_bool(const json *j, const char *key, int def) {
    json *v = json_obj_get(j, key);
    if (!v) return def;
    if (v->type == J_BOOL) return v->u.b;
    if (v->type == J_NUM) return v->u.num != 0;
    return def;
}

long long json_get_ll(const json *j, const char *key, long long def) {
    json *v = json_obj_get(j, key);
    if (!v || v->type != J_NUM) return def;
    return (long long)v->u.num;
}

void json_obj_set(json *j, const char *key, json *val) {
    if (!j || j->type != J_OBJ || !val) {
        json_free(val);
        return;
    }
    for (size_t i = 0; i < j->u.obj.len; i++) {
        if (strcmp(j->u.obj.keys[i], key) == 0) {
            json_free(j->u.obj.vals[i]);
            j->u.obj.vals[i] = val;
            return;
        }
    }
    if (j->u.obj.len == j->u.obj.cap) {
        size_t nc = j->u.obj.cap ? j->u.obj.cap * 2 : 8;
        j->u.obj.keys = xrealloc(j->u.obj.keys, nc * sizeof(char *));
        j->u.obj.vals = xrealloc(j->u.obj.vals, nc * sizeof(json *));
        j->u.obj.cap = nc;
    }
    j->u.obj.keys[j->u.obj.len] = xstrdup(key);
    j->u.obj.vals[j->u.obj.len] = val;
    j->u.obj.len++;
}

void json_arr_push(json *j, json *val) {
    if (!j || j->type != J_ARR || !val) {
        json_free(val);
        return;
    }
    if (j->u.arr.len == j->u.arr.cap) {
        size_t nc = j->u.arr.cap ? j->u.arr.cap * 2 : 8;
        j->u.arr.items = xrealloc(j->u.arr.items, nc * sizeof(json *));
        j->u.arr.cap = nc;
    }
    j->u.arr.items[j->u.arr.len++] = val;
}

/* ------------------------------------------------------------ parser */

typedef struct {
    const char *s;
    size_t len;
    size_t pos;
    int depth;
    char *err;
} parser;

static void set_err(parser *p, const char *msg) {
    if (!p->err) p->err = xstrdup(msg);
}

static void skip_ws(parser *p) {
    while (p->pos < p->len) {
        char c = p->s[p->pos];
        if (c == ' ' || c == '\t' || c == '\n' || c == '\r') p->pos++;
        else break;
    }
}

static void utf8_put(sb *b, unsigned cp) {
    if (cp < 0x80) {
        sb_putc(b, (char)cp);
    } else if (cp < 0x800) {
        sb_putc(b, (char)(0xC0 | (cp >> 6)));
        sb_putc(b, (char)(0x80 | (cp & 0x3F)));
    } else if (cp < 0x10000) {
        sb_putc(b, (char)(0xE0 | (cp >> 12)));
        sb_putc(b, (char)(0x80 | ((cp >> 6) & 0x3F)));
        sb_putc(b, (char)(0x80 | (cp & 0x3F)));
    } else {
        sb_putc(b, (char)(0xF0 | (cp >> 18)));
        sb_putc(b, (char)(0x80 | ((cp >> 12) & 0x3F)));
        sb_putc(b, (char)(0x80 | ((cp >> 6) & 0x3F)));
        sb_putc(b, (char)(0x80 | (cp & 0x3F)));
    }
}

static int hex4(parser *p, unsigned *out) {
    if (p->pos + 4 > p->len) return 0;
    unsigned v = 0;
    for (int i = 0; i < 4; i++) {
        char c = p->s[p->pos + i];
        int d;
        if (c >= '0' && c <= '9') d = c - '0';
        else if (c >= 'a' && c <= 'f') d = c - 'a' + 10;
        else if (c >= 'A' && c <= 'F') d = c - 'A' + 10;
        else return 0;
        v = (v << 4) | (unsigned)d;
    }
    p->pos += 4;
    *out = v;
    return 1;
}

static char *parse_string_raw(parser *p) {
    if (p->pos >= p->len || p->s[p->pos] != '"') {
        set_err(p, "expected string");
        return NULL;
    }
    p->pos++;
    sb b;
    sb_init(&b);
    while (p->pos < p->len) {
        unsigned char c = (unsigned char)p->s[p->pos++];
        if (c == '"') return sb_detach(&b, NULL);
        if (c < 0x20) {
            set_err(p, "control character in string");
            sb_free(&b);
            return NULL;
        }
        if (c != '\\') {
            sb_putc(&b, (char)c);
            continue;
        }
        if (p->pos >= p->len) {
            set_err(p, "unterminated escape");
            sb_free(&b);
            return NULL;
        }
        char e = p->s[p->pos++];
        switch (e) {
            case '"': sb_putc(&b, '"'); break;
            case '\\': sb_putc(&b, '\\'); break;
            case '/': sb_putc(&b, '/'); break;
            case 'b': sb_putc(&b, '\b'); break;
            case 'f': sb_putc(&b, '\f'); break;
            case 'n': sb_putc(&b, '\n'); break;
            case 'r': sb_putc(&b, '\r'); break;
            case 't': sb_putc(&b, '\t'); break;
            case 'u': {
                unsigned cp;
                if (!hex4(p, &cp)) {
                    set_err(p, "bad unicode escape");
                    sb_free(&b);
                    return NULL;
                }
                if (cp >= 0xD800 && cp <= 0xDBFF) {
                    if (p->pos + 1 < p->len && p->s[p->pos] == '\\' && p->s[p->pos + 1] == 'u') {
                        p->pos += 2;
                        unsigned lo;
                        if (!hex4(p, &lo) || lo < 0xDC00 || lo > 0xDFFF) {
                            set_err(p, "bad surrogate pair");
                            sb_free(&b);
                            return NULL;
                        }
                        cp = 0x10000 + ((cp - 0xD800) << 10) + (lo - 0xDC00);
                    } else {
                        set_err(p, "lone surrogate");
                        sb_free(&b);
                        return NULL;
                    }
                } else if (cp >= 0xDC00 && cp <= 0xDFFF) {
                    set_err(p, "lone surrogate");
                    sb_free(&b);
                    return NULL;
                }
                utf8_put(&b, cp);
                break;
            }
            default:
                set_err(p, "invalid escape");
                sb_free(&b);
                return NULL;
        }
    }
    set_err(p, "unterminated string");
    sb_free(&b);
    return NULL;
}

static json *parse_value(parser *p);

static json *parse_array(parser *p) {
    p->pos++; /* [ */
    json *arr = json_new_arr();
    skip_ws(p);
    if (p->pos < p->len && p->s[p->pos] == ']') {
        p->pos++;
        return arr;
    }
    for (;;) {
        skip_ws(p);
        json *v = parse_value(p);
        if (!v) {
            json_free(arr);
            return NULL;
        }
        json_arr_push(arr, v);
        skip_ws(p);
        if (p->pos >= p->len) {
            set_err(p, "unterminated array");
            json_free(arr);
            return NULL;
        }
        if (p->s[p->pos] == ',') {
            p->pos++;
            continue;
        }
        if (p->s[p->pos] == ']') {
            p->pos++;
            return arr;
        }
        set_err(p, "expected , or ] in array");
        json_free(arr);
        return NULL;
    }
}

static json *parse_object(parser *p) {
    p->pos++; /* { */
    json *obj = json_new_obj();
    skip_ws(p);
    if (p->pos < p->len && p->s[p->pos] == '}') {
        p->pos++;
        return obj;
    }
    for (;;) {
        skip_ws(p);
        char *key = parse_string_raw(p);
        if (!key) {
            json_free(obj);
            return NULL;
        }
        skip_ws(p);
        if (p->pos >= p->len || p->s[p->pos] != ':') {
            set_err(p, "expected : in object");
            free(key);
            json_free(obj);
            return NULL;
        }
        p->pos++;
        skip_ws(p);
        json *v = parse_value(p);
        if (!v) {
            free(key);
            json_free(obj);
            return NULL;
        }
        json_obj_set(obj, key, v);
        free(key);
        skip_ws(p);
        if (p->pos >= p->len) {
            set_err(p, "unterminated object");
            json_free(obj);
            return NULL;
        }
        if (p->s[p->pos] == ',') {
            p->pos++;
            continue;
        }
        if (p->s[p->pos] == '}') {
            p->pos++;
            return obj;
        }
        set_err(p, "expected , or } in object");
        json_free(obj);
        return NULL;
    }
}

static json *parse_number(parser *p) {
    size_t start = p->pos;
    if (p->pos < p->len && p->s[p->pos] == '-') p->pos++;
    if (p->pos >= p->len || !isdigit((unsigned char)p->s[p->pos])) {
        set_err(p, "invalid number");
        return NULL;
    }
    if (p->s[p->pos] == '0') {
        p->pos++;
    } else {
        while (p->pos < p->len && isdigit((unsigned char)p->s[p->pos])) p->pos++;
    }
    if (p->pos < p->len && p->s[p->pos] == '.') {
        p->pos++;
        if (p->pos >= p->len || !isdigit((unsigned char)p->s[p->pos])) {
            set_err(p, "invalid number");
            return NULL;
        }
        while (p->pos < p->len && isdigit((unsigned char)p->s[p->pos])) p->pos++;
    }
    if (p->pos < p->len && (p->s[p->pos] == 'e' || p->s[p->pos] == 'E')) {
        p->pos++;
        if (p->pos < p->len && (p->s[p->pos] == '+' || p->s[p->pos] == '-')) p->pos++;
        if (p->pos >= p->len || !isdigit((unsigned char)p->s[p->pos])) {
            set_err(p, "invalid number");
            return NULL;
        }
        while (p->pos < p->len && isdigit((unsigned char)p->s[p->pos])) p->pos++;
    }
    size_t n = p->pos - start;
    char *tmp = xstrndup(p->s + start, n);
    double d = strtod(tmp, NULL);
    free(tmp);
    return json_new_num(d);
}

static json *parse_value(parser *p) {
    if (p->depth > 200) {
        set_err(p, "nesting too deep");
        return NULL;
    }
    skip_ws(p);
    if (p->pos >= p->len) {
        set_err(p, "unexpected end of input");
        return NULL;
    }
    char c = p->s[p->pos];
    p->depth++;
    json *r = NULL;
    if (c == '{') {
        r = parse_object(p);
    } else if (c == '[') {
        r = parse_array(p);
    } else if (c == '"') {
        char *s = parse_string_raw(p);
        if (s) {
            r = xcalloc(1, sizeof(json));
            r->type = J_STR;
            r->u.str = s;
        }
    } else if (c == 't') {
        if (p->pos + 4 <= p->len && memcmp(p->s + p->pos, "true", 4) == 0) {
            p->pos += 4;
            r = json_new_bool(1);
        } else set_err(p, "invalid literal");
    } else if (c == 'f') {
        if (p->pos + 5 <= p->len && memcmp(p->s + p->pos, "false", 5) == 0) {
            p->pos += 5;
            r = json_new_bool(0);
        } else set_err(p, "invalid literal");
    } else if (c == 'n') {
        if (p->pos + 4 <= p->len && memcmp(p->s + p->pos, "null", 4) == 0) {
            p->pos += 4;
            r = json_new_null();
        } else set_err(p, "invalid literal");
    } else if (c == '-' || isdigit((unsigned char)c)) {
        r = parse_number(p);
    } else {
        set_err(p, "unexpected character");
    }
    p->depth--;
    return r;
}

json *json_parse(const char *s, size_t len, char **err) {
    if (err) *err = NULL;
    parser p = { s, len, 0, 0, NULL };
    /* skip UTF-8 BOM */
    if (len >= 3 && (unsigned char)s[0] == 0xEF && (unsigned char)s[1] == 0xBB && (unsigned char)s[2] == 0xBF) p.pos = 3;
    json *v = parse_value(&p);
    if (v) {
        skip_ws(&p);
        if (p.pos != p.len) {
            set_err(&p, "trailing characters after JSON value");
            json_free(v);
            v = NULL;
        }
    }
    if (!v && err) {
        *err = p.err ? p.err : xstrdup("parse error");
    } else {
        free(p.err);
    }
    return v;
}

/* ------------------------------------------------------------ serializer */

static void serialize_string(const char *s, sb *out) {
    json_escape_into(out, s);
}

static void serialize_number(double d, sb *out) {
    if (!isfinite(d)) {
        sb_puts(out, "null");
        return;
    }
    if (d == 0) {
        sb_puts(out, "0");
        return;
    }
    if (d == floor(d) && fabs(d) < 9e15) {
        sb_printf(out, "%lld", (long long)d);
        return;
    }
    sb_printf(out, "%.17g", d);
}

static void serialize_value(const json *j, sb *out, int canonical, int depth, int strip_stream);

typedef struct {
    const char *key;
    const json *val;
} kv;

static int kv_cmp(const void *a, const void *b) {
    return strcmp(((const kv *)a)->key, ((const kv *)b)->key);
}

static void serialize_object(const json *j, sb *out, int canonical, int depth, int strip_stream) {
    size_t n = j->u.obj.len;
    kv *pairs = NULL;
    size_t count = 0;
    if (canonical) pairs = xmalloc((n ? n : 1) * sizeof(kv));
    for (size_t i = 0; i < n; i++) {
        const char *k = j->u.obj.keys[i];
        if (canonical && depth == 0 && strip_stream &&
            (strcmp(k, "stream") == 0 || strcmp(k, "stream_options") == 0)) {
            continue;
        }
        if (canonical) {
            pairs[count].key = k;
            pairs[count].val = j->u.obj.vals[i];
            count++;
        }
    }
    sb_putc(out, '{');
    if (canonical) {
        if (count > 1) qsort(pairs, count, sizeof(kv), kv_cmp);
        for (size_t i = 0; i < count; i++) {
            if (i) sb_putc(out, ',');
            serialize_string(pairs[i].key, out);
            sb_putc(out, ':');
            serialize_value(pairs[i].val, out, canonical, depth + 1, strip_stream);
        }
        free(pairs);
    } else {
        int first = 1;
        for (size_t i = 0; i < n; i++) {
            if (!first) sb_putc(out, ',');
            first = 0;
            serialize_string(j->u.obj.keys[i], out);
            sb_putc(out, ':');
            serialize_value(j->u.obj.vals[i], out, canonical, depth + 1, strip_stream);
        }
    }
    sb_putc(out, '}');
}

static void serialize_value(const json *j, sb *out, int canonical, int depth, int strip_stream) {
    if (!j) {
        sb_puts(out, "null");
        return;
    }
    switch (j->type) {
        case J_NULL: sb_puts(out, "null"); break;
        case J_BOOL: sb_puts(out, j->u.b ? "true" : "false"); break;
        case J_NUM: serialize_number(j->u.num, out); break;
        case J_STR: serialize_string(j->u.str, out); break;
        case J_ARR:
            sb_putc(out, '[');
            for (size_t i = 0; i < j->u.arr.len; i++) {
                if (i) sb_putc(out, ',');
                serialize_value(j->u.arr.items[i], out, canonical, depth + 1, strip_stream);
            }
            sb_putc(out, ']');
            break;
        case J_OBJ: serialize_object(j, out, canonical, depth, strip_stream); break;
    }
}

void json_serialize(const json *j, sb *out) {
    serialize_value(j, out, 0, 0, 0);
}

void json_serialize_canonical(const json *j, sb *out, int strip_stream_keys) {
    serialize_value(j, out, 1, 0, strip_stream_keys);
}
