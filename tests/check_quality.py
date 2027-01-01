"""Guard new complexity and report duplicate functions without rewriting source."""
import ast
import json
import re
import subprocess
from pathlib import Path

# Aggregate coverage locked at the value measured on 1 January 2027 (item 94).
# The scope is fixed in .github/workflows/ci.yml; the lock is exact counts, never rounded.
COVERAGE = {'lines': 10211, 'statements': 10235, 'branches': 3172, 'branch_total': 3230}

# Item 202: one limit for every function, with no exceptions.
COMPLEXITY = 10
FUNCTION_LINES = 50
# Item 203: bot files stay small. An exception needs a written reason and stops at 300 lines.
FILE_LINES = 250
FILE_CEILING = 300
LARGE_FILES = {
    'database/restore.py': 'One restore transaction: its journal, rollback and reconciliation are read and reviewed together.',
}
# Item 201: this many equal lines in a row are a copied block.
BLOCK = 5


def sources():
    """Bot code only. Tests and the guide builder are outside the size rules."""
    return [path for folder in ('database', 'handlers', 'managers', 'utils') for path in sorted(Path(folder).rglob('*.py'))] + [
        Path(name) for name in ('bootstrap.py', 'config.py', 'main.py', 'prepare.py')]


def within_limit(message):
    score = re.search(r'\((\d+) > \d+\)', message)
    return bool(score and int(score[1]) <= COMPLEXITY)


def check_complexity():
    # Inline ignore comments do not count here.
    ruff = subprocess.run(['ruff', 'check', '--select', 'C901', '--ignore-noqa', '--output-format', 'json', '.'],
                          capture_output=True, text=True)
    if ruff.returncode not in (0, 1):
        raise SystemExit(ruff.stderr)
    failed = False
    for item in json.loads(ruff.stdout):
        if within_limit(item['message']):
            continue
        print(Path(item['filename']).relative_to(Path.cwd()).as_posix(), item['message'])
        failed = True
    return failed


def size_problem(name, lines):
    if lines <= FILE_LINES:
        return 'Exception no longer needed' if name in LARGE_FILES else None
    if name not in LARGE_FILES:
        return f'File has {lines} lines, limit {FILE_LINES}'
    return f'File has {lines} lines, ceiling {FILE_CEILING}' if lines > FILE_CEILING else None


def long_functions(tree):
    return [(node.name, node.end_lineno - node.lineno + 1) for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.end_lineno - node.lineno >= FUNCTION_LINES]


def check_sizes():
    failed = False
    for path in sources():
        text = path.read_text(encoding='utf-8')
        problem = size_problem(path.as_posix(), len(text.splitlines()))
        if problem:
            print(path, problem)
            failed = True
        for name, lines in long_functions(ast.parse(text)):
            print(path, name, f'has {lines} lines, limit {FUNCTION_LINES}')
            failed = True
    return failed


def repeated_blocks(texts):
    """The same lines in two places, in one file or across files. Imports, comments and bare brackets do not count."""
    seen, found = {}, []
    for name, text in texts:
        rows = [(number, line.strip()) for number, line in enumerate(text.splitlines(), 1)]
        rows = [(number, line) for number, line in rows if re.search(r'\w', line) and not line.startswith(('#', 'import ', 'from '))]
        for start in range(len(rows) - BLOCK + 1):
            key = tuple(line for _, line in rows[start:start + BLOCK])
            place = name, rows[start][0]
            if seen.setdefault(key, place) != place:
                found.append((seen[key], place))
    return found


def check_blocks():
    found = repeated_blocks((path.as_posix(), path.read_text(encoding='utf-8')) for path in sources())
    for first, second in found:
        print('Repeated block:', *first, *second)
    return bool(found)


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
    for path in sources():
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
    # Every check runs, so one report lists all problems.
    raise SystemExit(int(any([report_duplicates(), check_blocks(), check_complexity(), check_sizes(), check_coverage()])))
