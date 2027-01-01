"""البند 177: صفحات مشتركة لكل شاشة أزرار متغيرة العدد."""
from telethon import Button

from utils import localization as i18n

PAGE_SIZE = 20
LIMIT = 4096
pages = {}


def cut(uid, screen, rows):
	"""أزرار الصفحة الحالية ورقمها وعدد الصفحات. الصفحة المحفوظة تُصحّح إذا نقصت العناصر."""
	count = max(1, -(-len(rows) // PAGE_SIZE))
	page = min(max(0, pages.get((uid, screen), 0)), count - 1)
	pages.pop((uid, screen), None)
	if page:
		pages[uid, screen] = page
		if len(pages) > LIMIT:
			pages.pop(next(iter(pages)))
	return rows[page * PAGE_SIZE:(page + 1) * PAGE_SIZE], page, count


def arrows(uid, screen, page, count):
	row = []
	if page:
		row.append(Button.inline(i18n.text(uid, 'paging.previous'), f'page_{screen}_{page - 1}'.encode()))
	if page + 1 < count:
		row.append(Button.inline(i18n.text(uid, 'paging.next'), f'page_{screen}_{page + 1}'.encode()))
	return [row] if row else []


def layout(uid, screen, text, rows, before=(), after=(), width=None):
	shown, page, count = cut(uid, screen, rows)
	if width:
		shown = [shown[i:i + width] for i in range(0, len(shown), width)]
	if count > 1:
		text += '\n' + i18n.text(uid, 'paging.page', page=page + 1, pages=count)
	return text, [*before, *shown, *arrows(uid, screen, page, count), *after]


def reset(uid):
	# القائمة الأم تبدأ من الصفحة الأولى، والرجوع من عنصر يبقي صفحته.
	for key in [key for key in pages if key[0] == uid]:
		pages.pop(key)


async def turn(event, client, screens):
	_, screen, page = event.data.decode().split('_')
	name, _, target = screen.partition('-')
	handler = screens.get(name)
	if not handler:
		return
	pages[event.sender_id, screen] = int(page)
	await handler(event, client, *([int(target)] if target else []))
