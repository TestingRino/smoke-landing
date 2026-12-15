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
        ('unsafe model file', {'agents/a/card.yaml': CARD, 'models/w.pt': 'x', 'models/ok.safetensors': 'x'}, True,
         [{'root': '.', 'agents': ['a']}], ['ai-unsafe-model-file']),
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
                doc = af.report(self.PLAN, Path(d), 'o/r', 'c' * 40)
                self.assertTrue(doc['applies'])
                self.assertEqual(doc['agents'], ['agent-factory/agents/a'])
                self.assertEqual(sorted((f['rule'], f['severity']) for f in doc['findings']), sorted(want))

    def test_root_did_not_run(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            doc = af.report(self.PLAN, Path(d), 'o/r', 'c' * 40)
            self.assertEqual([(f['rule'], f['severity']) for f in doc['findings']], [('ai-checks-error', 'HIGH')])

    def test_agent_did_not_run(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            outputs(Path(d) / '0', {k: v for k, v in base().items() if not k.startswith('agents/')})
            doc = af.report(self.PLAN, Path(d), 'o/r', 'c' * 40)
            self.assertIn(('ai-checks-error', 'HIGH'), [(f['rule'], f['severity']) for f in doc['findings']])

    def test_plan_findings_carried(self) -> None:
        plan = dict(self.PLAN, findings=[af._finding('ai-unsafe-model-file', 'HIGH', 't', 'm.pkl', 'd')])
        with tempfile.TemporaryDirectory() as d:
            outputs(Path(d) / '0', base())
            doc = af.report(plan, Path(d), 'o/r', 'c' * 40)
            self.assertEqual([f['rule'] for f in doc['findings']], ['ai-unsafe-model-file'])

    def test_detail_is_bounded(self) -> None:
        f = af._finding('r', 'HIGH', 't', 'l', 'x' * 5000)
        self.assertEqual(len(f['detail']), af.MAX_DETAIL)


if __name__ == '__main__':
    unittest.main()
