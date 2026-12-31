"""Run all tests and report functional evidence. Usage: python -m tests.functional"""
import argparse
import json
import sys
import unittest
from pathlib import Path

# Pin required checks independently of discovery so removing a test cannot increase coverage.
EVIDENCE = {
	1: 'functional_ui.f01_roles',
	2: 'language.membership_only language.no_contact_link_when_unconfigured',
	3: 'login.steps login.other_account login.two_step',
	4: 'known_issues.f04_expired_attempt_clears_prompt login.cancelled_by_menu_and_stop login.expired_code functional_privacy.f04_timeout_disconnects_only_expired_attempt',
	5: 'events.reconnect database.session_label_upgrade functional_recovery.f05_resume_active_only',
	6: 'functional_ui.f06_pause_resume_keeps_data',
	7: 'events.logout functional_privacy.f07_logout_keeps_lists',
	8: 'lifecycle_v15.logout_cancels functional_privacy.f08_unconfirmed_not_usable',
	9: 'bunny.refresh functional_ui.f09_refresh_reads_current_selection_and_language',
	10: 'functional_ui.f10_reapprove',
	11: 'functional_ui.f11_duplicate',
	12: 'controls.pause functional_ui.f12_pause_blocks_readd_until_resume',
	13: 'database.membership functional_ui.f13_remove_retains_data',
	14: 'functional_ui.f14_cancel_purge',
	15: 'functional_ui.f15_purge_only_member_data',
	16: 'safety.unconfirmed_purge_retains_records functional_privacy.f16_purge_after_revocation',
	17: 'functional_ui.f17_owner_excluded',
	18: 'permissions.all_features_default_and_owner permissions.owner_panel_and_persistence',
	19: 'permissions.denial_while_in_form functional_ui.f19_revoke_between_draft_and_save',
	20: 'permissions.owner_panel_and_persistence functional_ui.f20_readded_member_inherits_policy',
	21: 'permissions.private_notice_throttled',
	22: 'functional_ui.f22_create_and_select functional_ui.f22_parallel_users',
	23: 'functional_ui.f23_shared_read_only functional_ui.f23_stale_shared_selection',
	24: 'language.recipients lifecycle_v15.private_no_alert functional_ui.f24_f30_shared_removal',
	25: 'functional_ui.f25_order_after_reopen',
	26: 'functional_ui.f26_append_once',
	27: 'functional_ui.f27_cancel_append',
	28: 'functional_ui.f28_cancel_draft',
	29: 'safety.cancelled_list_save_protects_committed_media functional_ui.f29_saved_media_cleanup',
	30: 'lifecycle_v15.failed_transaction functional_ui.f24_f30_shared_removal',
	31: 'functional_ui.f31_same_name',
	32: 'functional_ui.f32_shared_media_reference',
	33: 'language.restart language.parallel_dashboards functional_ui.f33_language_preserves_other_preferences',
	34: 'functional_ui.f34_interval_entry_and_cancel',
	35: 'functional_ui.f35_order',
	36: 'functional_ui.f36_reply_mode',
	37: 'functional_ui.f37_mute_mode',
	38: 'functional_ui.f38_stop_keyword_only',
	39: 'commands_v16.exact_field_count_and_forwarded_configuration functional_ui.f39_command_pair',
	40: 'commands_v16.conflict functional_ui.f40_conflict_is_atomic',
	41: 'commands_v16.bot_and_forwarded_messages_never_dispatch',
	42: 'controls.repeat functional_boundaries.f42_order_and_copy',
	43: 'functional_boundaries.f43_text_unchanged',
	44: 'reliability.untargeted_continuous',
	45: 'reliability.replacement reliability.targeted_interaction_ignores_other_speakers',
	46: 'reliability.untargeted_interaction_follows_each_speaker',
	47: 'permissions.prepared_tasks_keep_identity commands_v16.spaces functional_boundaries.f47_stop_during_wait',
	48: 'functional_boundaries.f48_identity_and_revocation',
	49: 'operations.limit functional_privacy.f49_f50_f51_independent_stop',
	50: 'controls.stop_first functional_privacy.f49_f50_f51_independent_stop',
	51: 'functional_privacy.f49_f50_f51_independent_stop',
	52: 'advanced.stop_members functional_privacy.f52_cancel_then_confirm',
	53: 'functional_privacy.f53_only_selected_peer functional_privacy.f53_dashboard functional_privacy.f53_unmute_during_lookup_protects_message functional_privacy.f53_mute_registration_scoped_to_one_chat',
	54: 'services_v16.unmute functional_privacy.f54_panel_keeps_other_rows functional_privacy.f54_undo_one_chat_only functional_privacy.f54_foreign_row_unchanged',
	55: 'functional_privacy.f55_clear_is_scoped',
	56: 'controls.switch permissions.mute_revoke_during_pending_reply functional_privacy.f56_no_reply_when_disabled',
	57: 'functional_privacy.f57_private_records_do_not_cross_accounts',
	58: 'functional_privacy.f58_private_notifications',
	59: 'permissions.background_preferences functional_privacy.f59_shutdown_stops_only_this_account',
	60: 'deletion_v15.album_retry deletion_v15.write_error functional_privacy.f60_exception_is_local_to_chat',
	61: 'commands_v16.cross deletion_v15.album_incomplete functional_boundaries.f61_do_not_cross_boundaries',
	62: 'operations.own',
	63: 'operations.range commands_v16.expired',
	64: 'operations.album deletion_v15.partial_and_denied',
	65: 'deletion_v15.delayed_confirmation deletion_v15.real_client_listener_cleanup functional_boundaries.f65_summary_matches_received_events',
	66: 'controls.stop_kick permissions.private_notice_throttled functional_boundaries.f66_deny_without_rights functional_boundaries.f66_exempt_accounts',
	67: 'transfer_delete.disabled transfer_delete.no_evidence transfer_delete.final_unknown_blocks_delete ownership.large_chat_is_contained_not_deleted ownership.restart_resumes_without_containment ownership.acknowledge_one_of_many',
	68: 'previous_owner.9575 previous_owner.missing_username previous_owner.lost_access',
	69: 'report_group.stop report_group.task_stop_cancels',
	70: 'report_group.task_unconfirmed functional_privacy.f70_log_privacy',
	71: 'backup_flow.rights functional_recovery.f71_reopen_binding',
	72: 'functional_recovery.f72_missing_password',
	73: 'backup_flow.selected recovery.corrupt',
	74: 'backup_flow.selected functional_recovery.f74_cancel_preview',
	75: 'functional_recovery.f75_selected_archive_restores_list_and_language',
	76: 'backup_flow.disaster recovery.corrupt functional_recovery.f76_invalid_upload_never_offers_restore',
	77: 'functional_recovery.f77_due_once functional_recovery.f77_busy_then_available',
	78: 'backup_flow.partial_retention backup_flow.disaster',
	79: 'permissions.saved_policy_survives_old_backup recovery.revoked functional_recovery.f79_restore_preserves_current_access',
	80: 'backup_flow.disaster recovery.clean_restore recovery.sidecar',
	81: 'chat_guide.reader_nested_sections_and_visibility chat_guide.read_edits_one_message_in_both_languages',
	82: 'chat_guide.owner_only',
	83: 'chat_guide.cancel_and_invalid_pages functional_ui.f83_f84_arabic_preview_cancel_save_reset',
	84: 'functional_ui.f83_f84_arabic_preview_cancel_save_reset',
	85: 'chat_guide.preview_then_save_reset_and_replay',
	86: 'chat_guide.live_commands_and_escaping chat_guide.catalog_titles_do_not_replace_saved_text',
	87: 'button_styles.native_colors_preserve_text_and_callback language.catalogs functional_ui.f87_dashboard_colors_and_labels',
	88: 'known_issues.f88_pause_updates_original_dashboard chat_guide.editor_uses_selected_language_and_returns_to_group bunny.cooldown functional_ui.f88_back_one_level functional_ui.f88_fallback_preserves_notifications',
	89: 'advanced.report reliability.ram functional_recovery.f89_health_in_both_languages',
	90: 'safety.shutdown_cancels_hung_backup functional_recovery.f90_clean_shutdown_restart functional_recovery.f90_restart_service',
	91: 'events.reconnect services_v16.silent_reconnect functional_recovery.f91_reconnect_wakes_waiters_once',
	92: 'startup_v15.restart startup_v15.post_only_to_owner bunny.owner functional_recovery.f92_failed_alert_retries_then_cools_down',
	93: 'setup_env.arabic_first_run launcher.prepare_without_network functional_install.f93_f94_interactive_restart functional_install.f93_f94_existing_data_blocks_setup',
	94: 'setup_env.arabic_first_run launcher.prepare_without_network functional_install.f93_f94_interactive_restart functional_install.f93_f94_existing_data_blocks_setup',
	96: 'database.legacy database.rollback database.legacy_settings_survive_repeated_startup functional_recovery.f96_read_preupgrade_snapshot',
}

# A green test for one branch is not enough to close these scenarios.
GAPS = {
	65: 'match actual Telegram confirmations',
	87: 'visual checks on both language clients',
	93: 'interactive setup on Windows',
	94: 'interactive setup on Linux',
	95: 'external check: docker/smoke.sh for this commit',
}


# Installation evidence is valid only for the host on which it ran.
if sys.platform == 'win32':
	del GAPS[93]
elif sys.platform == 'linux':
	del GAPS[94]


def flatten(suite):
	for item in suite:
		if isinstance(item, unittest.TestSuite):
			yield from flatten(item)
		else:
			yield item


def key(test):
	module, _, method = test.id().split('.')[-3:]
	return module.removeprefix('test_') + '.' + method.removeprefix('test_')


def index(suite):
	tests = {}
	for test in flatten(suite):
		name = key(test)
		if name in tests:
			raise ValueError(f'Ambiguous check: {name}')
		tests[name] = test.id()
	return tests


def assess(number, tests, passed):
	expected = set(EVIDENCE.get(number, '').split())
	missing = expected - tests.keys()
	if missing:
		return 'MISSING TEST: ' + ', '.join(sorted(missing))
	failed = {tests[name] for name in expected} - passed
	if failed:
		return 'NOT PASSED: ' + ', '.join(sorted(failed))
	if number in GAPS:
		return ('PARTIAL' if expected else 'OPEN') + ' - ' + GAPS[number]
	return 'PASS (offline)' if expected else 'MISSING TEST'


class Result(unittest.TextTestResult):
	def __init__(self, *args, **kwargs):
		super().__init__(*args, **kwargs)
		self.passed = set()

	def addSuccess(self, test):
		super().addSuccess(test)
		self.passed.add(test.id())


BASELINE = Path(__file__).with_name('functional_baseline.json')


def check_baseline(statuses):
	baseline = json.loads(BASELINE.read_text(encoding='utf-8'))['complete']
	regressed = [number for number in baseline if statuses[number] != 'PASS (offline)']
	for number in regressed:
		print(f'F{number:02}  REGRESSED: {statuses[number]}')
	print(f'Functional baseline: {len(baseline) - len(regressed)}/{len(baseline)} completed scenarios still pass')
	return bool(regressed)


def main():
	parser = argparse.ArgumentParser(description=__doc__)
	parser.add_argument('--details', action='store_true', help='List checks for each plan item')
	parser.add_argument('--check-baseline', action='store_true', help='Fail if a completed scenario regressed')
	args = parser.parse_args()
	suite = unittest.defaultTestLoader.discover('tests', top_level_dir='.')
	if unittest.defaultTestLoader.errors:
		raise SystemExit('\n'.join(unittest.defaultTestLoader.errors))
	tests = index(suite)
	result = unittest.TextTestRunner(resultclass=Result).run(suite)
	cases = range(1, 97)
	complete = 0
	incomplete_run = False
	statuses = {}
	for number in cases:
		status = statuses[number] = assess(number, tests, result.passed)
		if status == 'PASS (offline)':
			complete += 1
		elif status.startswith(('NOT PASSED', 'MISSING TEST')):
			incomplete_run = True
		print(f'F{number:02}  {status}')
		if args.details:
			for check in EVIDENCE.get(number, '').split():
				print('    ' + tests.get(check, check))
	print(f'Offline functional checks: {complete}/{len(cases)} ({complete / len(cases):.1%})')
	print(f'Unit tests passed: {len(result.passed)}/{result.testsRun}. No live Telegram verification.')
	regressed = args.check_baseline and check_baseline(statuses)
	return int(not result.wasSuccessful() or incomplete_run or regressed or complete != len(cases) - len(GAPS))


if __name__ == '__main__':
	raise SystemExit(main())
