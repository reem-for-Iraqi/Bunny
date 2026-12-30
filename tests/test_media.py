import json

from database import media
from tests.support import Case


class Paths(Case):
	async def test_album_parts_are_traversed(self):
		# R11: ألبوم من جزأين يُرجع مساريه، والعناصر المشوّهة تُرفض بلا انهيار.
		content = json.dumps([
			{'parts': [{'file_path': 'data/media/2/a.jpg'}, {'file_path': 'data/media/2/b.jpg'}]},
			{'file_path': 'data/media/2/c.jpg'},
			'malformed',
			{'parts': ['bad', {'file_path': 'data/media/2/d.jpg'}]},
		])
		found = [path.name for path in media.paths(content)]
		self.assertEqual(found, ['a.jpg', 'b.jpg', 'c.jpg', 'd.jpg'])
