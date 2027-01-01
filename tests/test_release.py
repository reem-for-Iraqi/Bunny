"""Dry-run the release names from the single version source (item 97) and the coverage lock (items 93, 94)."""
import ast
import json
import tempfile
import unittest
from pathlib import Path

from tests import check_quality

ROOT = Path(__file__).resolve().parent.parent


def totals(lines, statements, branches, branch_total):
	return {'totals': {'covered_lines': lines, 'num_statements': statements,
		'covered_branches': branches, 'num_branches': branch_total}}


class Release(unittest.TestCase):
	def test_names_derive_from_one_version_source(self):
		version = (ROOT / 'VERSION').read_text(encoding='utf-8').strip()
		self.assertRegex(version, r'^\d+\.\d+$')
		tag = 'v' + version
		archive = f'Bunny-{tag}-linux-amd64.tar.gz'
		readme = (ROOT / 'README.md').read_text(encoding='utf-8')
		self.assertIn(archive, readme)
		self.assertIn(f'releases/tag/{tag}', readme)
		workflow = (ROOT / '.github/workflows/ci.yml').read_text(encoding='utf-8')
		self.assertIn('tag="v$(cat VERSION)"', workflow)
		self.assertNotIn(f'tag={tag}', workflow)
		self.assertIn('Release Bunny $tag', workflow)
		self.assertNotIn(f'Bunny {tag}', workflow)
		for placeholder in ('blob/@@TAG@@/docs/operations-ar.md', 'blob/@@TAG@@/docs/operations-en.md', 'bunny:@@TAG@@'):
			self.assertIn(placeholder, workflow)


class Limits(unittest.TestCase):
	def test_complexity_has_no_exceptions(self):
		for score, accepted in ((9, True), (10, True), (11, False), (100, False)):
			self.assertEqual(check_quality.within_limit(f'`name` is too complex ({score} > 10)'), accepted)
		self.assertFalse(check_quality.within_limit('unreadable'))

	def test_file_sizes(self):
		large = next(iter(check_quality.LARGE_FILES))
		for name, lines, accepted in (('a.py', 250, True), ('a.py', 251, False), (large, 251, True), (large, 300, True), (large, 301, False), (large, 250, False)):
			with self.subTest(name=name, lines=lines):
				self.assertEqual(check_quality.size_problem(name, lines) is None, accepted)
		for name, reason in check_quality.LARGE_FILES.items():
			self.assertTrue((ROOT / name).is_file())
			self.assertGreater(len(reason), 20)

	def test_function_length(self):
		def tree(lines):
			return ast.parse('async def work():\n' + '\tcall()\n' * (lines - 1))
		self.assertEqual(check_quality.long_functions(tree(50)), [])
		self.assertEqual(check_quality.long_functions(tree(51)), [('work', 51)])

	def test_every_bot_file_is_measured(self):
		names = {path.as_posix() for path in check_quality.sources()}
		self.assertLessEqual({'main.py', 'config.py', 'bootstrap.py', 'prepare.py', 'handlers/user/delete/tasks.py'}, names)
		self.assertFalse([name for name in names if name.startswith(('tests/', 'docs/'))])


class Duplicates(unittest.TestCase):
	def function(self, source):
		return ast.parse(source).body[0]

	def test_renamed_copy_is_the_same_shape(self):
		first = self.function('def f(x):\n    y = x + 1\n    return y * 2\n')
		second = self.function('def g(n):\n    m = n + 1\n    return m * 2\n')
		self.assertEqual(check_quality.shape(first), check_quality.shape(second))

	def test_different_calls_stay_distinct(self):
		first = self.function('def f(c):\n    return c.send_message(1, 2)\n')
		second = self.function('def g(c):\n    return c.send_file(1, 2)\n')
		self.assertNotEqual(check_quality.shape(first), check_quality.shape(second))


	def test_copied_lines_are_found_anywhere(self):
		block = ''.join(f'\tstep({number})\n' for number in range(5))
		shorter = ''.join(f'\tstep({number})\n' for number in range(4))
		def found(*texts):
			return check_quality.repeated_blocks(list(enumerate(texts)))
		self.assertEqual(found('def a():\n' + block, '# note\ndef b():\n' + block), [((0, 2), (1, 3))])
		self.assertEqual(len(found('def a():\n' + block + 'def b():\n' + block)), 1)
		self.assertEqual(found('def a():\n' + shorter, 'def b():\n' + shorter), [])
		imports = ''.join(f'import part{number}\n' for number in range(6))
		self.assertEqual(found(imports, imports), [])


class Coverage(unittest.TestCase):
	def report(self, data):
		folder = tempfile.TemporaryDirectory()
		self.addCleanup(folder.cleanup)
		path = Path(folder.name) / 'coverage.json'
		path.write_text(json.dumps(data), encoding='utf-8')
		return check_quality.check_coverage(path)

	def test_lock_is_exact_and_never_rounded(self):
		lock = check_quality.COVERAGE
		self.assertFalse(self.report(totals(lock['lines'], lock['statements'], lock['branches'], lock['branch_total'])))
		self.assertTrue(self.report(totals(lock['lines'] - 1, lock['statements'], lock['branches'], lock['branch_total'])))
		self.assertTrue(self.report(totals(lock['lines'], lock['statements'], lock['branches'] - 1, lock['branch_total'])))
		self.assertTrue(self.report(totals(lock['lines'], lock['statements'] - 1, lock['branches'], lock['branch_total'])))

	def test_displayed_percentage_cannot_mask_a_drop(self):
		lock = check_quality.COVERAGE
		covered = lock['lines'] - 1
		self.assertEqual(f'{covered * 100 / lock["statements"]:.0f}%', f'{lock["lines"] * 100 / lock["statements"]:.0f}%')
		self.assertTrue(self.report(totals(covered, lock['statements'], lock['branches'], lock['branch_total'])))

	def test_ratio_rejects_more_uncovered_lines_despite_more_covered(self):
		# R17: العدد المغطّى زاد ومع ذلك النسبة انخفضت، فيجب أن تفشل البوابة.
		lock = check_quality.COVERAGE
		self.assertTrue(self.report(totals(lock['lines'] + 26, lock['statements'] + 328, lock['branches'], lock['branch_total'])))
		self.assertTrue(self.report(totals(lock['lines'] + 226, lock['statements'] + 428, lock['branches'] + 25, lock['branch_total'] + 100)))

	def test_meets_ratio_uses_integer_arithmetic(self):
		# R17: مساواة تامة تمر، وانحدار وحدة واحدة يفشل، والمقام الصفري يفشل.
		from tests.check_quality import meets_ratio
		self.assertTrue(meets_ratio(8365, 8932, 8365, 8932))
		self.assertFalse(meets_ratio(8364, 8932, 8365, 8932))
		self.assertFalse(meets_ratio(8616, 9226, 8365, 8932))
		self.assertFalse(meets_ratio(0, 0, 8365, 8932))
		self.assertFalse(meets_ratio(8365, 8932, 0, 0))
		self.assertFalse(meets_ratio(9000, 8932, 8365, 8932))
	def test_missing_report_fails(self):
		self.assertTrue(check_quality.check_coverage(Path(tempfile.gettempdir()) / 'missing-coverage.json'))


if __name__ == '__main__':
	unittest.main()
