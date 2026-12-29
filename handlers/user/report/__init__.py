import re

REPORT_LINKS = 'report_links'
REPORT_REASON = 'report_reason'
REPORT_COMMENT = 'report_comment'
REPORT_STATES = (REPORT_LINKS, REPORT_REASON, REPORT_COMMENT)

SENSITIVE = re.compile(r'https?://\S+|t\.me/\S+|@\w+|\b\d{6,}\b')


def clean(error):
	return SENSITIVE.sub('...', str(error)).replace('\n', ' ')[:160]
