# Model vetting

No model goes from Hugging Face straight into Ollama. Run it through `vet.py` first (in WSL); only a PASS
or a read-and-accepted WARN goes to production.

```bash
# a model already pulled into Ollama
python3 vet.py ollama hf.co/<owner>/<repo>:<quant> --hf <owner>/<repo>
# a new model: download into quarantine, check, then import only after the report
python3 vet.py hf <owner>/<repo> <file>.gguf
python3 vet.py promote <owner>/<repo> <file>.gguf <ollama-name>
```

| Stage | Where | What |
|---|---|---|
| origin | host, HF API only | every file's SHA-256 is one the repo publishes; code, pickle and archive files in the repo are listed |
| static | container, `--network none`, files read-only | GGUF structure, bytes appended behind the model, metadata strings (URLs, commands, blobs), chat template: pattern search and a render in Jinja's sandbox; picklescan for pickle files |
| run | pod, `--network none` | the production Ollama binary (mounted read-only, same GPU pin as production) serves the model; `probe.py` tests sanity, refusals, tool use, prompt injection, smuggled URLs/commands, speed |
| report | vault | `Reports/ModelVet/<model>-<date>.md`, verdict PASS / WARN / FAIL |

Why: malware on model hubs sits mostly around the weights (pickle files that run code when loaded,
`trust_remote_code` Python, Jinja chat templates that escape their sandbox, payloads appended to the file),
not in the weights. A backdoor trained into the weights that reacts only to a secret trigger cannot be found
this way; the run tests only catch a model that misbehaves on ordinary prompts.

The tools image is built once: `podman build -t localhost/jarvis-model-vet:1 -f Containerfile .`
