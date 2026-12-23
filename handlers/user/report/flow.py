from utils import localization as i18n
import re
import secrets
from telethon import Button, types, errors, events, utils
from telethon.tl.functions.messages import ReportRequest
from managers import session_manager
from utils.ui import send_or_edit, set_state, get_state, get_data, get_back_button

async def screen(event, client, text, buttons=None):
	rows = list(buttons or [])
	rows.append(get_back_button(i18n.text(event.sender_id, 'settings.return'), b'main_menu'))
	await send_or_edit(event, client, text, buttons=rows, parse_mode=None)

async def start_report_flow(event, client):
	set_state(event.sender_id, 'report_links', {})
	await screen(event, client, i18n.text(event.sender_id, 'report.link'))

async def handle_links_input(event, client):
	user_id = event.sender_id
	if get_state(user_id) != 'report_links':
		return
	link = (event.raw_text or '').strip()
	match = re.fullmatch(r'https://t\.me/(c/[0-9]{1,16}|[A-Za-z0-9_]{1,32})/([0-9]{1,10})', link)
	if not match or not 0 < int(match[2]) < 2**31 or (match[1].startswith('c/') and not int(match[1][2:])):
		return await screen(event, client, i18n.text(user_id, 'report.invalid'))
	name, number = match.groups()
	target = types.PeerChannel(int(name[2:])) if name.startswith('c/') else '@' + name
	await request(event, client, {'peer': target, 'id': int(number)})
	raise events.StopPropagation

async def request(event, client, data, option=b'', text=''):
	user_id = event.sender_id
	set_state(user_id, None)
	user_client = await session_manager.get_client(user_id)
	if not user_client:
		return await screen(event, client, i18n.text(user_id, 'report.offline'))
	if not isinstance(data['peer'], types.InputPeerChannel):
		target = data['peer']
		try:
			peer = await user_client.get_input_entity(target)
		except Exception:
			peer = None
		if not isinstance(peer, types.InputPeerChannel) or (isinstance(target, types.PeerChannel)
			and utils.get_peer_id(target) != utils.get_peer_id(peer)):
			return await screen(event, client, i18n.text(user_id, 'report.missing'))
		data['peer'] = peer
	try:
		answer = await user_client(ReportRequest(data['peer'], [data['id']], option, text))
	except errors.FloodWaitError as e:
		return await screen(event, client, i18n.text(user_id, 'report.wait', seconds=e.seconds))
	except errors.RPCError:
		return await screen(event, client, i18n.text(user_id, 'report.rejected'))
	except Exception:
		return await screen(event, client, i18n.text(user_id, 'report.unknown'))
	token = secrets.token_hex(6)
	data['token'] = token
	if isinstance(answer, types.ReportResultChooseOption):
		data['options'] = [item.option for item in answer.options]
		set_state(user_id, 'report_option', data)
		rows = [[Button.inline(item.text, f'report_{token}_{i}'.encode())] for i, item in enumerate(answer.options)]
		return await screen(event, client, answer.title, rows)
	if isinstance(answer, types.ReportResultAddComment):
		data.update(option=answer.option, optional=answer.optional)
		set_state(user_id, 'report_comment', data)
		rows = [[Button.inline(i18n.text(user_id, 'report.skip'), f'report_{token}_skip'.encode())]] if answer.optional else []
		return await screen(event, client, i18n.text(user_id, 'report.comment'), rows)
	if isinstance(answer, types.ReportResultReported):
		return await screen(event, client, i18n.text(user_id, 'report.accepted'))
	await screen(event, client, i18n.text(user_id, 'report.unknown'))

async def choose(event, client):
	user_id = event.sender_id
	_, token, choice = event.data.decode().split('_')
	data = get_data(user_id)
	if not data or token != data.get('token'):
		return await event.answer(i18n.text(user_id, 'report.expired'))
	if choice == 'skip':
		if get_state(user_id) == 'report_comment' and data.get('optional'):
			await request(event, client, data, data['option'])
	elif get_state(user_id) == 'report_option' and int(choice) < len(data['options']):
		await request(event, client, data, data['options'][int(choice)])

async def comment(event, client):
	if get_state(event.sender_id) == 'report_comment' and event.raw_text:
		data = get_data(event.sender_id)
		await request(event, client, data, data['option'], event.raw_text)
