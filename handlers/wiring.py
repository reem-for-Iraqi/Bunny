"""تنفيذ ما تطلبه الإدارة من الميزات، كما هو معرّف في managers/features.py."""
from collections.abc import MutableMapping
from typing import Any

import config
from handlers.user import client_events, draft_downloads, list_albums, list_editor, mute, mute_incoming, reply_target, transfer_catchup
from handlers.user.delete import commands as deletion
from utils.kinds import Client


def attach(client: Client, user_id: int) -> None:
	client_events.register_user_client_handlers(client, user_id)


def catch_up(client: Client, user_id: int) -> Any:
	return transfer_catchup.start(client, user_id)


def forget_account(user_id: int) -> None:
	client_events.forget_account(user_id)
	list_albums.drop_account(user_id)
	# R16: حالة مرجع الرد تتبع الحساب، فتُفرغ معه.
	reply_target.drop_account(user_id)


async def clear_queues(user_id: int) -> None:
	await mute_incoming.clear_queues(user_id)


def forget_ranges(user_id: int | None) -> None:
	"""بدايات نطاق الحذف لحساب واحد، أو لكل الأعضاء دون المالك عند None."""
	for key in list(deletion.range_starts):
		if key[0] == user_id or (user_id is None and key[0] != config.OWNER_ID):
			deletion.forget(key)


def refresh_hooks() -> None:
	client_events.refresh_hooks()


def revoke_mutes(feature: str, only: int | None = None) -> None:
	mute_incoming.revoke(feature, only=only)


async def recheck_mutes(user_id: int, client: Client) -> int:
	return await mute.recheck_muted_chats(user_id, client)


async def stop_drafts() -> None:
	await draft_downloads.stop_all()


def editors() -> set[int]:
	return list_editor.editing


def recent_events() -> MutableMapping[Any, float]:
	return client_events.seen
