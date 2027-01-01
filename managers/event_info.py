"""قراءة واحدة لبيانات الرسالة الواردة."""
from utils.kinds import Event

bot_id = None


def identity(event: Event) -> int | None:
	# البند 85: هوية القناة هوية مستقلة، لا تُنسب إلى شخص ولا تُستبدل بمعرّف مرسل آخر.
	return getattr(event, 'sender_id', None) or getattr(getattr(event, 'sender_chat', None), 'id', None)


class Inbound:
	# البند 92: استخراج واحد لبيانات الحدث، وكل ميزة تطبّق سياستها على هذه القيم بلا قراءة ثانية.
	def __init__(self, event: Event) -> None:
		self.sender_id = getattr(event, 'sender_id', None)
		self.chat_id = event.chat_id
		self.identity = identity(event)
		self.outgoing = bool(getattr(event, 'out', False))
		self.forwarded = bool(getattr(event.message, 'fwd_from', None))
		self.grouped_id = getattr(event.message, 'grouped_id', None)
		self.is_group = bool(getattr(event, 'is_group', False))
		self.bot = bot_message(event)
		self.album = bool(getattr(event, 'parts', None))


def classify(event: Event) -> Inbound:
	return Inbound(event)


def bot_message(event: Event) -> bool:
	# البند 50: رسائل البوت المضمّن تُعامل كعضو عادي، فلا تُسقط هنا؛ يُستثنى فقط الخاص بالبوت نفسه.
	return ((bot_id is not None and event.chat_id == bot_id)
		or getattr(getattr(event, 'chat', None), 'bot', False) is True)
