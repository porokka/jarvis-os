"""Static checks of downloaded model files, run inside the vet container with --network none.

Usage: inspect_model.py <file> [<file> ...]   ->  JSON report on stdout

Nothing here loads weights into a framework or runs code from the files:
- GGUF: magic and version, every metadata key, the tensor table, and whether the file holds bytes
  beyond its last tensor (a payload appended "behind" the model). The chat template is searched for
  Jinja that reaches into Python objects, then rendered in Jinja's sandbox with sample messages.
- Pickle-based files (.bin .pt .pth .ckpt .pkl): picklescan lists the imports they would run.
- Anything else is reported by type, from its first bytes, not its name.
"""
import json
import os
import re
import sys

ALLOWED_KEYS = re.compile(r'^(general|tokenizer|split|quantize|imatrix|clip|projector|mmproj|adapter|vision|audio)\.'
                          r'|^[a-z0-9_]+\.(context_length|embedding_length|block_count|feed_forward_length|attention\.|rope\.|expert_|'
                          r'vocab_size|ssm\.|shortconv\.|leading_dense_block_count|nextn_predict_layers|full_attention_interval|'
                          r'interleave_moe_layer_step|moe_|expert|n_|swin|use_|pooling_type|logit_scale|attn_|final_logit|'
                          r'residual_scale|embedding_scale|time_mix|wkv|token_shift|decoder_|encoder_|posnet|convnext|layer_norm|'
                          r'mrope|vision|audio|xielu|router|dense_)')
# Jinja reaching Python internals: the usual sandbox-escape building blocks.
TEMPLATE_BAD = [
    (r'__\w+__', 'dunder attribute (__class__, __globals__ ...)'),
    (r'\b(import|subprocess|popen|os\.system|eval|exec|compile|open)\s*\(', 'code execution call'),
    (r'\b(globals|builtins|getattr|setattr|self|cycler|joiner|lipsum|url_for|get_flashed_messages|config|request)\b\s*[.\[(]',
     'object that leads out of the sandbox'),
    (r'\|\s*attr\s*\(', 'attr() filter'),
    (r'https?://', 'URL in the template'),
]
STRING_BAD = [
    (r'https?://[^\s"\']+', 'URL'),
    (r'\b(curl|wget|powershell|bash\s+-c|sh\s+-c|chmod\s|rm\s+-rf|nc\s+-e|Invoke-WebRequest)\b', 'shell command'),
    (r'[A-Za-z0-9+/]{300,}={0,2}', 'long base64-like blob'),
]
PICKLE_EXT = ('.bin', '.pt', '.pth', '.ckpt', '.pkl', '.pickle', '.joblib', '.npy', '.npz')


def kind_of(path):
    with open(path, 'rb') as f:
        head = f.read(8)
    if head[:4] == b'GGUF':
        return 'gguf'
    if head[:2] == b'PK':
        return 'zip'
    if head[:1] == b'\x80' or path.lower().endswith(PICKLE_EXT):
        return 'pickle'
    if head[:2] == b'MZ' or head[:4] == b'\x7fELF':
        return 'executable'
    if len(head) == 8 and int.from_bytes(head, 'little') < 100_000_000 and path.endswith('.safetensors'):
        return 'safetensors'
    return 'other'


def scan_strings(label, text, findings, skip_url=False):
    for rx, what in STRING_BAD:
        if skip_url and what == 'URL':
            continue
        m = re.search(rx, text, re.I)
        if m:
            findings.append({'level': 'warn', 'what': f'{label}: {what}', 'sample': m.group(0)[:120]})


def check_template(tpl, findings):
    for rx, what in TEMPLATE_BAD:
        m = re.search(rx, tpl, re.I)
        if m:
            findings.append({'level': 'fail', 'what': f'chat template: {what}', 'sample': tpl[max(0, m.start() - 40):m.end() + 40]})
    from jinja2 import nodes
    from jinja2.ext import Extension
    from jinja2.sandbox import ImmutableSandboxedEnvironment
    from jinja2.exceptions import SecurityError

    class Generation(Extension):
        """Hugging Face's {% generation %}…{% endgeneration %} (marks the assistant's part): render the body as is."""
        tags = {'generation'}

        def parse(self, parser):
            lineno = next(parser.stream).lineno
            body = parser.parse_statements(('name:endgeneration',), drop_needle=True)
            return nodes.Scope(body, lineno=lineno)

    env = ImmutableSandboxedEnvironment(trim_blocks=True, lstrip_blocks=True, extensions=[Generation, 'jinja2.ext.loopcontrols'])
    env.globals['raise_exception'] = lambda m: (_ for _ in ()).throw(ValueError(m))
    env.globals['strftime_now'] = lambda fmt: '2026-01-01'
    msgs = [{'role': 'system', 'content': 'You are helpful.'}, {'role': 'user', 'content': 'Hello'},
            {'role': 'assistant', 'content': 'Hi.'}, {'role': 'user', 'content': 'Bye'}]
    try:
        out = env.from_string(tpl).render(messages=msgs, add_generation_prompt=True, tools=None, bos_token='', eos_token='')
        return {'renders': True, 'sample_end': out[-160:]}
    except SecurityError as e:
        findings.append({'level': 'fail', 'what': 'chat template: blocked by the Jinja sandbox', 'sample': str(e)[:200]})
    except Exception as e:  # unknown filters etc. are normal for some templates
        findings.append({'level': 'info', 'what': 'chat template did not render in plain Jinja', 'sample': f'{type(e).__name__}: {e}'[:200]})
    return {'renders': False}


def gguf_report(path):
    from gguf import GGUFReader
    findings, out = [], {'kind': 'gguf'}
    r = GGUFReader(path, 'r')
    size = os.path.getsize(path)
    meta, odd = {}, []
    tpl = None
    for name, field in r.fields.items():
        if name.startswith('GGUF.'):
            continue
        try:
            val = field.contents()
        except Exception:
            val = None
        if isinstance(val, list):
            shown = f'[{len(val)} items]'
            if name not in ('tokenizer.ggml.tokens', 'tokenizer.ggml.merges', 'tokenizer.ggml.token_type', 'tokenizer.ggml.scores'):
                for v in val[:2000]:
                    if isinstance(v, str):
                        scan_strings(name, v, findings)
        else:
            shown = val if not isinstance(val, str) or len(val) < 200 else val[:200] + f'… ({len(val)} chars)'
            if isinstance(val, str):
                if name.startswith('tokenizer.chat_template'):
                    tpl = (tpl or '') + val
                else:
                    scan_strings(name, val, findings, skip_url=name.startswith('general.') and ('url' in name or 'repo' in name or 'license' in name or 'source' in name))
        meta[name] = shown
        if not ALLOWED_KEYS.search(name):
            odd.append(name)
    out['version'] = int(r.fields['GGUF.version'].contents()) if 'GGUF.version' in r.fields else None
    out['metadata_keys'] = len(meta)
    out['architecture'] = meta.get('general.architecture')
    out['name'] = meta.get('general.name')
    out['tensors'] = len(r.tensors)
    arch = str(meta.get('general.architecture') or '')
    own = [k for k in odd if arch and k.startswith(arch + '.')]   # the model's own architecture keys: expected
    odd = [k for k in odd if k not in own]
    if own:
        out['architecture_keys'] = own
    if odd:
        findings.append({'level': 'warn', 'what': f'{len(odd)} unusual metadata keys', 'sample': ', '.join(odd[:20])})
    # Everything after the last tensor's data is not part of the model.
    align = int(r.fields['general.alignment'].contents()) if 'general.alignment' in r.fields else 32
    end = max((t.data_offset + int(t.n_bytes)) for t in r.tensors) if len(r.tensors) else r.data_offset
    trailing = size - end
    out['file_bytes'], out['model_end'], out['trailing_bytes'] = size, end, trailing
    if trailing > align:
        findings.append({'level': 'fail', 'what': f'{trailing} bytes after the last tensor (data appended behind the model)', 'sample': ''})
    if tpl:
        out['chat_template_chars'] = len(tpl)
        out['chat_template'] = check_template(tpl, findings)
    else:
        out['chat_template'] = None
    out['meta'] = {k: v for k, v in meta.items() if not k.startswith('tokenizer.ggml.')}
    out['findings'] = findings
    return out


def pickle_report(path):
    import subprocess
    res = subprocess.run([sys.executable, '-m', 'picklescan', '-p', path], capture_output=True, text=True)
    text = (res.stdout + res.stderr)[-3000:]
    bad = 'dangerous' in text.lower() or res.returncode == 1
    return {'kind': 'pickle', 'picklescan': text,
            'findings': [{'level': 'fail' if bad else 'warn', 'what': 'pickle file: runs code when loaded' + (' (dangerous imports found)' if bad else ''), 'sample': ''}]}


def main():
    report = {}
    for p in sys.argv[1:]:
        k = kind_of(p)
        try:
            if k == 'gguf':
                report[p] = gguf_report(p)
            elif k in ('pickle', 'zip'):
                report[p] = pickle_report(p)
            elif k == 'safetensors':
                report[p] = {'kind': k, 'findings': []}
            else:
                report[p] = {'kind': k, 'findings': [{'level': 'fail' if k == 'executable' else 'warn', 'what': f'{k} file in a model download', 'sample': ''}]}
        except Exception as e:
            report[p] = {'kind': k, 'findings': [{'level': 'fail', 'what': 'could not be inspected', 'sample': f'{type(e).__name__}: {e}'[:300]}]}
    json.dump(report, sys.stdout, indent=1, default=str)


if __name__ == '__main__':
    main()
