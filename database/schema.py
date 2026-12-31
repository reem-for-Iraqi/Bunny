tables = {
	'users': '''
		user_id INTEGER PRIMARY KEY,
		username TEXT,
		is_paused BOOLEAN DEFAULT 0,
		is_approved BOOLEAN DEFAULT 0
	''',
	'sessions': '''
		user_id INTEGER PRIMARY KEY,
		session_string TEXT,
		logout_pending BOOLEAN DEFAULT 0,
		FOREIGN KEY(user_id) REFERENCES users(user_id)
	''',
	'settings': '''
		user_id INTEGER PRIMARY KEY,
		language TEXT NOT NULL DEFAULT 'ar' CHECK (language IN ('ar', 'en')),
		interval_ms INTEGER DEFAULT 1000,
		random_send BOOLEAN DEFAULT 0,
		reply_status TEXT DEFAULT 'continuous',
		active_list_id INTEGER,
		is_active BOOLEAN DEFAULT 1,
		block_transfer BOOLEAN DEFAULT 0,
		block_transfer_text TEXT,
		recent_transfers TEXT DEFAULT '[]',
		keep_online BOOLEAN DEFAULT 0,
		mute_reply BOOLEAN DEFAULT 0,
		FOREIGN KEY(user_id) REFERENCES users(user_id)
	''',
	'lists': '''
		list_id INTEGER PRIMARY KEY AUTOINCREMENT,
		user_id INTEGER,
		name TEXT,
		content TEXT,
		is_ready BOOLEAN DEFAULT 0,
		FOREIGN KEY(user_id) REFERENCES users(user_id)
	''',
	'commands': '''
		id INTEGER PRIMARY KEY AUTOINCREMENT,
		start_keyword TEXT DEFAULT 'start',
		stop_keyword TEXT DEFAULT 'stop',
		repeat_keyword TEXT DEFAULT 'repeat',
		mute_keyword TEXT DEFAULT 'mute',
		unmute_keyword TEXT DEFAULT 'unmute',
		prefix_symbol TEXT DEFAULT '_',
		suffix_symbol TEXT DEFAULT '/',
		kickall_keyword TEXT DEFAULT 'kickall',
		delete_keyword TEXT DEFAULT 'delete',
		delete_start_keyword TEXT DEFAULT 'delstart',
		delete_end_keyword TEXT DEFAULT 'delend',
		delete_me_keyword TEXT DEFAULT 'delme',
		mention_keyword TEXT DEFAULT 'منشن',
		kick_stop_keyword TEXT DEFAULT 'stopkick',
		delete_exclude_keyword TEXT DEFAULT 'delexclude'
	''',
	'muted_users': '''
		id INTEGER PRIMARY KEY AUTOINCREMENT,
		db_user_id INTEGER,
		chat_id INTEGER,
		chat_name TEXT,
		target_user_id INTEGER,
		target_user_name TEXT,
		FOREIGN KEY(db_user_id) REFERENCES users(user_id)
	''',
	'monitored_users': '''
		id INTEGER PRIMARY KEY AUTOINCREMENT,
		db_user_id INTEGER,
		target_id INTEGER,
		target_name TEXT,
		is_paused BOOLEAN DEFAULT 0,
		FOREIGN KEY(db_user_id) REFERENCES users(user_id)
	''',
	'excluded_messages': '''
		chat_id INTEGER NOT NULL,
		message_id INTEGER NOT NULL,
		group_id INTEGER DEFAULT NULL,
		PRIMARY KEY (chat_id, message_id)
	''',
}

def definitions(body):
	for line in body.strip().splitlines():
		line = line.strip().rstrip(',')
		if not line.startswith(('FOREIGN KEY', 'PRIMARY KEY')):
			yield line.split()[0], line
