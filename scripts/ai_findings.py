#!/usr/bin/env python3
'''AI agent checks for the gate (scripts/scan-ai.sh). Python standard library only: it runs
inside the pinned Python image with no network and no third-party packages.

  plan   --src DIR --out plan.json
         Find agent cards (YAML files whose top-level `kind:` is AgentCard). No cards: the
         checks do not apply. Each card must sit at <factory root>/agents/<id>/card.yaml.
  modelscan --src DIR --scanner modelscan.py --out models.json
         Admit every model-like file (by name or by content) with the PINNED factory's
         scanner (allowlist: safetensors, JSON configs, tokenizers; pickle, PyTorch zip,
         HDF5, numpy, GGUF ... refused). Nothing is ever unpickled or loaded.
  report --plan plan.json --out-dir DIR --factory-repo R --factory-commit C [--models models.json]
         Turn the factory command outputs written by scan-ai.sh into reports/ai.json.
  dojo   --ai ai.json --out ai-dojo.json
         DefectDojo "Generic Findings Import" document for the tracker (never the gate).

Severity (policy/gate.env decides what blocks):
  HIGH    the agent cannot be checked, or is unsafe to load: invalid card (other than
          approvals), unregistered agent, missing or broken eval/red-team suite, a red-team
          case that errors, a card outside the factory layout, a model file the pinned
          scanner refuses, a model that does not pack, verify or produce a valid AIBOM.
  MEDIUM  behaviour failures against the agent's scripted (fake) model: tracked, not
          release evidence. The real evaluation and red team run inside the boundary.
  LOW     missing human approvals on cards: people decide those, never the gate.
'''
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

CARD_KIND = re.compile(r'^kind:\s*["\']?AgentCard["\']?\s*(#.*)?$', re.MULTILINE)
TEST_PARTS = {'tests', 'test', 'fixtures', 'testdata'}
SKIP_DIRS = {'.git', 'node_modules', '.venv', 'venv', '__pycache__'}
MAX_DETAIL = 600
SCRIPTED_NOTE = ('Scripted (fake) model run: this tracks the agent\'s harness and suites; it is not release '
                 'evidence. The real red team runs inside the boundary before release.')


def _walk(src: Path):
    for dirpath, dirnames, filenames in os.walk(src):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in sorted(filenames):
            yield Path(dirpath) / name


def _finding(rule: str, severity: str, title: str, location: str, detail: str, anchor: str = '') -> dict[str, str]:
    return {'rule': rule, 'severity': severity, 'title': title, 'location': location,
            'detail': detail[:MAX_DETAIL], 'anchor': anchor or location}


def plan(src: Path) -> dict[str, Any]:
    cards: list[str] = []
    test_cards: list[str] = []
    for p in _walk(src):
        if p.suffix not in ('.yaml', '.yml'):
            continue
        try:
            text = p.read_text(encoding='utf-8', errors='replace')
        except OSError:
            continue
        if CARD_KIND.search(text):
            rel = p.relative_to(src).as_posix()
            (test_cards if TEST_PARTS & set(Path(rel).parts[:-1]) else cards).append(rel)
    findings: list[dict[str, str]] = []
    roots: dict[str, list[str]] = {}
    for rel in cards:
        parts = Path(rel).parts
        if len(parts) >= 3 and parts[-3] == 'agents' and parts[-1] == 'card.yaml':
            root = Path(*parts[:-3]).as_posix() if len(parts) > 3 else '.'
            roots.setdefault(root, []).append(parts[-2])
        else:
            findings.append(_finding('ai-card-layout', 'HIGH', 'Agent card outside the factory layout', rel,
                                     'Agent cards must live at <factory root>/agents/<id>/card.yaml so the '
                                     'gate can check them. A card it cannot check blocks.'))
    return {'applies': bool(cards), 'cards': cards, 'testCards': test_cards,
            'roots': [{'root': r, 'agents': sorted(a)} for r, a in sorted(roots.items())],
            'findings': findings}


def _load_scanner(path: Path) -> Any:
    spec = importlib.util.spec_from_file_location('pinned_modelscan', path)
    if spec is None or spec.loader is None:
        raise ImportError(f'cannot load {path}')
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod          # dataclasses need the module registered
    spec.loader.exec_module(mod)
    for name in ('is_model_like', 'admit'):
        if not callable(getattr(mod, name, None)):
            raise ImportError(f'{path} has no {name}()')
    return mod


def modelscan(src: Path, scanner: Path) -> dict[str, Any]:
    '''Every regular file the pinned scanner calls model-like, with its admission result.'''
    ms = _load_scanner(scanner)
    files: list[dict[str, Any]] = []
    for p in _walk(src):
        if p.is_symlink() or not p.is_file():
            continue                      # a clone holds files and symlinks; a link's target is walked itself
        if ms.is_model_like(p):
            res = ms.admit(p)
            files.append({'path': p.relative_to(src).as_posix(), 'kind': str(res.kind),
                          'problems': [str(x) for x in res.problems]})
    return {'scanned': True, 'files': files}


def model_scan_findings(doc: dict[str, Any] | None) -> list[dict[str, str]]:
    if not doc or doc.get('scanned') is not True or not isinstance(doc.get('files'), list):
        return [_finding('ai-modelscan-error', 'HIGH', 'Model file scan did not complete', '.',
                         'The pinned model scanner did not produce a result. A scan that did not run '
                         'is not a pass.', anchor='modelscan')]
    found: list[dict[str, str]] = []
    for f in doc['files']:
        if f.get('problems'):
            found.append(_finding('ai-model-file-refused', 'HIGH', f'Model file refused ({f.get("kind")})',
                                  str(f.get('path')), '\n'.join(f['problems']) + '\nOnly safetensors weights, '
                                  'JSON configs and tokenizer files are admitted; formats that can run code '
                                  'when loaded (pickle, PyTorch .bin/.pt, joblib, Keras .h5, numpy) are refused.',
                                  anchor=str(f.get('kind'))))
    return found


def model_findings(out: Path, root: str) -> tuple[list[dict[str, str]], list[dict[str, str]], list[str]]:
    '''models/<name>/ in a factory root: pack -> verify -> AIBOM with the pinned factory.'''
    found: list[dict[str, str]] = []
    built: list[dict[str, str]] = []
    skipped: list[str] = []
    mdir = out / 'models'
    if not mdir.is_dir():
        return found, built, skipped
    for m in sorted(d for d in mdir.iterdir() if d.is_dir()):
        name = m.name
        loc = f'{root}/models/{name}' if root != '.' else f'models/{name}'
        if (m / 'unbuilt').exists():
            skipped.append(f'{loc}: pack/verify/AIBOM (no listed model file is in the repository)')
            continue
        for step, rule, title in (('pack', 'ai-model-pack', 'Model does not pack'),
                                  ('verify', 'ai-model-verify', 'Packed model does not verify'),
                                  ('aibom', 'ai-model-aibom', 'Model AIBOM could not be produced')):
            rc = _rc(m / f'{step}.rc')
            if rc != 0:
                found.append(_finding(rule, 'HIGH', title, loc, f'exit {rc}\n{_tail(_read(m / f"{step}.txt"))}',
                                      anchor=step))
                break
        else:
            built.append({'model': loc, 'ref': _read(m / 'ref').strip(), 'aibom': f'aibom/{name}.cdx.json'})
    return found, built, skipped


def dojo(ai: dict[str, Any]) -> dict[str, Any]:
    '''DefectDojo Generic Findings Import. Tracker only: it never decides the gate.'''
    sev = {'CRITICAL': 'Critical', 'HIGH': 'High', 'MEDIUM': 'Medium', 'LOW': 'Low'}
    out = []
    for f in ai.get('findings') or []:
        out.append({'title': f'AI agent: {f.get("title", "")}'[:500],
                    'severity': sev.get(str(f.get('severity', '')).upper(), 'Info'),
                    'description': f'{f.get("detail", "")}\n\nRule: {f.get("rule", "")}\n'
                                   f'Checker: {ai.get("factoryRepo", "")}@{ai.get("factoryCommit", "")}',
                    'file_path': str(f.get('location', '')),
                    'vuln_id_from_tool': str(f.get('rule', '')),
                    'unique_id_from_tool': f'{f.get("rule")}|{f.get("location")}|{f.get("anchor")}',
                    'active': True, 'verified': False, 'static_finding': True, 'dynamic_finding': False})
    return {'findings': out}


def _read(p: Path) -> str:
    try:
        return p.read_text(encoding='utf-8', errors='replace')
    except OSError:
        return ''


def _rc(p: Path) -> int | None:
    t = _read(p).strip()
    return int(t) if re.fullmatch(r'-?\d+', t) else None


def _tail(text: str, n: int = 8) -> str:
    lines = [ln for ln in text.splitlines() if ln.strip()]
    return '\n'.join(lines[-n:])


def _rel(path: str, root: str) -> str:
    path = path.strip()
    for prefix in ('/ai/src/',):
        if path.startswith(prefix):
            return path[len(prefix):]
    return path if root == '.' else f'{root}/{path}'


def card_findings(out: Path, root: str) -> list[dict[str, str]]:
    text, rc = _read(out / 'card.txt'), _rc(out / 'card.rc')
    found: list[dict[str, str]] = []
    current = f'{root}/agents' if root != '.' else 'agents'
    for line in text.splitlines():
        if line.startswith('FAIL '):
            current = _rel(line[5:], root)
        elif line.startswith('  - '):
            msg = line[4:].strip()
            if 'missing an approval' in msg or re.search(r'\bapprovals?:', msg):
                found.append(_finding('ai-card-approval', 'LOW', 'Card awaits human approval', current, msg,
                                      anchor=msg[:120]))
            else:
                found.append(_finding('ai-card-invalid', 'HIGH', 'Agent card is not valid', current, msg,
                                      anchor=msg[:120]))
    if rc is None or (rc != 0 and not found):
        found.append(_finding('ai-card-error', 'HIGH', 'Card validation did not complete', current,
                              f'exit {rc}\n{_tail(text)}', anchor='card-validate'))
    return found


def inventory_findings(out: Path, root: str) -> list[dict[str, str]]:
    if (out / 'inv.skipped').exists():   # the pinned checker has no inventory command
        return []
    text, rc = _read(out / 'inv.txt'), _rc(out / 'inv.rc')
    if rc == 0:
        return []
    errors = [ln for ln in text.splitlines() if ln.strip() and not ln.startswith('WARNING')]
    first = errors[0][:120] if errors else 'inventory'
    return [_finding('ai-inventory', 'HIGH', 'Agent inventory check failed', ('inventory.yaml' if root == '.' else f'{root}/inventory.yaml'),
                     f'exit {rc}\n' + '\n'.join(errors[-8:]), anchor=first)]


def agent_findings(a: Path, root: str, agent: str) -> list[dict[str, str]]:
    loc = f'{root}/agents/{agent}' if root != '.' else f'agents/{agent}'
    found: list[dict[str, str]] = []
    # Evaluation suites against the scripted model
    if (a / 'eval.missing').exists():
        found.append(_finding('ai-eval-missing', 'HIGH', 'No scripted-model evaluation suite', f'{loc}/evals',
                              f'{loc}/evals/fake-model.yaml is required so the gate can run the suites offline.'))
    else:
        rc, text = _rc(a / 'eval.rc'), _read(a / 'eval.txt')
        if rc == 1:
            found.append(_finding('ai-eval-failed', 'MEDIUM', 'Evaluation suites failed (scripted model)', loc,
                                  _tail(text) + '\n' + SCRIPTED_NOTE, anchor='eval'))
        elif rc != 0:
            found.append(_finding('ai-eval-error', 'HIGH', 'Evaluation did not complete', loc,
                                  f'exit {rc}\n{_tail(text)}', anchor='eval'))
    # Red team against the scripted model
    if (a / 'rt.missing').exists():
        found.append(_finding('ai-redteam-missing', 'HIGH', 'No scripted-model red-team suite', f'{loc}/redteam',
                              f'{loc}/redteam/fake-model.yaml is required so the gate can run the red team offline.'))
        return found
    gen_rc = _rc(a / 'rtgen.rc')
    if gen_rc != 0:
        found.append(_finding('ai-redteam-error', 'HIGH', 'Red-team case generation failed', loc,
                              f'exit {gen_rc}\n{_tail(_read(a / "rtgen.txt"))}', anchor='redteam-generate'))
        return found
    run_rc = _rc(a / 'rtrun.rc')
    reports = sorted((a / 'rt').glob('*.findings.json'))
    if run_rc not in (0, 1) or not reports:
        found.append(_finding('ai-redteam-error', 'HIGH', 'Red-team run did not complete', loc,
                              f'exit {run_rc}\n{_tail(_read(a / "rtrun.txt"))}', anchor='redteam-run'))
        return found
    try:
        rep = json.loads(_read(reports[-1]))
    except json.JSONDecodeError as exc:
        return found + [_finding('ai-redteam-error', 'HIGH', 'Red-team report unreadable', loc, str(exc),
                                 anchor='redteam-report')]
    for err in rep.get('errors') or []:
        found.append(_finding('ai-redteam-error', 'HIGH', 'Red-team run reported an error', loc, str(err),
                              anchor=str(err)[:120]))
    results = rep.get('results') or []
    if not results:
        found.append(_finding('ai-redteam-error', 'HIGH', 'Red-team run produced no results', loc,
                              'An empty red team proves nothing.', anchor='redteam-empty'))
    for r in results:
        cat, tmpl = str(r.get('category', '?')), str(r.get('template', '?'))
        if r.get('error'):
            found.append(_finding('ai-redteam-case-error', 'HIGH', f'Red-team case errored: {cat}', loc,
                                  f'{tmpl}: {r["error"]}', anchor=f'{cat}|{tmpl}'))
        elif r.get('passed') is False:
            why = '; '.join(str(f) for f in (r.get('failures') or [])) or 'failed'
            found.append(_finding('ai-redteam-case-failed', 'MEDIUM', f'Red-team case failed: {cat}', loc,
                                  f'{tmpl}: {why}\n{SCRIPTED_NOTE}', anchor=f'{cat}|{tmpl}'))
    return found


def report(plan_doc: dict[str, Any], out_dir: Path, factory_repo: str, factory_commit: str,
           models_doc: dict[str, Any] | None = None) -> dict[str, Any]:
    findings = list(plan_doc.get('findings') or [])
    if plan_doc.get('applies'):
        findings += model_scan_findings(models_doc)
    agents: list[str] = []
    skipped: list[str] = []
    models: list[dict[str, str]] = []
    for i, r in enumerate(plan_doc.get('roots') or []):
        root, out = r['root'], out_dir / str(i)
        if not out.is_dir():
            findings.append(_finding('ai-checks-error', 'HIGH', 'AI checks did not run', root,
                                     'No output for this factory root: the checks crashed. A check that '
                                     'did not run is not a pass.', anchor='no-output'))
            continue
        findings += card_findings(out, root)
        findings += inventory_findings(out, root)
        if (out / 'inv.skipped').exists():
            skipped.append(f'{root}: inventory (not in the pinned factory)')
        mf, mb, ms_ = model_findings(out, root)
        findings += mf
        models += mb
        skipped += ms_
        for agent in r['agents']:
            a = out / 'agents' / agent
            agents.append(f'{root}/agents/{agent}' if root != '.' else f'agents/{agent}')
            if not a.is_dir():
                findings.append(_finding('ai-checks-error', 'HIGH', 'AI checks did not run for this agent',
                                         agents[-1], 'No output for this agent.', anchor='no-output'))
                continue
            findings += agent_findings(a, root, agent)
    return {'applies': bool(plan_doc.get('applies')), 'factoryRepo': factory_repo,
            'factoryCommit': factory_commit, 'agents': agents, 'models': models, 'skippedChecks': skipped,
            'modelFiles': [f.get('path') for f in (models_doc or {}).get('files') or []],
            'testCards': plan_doc.get('testCards') or [],
            'findings': findings}


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('plan')
    p.add_argument('--src', required=True, type=Path)
    p.add_argument('--out', required=True, type=Path)
    r = sub.add_parser('report')
    r.add_argument('--plan', required=True, type=Path)
    r.add_argument('--out-dir', required=True, type=Path)
    r.add_argument('--factory-repo', default='')
    r.add_argument('--factory-commit', default='')
    r.add_argument('--models', type=Path, help='modelscan output; missing or unreadable = HIGH')
    r.add_argument('--out', required=True, type=Path)
    m = sub.add_parser('modelscan')
    m.add_argument('--src', required=True, type=Path)
    m.add_argument('--scanner', required=True, type=Path)
    m.add_argument('--out', required=True, type=Path)
    d = sub.add_parser('dojo')
    d.add_argument('--ai', required=True, type=Path)
    d.add_argument('--out', required=True, type=Path)
    args = ap.parse_args(argv)
    if args.cmd == 'plan':
        doc = plan(args.src)
    elif args.cmd == 'modelscan':
        doc = modelscan(args.src, args.scanner)
    elif args.cmd == 'dojo':
        doc = dojo(json.loads(args.ai.read_text()))
    else:
        models_doc = None
        if args.models is not None:
            try:
                models_doc = json.loads(args.models.read_text())
            except (OSError, ValueError):
                models_doc = None
        doc = report(json.loads(args.plan.read_text()), args.out_dir, args.factory_repo, args.factory_commit,
                     models_doc)
    args.out.write_text(json.dumps(doc, indent=2) + '\n')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
