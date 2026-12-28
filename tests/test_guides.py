"""Offline checks for guide navigation, translation coverage and generated HTML."""
import json
import re
import unittest

from docs import build_guides as guides
from managers.permissions import FEATURES


class GuideTests(unittest.TestCase):
    def test_local_links(self):
        root = guides.ROOT.parent
        for path in [root / 'README.md', *guides.ROOT.rglob('*.md')]:
            for link in re.findall(r'\]\(([^)]+)\)', guides.read(path)):
                if link.startswith(('https://', 'http://', '../../actions/', '../../releases/')):
                    continue
                target = path.parent / link.split('#')[0]
                self.assertTrue(target.is_file(), f'{path.name} → {link}')

    def test_pages_match_both_indexes(self):
        indexes = []
        for lang in guides.LANGUAGES:
            folder = guides.GUIDE / lang
            pages = {p.stem for p in folder.glob('*.md')} - {'README'}
            index = [slug for _, slug in guides.LINK.findall(guides.read(folder / 'README.md'))]
            self.assertCountEqual(index, pages)
            indexes.append(index)
        self.assertEqual(*indexes)

    def test_offline_navigation(self):
        for lang in guides.LANGUAGES:
            html = guides.render(lang)
            ids = re.findall(r' id="([^"]+)"', html)
            self.assertEqual(len(ids), len(set(ids)))
            links = set(re.findall(r'<a [^>]*href="#([^"]+)"', html.split('<script>')[0]))
            self.assertFalse(links - set(ids), links - set(ids))
            self.assertNotIn('](', html)
            self.assertNotIn('{{', html)
            self.assertEqual(html, guides.read(guides.output(lang)), 'Run python -m docs.build_guides')

    def test_all_permission_names(self):
        for lang in guides.LANGUAGES:
            source = 'messages.json' if lang == 'ar' else 'messages.en.json'
            labels = json.loads(guides.read(guides.ROOT.parent / source))['permissions']
            page = guides.read(guides.GUIDE / lang / 'permissions.md')
            for key in (*FEATURES, 'everyone', 'owner', 'contact'):
                self.assertIn(labels[key], page)
