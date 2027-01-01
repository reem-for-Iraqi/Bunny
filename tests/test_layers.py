"""Lower layers never import the features. They ask through managers/features.py."""
import ast
import inspect
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

import main
from handlers import wiring
from managers import features
from tests.support import Case

ROOT = Path(__file__).resolve().parents[1]


def imported(path):
	for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
		if isinstance(node, ast.Import):
			yield from (alias.name for alias in node.names)
		elif isinstance(node, ast.ImportFrom):
			yield node.module or ''


class Layers(TestCase):
	def test_lower_layers_do_not_import_the_features(self):
		for folder in ('managers', 'database', 'utils'):
			for path in (ROOT / folder).glob('*.py'):
				found = [name for name in imported(path) if name.split('.')[0] == 'handlers']
				self.assertEqual(found, [], f'{folder}/{path.name}: use managers/features.py')

	def test_every_request_has_one_matching_answer(self):
		wanted = {name: item for name, item in vars(features.Features).items() if inspect.isfunction(item) and not name.startswith('_')}
		offered = {name: item for name, item in vars(wiring).items() if inspect.isfunction(item)}
		self.assertEqual(set(wanted), set(offered))
		for name, item in wanted.items():
			self.assertEqual(list(inspect.signature(item).parameters)[1:], list(inspect.signature(offered[name]).parameters), name)
			self.assertEqual(inspect.iscoroutinefunction(item), inspect.iscoroutinefunction(offered[name]), name)

	def test_forgotten_binding_is_loud(self):
		with patch.object(features, 'bound', None):
			with self.assertRaises(RuntimeError):
				features.use()
			features.bind(wiring)
			self.assertIs(features.use(), wiring)


class Start(Case):
	async def test_service_binds_before_anything_else(self):
		with patch.object(features, 'bound', None), patch.object(main.os, 'umask'), patch.object(main, 'recovery_mode', side_effect=SystemExit):
			with self.assertRaises(SystemExit):
				await main.main()
			self.assertIs(features.bound, wiring)
