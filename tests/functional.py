"""Run all tests and report functional evidence. Usage: python -m tests.functional"""
import argparse
import re
import unittest

# Existing regression tests use module.method. New tests carry F numbers in their names.
EVIDENCE = {
	2: 'language.membership_only language.no_contact_link_when_unconfigured',
	3: 'login.steps login.other_account login.two_step',
	4: 'login.cancelled_by_menu_and_stop login.expired_code',
	5: 'events.reconnect database.session_label_upgrade',
	7: 'events.logout',
	8: 'lifecycle_v15.logout_cancels',
	9: 'bunny.refresh',
	12: 'controls.pause',
	13: 'database.membership',
	16: 'safety.unconfirmed_purge_retains_records',
	18: 'permissions.all_features_default_and_owner permissions.owner_panel_and_persistence',
	19: 'permissions.denial_while_in_form',
	20: 'permissions.owner_panel_and_persistence',
	21: 'permissions.private_notice_throttled',
	24: 'language.recipients lifecycle_v15.private_no_alert',
	29: 'safety.cancelled_list_save_protects_committed_media',
	30: 'lifecycle_v15.failed_transaction',
	33: 'language.restart language.parallel_dashboards',
	39: 'commands_v16.exact_field_count_and_forwarded_configuration',
	40: 'commands_v16.conflict',
	41: 'commands_v16.bot_and_forwarded_messages_never_dispatch',
	42: 'controls.repeat',
	44: 'reliability.untargeted_continuous',
	45: 'reliability.replacement reliability.targeted_interaction_ignores_other_speakers',
	46: 'reliability.untargeted_interaction_follows_each_speaker',
	47: 'permissions.prepared_tasks_keep_identity commands_v16.spaces',
	49: 'operations.limit',
	50: 'controls.stop_first',
	52: 'advanced.stop_members',
	54: 'services_v16.unmute',
	56: 'controls.switch permissions.mute_revoke_during_pending_reply',
	59: 'permissions.background_preferences',
	60: 'deletion_v15.album_retry deletion_v15.write_error',
	61: 'commands_v16.cross deletion_v15.album_incomplete',
	62: 'operations.own',
	63: 'operations.range commands_v16.expired',
	64: 'operations.album deletion_v15.partial_and_denied',
	65: 'deletion_v15.delayed_confirmation deletion_v15.real_client_listener_cleanup',
	66: 'controls.stop_kick permissions.private_notice_throttled',
	67: 'transfer_delete.disabled transfer_delete.no_evidence transfer_delete.final_unknown_does_not_authorize_delete',
	68: 'previous_owner.9575 previous_owner.missing_username previous_owner.lost_access',
	69: 'report_group.stop report_group.task_stop_cancels',
	70: 'report_group.task_unconfirmed',
	71: 'backup_flow.rights',
	73: 'backup_flow.selected recovery.corrupt',
	74: 'backup_flow.selected',
	76: 'backup_flow.disaster recovery.corrupt',
	78: 'backup_flow.partial_retention backup_flow.disaster',
	79: 'permissions.saved_policy_survives_old_backup recovery.revoked',
	80: 'backup_flow.disaster recovery.clean_restore recovery.sidecar',
	81: 'chat_guide.reader_nested_sections_and_visibility chat_guide.read_edits_one_message_in_both_languages',
	82: 'chat_guide.owner_only',
	83: 'chat_guide.cancel_and_invalid_pages',
	85: 'chat_guide.preview_then_save_reset_and_replay',
	86: 'chat_guide.live_commands_and_escaping chat_guide.catalog_titles_do_not_replace_saved_text',
	87: 'button_styles.native_colors_preserve_text_and_callback language.catalogs',
	88: 'chat_guide.editor_uses_selected_language_and_returns_to_group bunny.cooldown',
	89: 'advanced.report reliability.ram',
	90: 'safety.shutdown_cancels_hung_backup',
	91: 'events.reconnect services_v16.silent_reconnect',
	92: 'startup_v15.restart startup_v15.post_only_to_owner bunny.owner',
	93: 'setup_env.arabic_first_run launcher.prepare_without_network',
	94: 'setup_env.arabic_first_run launcher.prepare_without_network',
	96: 'database.legacy database.rollback database.legacy_settings_survive_repeated_startup',
}

# A green test for one branch is not enough to close these scenarios.
GAPS = {
	4: 'attempt timeout',
	42: 'random ordering',
	43: 'prefix and suffix rendering',
	47: 'post-cancellation output',
	48: 'mention preview',
	58: 'notification privacy across users',
	59: 'shutdown while online',
	61: 'full count and reply boundaries',
	65: 'match actual Telegram confirmations',
	66: 'protected accounts and missing admin rights',
	70: 'log privacy',
	87: 'visual checks on both language clients',
	88: 'consistent back navigation and notification cleanup',
	93: 'actual Windows launcher',
	94: 'actual Linux launcher',
	95: 'Docker volume persistence after recreation',
}


def flatten(suite):
	for item in suite:
		if isinstance(item, unittest.TestSuite):
			yield from flatten(item)
		else:
			yield item


def index(suite):
	cases = {i: set() for i in range(1, 97)}
	tests = {}
	for test in flatten(suite):
		module, _, method = test.id().split('.')[-3:]
		key = module.removeprefix('test_') + '.' + method.removeprefix('test_')
		if key in tests:
			raise ValueError(f'Ambiguous check: {key}')
		tests[key] = test.id()
		for number in re.findall(r'_f(\d\d)(?=_)', method):
			cases[int(number)].add(test.id())
	for number, names in EVIDENCE.items():
		cases[number].update(tests[name] for name in names.split())
	return cases


class Result(unittest.TextTestResult):
	def __init__(self, *args, **kwargs):
		super().__init__(*args, **kwargs)
		self.passed = set()

	def addSuccess(self, test):
		super().addSuccess(test)
		self.passed.add(test.id())


def main():
	parser = argparse.ArgumentParser(description=__doc__)
	parser.add_argument('--details', action='store_true', help='List checks for each plan item')
	args = parser.parse_args()
	suite = unittest.defaultTestLoader.discover('tests', top_level_dir='.')
	if unittest.defaultTestLoader.errors:
		raise SystemExit('\n'.join(unittest.defaultTestLoader.errors))
	cases = index(suite)
	result = unittest.TextTestRunner(resultclass=Result).run(suite)
	complete = 0
	incomplete_run = False
	for number, checks in cases.items():
		missing = checks - result.passed
		if missing:
			incomplete_run = True
			status = 'NOT PASSED: ' + ', '.join(sorted(missing))
		elif number in GAPS:
			status = ('PARTIAL' if checks else 'OPEN') + ' - ' + GAPS[number]
		elif not checks:
			status = 'MISSING TEST'
		else:
			status = 'PASS (offline)'
			complete += 1
		print(f'F{number:02}  {status}')
		if args.details:
			for check in sorted(checks):
				print('    ' + check)
	print(f'Offline functional checks: {complete}/{len(cases)} ({complete / len(cases):.1%})')
	print(f'Unit tests passed: {len(result.passed)}/{result.testsRun}. No live Telegram verification.')
	return int(not result.wasSuccessful() or incomplete_run or complete != len(cases) - len(GAPS))


if __name__ == '__main__':
	raise SystemExit(main())
