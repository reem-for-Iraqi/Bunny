"""Build the in-chat guide from the same bilingual Markdown as the offline guide."""
from functools import lru_cache
from html import escape, unescape
from pathlib import Path
import re

from database import db, models

ROOT = Path(__file__).resolve().parents[1] / 'docs' / 'guide'
PUBLIC = ('logout', 'new', 'choose', 'edit', 'stop', 'online', 'former', 'exclude', 'mine')
OWNER = ('members', 'advanced', 'permissions')
COMMANDS = {'stop': 'stop_keyword', 'delexclude': 'delete_exclude_keyword', 'delme': 'delete_me_keyword'}


@lru_cache(maxsize=2)
def originals(lang):
	if lang not in ('ar', 'en'):
		raise ValueError('Unknown language')
	pages = {}
	for slug in PUBLIC + OWNER:
		source = (ROOT / lang / (slug + '.md')).read_text(encoding='utf-8')
		title, body = source.split('\n# ', 1)[1].split('\n', 1)
		body = re.split(r'^## (?:اقرأ أيضًا|Related guides)\s*$', body, flags=re.M)[0]
		body = re.sub(r'\[([^\]]+)\]\([\w-]+\.md\)', r'\1', body)
		pages[slug] = title.strip(), body.strip()
	return pages


async def pages(lang, owner):
	rows = await db.fetchall('SELECT page, body FROM guide_overrides WHERE language=?', (lang,))
	changes = dict(rows)
	return {slug: (title, changes.get(slug, body))
		for slug, (title, body) in originals(lang).items() if owner or slug in PUBLIC}


async def save(lang, slug, body):
	if slug not in originals(lang):
		raise ValueError('Unknown section')
	if body is None:
		await db.execute('DELETE FROM guide_overrides WHERE language=? AND page=?', (lang, slug))
	else:
		await db.execute('INSERT INTO guide_overrides(language,page,body) VALUES (?,?,?) '
			'ON CONFLICT(language,page) DO UPDATE SET body=excluded.body', (lang, slug, body))


def render_line(line, commands):
	def code(text):
		name, space, suffix = text.partition(' ')
		value = commands.get(COMMANDS.get(name)) or name
		return '<code>' + escape(value + space + suffix) + '</code>'

	tag = 'p'
	if line.startswith('## '):
		tag, line = 'h3', line[3:]
	elif line.startswith('**') and line.endswith('**'):
		tag, line = 'h4', line[2:-2]
	line = line.removeprefix('> ')
	parts = re.split(r'(`[^`]+`)', line)
	html = ''.join(code(part[1:-1]) if i % 2 else escape(part)
		for i, part in enumerate(parts))
	return f'<{tag}>{html}</{tag}>'


def content(body, commands):
	return '\n'.join(render_line(line.strip(), commands) for line in body.splitlines()
		if line.strip() and line != '> [!WARNING]')


def document(sections, commands, labels):
	title = escape(labels['title'])
	index = escape(labels['index'])
	blocks = [f'<a name="top"></a><h1>{title}</h1>']
	for slug, (name, _) in sections.items():
		blocks.append(f'<p><a href="#{slug}">{escape(name)}</a></p>')
	for slug, (name, body) in sections.items():
		blocks.append(f'<a name="{slug}"></a><details><summary>{escape(name)}</summary>')
		blocks.append(content(body, commands))
		blocks.append(f'<p><a href="#top">{index}</a></p></details>')
	return '\n'.join(blocks)


async def render(lang, owner, labels, draft=None):
	sections = await pages(lang, owner)
	if draft:
		slug, body = draft
		title, original = originals(lang)[slug]
		sections[slug] = (title, original if body is None else body)
	commands = await models.get_commands() or {}
	html = document(sections, commands, labels)
	if draft:
		# Count the entire resulting guide, including headings, index and return links.
		if len(unescape(re.sub(r'<[^>]+>', '', html))) > 32768 or html.count('<p>') + html.count('<h') + 4 * len(sections) > 490:
			raise ValueError('Guide too long')
		title, body = sections[slug]
		return '<h1>' + escape(labels['preview']) + '</h1><h2>' + escape(title) + '</h2>' + content(body, commands)
	return html
