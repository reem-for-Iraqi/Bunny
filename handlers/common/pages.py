"""خريطة شاشات الصفحات. أي شاشة جديدة متغيرة العدد تُضاف هنا."""
from telethon import events
from handlers.owner import advanced, members
from handlers.owner import advanced_view, restore_screen
from handlers.user import lists, monitor, mute, paging


async def policy(event, client):
	await advanced.policy_panel(event, client, 'permissions')


async def backups(event, client):
	if advanced_view.authorized(event):
		await restore_screen.restore_panel(event, client, 'restore')


SCREENS = {
	'ready': lists.view_ready_lists, 'custom': lists.view_custom_lists, 'muted': mute.mute_dashboard,
	'monitor': monitor.monitor_dashboard, 'members': members.members_dashboard, 'perms': members.member_permissions,
	'policy': policy, 'backups': backups,
}


def register(bot):
	bot.add_event_handler(lambda e: paging.turn(e, bot, SCREENS), events.CallbackQuery(pattern=br'^page_[a-z]+(?:-[0-9]+)?_[0-9]{1,5}$'))
