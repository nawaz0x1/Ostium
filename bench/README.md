# Benchmarks

These are back-of-the-envelope loopback numbers measured on a 12-vCPU / 11.7 GB RAM machine (WSL2), Linux kernel 6.x, using a temporary gateway instance (`-p 18081 -d /tmp/gwbench`) so no real data or providers were touched. They are meant to show orders of magnitude, not to serve as a rigorous benchmark suite.

## Reproduce

```bash
make bench-tools                # builds bench/loadgen
python3 bench/mock_upstream.py 18111 0  &   # instant mock upstream
python3 bench/mock_upstream.py 18112 50 &   # 50 ms mock upstream

# 1. start a scratch gateway and note its admin token + default API key
./ostium -p 18081 -d /tmp/gwbench &

# 2. cache-hit path: make one real request through any provider, then hammer the identical body
#    (the second identical request is served from cache without touching upstream)
bench/loadgen 18081 64 20000 "$GW_KEY" body.json 0 127.0.0.1

# 3. uncached path: add a mock provider (base_url http://127.0.0.1:18111/v1, models ["mock/*"])
#    and send requests with X-No-Cache (NO_CACHE=1)
bench/loadgen 18081 64 15000 "$GW_KEY" mock_body.json 1 127.0.0.1
```

`body.json` is a small chat-completions request whose response is cached; `mock_body.json` targets the mock provider's model (`mock/bench`). Gateway CPU seconds were read from `/proc/<pid>/stat` (`utime+stime`) around each run.

## Results

| Workload | Throughput | Latency | Gateway cost |
|---|---|---|---|
| Cache **HIT**, 64 clients, tiny cached body | **19,830 req/s** | p50 2.9 ms, p99 7.1 ms | 2.9 cores, 16.7 MB RSS |
| Cache **HIT**, 4 load generators × 96 clients (160k requests) | **29,952 req/s**, 0 failures | p50 12.4 ms, p99 18 ms | 4.0 cores |
| Uncached proxy → instant mock upstream, 64 concurrent | 4,762 req/s | p50 12.4 ms | 3.1 cores, 66 threads, 23.8 MB RSS |
| Uncached proxy → 50 ms mock upstream, 200 concurrent | 1,680 req/s | avg 114 ms | 2.1 cores, 202 threads, 50 MB RSS |
| Uncached proxy → 50 ms mock upstream, 600 concurrent | 2,558 req/s | avg 220 ms | 3.0 cores, 602 threads, 107 MB RSS |

Notes:

- The cache-hit runs were **client-limited**: the load generator saturated before the gateway did, so >30k req/s is likely with more client capacity.
- The uncached runs were **mock-limited**: the single-core Python mock tops out at ~8.6k req/s instantly and ~2.5k req/s with a 50 ms sleep when hit directly, and sharing the 12 cores with the gateway and generator lowers that further. The gateway itself was not the bottleneck.
- Memory per in-flight short request is ~150 KB (thread stack pages + socket buffers + request/response copies), measured as (107 MB − 17 MB) / 600.
- Real uncached provider calls are dominated by provider latency and rate limits, not gateway overhead. Expect ~0.5 ms of gateway CPU per uncached request (thread creation, fresh libcurl handle, TLS handshake) versus ~0.13 ms per cache hit.
- Streaming responses are proxied chunk-by-chunk and hold one thread for the lifetime of the stream; they are never cached.
