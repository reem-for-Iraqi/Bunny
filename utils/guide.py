"""Build the in-chat guide from the same bilingual Markdown as the offline guide."""
import re
from functools import lru_cache
from html import escape, unescape
from pathlib import Path
from typing import Any

from database import db, models
from utils import localization as i18n

ROOT = Path(__file__).resolve().parents[1] / 'docs' / 'guide' / 'source'
# One ordered directory for the reader and editor. Stable page IDs keep saved edits.
GROUPS = {
	'settings': ('start.settings_btn', ('language', 'interval', 'random', 'reply_status', 'mute_reply', 'transfer_warning', 'online')),
	'lists': ('start.lists_btn', ('new', 'choose', 'private', 'edit', 'remove_list', 'global')),
	'account': ('guide.account', ('stop', 'pause', 'logout')),
	'chats': ('guide.chats', ('former', 'exclude', 'person', 'mine')),
	'admin': ('advanced.title', ('members', 'permissions', 'advanced', 'restore', 'health', 'halt')),
}
OWNER = {'global', *GROUPS['admin'][1]}
PARENT = {slug: group for group, (_, slugs) in GROUPS.items() for slug in slugs}
PUBLIC = tuple(slug for slug in PARENT if slug not in OWNER)
TITLES = {
	'transfer_warning': 'block_transfer.title', 'online': 'settings.keep_online', 'new': 'lists.create', 'choose': 'lists.choose_ready',
	'private': 'lists.custom_lists', 'edit': 'lists.add_items', 'remove_list': 'lists.delete',
	'global': 'lists.create_ready', 'stop': 'start.stop_all_btn', 'pause': 'start.toggle_off_btn',
	'logout': 'start.logout_btn', 'former': 'block_transfer.contact', 'exclude': 'permissions.exclude',
	'mine': 'permissions.delete_own', 'person': 'owner.cmd_btn_deluser', 'members': 'start.manage_members_btn',
	'permissions': 'advanced.permissions', 'advanced': 'advanced.save', 'restore': 'advanced.restore',
	'health': 'advanced.health', 'halt': 'advanced.stop',
}
COMMANDS = {'stop': 'stop_keyword', 'delexclude': 'delete_exclude_keyword', 'delme': 'delete_me_keyword', 'deluser': 'delete_user_keyword'}


def label(lang: str, key: str) -> str:
	group, name = key.split('.')
	return i18n.messages[lang][group][name].rstrip(':')


def directory(lang: str, owner: int) -> dict[str, tuple[str, tuple[Any, ...]]]:
	result = {}
	for group, (key, features) in GROUPS.items():
		visible = tuple(slug for slug in features if owner or slug not in OWNER)
		if visible:
			result[group] = (label(lang, key), visible)
	return result


@lru_cache(maxsize=48)
def source(lang: str, slug: str) -> str:
	markdown = i18n.names(lang, (ROOT / lang / (slug + '.md')).read_text(encoding='utf-8'))
	body = markdown.split('\n# ', 1)[1].split('\n', 1)[1]
	body = re.split(r'^## (?:اقرأ أيضًا|Related guides)\s*$', body, flags=re.M)[0]
	return re.sub(r'\[([^\]]+)\]\([\w-]+\.md\)', r'\1', body).strip()


def steps(lang: str, slug: str) -> list[str]:
	return re.findall(r'^\d+\. (.+)$', source(lang, slug), re.M)


@lru_cache(maxsize=2)
def bodies(lang: str) -> dict[str, str]:
	if lang not in ('ar', 'en'):
		raise ValueError('Unknown language')
	result = {key: source(lang, key) for key in ('exclude', 'person', 'mine')}
	result.update({key: i18n.names(lang, text) for key, text in i18n.messages[lang]['guide_summary'].items()})
	result['transfer_warning'] = i18n.messages[lang]['settings']['warning']
	ready, private, check = steps(lang, 'choose')
	add, item, remove, after = steps(lang, 'edit')
	_, pause, logout, verify = steps(lang, 'logout')
	result.update(choose=ready + '\n' + check, private=private + '\n' + check,
		edit=add, remove_list=item + '\n' + remove + '\n' + after, pause=pause, logout=logout + '\n' + verify)
	result['interval'] = steps(lang, 'speed')[0]
	result['mute_reply'] = steps(lang, 'mute')[0]
	return result


def originals(lang: str) -> dict[str, tuple[str, str]]:
	texts = bodies(lang).copy()
	settings = i18n.messages[lang]['settings']
	texts['language'] = '\n'.join(settings[k] for k in ('choose', 'arabic', 'english'))
	texts['random'] = '\n'.join(settings[k] for k in ('random_off', 'random_on'))
	texts['reply_status'] = '\n'.join(settings[k] for k in ('status_continuous', 'status_interaction'))
	return {slug: (label(lang, TITLES.get(slug, 'settings.' + slug)), texts[slug]) for slug in PARENT}


async def pages(lang: str, owner: int) -> dict[str, tuple[str, str]]:
	rows = await db.fetchall('SELECT page, body FROM guide_overrides WHERE language=?', (lang,))
	changes: dict[Any, Any] = dict(rows)
	return {slug: (title, changes.get(slug, body))
		for slug, (title, body) in originals(lang).items() if owner or slug in PUBLIC}


async def save(lang: str, slug: str, body: str | None) -> None:
	if slug not in originals(lang):
		raise ValueError('Unknown section')
	if body is None:
		await db.execute('DELETE FROM guide_overrides WHERE language=? AND page=?', (lang, slug))
	else:
		await db.execute('INSERT INTO guide_overrides(language,page,body) VALUES (?,?,?) '
			'ON CONFLICT(language,page) DO UPDATE SET body=excluded.body', (lang, slug, body))


def render_line(line: str, commands: dict[str, Any]) -> str:
	def code(text: str) -> str:
		name, space, suffix = text.partition(' ')
		value = commands.get(COMMANDS.get(name, '')) or name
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


def content(body: str, commands: dict[str, Any]) -> str:
	return '\n'.join(render_line(line.strip(), commands) for line in body.splitlines()
		if line.strip() and line != '> [!WARNING]')


def document(groups: dict[str, tuple[str, tuple[Any, ...]]], sections: dict[str, tuple[str, str]], commands: dict[str, Any], labels: dict[str, str]) -> str:
	title = escape(labels['title'])
	index = escape(labels['index'])
	blocks = [f'<a name="top"></a><h1>{title}</h1>']
	for group, (name, _) in groups.items():
		blocks.append(f'<p><a href="#{group}">{escape(name)}</a></p>')
	for group, (name, slugs) in groups.items():
		blocks.append(f'<a name="{group}"></a><details><summary>{escape(name)}</summary>')
		for slug in slugs:
			feature, body = sections[slug]
			blocks.append(f'<details><summary>{escape(feature)}</summary>')
			blocks.append(content(body, commands))
			blocks.append('</details>')
		blocks.append(f'<p><a href="#top">{index}</a></p></details>')
	return '\n'.join(blocks)


async def render(lang: str, owner: int, labels: dict[str, str], draft: tuple[str, str | None] | None = None) -> str:
	sections = await pages(lang, owner)
	if draft:
		slug, body = draft
		title, original = originals(lang)[slug]
		sections[slug] = (title, original if body is None else body)
	commands = await models.get_commands() or {}
	if owner and 'stop' in sections:
		sections['stop'] = (label(lang, 'advanced.mine'), sections['stop'][1])
	html = document(directory(lang, owner), sections, commands, labels)
	if draft:
		# Count the entire resulting guide, including headings, index and return links.
		if len(unescape(re.sub(r'<[^>]+>', '', html))) > 32768 or len(re.findall(r'<(?:p|h[1-6]|details|a name=)', html)) > 490:
			raise ValueError('Guide too long')
		title, body = sections[slug]
		return '<h1>' + escape(labels['preview']) + '</h1><h2>' + escape(title) + '</h2>' + content(body, commands)
	return html
