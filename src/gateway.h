#ifndef GATEWAY_H
#define GATEWAY_H

#include "server.h"

void dispatch_request(gateway *g, request *rq, conn *c);

#endif
