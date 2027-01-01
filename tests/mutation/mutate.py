"""Mutation measurement in disposable copies. See README.md in this folder.

The runtime never imports this file and the project itself is never edited.
"""
import argparse
import ast
import json
import lzma
import os
import queue
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RUNNER = Path(__file__).with_name('case_runner.py')
CHUNKS = (6, 25, 150, 100000)
SWAP = {
    ast.Eq: '!=', ast.NotEq: '==', ast.Lt: '<=', ast.LtE: '<', ast.Gt: '>=', ast.GtE: '>',
    ast.Is: 'is not', ast.IsNot: 'is', ast.In: 'not in', ast.NotIn: 'in',
}


# Mutants

def swap_logic(node, text):
    if isinstance(node, ast.Compare) and len(node.ops) == 1:
        return 'compare', f'({text(node.left)} {SWAP[type(node.ops[0])]} {text(node.comparators[0])})'
    if isinstance(node, ast.BoolOp):
        joiner = ' or ' if isinstance(node.op, ast.And) else ' and '
        return 'logic', '(' + joiner.join(f'({text(value)})' for value in node.values) + ')'
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return 'logic', f'(bool({text(node.operand)}))'
    return None


def drop_statement(node, text):
    if isinstance(node, ast.Return) and node.value is not None and text(node.value) != 'None':
        return 'return', 'return None'
    if isinstance(node, ast.Raise) and node.exc is not None:
        return 'raise', 'pass'
    if isinstance(node, ast.Expr) and isinstance(node.value, (ast.Await, ast.Call)):
        source = ast.unparse(node)
        return ('log' if source.startswith(('logging.', 'print(')) else 'call'), 'pass'
    return None


def change_constant(node, text):
    if not isinstance(node, ast.Constant):
        return None
    if type(node.value) is bool:
        return 'flag', str(not node.value)
    if type(node.value) in (int, float):
        return 'number', f'({node.value + 1!r})'
    return None


def replacement(node, text):
    return swap_logic(node, text) or drop_statement(node, text) or change_constant(node, text)


def owners(tree):
    """Map each node to the enclosing function, so an id survives edits elsewhere in the file."""
    names = {}

    def walk(node, name):
        for child in ast.iter_child_nodes(node):
            inner = name
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                inner = f'{name}.{child.name}'.strip('.')
            names[child] = inner
            walk(child, inner)
    walk(tree, '')
    return names


def mutants(root, path):
    raw = (root / path).read_bytes()
    source = raw.decode('utf-8')
    starts = [0]
    for line in raw.split(b'\n'):
        starts.append(starts[-1] + len(line) + 1)
    tree = ast.parse(source)
    names = owners(tree)
    # CRLF files: byte offsets come from the raw text, node text from the parsed one.
    lines = source.replace('\r\n', '\n')
    seen = Counter()
    for node in ast.walk(tree):
        if not getattr(node, 'lineno', 0):
            continue
        found = replacement(node, lambda item: ast.get_source_segment(lines, item))
        if not found:
            continue
        begin = starts[node.lineno - 1] + node.col_offset
        end = starts[node.end_lineno - 1] + node.end_col_offset
        old = raw[begin:end].decode('utf-8')
        key = path, names.get(node, ''), found[0], ' '.join(old.split())
        seen[key] += 1
        yield dict(id='|'.join((*key, str(seen[key]))), path=path, function=key[1], kind=found[0],
                   line=node.lineno, begin=begin, end=end, old=old, new=found[1])


# Disposable copies

def project_files(root):
    git = ['git', '-C', str(root), 'ls-files', '-z', '--cached', '--others', '--exclude-standard']
    return [name for name in subprocess.check_output(git).decode('utf-8').split('\0') if name]


def make_copy(target):
    shutil.rmtree(target, ignore_errors=True)
    for name in project_files(ROOT):
        if (ROOT / name).is_file():
            (target / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / name, target / name)
    subprocess.run(['git', 'init', '-q', str(target)], check=True)


class Copy:
    """One worker: a private project copy, a private home and no package index."""

    def __init__(self, work, name):
        self.root = work / name / 'project'
        self.home = work / name / 'home'
        make_copy(self.root)
        shutil.rmtree(self.home, ignore_errors=True)
        self.home.mkdir(parents=True)
        self.prefix = []
        if os.name == 'posix' and os.geteuid() == 0 and shutil.which('setpriv'):
            # A mutant must not run as root: it can delete files or skip checks.
            subprocess.run(['chown', '-R', 'nobody', str(work / name)], check=True)
            self.prefix = ['setpriv', '--reuid=nobody', '--clear-groups']

    def environment(self):
        # Credentials and tokens of the host never reach a mutant.
        kept = {key: os.environ[key] for key in ('PATH', 'LANG', 'SYSTEMROOT') if key in os.environ}
        return kept | dict(HOME=str(self.home), TMPDIR=str(self.home), PIP_NO_INDEX='1', PYTHONUTF8='1')

    def run(self, names, limit):
        output = self.home / 'result.json'
        output.unlink(missing_ok=True)
        chosen = '-'
        if names is not None:
            chosen = str(self.home / 'names.json')
            Path(chosen).write_text(json.dumps(names), encoding='utf-8')
        command = [*self.prefix, sys.executable, '-B', str(self.root / RUNNER.relative_to(ROOT)), str(output), chosen]
        process = subprocess.Popen(command, cwd=self.root, env=self.environment(), stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, start_new_session=os.name == 'posix')
        try:
            process.wait(limit)
        except subprocess.TimeoutExpired:
            stop(process)
            return {'(timeout)': 'timeout'}
        if not output.exists():
            return {'(crash)': 'crash'}
        return json.loads(output.read_text(encoding='utf-8'))['bad']

    def apply(self, mutant):
        raw = (ROOT / mutant['path']).read_bytes()
        changed = raw[:mutant['begin']] + mutant['new'].encode() + raw[mutant['end']:]
        try:
            compile(changed, mutant['path'], 'exec')
        except SyntaxError:
            return False
        (self.root / mutant['path']).write_bytes(changed)
        return True

    def restore(self, mutant):
        shutil.copyfile(ROOT / mutant['path'], self.root / mutant['path'])


def stop(process):
    if os.name == 'posix':
        os.killpg(process.pid, signal.SIGKILL)
    else:
        process.kill()
    process.wait()


# Measurement

def build_map(work):
    """Which tests reach which line. Every later answer depends on a clean first run."""
    import coverage
    copy = Copy(work, 'map')
    bad = copy.run(None, 1800)
    if bad:
        raise SystemExit(f'The unchanged project fails: {bad}')
    data = coverage.CoverageData(str(copy.home / 'result.json.cov'))
    data.read()
    reach = {}
    for file in data.measured_files():
        lines = data.contexts_by_lineno(file)
        path = Path(file).relative_to(copy.root).as_posix()
        reach[path] = {str(line): sorted(filter(None, tests)) for line, tests in lines.items()}
    seconds = json.loads((copy.home / 'result.json').read_text(encoding='utf-8'))['seconds']
    return reach, seconds


def judge(copy, mutant, tests, seconds, patience):
    if not copy.apply(mutant):
        return dict(status='invalid', by={})
    try:
        for size in CHUNKS:
            chosen, tests = tests[:size], tests[size:]
            if not chosen:
                break
            bad = copy.run(chosen, patience * (15 + 4 * sum(seconds.get(test, 1) for test in chosen)))
            if bad:
                return dict(status='killed', by=bad)
        return dict(status='survived', by={})
    finally:
        copy.restore(mutant)


def plan(reach, files):
    """Narrow tests first: they fail fastest and explain the most."""
    breadth = Counter(test for lines in reach.values() for tests in lines.values() for test in tests)
    jobs, results = [], []
    for path in sorted(files):
        for mutant in mutants(ROOT, path):
            tests = reach[path].get(str(mutant['line']))
            if mutant['kind'] == 'log':
                results.append(mutant | dict(status='log', by={}))
                continue
            if tests:
                jobs.append((mutant, sorted(tests, key=lambda test: (breadth[test], test))))
            else:
                results.append(mutant | dict(status='import' if tests == [] else 'unreached', by={}))
    return jobs, results


def measure(work, jobs, seconds, args, sink):
    todo = queue.Queue()
    for job in jobs:
        todo.put(job)
    lock = threading.Lock()

    def worker(number):
        copy = Copy(work, f'worker{number}')
        while True:
            try:
                mutant, tests = todo.get_nowait()
            except queue.Empty:
                return
            result = mutant | judge(copy, mutant, tests, seconds, args.patience)
            with lock:
                sink(result)
    threads = [threading.Thread(target=worker, args=(number,)) for number in range(args.jobs)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


# Directed mutants: a hand-written fault for tests that general mutants reach only through crashes

def edit(copy, path, old, new):
    text = (copy.root / path).read_bytes().decode('utf-8')
    ending = '\r\n' if '\r\n' in text else '\n'
    text = text.replace('\r\n', '\n')
    if old not in text:
        raise SystemExit(f'Outdated directed mutant: {path}: {old!r}')
    (copy.root / path).write_bytes(text.replace(old, new).replace('\n', ending).encode())


def directed(args):
    work = Path(tempfile.mkdtemp(prefix='bunny-directed-')).resolve()
    work.chmod(0o755)
    copy = Copy(work, 'worker')
    missed = 0
    for case in json.loads(Path(__file__).with_name('directed.json').read_text(encoding='utf-8')):
        for path, old, new in case['edits']:
            edit(copy, path, old, new)
        # Every named test must notice the fault by itself.
        for test in case['tests']:
            answer = copy.run(['tests.' + test], 120)
            missed += not answer
            print(next(iter(answer.values()), 'MISSED').ljust(22), test, flush=True)
        for path in {item[0] for item in case['edits']}:
            copy.restore(dict(path=path))
    shutil.rmtree(work, ignore_errors=True)
    raise SystemExit(bool(missed))


# Results

def score(rows):
    """Unreached code counts as undetected. Import-time code has no test to blame, so it is left out."""
    total = Counter(row['status'] for row in rows)
    base = total['killed'] + total['survived'] + total['unreached']
    return total, base


def report(rows, reviewed):
    files = defaultdict(list)
    for row in rows:
        files[row['path']].append(row)
    ranked = []
    for path, group in files.items():
        total, base = score(group)
        if base:
            ranked.append((total['killed'] / base, path, total['killed'], base))
    for rate, path, killed, base in sorted(ranked, reverse=True):
        print(f'{rate:7.1%}  {killed}/{base}  {path}')
    total, base = score(rows)
    print('Statuses:', dict(total))
    print(f"Raw score: {total['killed']}/{base} = {total['killed'] / base:.2%}")
    # Stricter readings of the same rows, so one number never hides how it was reached.
    clear = sum('assertion' in row['by'].values() for row in rows if row['status'] == 'killed')
    print(f"By an explicit check, not only a crash or a hang: {clear}/{base} = {clear / base:.2%}")
    everything = base + total['import'] + total['log']
    print(f"Counting log and import-time lines as undetected: {total['killed']}/{everything} = {total['killed'] / everything:.2%}")
    kept = [row for row in rows if row['status'] == 'killed' or row['id'] not in reviewed]
    total, base = score(kept)
    print(f"Without {len(rows) - len(kept)} reviewed equivalents: {total['killed']}/{base} = {total['killed'] / base:.2%}")


def load_rows(path):
    opener = lzma.open if str(path).endswith('.xz') else open
    with opener(path, 'rt', encoding='utf-8') as file:
        return [json.loads(line) for line in file]


def load_reviewed():
    path = Path(__file__).with_name('equivalent.json')
    return json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}


def run(args):
    work = Path(args.work or tempfile.mkdtemp(prefix='bunny-mutation-')).resolve()
    if ROOT == work or ROOT in work.parents:
        raise SystemExit('Choose a work folder outside the project')
    work.mkdir(parents=True, exist_ok=True)
    work.chmod(0o755)
    reach, seconds = build_map(work)
    files = args.files or sorted(reach)
    jobs, rows = plan(reach, files)
    if args.again:
        wanted = {row['id'] for row in load_rows(args.again) if row['status'] == args.status}
        jobs = [job for job in jobs if job[0]['id'] in wanted]
        rows = []
    print(f'{len(jobs)} mutants to run in {work}', flush=True)
    with open(args.output, 'w', encoding='utf-8') as file:
        def sink(row):
            rows.append(row)
            file.write(json.dumps(row, ensure_ascii=False) + '\n')
            file.flush()
        for row in list(rows):
            file.write(json.dumps(row, ensure_ascii=False) + '\n')
        measure(work, jobs, seconds, args, sink)
    report(rows, load_reviewed())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    start = commands.add_parser('run', help='Measure and write one JSON row per mutant')
    start.add_argument('output')
    start.add_argument('--work', help='Folder for disposable copies, outside the project')
    start.add_argument('--jobs', type=int, default=4)
    start.add_argument('--patience', type=float, default=1, help='Multiply time limits, to tell a hang from a slow machine')
    start.add_argument('--files', nargs='*', help='Only these project files')
    start.add_argument('--again', help='Repeat rows of an earlier output')
    start.add_argument('--status', default='survived', help='Which rows --again repeats')
    shown = commands.add_parser('report', help='Print scores from an output')
    shown.add_argument('output')
    commands.add_parser('directed', help='Check hand-written faults against their named tests')
    args = parser.parse_args()
    if args.command == 'run':
        run(args)
    elif args.command == 'directed':
        directed(args)
    else:
        report(load_rows(args.output), load_reviewed())


if __name__ == '__main__':
    main()
