"""JSON-safe Telegram document metadata for new list entries."""
from base64 import b64decode, b64encode
from typing import Any

from telethon import types as t

ATTRIBUTES = {
	'video': t.DocumentAttributeVideo,
	'audio': t.DocumentAttributeAudio,
	'animated': t.DocumentAttributeAnimated,
	'image': t.DocumentAttributeImageSize,
	'filename': t.DocumentAttributeFilename,
}


def describe(message: Any) -> dict[str, dict[str, Any]]:
	doc = message.document
	if not isinstance(doc, t.Document):
		return {}
	info = {'mime': doc.mime_type}
	for attr in doc.attributes:
		if isinstance(attr, t.DocumentAttributeSticker):
			group = attr.stickerset
			if isinstance(group, t.InputStickerSetID):
				info['pack'] = [group.id, group.access_hash]
			elif isinstance(group, t.InputStickerSetShortName):
				info['short_name'] = group.short_name
			continue
		for key, cls in ATTRIBUTES.items():
			if isinstance(attr, cls):
				fields = {k: v for k, v in attr.to_dict().items() if k != '_' and v is not None}
				if 'waveform' in fields:
					fields['waveform'] = b64encode(fields['waveform']).decode('ascii')
				info[key] = fields
	return {'document': info}


def sticker(item: dict[str, Any], info: dict[str, Any]) -> Any:
	group = t.InputStickerSetEmpty()
	if info.get('pack'):
		group = t.InputStickerSetID(*info['pack'])
	elif info.get('short_name'):
		group = t.InputStickerSetShortName(info['short_name'])
	return t.DocumentAttributeSticker(alt=item.get('alt', ''), stickerset=group)


def upload_options(item: dict[str, Any]) -> dict[str, Any]:
	info = item.get('document', {})
	options: dict[str, Any] = {}
	attrs = []
	for key, cls in ATTRIBUTES.items():
		if key in info:
			fields = dict(info[key])
			if key == 'audio' and 'waveform' in fields:
				fields['waveform'] = b64decode(fields['waveform'], validate=True)
			attrs.append(cls(**fields))
	if item['type'] == 'sticker':
		attrs.append(sticker(item, info))
	elif item['type'] == 'voice':
		options['voice_note'] = True
	if info:
		options['mime_type'] = info['mime']
		options['force_document'] = not any(k in info for k in ('video', 'animated', 'audio')) and item['type'] == 'media'
	if 'video' in info and 'animated' not in info and item['type'] == 'media':
		options['nosound_video'] = True
	if attrs:
		options['attributes'] = attrs
	return options
