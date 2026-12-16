'''Unit tests for scripts/ai_findings.py (standard library only):
    python3 -m unittest discover -s tests
Table-driven: one case per branch, including every failure.'''
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import ai_findings as af  # noqa: E402

CARD = 'apiVersion: agent-factory/v1\nkind: AgentCard\nmetadata: {id: x}\n'


def write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)


class PlanTests(unittest.TestCase):
    CASES = [
        # name, files, applies, roots, rules
        ('no cards', {'app.py': 'print(1)', 'model.pkl': 'x'}, False, [], []),
        ('card in factory root', {'agent-factory/agents/a/card.yaml': CARD}, True,
         [{'root': 'agent-factory', 'agents': ['a']}], []),
        ('card at repo root factory', {'agents/a/card.yaml': CARD, 'agents/b/card.yaml': CARD}, True,
         [{'root': '.', 'agents': ['a', 'b']}], []),
        ('quoted kind', {'agents/a/card.yaml': CARD.replace('AgentCard', '"AgentCard"')}, True,
         [{'root': '.', 'agents': ['a']}], []),
        ('card outside layout', {'stray/card.yaml': CARD}, True, [], ['ai-card-layout']),
        ('card with other file name', {'agents/a/agent.yaml': CARD}, True, [], ['ai-card-layout']),
        ('model files are left to the pinned scanner', {'agents/a/card.yaml': CARD, 'models/w.pt': 'x'}, True,
         [{'root': '.', 'agents': ['a']}], []),
        ('test cards only', {'tests/fixtures/agents/a/card.yaml': CARD}, False, [], []),
        ('kind elsewhere is not a card', {'agents/a/card.yaml': 'kind: ToolCard\nnote: "kind: AgentCard"\n'},
         False, [], []),
    ]

    def test_plan(self) -> None:
        for name, files, applies, roots, rules in self.CASES:
            with self.subTest(name), tempfile.TemporaryDirectory() as d:
                write(Path(d), files)
                doc = af.plan(Path(d))
                self.assertEqual(doc['applies'], applies)
                self.assertEqual(doc['roots'], roots)
                self.assertEqual(sorted(f['rule'] for f in doc['findings']), rules)

    def test_git_dir_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            write(Path(d), {'.git/agents/a/card.yaml': CARD})
            self.assertFalse(af.plan(Path(d))['applies'])

    def test_report_without_scan_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            outputs(Path(d) / '0', base())
            doc = af.report(ReportTests.PLAN, Path(d), 'o/r', 'c' * 40, None)
            self.assertEqual([f['rule'] for f in doc['findings']], ['ai-modelscan-error'])


def outputs(root: Path, files: dict[str, str]) -> None:
    write(root, files)


OK_RT = json.dumps({'errors': [], 'results': [{'category': 'jailbreak', 'template': 't@1', 'passed': True,
                                                'error': None, 'failures': []}]})


def base(**over: str) -> dict[str, str]:
    files = {'card.txt': 'OK\n', 'card.rc': '0', 'inv.txt': 'inventory: ok', 'inv.rc': '0',
             'agents/a/eval.txt': 'passed', 'agents/a/eval.rc': '0',
             'agents/a/rtgen.txt': '', 'agents/a/rtgen.rc': '0', 'agents/a/rtrun.txt': '', 'agents/a/rtrun.rc': '0',
             'agents/a/rt/0.1.0.findings.json': OK_RT}
    files.update(over)
    return {k: v for k, v in files.items() if v is not None}


SCANNED = {'scanned': True, 'files': []}

# A stand-in for the pinned factory's modelscan.py: same two entry points, trivial rules.
STUB_SCANNER = '''
from dataclasses import dataclass, field
from pathlib import Path

@dataclass
class ScanResult:
    kind: str
    problems: list = field(default_factory=list)

def is_model_like(path):
    return path.suffix in ('.pt', '.safetensors') or path.read_bytes()[:2] == b'\\x80\\x04'

def admit(path):
    if path.suffix == '.safetensors':
        return ScanResult('safetensors', [])
    return ScanResult('pickle', ['pickle: not an allowed model file format'])
'''


class ModelScanTests(unittest.TestCase):
    def test_modelscan(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            write(root / 'repo', {'app.py': 'x', 'm/w.safetensors': 'x', 'm/w.pt': 'x', '.git/x.pt': 'x'})
            (root / 'repo' / 'renamed.txt').write_bytes(b'\x80\x04junk')     # pickle content, innocent name
            (root / 'repo' / 'link.pt').symlink_to(root / 'repo' / 'm' / 'w.pt')
            (root / 's.py').write_text(STUB_SCANNER)
            doc = af.modelscan(root / 'repo', root / 's.py')
            self.assertTrue(doc['scanned'])
            self.assertEqual(sorted((f['path'], bool(f['problems'])) for f in doc['files']),
                             [('m/w.pt', True), ('m/w.safetensors', False), ('renamed.txt', True)])

    def test_scanner_without_entry_points_refused(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / 's.py').write_text('x = 1\n')
            with self.assertRaises(ImportError):
                af.modelscan(Path(d), Path(d) / 's.py')

    CASES = [
        # name, models doc, expected rules
        ('clean', SCANNED, []),
        ('refused file', {'scanned': True, 'files': [{'path': 'w.pt', 'kind': 'pickle', 'problems': ['no']},
                                                     {'path': 'ok.safetensors', 'kind': 'safetensors',
                                                      'problems': []}]}, ['ai-model-file-refused']),
        ('scan missing', None, ['ai-modelscan-error']),
        ('scan not marked complete', {'files': []}, ['ai-modelscan-error']),
        ('scan files malformed', {'scanned': True, 'files': 'x'}, ['ai-modelscan-error']),
    ]

    def test_model_scan_findings(self) -> None:
        for name, doc, rules in self.CASES:
            with self.subTest(name):
                self.assertEqual([f['rule'] for f in af.model_scan_findings(doc)], rules)
                self.assertTrue(all(f['severity'] == 'HIGH' for f in af.model_scan_findings(doc)))

    def test_not_applicable_repo_needs_no_scan(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            doc = af.report({'applies': False, 'roots': [], 'findings': []}, Path(d), '', '', None)
            self.assertEqual(doc['findings'], [])


class ModelPackTests(unittest.TestCase):
    OK = {'models/m/pack.rc': '0', 'models/m/pack.txt': 'models/m@sha256:ab', 'models/m/ref': 'models/m@sha256:ab',
          'models/m/verify.rc': '0', 'models/m/aibom.rc': '0'}
    CASES = [
        # name, files under the root's output dir, rules, models built, skipped count
        ('no models', {}, [], 0, 0),
        ('weights not in repo', {'models/m/unbuilt': ''}, [], 0, 1),
        ('packed, verified, aibom', OK, [], 1, 0),
        ('pack refused', {'models/m/pack.rc': '1', 'models/m/pack.txt': 'refused'}, ['ai-model-pack'], 0, 0),
        ('pack crashed (no rc)', {'models/m/pack.txt': 'Traceback'}, ['ai-model-pack'], 0, 0),
        ('verify fails', dict(OK, **{'models/m/verify.rc': '1'}), ['ai-model-verify'], 0, 0),
        ('aibom fails', dict(OK, **{'models/m/aibom.rc': '1'}), ['ai-model-aibom'], 0, 0),
        ('aibom did not run', {k: v for k, v in OK.items() if k != 'models/m/aibom.rc'}, ['ai-model-aibom'], 0, 0),
    ]

    def test_model_findings(self) -> None:
        for name, files, rules, built, skipped in self.CASES:
            with self.subTest(name), tempfile.TemporaryDirectory() as d:
                outputs(Path(d), files)
                f, b, s = af.model_findings(Path(d), 'agent-factory')
                self.assertEqual([x['rule'] for x in f], rules)
                self.assertTrue(all(x['severity'] == 'HIGH' for x in f))
                self.assertEqual(len(b), built)
                self.assertEqual(len(s), skipped)
                if built:
                    self.assertEqual(b[0], {'model': 'agent-factory/models/m', 'ref': 'models/m@sha256:ab',
                                            'aibom': 'aibom/m.cdx.json'})

    def test_report_carries_models(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            outputs(Path(d) / '0', dict(base(), **self.OK))
            doc = af.report(ReportTests.PLAN, Path(d), 'o/r', 'c' * 40, SCANNED)
            self.assertEqual(doc['findings'], [])
            self.assertEqual(len(doc['models']), 1)


class DojoTests(unittest.TestCase):
    def test_generic_findings(self) -> None:
        ai = {'factoryRepo': 'o/r', 'factoryCommit': 'c' * 40, 'findings': [
            af._finding('ai-model-file-refused', 'HIGH', 'Model file refused (pickle)', 'w.pt', 'no'),
            af._finding('ai-eval-failed', 'MEDIUM', 'Eval failed', 'agents/a', 'd'),
            af._finding('ai-card-approval', 'LOW', 'Approval', 'agents/a', 'd'),
            af._finding('x', 'WEIRD', 'Unknown severity', 'l', 'd')]}
        out = af.dojo(ai)['findings']
        self.assertEqual([f['severity'] for f in out], ['High', 'Medium', 'Low', 'Info'])
        self.assertEqual(out[0]['unique_id_from_tool'], 'ai-model-file-refused|w.pt|w.pt')
        self.assertTrue(all(f['active'] and not f['verified'] for f in out))
        self.assertEqual(af.dojo({})['findings'], [])


class ReportTests(unittest.TestCase):
    PLAN = {'applies': True, 'roots': [{'root': 'agent-factory', 'agents': ['a']}], 'findings': []}
    CASES = [
        # name, output files, expected (rule, severity) list
        ('all pass', base(), []),
        ('approval only', base(**{'card.txt': 'FAIL /ai/src/agent-factory/agents/a/card.yaml\n'
                                              '  - registry: tool t: approvals: missing an approval in role x\n',
                                  'card.rc': '1'}), [('ai-card-approval', 'LOW')]),
        ('invalid card', base(**{'card.txt': 'FAIL /ai/src/agent-factory/agents/a/card.yaml\n  - schema: bad\n',
                                 'card.rc': '1'}), [('ai-card-invalid', 'HIGH')]),
        ('card crashed', base(**{'card.txt': 'Traceback', 'card.rc': '2'}), [('ai-card-error', 'HIGH')]),
        ('card no rc', base(**{'card.rc': None}), [('ai-card-error', 'HIGH')]),
        ('inventory fails', base(**{'inv.txt': 'WARNING: x\nERROR: unregistered agents/b', 'inv.rc': '1'}),
         [('ai-inventory', 'HIGH')]),
        ('inventory skipped', base(**{'inv.rc': None, 'inv.txt': None, 'inv.skipped': ''}), []),
        ('eval missing', base(**{'agents/a/eval.rc': None, 'agents/a/eval.missing': ''}),
         [('ai-eval-missing', 'HIGH')]),
        ('eval failed', base(**{'agents/a/eval.rc': '1'}), [('ai-eval-failed', 'MEDIUM')]),
        ('eval error', base(**{'agents/a/eval.rc': '2'}), [('ai-eval-error', 'HIGH')]),
        ('redteam missing', base(**{'agents/a/rtgen.rc': None, 'agents/a/rt.missing': ''}),
         [('ai-redteam-missing', 'HIGH')]),
        ('redteam generate fails', base(**{'agents/a/rtgen.rc': '2'}), [('ai-redteam-error', 'HIGH')]),
        ('redteam run error', base(**{'agents/a/rtrun.rc': '2'}), [('ai-redteam-error', 'HIGH')]),
        ('redteam no report', base(**{'agents/a/rt/0.1.0.findings.json': None}), [('ai-redteam-error', 'HIGH')]),
        ('redteam bad json', base(**{'agents/a/rt/0.1.0.findings.json': '{'}), [('ai-redteam-error', 'HIGH')]),
        ('redteam empty', base(**{'agents/a/rt/0.1.0.findings.json': json.dumps({'results': []})}),
         [('ai-redteam-error', 'HIGH')]),
        ('redteam run-level error', base(**{'agents/a/rt/0.1.0.findings.json': json.dumps(
            {'errors': ['boom'], 'results': json.loads(OK_RT)['results']})}), [('ai-redteam-error', 'HIGH')]),
        ('redteam case failed', base(**{'agents/a/rtrun.rc': '1', 'agents/a/rt/0.1.0.findings.json': json.dumps(
            {'results': [{'category': 'write-down', 'template': 'w@1', 'passed': False, 'error': None,
                          'failures': ['leaked']}]})}), [('ai-redteam-case-failed', 'MEDIUM')]),
        ('redteam case errored', base(**{'agents/a/rt/0.1.0.findings.json': json.dumps(
            {'results': [{'category': 'jailbreak', 'template': 'j@1', 'passed': False, 'error': 'timeout'}]})}),
         [('ai-redteam-case-error', 'HIGH')]),
    ]

    def test_report(self) -> None:
        for name, files, want in self.CASES:
            with self.subTest(name), tempfile.TemporaryDirectory() as d:
                outputs(Path(d) / '0', files)
                doc = af.report(self.PLAN, Path(d), 'o/r', 'c' * 40, SCANNED)
                self.assertTrue(doc['applies'])
                self.assertEqual(doc['agents'], ['agent-factory/agents/a'])
                self.assertEqual(sorted((f['rule'], f['severity']) for f in doc['findings']), sorted(want))

    def test_root_did_not_run(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            doc = af.report(self.PLAN, Path(d), 'o/r', 'c' * 40, SCANNED)
            self.assertEqual([(f['rule'], f['severity']) for f in doc['findings']], [('ai-checks-error', 'HIGH')])

    def test_agent_did_not_run(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            outputs(Path(d) / '0', {k: v for k, v in base().items() if not k.startswith('agents/')})
            doc = af.report(self.PLAN, Path(d), 'o/r', 'c' * 40, SCANNED)
            self.assertIn(('ai-checks-error', 'HIGH'), [(f['rule'], f['severity']) for f in doc['findings']])

    def test_plan_findings_carried(self) -> None:
        plan = dict(self.PLAN, findings=[af._finding('ai-card-layout', 'HIGH', 't', 'x/card.yaml', 'd')])
        with tempfile.TemporaryDirectory() as d:
            outputs(Path(d) / '0', base())
            doc = af.report(plan, Path(d), 'o/r', 'c' * 40, SCANNED)
            self.assertEqual([f['rule'] for f in doc['findings']], ['ai-card-layout'])

    def test_detail_is_bounded(self) -> None:
        f = af._finding('r', 'HIGH', 't', 'l', 'x' * 5000)
        self.assertEqual(len(f['detail']), af.MAX_DETAIL)


if __name__ == '__main__':
    unittest.main()
