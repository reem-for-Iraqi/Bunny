import re
from collections import Counter
from functools import lru_cache
from typing import Any


def normalize(value: str) -> str:
	return (value or '').strip().lower()

def parse_count_arg(clean_text: str, keyword: str) -> int | None:
	if not keyword or not clean_text.startswith(keyword):
		return None
	rest = clean_text[len(keyword):]
	if not rest or not rest[0].isspace():
		return None
	arg = rest.strip()
	if len(arg) > 19 or not arg.isdecimal():
		return None
	val = int(arg)
	return val if val > 0 else None

def in_url(text: str, index: int) -> bool:
	# البند 103: أي / داخل رابط ليس فاصلاً للاحقة.
	start = index
	while start > 0 and not text[start - 1].isspace():
		start -= 1
	return text[start:index].lower().startswith('http')


def find_symbol(text: str, symbol: str, start: int = 0) -> int:
	# البند 103: // تعني / حرفياً، والرابط لا يُقرأ فاصلاً؛ البند 148: البحث يبدأ بعد البادئة كاملة.
	if not symbol:
		return -1
	index = start
	pattern = re.compile(re.escape(symbol), re.I)
	while True:
		match = pattern.search(text, index)
		if not match:
			return -1
		index = match.start()
		if pattern.match(text, match.end()):
			index += len(symbol) * 2
			continue
		if symbol == '/' and in_url(text, index):
			index += 1
			continue
		return index


def unescape(text: str) -> str:
	# البند 103: // تعني / حرفياً خارج الروابط فقط، فالرابط يبقى كما هو.
	result, index = [], 0
	while index < len(text):
		if text.startswith('//', index) and not in_url(text, index):
			result.append('/')
			index += 2
			continue
		result.append(text[index])
		index += 1
	return ''.join(result)


def overlap(cmds: dict[str, Any]) -> bool:
	# البند 148: رموز البداية والنهاية المتداخلة تُنبَّه عند الحفظ دون منعها.
	prefix = (cmds.get('prefix_symbol') or '').strip()
	suffix = (cmds.get('suffix_symbol') or '').strip()
	return bool(prefix and suffix and (prefix.startswith(suffix) or suffix.startswith(prefix)))


def accepts(cmds: dict[str, str], key: str, text: str) -> bool:
	word = cmds.get(key)
	if not word:
		return False
	if text == word:
		return True
	if key in ('delete_keyword', 'delete_me_keyword', 'delete_user_keyword'):
		return parse_count_arg(text, word) is not None
	if key in ('repeat_keyword', 'mention_keyword'):
		return text.startswith(word + ' ')
	if key == 'start_keyword':
		return any(cmds.get(sym) and text.startswith(word + cmds[sym]) for sym in ('prefix_symbol', 'suffix_symbol'))
	return False

def ambiguous(cmds: dict[str, str], text: str) -> bool:
	return sum(accepts(cmds, key, text) for key in cmds if key.endswith('_keyword')) > 1

def conflicts(cmds: dict[str, Any]) -> frozenset[str]:
	items = tuple((k, normalize(v)) for k, v in cmds.items() if k.endswith(('_keyword', '_symbol')))
	return detect(items)

@lru_cache(maxsize=8)
def detect(items: tuple[tuple[str, str], ...]) -> frozenset[str]:
	words = dict(items)
	bad = {v for v, n in Counter(words.values()).items() if n > 1 or not v}
	for key, word in words.items():
		if not key.endswith('_keyword'):
			continue
		if ambiguous(words, word):
			bad.add(word)
		if key == 'start_keyword':
			for symbol in ('prefix_symbol', 'suffix_symbol'):
				prefix = word + words.get(symbol, '')
				if ambiguous(words, prefix) or ambiguous(words, prefix + '1'):
					bad.add(word)
	return frozenset(bad)
