"""Offline checks for guide navigation, translation coverage and generated HTML."""
import json
import re
import unittest
from unittest.mock import patch

from docs import build_guides as guides
from managers.permissions import FEATURES
from utils import guide
from utils import localization as i18n


class GuideTests(unittest.TestCase):
    def test_local_links(self):
        root = guides.ROOT.parent
        for path in [root / 'README.md', *guides.ROOT.rglob('*.md')]:
            if guides.SOURCE in path.parents:
                continue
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

    def test_pages_are_current_and_names_come_from_the_bot(self):
        for lang in guides.LANGUAGES:
            built = guides.pages(lang)
            self.assertEqual(set(built), set((guides.GUIDE / lang).glob('*.md')))
            for path, text in built.items():
                self.assertEqual(text, guides.read(path), f'{path.name}: run python -m docs.build_guides')
                self.assertIsNone(i18n.NAME.search(text))
            with patch.dict(i18n.messages[lang]['settings'], status_interaction='Renamed:'), patch.dict(i18n.messages['ar']['settings'], status_interaction='Renamed:'):
                self.assertIn('Renamed', guides.page(lang, 'reply.md'))
                self.assertNotIn('Renamed:', guides.page(lang, 'reply.md'))

    def test_arabic_quotes_hold_no_handwritten_button_name(self):
        names = {i18n.name('ar', f'{group}.{key}') for group, texts in i18n.messages['ar'].items() for key, text in texts.items() if isinstance(text, str)}
        for path in (guides.SOURCE / 'ar').glob('*.md'):
            self.assertFalse(names & set(re.findall('«([^»]+)»', guides.read(path))), path.name)

    def test_guide_inside_the_bot_uses_live_names(self):
        for lang in guides.LANGUAGES:
            guide.bodies.cache_clear()
            guide.source.cache_clear()
            self.addCleanup(guide.bodies.cache_clear)
            self.addCleanup(guide.source.cache_clear)
            with patch.dict(i18n.messages[lang]['lists'], save='Renamed', set_active='Chosen'):
                text = ' '.join(guide.bodies(lang).values())
            self.assertIsNone(i18n.NAME.search(text))
            self.assertIn('Renamed', guide.source(lang, 'edit'))
            self.assertIn('Chosen', guide.bodies(lang)['new'])

    def test_unknown_name_stops_the_build(self):
        with self.assertRaises(KeyError):
            i18n.names('ar', '{lists.missing}')
        self.assertEqual(i18n.names('en', '{lists.save|ar} {lists.save} {x}'), 'Save (حفظ) Save {x}')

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
            for key in (*FEATURES, 'owner', 'contact'):
                self.assertIn(labels[key], page)
