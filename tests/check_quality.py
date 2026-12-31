"""Guard new complexity and report duplicate functions without rewriting source."""
import ast
import re
import json
from pathlib import Path
import subprocess

# Aggregate coverage locked at the value measured on 31 December 2026 (item 94).
# The scope is fixed in .github/workflows/ci.yml; the lock is exact counts, never rounded.
COVERAGE = {'lines': 8230, 'statements': 8257, 'branches': 2796, 'branch_total': 2864}

# Existing functions outside the approved refactor. Do not increase their scores.
LEGACY = {
    # Locked at the measured value on 30 December 2026 (item 132). Lower a score when it improves.
    ('handlers/owner/members.py', 'member_manage'): 12,
    ('handlers/user/block_transfer.py', 'check_block_transfer'): 11,
    ('handlers/user/delete/tasks.py', 'run_delete'): 16,
    ('handlers/user/kick_all.py', 'handle_kickall'): 13,
    ('handlers/user/mute_incoming.py', 'deliver'): 11,
    ('handlers/user/mute_incoming.py', 'handle_muted'): 11,
    ('handlers/user/sending_task.py', 'start_sending_task'): 15,
    ('handlers/user/sending_task.py', 'task_loop'): 12,
    ('handlers/user/start_cmd.py', 'process_start_command'): 14,
    ('handlers/user/transfer_delete.py', 'identify'): 11,
}


def within_limit(key, message):
    score = re.search(r'\((\d+) > \d+\)', message)
    return bool(score and int(score[1]) <= LEGACY.get(key, 10))


def check_complexity():
    ruff = subprocess.run(['ruff', 'check', '--select', 'C901', '--output-format', 'json', '.'],
                          capture_output=True, text=True)
    if ruff.returncode not in (0, 1):
        raise SystemExit(ruff.stderr)
    failed = False
    for item in json.loads(ruff.stdout):
        path = Path(item['filename']).relative_to(Path.cwd()).as_posix()
        message = item['message']
        key = path, message.split('`')[1]
        if within_limit(key, message):
            continue
        print(path, message)
        failed = True
    return failed


# Pairs reviewed and kept. Add only after reading both bodies.
DUPLICATE_ALLOWED = set()


class Shape(ast.NodeTransformer):
    """Blank out local names and constants so a renamed copy still matches."""

    def visit_Name(self, node):
        return ast.copy_location(ast.Name(id='_', ctx=node.ctx), node)

    def visit_arg(self, node):
        return ast.copy_location(ast.arg(arg='_'), node)

    def visit_Constant(self, node):
        return ast.copy_location(ast.Constant(value=None), node)


def shape(node):
    # Item 133: the same logic under different names is duplication too.
    return tuple(ast.dump(Shape().visit(stmt)) for stmt in node.body)


def report_duplicates():
    seen = {}
    failed = False
    for folder in ('handlers', 'managers', 'utils', 'database'):
        for path in sorted(Path(folder).rglob('*.py')):
            for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                if node.end_lineno - node.lineno < 8:
                    continue
                key = shape(node)
                first = seen.setdefault(key, (path, node.name))
                if first == (path, node.name):
                    continue
                if (path.as_posix(), node.name) in DUPLICATE_ALLOWED:
                    continue
                print('Duplicate body:', first, path, node.name)
                failed = True
    return failed


def meets_ratio(covered, total, baseline_covered, baseline_total):
    # R17: المقارنة بالنسب الصحيحة، فلا يُخفي ارتفاعُ العدد المغطّى انخفاضَ النسبة.
    return (0 < total and 0 < baseline_total
            and 0 <= covered <= total
            and covered * baseline_total >= baseline_covered * total)


def check_coverage(path=Path('coverage.json')):
    if not path.exists():
        print('Coverage report missing:', path)
        return True
    totals = json.loads(path.read_text(encoding='utf-8'))['totals']
    failed = False
    parts = (
        ('lines', totals['covered_lines'], totals['num_statements'], COVERAGE['lines'], COVERAGE['statements']),
        ('branches', totals['covered_branches'], totals['num_branches'], COVERAGE['branches'], COVERAGE['branch_total']),
        ('aggregate', totals['covered_lines'] + totals['covered_branches'],
         totals['num_statements'] + totals['num_branches'],
         COVERAGE['lines'] + COVERAGE['branches'], COVERAGE['statements'] + COVERAGE['branch_total']),
    )
    for name, covered, total, lock, lock_total in parts:
        shown = f'{covered * 100 / total:.2f}%' if total else 'no data'
        print(f'{name}: {covered}/{total} = {shown} (locked {lock}/{lock_total})')
        if covered < lock or total < lock_total or not meets_ratio(covered, total, lock, lock_total):
            print(f'Coverage dropped in {name}')
            failed = True
    return failed


if __name__ == '__main__':
    raise SystemExit(int(report_duplicates() or check_complexity() or check_coverage()))
