"""Keep the offline plan enforceable under standard unittest discovery."""
import json
import sys
import unittest

from tests import functional


class Evidence(unittest.TestCase):
	def test_required_checks_exist(self):
		loader = unittest.TestLoader()
		suite = loader.discover('tests', top_level_dir='.' if __package__ else 'tests')
		self.assertFalse(loader.errors)
		tests = functional.index(suite)
		self.assertEqual(set(functional.EVIDENCE) | set(functional.GAPS), set(range(1, 97)))
		for number, names in functional.EVIDENCE.items():
			with self.subTest(number=number):
				self.assertTrue(names.split())
				self.assertFalse(set(names.split()) - tests.keys())
		for name in tests:
			if name.startswith('functional_') and '.f' in name:
				for part in name.split('.')[1].split('_'):
					if len(part) == 3 and part.startswith('f') and part[1:].isdigit():
						self.assertIn(name, functional.EVIDENCE[int(part[1:])].split())

	def test_missing_or_skipped_check_blocks_credit(self):
		for number, names in functional.EVIDENCE.items():
			tests = {name: name for name in names.split()}
			for name in tests:
				with self.subTest(number=number, name=name):
					others = {k: k for k in tests if k != name}
					self.assertEqual(functional.assess(number, others, set(others)), 'MISSING TEST: ' + name)
					self.assertEqual(functional.assess(number, tests, set(others)), 'NOT PASSED: ' + name)

	def test_baseline_blocks_regressions(self):
		baseline = json.loads(functional.BASELINE.read_text(encoding='utf-8'))['complete']
		self.assertEqual(len(baseline), len(set(baseline)))
		self.assertTrue(set(baseline) <= set(range(1, 97)))
		self.assertFalse(set(baseline) & (set(functional.GAPS) - {93, 94}))
		self.assertFalse(functional.check_baseline({number: 'PASS (offline)' for number in baseline}))
		statuses = {number: 'PASS (offline)' for number in baseline}
		statuses[baseline[0]] = 'NOT PASSED: example'
		self.assertTrue(functional.check_baseline(statuses))

	def test_installation_credit_is_host_specific(self):
		for number, platform in [(93, 'win32'), (94, 'linux')]:
			checks = {name: name for name in functional.EVIDENCE[number].split()}
			status = functional.assess(number, checks, set(checks))
			self.assertEqual(status == 'PASS (offline)', sys.platform == platform)
		self.assertIn(95, functional.GAPS)

	def test_partial_and_open_never_count_as_complete(self):
		for number in functional.GAPS:
			checks = {name: name for name in functional.EVIDENCE.get(number, '').split()}
			status = functional.assess(number, checks, set(checks))
			self.assertTrue(status.startswith('PARTIAL' if checks else 'OPEN'))
