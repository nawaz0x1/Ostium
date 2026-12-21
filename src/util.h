#ifndef UTIL_H
#define UTIL_H

#include <stddef.h>
#include <stdint.h>

/* ---- growable string buffer ---- */
typedef struct {
    char *data;
    size_t len;
    size_t cap;
} sb;

void sb_init(sb *b);
void sb_free(sb *b);
void sb_clear(sb *b);
void sb_reserve(sb *b, size_t extra);
void sb_append(sb *b, const void *data, size_t len);
void sb_puts(sb *b, const char *s);
void sb_putc(sb *b, char c);
void sb_printf(sb *b, const char *fmt, ...) __attribute__((format(printf, 2, 3)));
char *sb_detach(sb *b, size_t *len);
char *sb_cstr(sb *b);

/* ---- memory ---- */
void *xmalloc(size_t n);
void *xcalloc(size_t n, size_t sz);
void *xrealloc(void *p, size_t n);
char *xstrdup(const char *s);
char *xstrndup(const char *s, size_t n);
char *xasprintf(const char *fmt, ...) __attribute__((format(printf, 1, 2)));

/* ---- time / random ---- */
uint64_t now_sec(void);
uint64_t now_ms(void);
uint64_t mono_ms(void);
void rand_bytes(void *buf, size_t n);
uint64_t rng_next(void);
void hex_encode(const uint8_t *in, size_t n, char *out);

/* ---- strings ---- */
char *str_trim(char *s);
int str_ieq(const char *a, const char *b);
int str_istarts(const char *s, const char *prefix);
void str_tolower(char *s);
char *url_decode(const char *s, size_t n);
void json_escape_into(sb *b, const char *s);
uint64_t fnv1a(const char *s, size_t n);

#endif
