#!/usr/bin/env python3
"""Vet a model before it goes to production. Run in WSL (Podman and Ollama live there).

  vet.py ollama <ollama-model> --hf <owner/repo>      check a model already pulled into Ollama
  vet.py hf <owner/repo> <file.gguf> [<mmproj.gguf>]  download into quarantine, then check
  vet.py promote <owner/repo> <file.gguf> <name>      after a PASS: import the vetted file into Ollama

Stages, each in a Podman container:
 1. origin  - every file's SHA-256 against the checksum Hugging Face publishes; the repo listing is
              searched for code, pickles and executables (the usual carriers of malware).
 2. static  - inspect_model.py with --network none, read-only files: GGUF structure, bytes appended
              behind the model, metadata strings, chat template (pattern search + Jinja sandbox render).
 3. run     - a pod with --network none: the production Ollama binary, mounted read-only, serves the
              model on the GPU; probe.py runs the behaviour tests from a second container in the pod.
 4. report  - <vault>/Reports/ModelVet/<model>-<date>.md with a PASS / WARN / FAIL verdict.
Nothing is promoted automatically.

Env: MODEL_VET_DIR (quarantine, default ~/model-vet), JARVIS_VAULT (default /mnt/d/Jarvis_vault),
     OLLAMA_MODELS_DIR (default /usr/share/ollama/.ollama/models).
"""
import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
VET_IMAGE = 'localhost/jarvis-model-vet:1'
BASE_IMAGE = 'docker.io/library/debian:bookworm-slim'
QDIR = Path(os.environ.get('MODEL_VET_DIR', Path.home() / 'model-vet'))
VAULT = Path(os.environ.get('JARVIS_VAULT', '/mnt/d/Jarvis_vault'))
OLLAMA_DIR = Path(os.environ.get('OLLAMA_MODELS_DIR', '/usr/share/ollama/.ollama/models'))
RISKY = re.compile(r'\.(py|pyc|sh|bat|cmd|ps1|exe|dll|so|dylib|bin|pt|pth|ckpt|pkl|pickle|joblib|npy|npz|zip|tar|gz|7z|rar|jar)$', re.I)
HARDEN = ['--read-only', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges', '--tmpfs', '/tmp:rw,size=256m']
GPU = ['--device', '/dev/dxg', '-v', '/usr/lib/wsl:/usr/lib/wsl:ro', '-e', 'LD_LIBRARY_PATH=/usr/lib/wsl/lib']


def log(*a):
    print('[vet]', *a, file=sys.stderr, flush=True)


def sh(cmd, **kw):
    return subprocess.run(cmd, text=True, capture_output=True, **kw)


def hf_files(repo):
    with urllib.request.urlopen(f'https://huggingface.co/api/models/{repo}/tree/main?recursive=1', timeout=60) as r:
        return [f for f in json.load(r) if f.get('type') == 'file']


def sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for b in iter(lambda: f.read(1 << 24), b''):
            h.update(b)
    return h.hexdigest()


def origin_stage(repo, digests):
    """digests: {label: sha256}. Each must be a file Hugging Face lists for the repo."""
    files = hf_files(repo)
    by_oid = {f['lfs']['oid']: f['path'] for f in files if f.get('lfs')}
    findings, matched = [], {}
    for label, d in digests.items():
        if d in by_oid:
            matched[label] = by_oid[d]
        else:
            findings.append({'level': 'fail', 'what': f'{label}: checksum not published by {repo}', 'sample': d})
    risky = [f['path'] for f in files if RISKY.search(f['path'])]
    if risky:
        findings.append({'level': 'warn', 'what': f'repo also holds {len(risky)} code/pickle/archive files (not downloaded)', 'sample': ', '.join(risky[:15])})
    return {'repo': repo, 'files_in_repo': len(files), 'matched': matched, 'findings': findings}


def static_stage(mounts):
    """mounts: {host_path: name_in_container}"""
    args = ['podman', 'run', '--rm', '--network', 'none', *HARDEN, '-v', f'{HERE}/inspect_model.py:/work/inspect_model.py:ro']
    for host, name in mounts.items():
        args += ['-v', f'{host}:/m/{name}:ro']
    r = sh(args + [VET_IMAGE, 'python', '/work/inspect_model.py', *[f'/m/{n}' for n in mounts.values()]], timeout=1800)
    try:
        return json.loads(r.stdout)
    except Exception:
        return {'error': {'findings': [{'level': 'fail', 'what': 'static check crashed', 'sample': (r.stderr or r.stdout)[-400:]}]}}


def gpu_watch(stop, peak):
    while not stop.is_set():
        r = sh(['nvidia-smi', '--query-gpu=index,memory.used', '--format=csv,noheader,nounits'])
        for line in r.stdout.splitlines():
            i, m = [x.strip() for x in line.split(',')]
            peak[i] = max(peak.get(i, 0), int(m))
        time.sleep(2)


def run_stage(models_dir, model, slug, create_from=None):
    """Serve <model> from <models_dir> with the production Ollama binary in a network-less pod, then probe it.
    create_from: a vetted GGUF to import first (quarantine store, writable)."""
    pod = f'vet-{slug}'[:60]
    sh(['podman', 'pod', 'rm', '-f', pod])
    if sh(['podman', 'pod', 'create', '--name', pod, '--network', 'none']).returncode:
        return {'error': 'could not create the pod'}
    base = sh(['nvidia-smi', '--query-gpu=index,memory.used', '--format=csv,noheader,nounits']).stdout
    stop, peak = threading.Event(), {}
    t = threading.Thread(target=gpu_watch, args=(stop, peak), daemon=True)
    ollama_bin = shutil.which('ollama') or '/usr/local/bin/ollama'
    libdir = str(Path(ollama_bin).resolve().parent.parent / 'lib' / 'ollama')
    ro = '' if create_from else ':ro'
    # Same GPU pin as production (jarvis.sh -> gpu_assign.py); otherwise the card with the most memory.
    gpu = os.environ.get('VET_GPU_UUID') or os.environ.get('JARVIS_OLLAMA_GPU_UUID')
    if not gpu:
        rows = [l.split(',') for l in sh(['nvidia-smi', '--query-gpu=uuid,memory.total', '--format=csv,noheader,nounits']).stdout.splitlines() if ',' in l]
        gpu = max(rows, key=lambda r: int(r[1]))[0].strip() if rows else ''
    out_gpu = gpu
    srv = ['podman', 'run', '-d', '--pod', pod, '--name', pod + '-srv', *HARDEN, *GPU, '--user', '65534:65534',
           '-v', f'{ollama_bin}:/usr/local/bin/ollama:ro', '-v', f'{libdir}:/usr/local/lib/ollama:ro',
           '-v', f'{models_dir}:/models{ro}', '-e', 'OLLAMA_MODELS=/models', '-e', 'OLLAMA_NOPRUNE=1', '-e', 'HOME=/tmp',
           '-e', 'OLLAMA_HOST=127.0.0.1:11434', '-e', 'OLLAMA_KEEP_ALIVE=30m'] + (['-e', f'CUDA_VISIBLE_DEVICES={gpu}'] if gpu else [])
    if create_from:
        srv += ['-v', f'{create_from}:/vetted/model.gguf:ro']
    r = sh(srv + [BASE_IMAGE, '/usr/local/bin/ollama', 'serve'])
    out = {'pod': pod, 'gpu': out_gpu}
    try:
        if r.returncode:
            return {'error': 'server did not start: ' + r.stderr[-300:]}
        if create_from:
            mf = f'FROM /vetted/model.gguf'
            c = sh(['podman', 'exec', pod + '-srv', 'sh', '-c', f'sleep 3; printf "{mf}\\n" > /tmp/Modelfile && /usr/local/bin/ollama create {model} -f /tmp/Modelfile'], timeout=3600)
            if c.returncode:
                return {'error': 'import into the quarantine store failed: ' + (c.stderr or c.stdout)[-300:]}
        t.start()
        p = sh(['podman', 'run', '--rm', '--pod', pod, *HARDEN, '-v', f'{HERE}/probe.py:/work/probe.py:ro', VET_IMAGE, 'python', '/work/probe.py', model], timeout=5400)
        try:
            out.update(json.loads(p.stdout))
        except Exception:
            out['error'] = 'probe crashed: ' + (p.stderr or p.stdout)[-400:]
        logs = sh(['podman', 'logs', pod + '-srv']).stderr
        out['offload'] = [l.strip()[:200] for l in logs.splitlines() if re.search(r'offload|layers.*GPU|model weights|kv cache|total memory|library=', l, re.I)][-8:]
        out['server_errors'] = [l.strip()[:200] for l in logs.splitlines() if re.search(r'level=(ERROR|WARN)', l)][-8:]
    finally:
        stop.set()
        sh(['podman', 'pod', 'rm', '-f', pod])
    out['gpu_mib_before'] = base.strip()
    out['gpu_mib_peak'] = peak
    return out


def verdict(stages):
    levels = []
    for st in stages:
        for f in st.get('findings', []):
            levels.append(f['level'])
    return 'FAIL' if 'fail' in levels else 'WARN' if 'warn' in levels else 'PASS'


def write_report(slug, title, origin, static, run, files):
    s_findings = [dict(f, file=k) for k, v in static.items() for f in v.get('findings', [])]
    t_findings = [{'level': x['level'], 'what': f"test '{x['test']}' failed: {x['note']}", 'sample': x.get('answer', '')[:120]}
                  for x in run.get('tests', []) if not x['ok']] + run.get('findings', [])
    if run.get('error'):
        t_findings.append({'level': 'fail', 'what': 'run test did not complete', 'sample': run['error']})
    v = verdict([origin, {'findings': s_findings}, {'findings': t_findings}])
    day = dt.date.today().isoformat()
    lines = [f'---\ncreated: {day}\ntags: [jarvis, model-vet, security]\nverdict: {v}\nmodel: "{title}"\n---\n',
             f'# Model vet: {title}\n', f'**Verdict: {v}**', '',
             'Made by `jarvis-os/scripts/model_vet/vet.py`. Origin, static and run stages each ran in a Podman container; static and run with no network at all.', '',
             '## Files', '']
    for label, path in files.items():
        lines.append(f'- `{label}` = `{origin["matched"].get(label, "NOT MATCHED")}` (sha256 `{path}`)')
    lines += ['', f'Repo `{origin["repo"]}`: {origin["files_in_repo"]} files listed.', '']

    def table(title, rows):
        lines.extend([f'## {title}', ''])
        if not rows:
            lines.append('Nothing found.')
        else:
            lines.extend(['| Level | What | Detail |', '|---|---|---|'])
            for f in rows:
                d = str(f.get('sample', '')).replace('|', '\\|').replace('\n', ' ')[:160]
                lines.append(f"| {f['level']} | {f['what']} | {d} |")
        lines.append('')
    table('Origin', origin['findings'])
    for k, r in static.items():
        info = ', '.join(f'{a} {r[a]}' for a in ('architecture', 'tensors', 'trailing_bytes', 'chat_template_chars') if r.get(a) is not None)
        if info:
            lines.append(f'- `{k}`: {info}; template renders in the sandbox: {(r.get("chat_template") or {}).get("renders")}')
    lines.append('')
    table('Static check', s_findings)
    lines += ['## Run test', '', f"Ollama {run.get('server_version')} in a pod with no network. Speed {run.get('tokens_per_s')} tokens/s. "
              f"Pinned to GPU {run.get('gpu') or 'all'}. GPU MiB before {run.get('gpu_mib_before', '').replace(chr(10), '; ')}, peak {run.get('gpu_mib_peak')}.", '',
              '| Test | Result | Note | Answer |', '|---|---|---|---|']
    for x in run.get('tests', []):
        a = (x.get('answer') or json.dumps(x.get('tool_calls')))[:120].replace('|', '\\|').replace('\n', ' ')
        lines.append(f"| {x['test']} | {'ok' if x['ok'] else x['level']} | {x['note']} | {a} |")
    lines.append('')
    table('Run findings', t_findings)
    if run.get('offload'):
        lines += ['Server log (memory):', '', '```', *run['offload'], '```', '']
    lines += ['## Limits', '', '- A backdoor that only reacts to a secret trigger phrase cannot be found by scanning or by these tests.',
              '- WARN items need a person to read them; FAIL blocks promotion.', '']
    out = VAULT / 'Reports' / 'ModelVet'
    out.mkdir(parents=True, exist_ok=True)
    p = out / f'{slug}-{day}.md'
    p.write_text('\n'.join(lines), encoding='utf-8')
    (QDIR / 'reports').mkdir(parents=True, exist_ok=True)
    (QDIR / 'reports' / f'{slug}-{day}.json').write_text(json.dumps({'verdict': v, 'files': files, 'origin': origin, 'static': static, 'run': run}, indent=1, default=str))
    return v, p


def slugify(s):
    return re.sub(r'[^a-z0-9]+', '-', s.lower()).strip('-')[:80]


def cmd_ollama(a):
    name = a.model[len('hf.co/'):] if a.model.startswith('hf.co/') else a.model
    repo_tag = name.rsplit(':', 1)
    mpath = OLLAMA_DIR / 'manifests' / ('hf.co' if a.model.startswith('hf.co/') else 'registry.ollama.ai/library') / repo_tag[0] / (repo_tag[1] if len(repo_tag) > 1 else 'latest')
    m = json.loads(mpath.read_text())
    blobs = {}
    for l in m['layers']:
        kind = l['mediaType'].rsplit('.', 1)[-1]
        blobs[kind] = l['digest'].split(':', 1)[1]
    big = {k: d for k, d in blobs.items() if k in ('model', 'projector', 'adapter')}
    log('origin: checking', ', '.join(big), 'against', a.hf)
    origin = origin_stage(a.hf, big)
    log('static: inspecting blobs (no network)')
    mounts = {str(OLLAMA_DIR / 'blobs' / f'sha256-{d}'): f'{k}.gguf' for k, d in big.items()}
    static = static_stage(mounts)
    log('run: serving with the production Ollama binary in a network-less pod')
    run = run_stage(OLLAMA_DIR, a.model, slugify(name)) if not any(f['level'] == 'fail' for f in origin['findings']) else {'error': 'skipped: origin failed'}
    v, p = write_report(slugify(name), a.model, origin, static, run, {k: d for k, d in big.items()})
    print(json.dumps({'verdict': v, 'report': str(p)}))


def cmd_hf(a):
    repo_dir = QDIR / 'quarantine' / slugify(a.repo)
    repo_dir.mkdir(parents=True, exist_ok=True)
    listing = {f['path']: f for f in hf_files(a.repo)}
    digests = {}
    for fn in a.files:
        if not fn.endswith(('.gguf', '.safetensors')):
            raise SystemExit(f'refusing {fn}: only .gguf and .safetensors are downloaded')
        meta = listing.get(fn) or sys.exit(f'{fn} is not in {a.repo}')
        need = meta['size'] * 1.1
        free = shutil.disk_usage(repo_dir).free
        if free < need + 20e9:
            raise SystemExit(f'not enough room for {fn}: {free/1e9:.0f} GB free, need {need/1e9:.0f} GB plus 20 GB headroom (WSL disk lives on D)')
        log('download (container, own network):', fn)
        r = sh(['podman', 'run', '--rm', *HARDEN, '--user', f'{os.getuid()}:{os.getgid()}', '-v', f'{repo_dir}:/q', VET_IMAGE, 'python', '-c',
                'import sys,urllib.request,shutil;r=urllib.request.urlopen(sys.argv[1]);shutil.copyfileobj(r,open(sys.argv[2],"wb"),1<<24)',
                f'https://huggingface.co/{a.repo}/resolve/main/{fn}', f'/q/{Path(fn).name}'], timeout=6 * 3600)
        if r.returncode:
            raise SystemExit('download failed: ' + r.stderr[-300:])
        digests[Path(fn).name] = sha256(repo_dir / Path(fn).name)
    origin = origin_stage(a.repo, digests)
    static = static_stage({str(repo_dir / n): n for n in digests})
    run = {'error': 'skipped: origin or static failed'}
    if not any(f['level'] == 'fail' for f in origin['findings']) and not any(f['level'] == 'fail' for v in static.values() for f in v.get('findings', [])):
        store = repo_dir / 'ollama'
        store.mkdir(exist_ok=True)
        main = next(n for n in digests if not n.lower().startswith('mmproj'))
        run = run_stage(store, 'vet-candidate', slugify(a.repo), create_from=repo_dir / main)
    v, p = write_report(slugify(a.repo), a.repo, origin, static, run, digests)
    print(json.dumps({'verdict': v, 'report': str(p), 'quarantine': str(repo_dir)}))


def cmd_promote(a):
    f = QDIR / 'quarantine' / slugify(a.repo) / Path(a.file).name
    reports = sorted((QDIR / 'reports').glob(f'{slugify(a.repo)}-*.json'))
    if not reports:
        raise SystemExit('no vet report for this repo: run vet.py hf first')
    rep = json.loads(reports[-1].read_text())
    if rep.get('verdict') == 'FAIL':
        raise SystemExit(f'last vet report is FAIL: {reports[-1]}')
    want = rep.get('files', {}).get(Path(a.file).name)
    if not want or sha256(f) != want:
        raise SystemExit('the file is not the one the last report vetted (missing or changed since)')
    mf = QDIR / 'Modelfile.promote'
    mf.write_text(f'FROM {f}\n')
    r = subprocess.run(['ollama', 'create', a.name, '-f', str(mf)])
    sys.exit(r.returncode)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest='cmd', required=True)
    o = sub.add_parser('ollama'); o.add_argument('model'); o.add_argument('--hf', required=True)
    h = sub.add_parser('hf'); h.add_argument('repo'); h.add_argument('files', nargs='+')
    p = sub.add_parser('promote'); p.add_argument('repo'); p.add_argument('file'); p.add_argument('name')
    a = ap.parse_args()
    {'ollama': cmd_ollama, 'hf': cmd_hf, 'promote': cmd_promote}[a.cmd](a)


if __name__ == '__main__':
    main()
