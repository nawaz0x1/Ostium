#ifndef SHA256_H
#define SHA256_H

#include <stddef.h>
#include <stdint.h>

/* Computes SHA-256 of data and writes 64 lowercase hex chars + NUL into out. */
void sha256_hex(const void *data, size_t len, char out[65]);

#endif
