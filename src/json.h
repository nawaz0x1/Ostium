#ifndef JSON_H
#define JSON_H

#include <stddef.h>
#include "util.h"

typedef enum { J_NULL, J_BOOL, J_NUM, J_STR, J_ARR, J_OBJ } jtype;

typedef struct json json;
struct json {
    jtype type;
    union {
        int b;
        double num;
        char *str;
        struct { json **items; size_t len, cap; } arr;
        struct { char **keys; json **vals; size_t len, cap; } obj;
    } u;
};

json *json_parse(const char *s, size_t len, char **err);
void json_free(json *j);

json *json_new_null(void);
json *json_new_bool(int b);
json *json_new_num(double n);
json *json_new_str(const char *s);
json *json_new_arr(void);
json *json_new_obj(void);

json *json_obj_get(const json *j, const char *key);
const char *json_get_str(const json *j, const char *key);
double json_get_num(const json *j, const char *key, double def);
int json_get_bool(const json *j, const char *key, int def);
long long json_get_ll(const json *j, const char *key, long long def);

void json_obj_set(json *j, const char *key, json *val); /* takes ownership of val */
void json_arr_push(json *j, json *val);                /* takes ownership of val */

void json_serialize(const json *j, sb *out);
void json_serialize_canonical(const json *j, sb *out, int strip_stream_keys);

#endif
