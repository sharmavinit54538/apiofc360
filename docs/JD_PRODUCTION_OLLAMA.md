# Production JD generation: Ollama connection

JD generation requires a reachable Ollama server with the configured chat model installed. The API and `jd_worker` must both reach the same server. A working Ollama installation on a developer laptop does not make it available to a deployed backend.

Set `OLLAMA_BASE_URL` in the production environment to the address reachable **from the API and JD worker containers**:

- Ollama in the same Docker Compose network: `http://ollama:11434` (start the `ai` profile and pull the model in that container).
- Ollama on the Docker host: `http://host.docker.internal:11434` (the host daemon must accept connections from containers).
- Separate private server: `http://<private-host>:11434`.

Do not use `127.0.0.1` for an Ollama server outside the API container. The provider rewrites local addresses to `host.docker.internal` inside Docker for legacy deployments, but an explicit production URL is easier to verify.

Use the same model name in `OLLAMA_MODEL` as the installed model, for example `llama3.2:3b`. Check from **both** containers:

```sh
docker compose exec api python -c "import os,httpx; u=os.environ['OLLAMA_BASE_URL']; r=httpx.get(u+'/api/tags', timeout=10); print(r.status_code, [m['name'] for m in r.json().get('models', [])])"
docker compose exec jd_worker python -c "import os,httpx; u=os.environ['OLLAMA_BASE_URL']; r=httpx.get(u+'/api/tags', timeout=10); print(r.status_code, [m['name'] for m in r.json().get('models', [])])"
```

If Ollama is the Compose `ai` profile service, start it and install the model before generating a JD:

```sh
docker compose --profile ai up -d ollama
docker compose exec ollama ollama pull llama3.2:3b
```

Then redeploy/restart the API and JD worker with the updated environment. For a failed asynchronous JD, inspect `docker compose logs jd_worker --tail=100`; it now records the underlying exception and returns the specific safe error message in the job status.
