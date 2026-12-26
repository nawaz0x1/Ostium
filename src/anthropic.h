#ifndef ANTHROPIC_H
#define ANTHROPIC_H

#include "server.h"

/* Anthropic Messages API compatibility layer:
 *   POST /v1/messages
 *   POST /v1/messages/count_tokens
 * Accepts Anthropic-format requests (x-api-key or Bearer auth), translates them
 * to OpenAI chat completions for the gateway's own routing/caching/failover
 * pipeline, and translates the response (JSON or SSE) back to Anthropic format.
 */
void handle_anthropic(gateway *g, request *rq, conn *c);

#endif
