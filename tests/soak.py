import argparse
import asyncio
import gc
import os
import tempfile
import time
from contextlib import chdir
from pathlib import Path
from unittest.mock import patch

import psutil

import config
from database import archive, db, models, vault
from tests.stress_delete import wave


async def run(seconds):
	process = psutil.Process()
	start = time.monotonic()
	rounds = saved = 0
	next_save = start
	peak = 0
	await db.init_db()
	fds = process.num_fds()
	await db.open_pool()
	try:
		for uid in range(1,14):
			await models.add_user(uid)
			await models.save_session(uid,f'test-{uid}')
		media = Path('data/media/1/item')
		media.parent.mkdir(parents=True)
		media.write_bytes(os.urandom(1200000))
		await models.add_list(1,'sample',[dict(type='media',file_path=str(media))])
		await wave(13,100)
		steady = None
		while time.monotonic()-start < seconds:
			rounds += 1
			config.DELETE_BATCH_DELAY = 2 if rounds%5 == 0 else 0
			jobs = [wave(13,200,rounds%5==0),models.update_settings(2,interval_ms=100+rounds)]
			if time.monotonic() >= next_save:
				path = Path('test.bunny')
				jobs.append(db.archive_job(archive.create,path))
			await asyncio.gather(*jobs)
			assert (await models.get_settings(2))['interval_ms'] == 100+rounds
			if len(jobs) == 3:
				path.unlink()
				next_save = time.monotonic()+10
				saved += 1
				gc.collect()
				if steady is None:
					steady = process.num_fds()
				assert process.num_fds() == steady
				print(f'{time.monotonic()-start:.1f}s rounds={rounds} backups={saved} rss={process.memory_info().rss/1048576:.1f} fd={process.num_fds()}',flush=True)
			peak = max(peak,process.memory_info().rss)
			await asyncio.sleep(.05)
		assert (await db.fetchone('PRAGMA integrity_check'))[0] == 'ok'
		assert len(asyncio.all_tasks()) == 1
	finally:
		await db.close_pool()
	assert process.num_fds() == fds
	print(f'OK rounds={rounds} backups={saved} sampled_peak_mib={peak/1048576:.1f} fd_after_close={fds}')

if __name__ == '__main__':
	parser = argparse.ArgumentParser()
	parser.add_argument('--seconds',type=int,default=120)
	args = parser.parse_args()
	with tempfile.TemporaryDirectory() as folder, chdir(folder), patch.multiple(config,OWNER_ID=1,DB_PATH='lab.db',DELETE_BATCH_DELAY=0):
		with patch.dict(os.environ,BUNNY_KEY_FILE='test.key',BACKUP_PASSWORD=os.urandom(32).hex()):
			vault.create_key()
			asyncio.run(run(args.seconds))
