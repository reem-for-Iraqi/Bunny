"""خريطة شاشات الصفحات. أي شاشة جديدة متغيرة العدد تُضاف هنا."""
from telethon import events

from handlers.owner import advanced, advanced_view, members, restore_screen
from handlers.user import list_contents, lists, monitor, mute, paging
from utils.kinds import Client, Event


async def policy(event: Event, client: Client) -> None:
	await advanced.policy_panel(event, client, 'permissions')


async def backups(event: Event, client: Client) -> None:
	if advanced_view.authorized(event):
		await restore_screen.restore_panel(event, client, 'restore')


SCREENS = {
	'ready': lists.view_ready_lists, 'custom': lists.view_custom_lists, 'items': list_contents.view_items, 'muted': mute.mute_dashboard,
	'monitor': monitor.monitor_dashboard, 'members': members.members_dashboard, 'perms': members.member_permissions,
	'policy': policy, 'backups': backups,
}


def register(bot: Client) -> None:
	bot.add_event_handler(lambda e: paging.turn(e, bot, SCREENS), events.CallbackQuery(pattern=br'^page_[a-z]+(?:-[0-9]+)?_[0-9]{1,5}$'))
