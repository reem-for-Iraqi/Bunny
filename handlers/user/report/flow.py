from utils import localization as i18n
import re
import secrets
import logging
from telethon import Button, types, errors, events, utils
from telethon.tl.functions.messages import ReportRequest
from managers import session_manager, process_manager
from handlers.user.report import REPORT_COMMENT, REPORT_LINKS, REPORT_REASON
from utils.ui import send_or_edit, set_state, get_state, get_data, get_back_button
import config

REPORT_PROCESS_KEY = -998
LINK = re.compile(r'https://t\.me/(c/[0-9]{1,16}|[A-Za-z0-9_]{1,32})/([0-9]{1,10})')
CALLBACK = re.compile(r'report_(opt|skip)_([0-9a-f]{12})(?:_([0-9]{1,4}))?')


def parse_link(line):
	match = LINK.fullmatch(line)
	if not match:
		return None
	name, number = match.groups()
	message = int(number)
	if not 0 < message < 2 ** 31 or (name.startswith('c/') and not int(name[2:])):
		return None
	return name, message


def link_of(name, message):
	return f'https://t.me/{name}/{message}'


def unique(text):
	lines = []
	for line in (text or '').splitlines():
		line = line.strip()
		if line and line not in lines:
			lines.append(line)
	return lines


def preview(items, limit=10):
	shown = list(items[:limit])
	if len(items) > limit:
		shown.append('…')
	return '\n'.join(shown)


def stopped_text(user_id, ids, reason, sent=True):
	# البند 42 مع R08: التقرير يبيّن المُرسل والمؤكد وغير المعروف، والخطأ المحلي قبل الإرسال ليس طلباً مُرسلاً.
	return i18n.text(user_id, 'report.stopped', msgs=len(ids), done=0, sent=1 if reason and sent else 0,
		unknown=1 if reason else 0, total=max(1, int(config.REPORT_MAX_COUNT)), error=reason)


async def screen(event, client, text, buttons=None):
	rows = list(buttons or [])
	rows.append(get_back_button(i18n.text(event.sender_id, 'report.cancel_btn'), b'main_menu'))
	await send_or_edit(event, client, text, buttons=rows, parse_mode=None)


async def discard(event):
	try:
		await event.delete()
	except Exception:
		pass


async def start_report_flow(event, client):
	user_id = event.sender_id
	await event.answer()
	set_state(user_id, REPORT_LINKS, {'links': []})
	await screen(event, client, i18n.text(user_id, 'report.ask_links'))


async def handle_links_input(event, client):
	user_id = event.sender_id
	if get_state(user_id) != REPORT_LINKS:
		return
	await discard(event)
	data = get_data(user_id)
	links = data.setdefault('links', [])
	lines = unique(event.message.text)
	bad = []
	for line in lines:
		parsed = parse_link(line)
		if not parsed:
			bad.append(line)
		elif parsed not in links:
			links.append(parsed)
	if not lines:
		await screen(event, client, i18n.text(user_id, 'report.ask_links'))
	elif bad:
		await screen(event, client, i18n.text(user_id, 'report.invalid_links', link=preview(bad)))
	else:
		await resolve(event, client, data)
	raise events.StopPropagation


async def resolve_channel(user_client, name):
	target = types.PeerChannel(int(name[2:])) if name.startswith('c/') else '@' + name
	try:
		peer = await user_client.get_input_entity(target)
	except Exception:
		return None
	if not isinstance(peer, types.InputPeerChannel):
		return None
	if isinstance(target, types.PeerChannel) and utils.get_peer_id(target) != utils.get_peer_id(peer):
		return None
	return peer


async def resolve(event, client, data):
	user_id = event.sender_id
	user_client = await session_manager.get_client(user_id)
	if not user_client:
		set_state(user_id, None)
		return await screen(event, client, i18n.text(user_id, 'report.no_session'))
	peers, items, failed = {}, [], []
	for name, message in data['links']:
		peer = await resolve_channel(user_client, name)
		if peer is None:
			failed.append(link_of(name, message))
			continue
		peer_id = utils.get_peer_id(peer)
		peers[peer_id] = peer
		items.append((peer_id, message))
	if failed:
		data['links'] = [link for link in data['links'] if link_of(*link) not in failed]
		return await screen(event, client, i18n.text(user_id, 'report.no_access', link=preview(failed)))
	if len(peers) > 1:
		data['links'] = []
		return await screen(event, client, i18n.text(user_id, 'report.mixed'))
	ids = []
	for _, message in items:
		if message not in ids:
			ids.append(message)
	if len(ids) > config.REPORT_MAX_LINKS:
		data['links'] = []
		return await screen(event, client, i18n.text(user_id, 'report.many', max=config.REPORT_MAX_LINKS))
	data.update(links=[], peer=peers.popitem()[1], ids=ids, path=[], final=b'',
		token=secrets.token_hex(6))
	await probe_report_options(event, client, user_client, data)


async def submit_report(event, client, user_client, data, option=b'', text=''):
	user_id = event.sender_id
	# R08: ما يُرسل فعلاً يُسجَّل، فالتأكيد دليل على هذا النطاق وحده.
	data['submitted'] = [data['ids'][0]]
	sent = True
	try:
		return await user_client(ReportRequest(data['peer'], [data['ids'][0]], option, text))
	except errors.FloodWaitError as e:
		logging.warning('Report submit failed: %s: %s seconds', type(e).__name__, e.seconds)
		reason = i18n.text(user_id, 'report.wait', seconds=e.seconds)
	except errors.RPCError as e:
		logging.warning('Report submit failed: %s', type(e).__name__)
		reason = i18n.text(user_id, 'report.rejected')
	except Exception as e:
		# R08: خطأ محلي قبل الإرسال لا يُسمّى طلباً مُرسلاً؛ النتيجة تبقى غير معروفة.
		logging.warning('Report submit failed: %s', type(e).__name__)
		reason = i18n.text(user_id, 'report.unknown')
		# R08: المهلة بعد الإرسال تبقى غير معروفة ولا تُعاد تلقائياً؛ وغيرها خطأ محلي قبل الإرسال.
		sent = isinstance(e, TimeoutError)
	set_state(user_id, None)
	await screen(event, client, stopped_text(user_id, data['ids'], reason, sent))
	return None


async def probe_report_options(event, client, user_client, data):
	answer = await submit_report(event, client, user_client, data)
	if answer is None:
		return
	await advance_report(event, client, data, answer)


async def advance_report(event, client, data, answer):
	user_id = event.sender_id
	if isinstance(answer, types.ReportResultChooseOption):
		token = secrets.token_hex(6)
		data.update(token=token, options=[item.option for item in answer.options])
		set_state(user_id, REPORT_REASON, data)
		rows = [[Button.inline(item.text, f'report_opt_{token}_{index}'.encode())]
			for index, item in enumerate(answer.options)]
		return await screen(event, client, i18n.text(user_id, 'report.choose_type'), rows)
	if isinstance(answer, types.ReportResultAddComment):
		data.update(option=answer.option, final=answer.option, optional=bool(answer.optional))
		set_state(user_id, REPORT_COMMENT, data)
		rows = []
		if answer.optional:
			rows.append([Button.inline(i18n.text(user_id, 'report.skip_btn'), f'report_skip_{data["token"]}'.encode())])
		key = 'report.ask_message_optional' if answer.optional else 'report.ask_message'
		return await screen(event, client, i18n.text(user_id, key), rows)
	if isinstance(answer, types.ReportResultReported):
		# البند 42 مع R08: التأكيد النهائي دليل على ما أُرسل فعلاً وحده، ولا يُعاد إرسال المؤكد.
		scope = list(data.get('submitted') or data['ids'][:1])
		confirmed = data.setdefault('confirmed_ids', [])
		for mid in scope:
			if mid not in confirmed:
				confirmed.append(mid)
		remaining = [mid for mid in data['ids'] if mid not in confirmed]
		data['confirmed'] = True
		set_state(user_id, None)
		if not remaining:
			# R08: لا عمل مصرّح متبقٍ، فتُعرض النتيجة النهائية بلا عامل جديد.
			from handlers.user.report.task import summary
			progress = {'done': len(confirmed), 'total': max(1, int(config.REPORT_MAX_COUNT)),
				'msgs': len(data['ids']), 'sent': 1, 'unknown': 0}
			return await screen(event, client, summary(user_id, 'report.done', progress))
		data['ids'] = remaining
		return await launch(event, client, data)
	return await screen(event, client, i18n.text(user_id, 'report.unknown'))


def pressed(event, state, action, data):
	match = CALLBACK.fullmatch((event.data or b'').decode())
	if not match or match[1] != action or match[2] != data.get('token'):
		return None
	if get_state(event.sender_id) != state:
		return None
	return int(match[3] or 0)


async def choose(event, client):
	user_id = event.sender_id
	data = get_data(user_id)
	index = pressed(event, REPORT_REASON, 'opt', data)
	if index is None or index >= len(data.get('options', [])):
		return await event.answer(i18n.text(user_id, 'report.expired'))
	await event.answer()
	set_state(user_id, None)
	user_client = await session_manager.get_client(user_id)
	if not user_client:
		return await screen(event, client, i18n.text(user_id, 'report.no_session'))
	option = data['options'][index]
	data.update(path=data.get('path', []) + [option])
	if data.get('confirmed'):
		return await launch(event, client, data)
	answer = await submit_report(event, client, user_client, data, option)
	if answer is None:
		return
	await advance_report(event, client, data, answer)


async def skip(event, client):
	user_id = event.sender_id
	data = get_data(user_id)
	if pressed(event, REPORT_COMMENT, 'skip', data) is None or not data.get('optional'):
		return await event.answer(i18n.text(user_id, 'report.expired'))
	await event.answer()
	set_state(user_id, None)
	data['comment'] = ''
	await launch(event, client, data)


async def comment(event, client):
	user_id = event.sender_id
	if get_state(user_id) != REPORT_COMMENT:
		return
	await discard(event)
	data = get_data(user_id)
	data['comment'] = (event.message.text or '').strip()
	set_state(user_id, None)
	await launch(event, client, data)
	raise events.StopPropagation


async def launch(event, client, data):
	user_id = event.sender_id
	error = process_manager.unavailable(user_id, REPORT_PROCESS_KEY)
	if error:
		return await screen(event, client, i18n.text(user_id, error))
	from handlers.user.report.task import progress_text, run_report_task
	buttons = [[Button.inline(i18n.text(user_id, 'report.stop_btn'), b'report_stop')]]
	progress = await send_or_edit(event, client,
		progress_text(user_id, {'done': 0, 'total': config.REPORT_MAX_COUNT, 'msgs': len(data['ids'])}),
		buttons=buttons, parse_mode=None)
	if not progress:
		return
	started = await process_manager.start(user_id, REPORT_PROCESS_KEY, 'report',
		run_report_task(client, user_id, data, progress.id))
	if not started:
		await screen(event, client, i18n.text(user_id, 'tasks.busy'))


async def stop(event, client):
	await event.answer()
	await process_manager.stop(event.sender_id, REPORT_PROCESS_KEY)
