# SYTYCC Judge

A standalone Python service for compiling and running Python, C++20, and Node.js in disposable Linux containers. It uses the local Docker engine and requires neither Django nor a database.

**Status: development prototype.** The service starts a Docker container for every case. A 100-case Python fixture took about 110 seconds on the development machine, which exceeds the current 60-second submission budget. Keep this service private and use it for development and evaluation while the execution design is revisited.

Set `JUDGE_TOKEN` in a local `.env` to a random secret of at least 32 printable characters without spaces. From this directory, run `docker compose up --build` with Docker running Linux containers. The service pulls missing runtime images at startup and refuses to start if its configured Docker runtime is unavailable. Standalone Compose binds port 8080 to localhost.

```bash
set -a
. ./.env
set +a
curl -H "Authorization: Bearer $JUDGE_TOKEN" http://localhost:8080/health
curl -H "Authorization: Bearer $JUDGE_TOKEN" -H 'Content-Type: application/json' \
  -d '{"language":"python","source":"print(input())","inputs":["Hello"]}' \
  http://localhost:8080/v1/execute
```

`POST /v1/execute` accepts `language` (`python`, `cpp`, or `javascript`), `source` (up to 16,000 characters), and an ordered list of 1–100 string `inputs`. The request body may be up to 4 MiB. Each input runs in its own container. A C++ source is compiled once per request.

The response is a JSON object with a `results` array ordered by input. Each entry has `status`, `stdout`, and `stderr`. Status values are `completed`, `compilation_error`, `runtime_error`, `time_limit`, `output_limit`, and `judge_error`. Compilation failure returns one result. Execution ends after the first failed run. Expected outputs and final acceptance decisions belong to the calling application.

To check each output before requesting the next run, send the same payload to `POST /v1/batches`. Success returns HTTP 201 with an `id`. Preparation failure returns HTTP 200 with a `result` and no batch ID. Call `POST /v1/batches/{id}/next` once per case and inspect its `result`. Call `DELETE /v1/batches/{id}` to stop early. The batch is released automatically after its last case or an execution failure. An abandoned batch becomes reclaimable after its deadline and a short grace period.

Run the judge tests with `python -m unittest` from this directory. Those tests simulate the container boundary.

### Scaling and isolation

- Set `JUDGE_SLOTS` according to available CPU and memory. Each slot runs one submission batch. Additional requests get HTTP 503 when all slots are reserved. The HTTP server also limits simultaneous connections.
- Give callers a stable origin per judge instance. A batch ID belongs to the instance that created it. A load balancer needs batch affinity if it puts multiple instances behind one origin.
- Run the service on a private execution host. Terminate TLS and enforce request deadlines and rate limits at a reverse proxy for remote callers. Keep the Docker socket and bearer token out of submitted programs. The standalone HTTP server is intended for trusted internal callers.
- The default `runc` configuration is for local development. To evaluate an additional isolation boundary on a supported Linux host, install [gVisor](https://gvisor.dev/docs/user_guide/quick_start/docker/) and set `JUDGE_CONTAINER_RUNTIME=runsc`. The service will refuse to start if the runtime is missing. Validate candidate runtimes with all supported languages and an isolation review before exposing the judge to public submissions.

### Benchmark

The benchmark runs a fixed source program and reports median and p95 wall time per case, including setup and cleanup. Use `docker compose exec judge python benchmark.py docker` with the standalone service running. On a dedicated Linux machine with [Isolate](https://github.com/ioi/isolate) and cgroups v2 configured, use `python3 benchmark.py isolate --box-id N`, replacing `N` with a box reserved exclusively for the benchmark. The service currently uses Docker for all submissions. The Isolate path is for evaluating the sandbox and is separate from the service.
