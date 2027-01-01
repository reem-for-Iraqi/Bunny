from telethon import events

from handlers.user.report import REPORT_COMMENT, REPORT_LINKS, flow
from utils.kinds import Client
from utils.ui import get_state


def register_report_handlers(bot: Client) -> None:
	bot.add_event_handler(lambda e: flow.start_report_flow(e, bot), events.CallbackQuery(data=b'report_start'))
	bot.add_event_handler(lambda e: flow.choose(e, bot), events.CallbackQuery(pattern=b'^report_opt_[0-9a-f]{12}_[0-9]{1,4}$'))
	bot.add_event_handler(lambda e: flow.skip(e, bot), events.CallbackQuery(pattern=b'^report_skip_[0-9a-f]{12}$'))
	bot.add_event_handler(lambda e: flow.stop(e, bot), events.CallbackQuery(data=b'report_stop'))
	bot.add_event_handler(lambda e: flow.handle_links_input(e, bot), events.NewMessage(func=lambda e: get_state(e.sender_id) == REPORT_LINKS))
	bot.add_event_handler(lambda e: flow.comment(e, bot), events.NewMessage(func=lambda e: get_state(e.sender_id) == REPORT_COMMENT))
