"""Build both offline guides from the Markdown indexes and pages, without network access."""
import re
from html import escape
from pathlib import Path
from typing import Any

from utils import localization as i18n

ROOT = Path(__file__).resolve().parent
GUIDE = ROOT / 'guide'
SOURCE = GUIDE / 'source'
NOTE = '<!-- Generated from docs/guide/source. Run python -m docs.build_guides -->\n'
LANGUAGES = {
    'ar': dict(direction='rtl', title='دليل الاستخدام', features='كل المميزات',
               commands='دليل الأوامر', search='ابحث عن ميزة أو أمر مثل كتم أو stop',
               headline='وش تبي تسوي في Bunny؟', intro='ابدأ من هنا', demo='جرّب أول رد',
               results='نتائج البحث', empty='ما لقينا نتيجة. جرّب كلمة أقصر أو اسم الزر.', arrow='←'),
    'en': dict(direction='ltr', title='User guide', features='All features',
               commands='Commands', search='Search features, buttons or commands',
               headline='What would you like to do?', intro='Get started', demo='Try one reply',
               results='Search results', empty='No results. Try a shorter word or a button label.', arrow='→'),
}
LINK = re.compile(r'\[([^\]]+)\]\(([a-z_]+)\.md\)')


def read(path: Path) -> str:
    return path.read_text(encoding='utf-8')


def page(lang: str, name: str) -> str:
    """One source page with every button name taken from the bot messages."""
    return i18n.names(lang, read(SOURCE / lang / name))


def pages(lang: str) -> dict[Path, str]:
    return {GUIDE / lang / path.name: NOTE + page(lang, path.name) for path in sorted((SOURCE / lang).glob('*.md'))}


def inline(text: str) -> str:
    text = re.sub(r'`([^`]+)`', r'<code dir="auto">\1</code>', escape(text))
    return LINK.sub(r'<a href="#\2">\1</a>', text)


def item(key: str, label: str, arrow: str) -> str:
    return f'<a class="item" href="#{key}">{inline(label)}<span>{arrow}</span></a>'


def block(lines: list[str], arrow: str) -> str:
    first = lines[0]
    if first.startswith('> [!WARNING]'):
        return '<aside>' + inline(' '.join(s.removeprefix('> ') for s in lines[1:])) + '</aside>'
    if first.startswith('> '):
        return f'<p class="note">{inline(first[2:])}</p>'
    if first.startswith('**') and first.endswith('**'):
        return f'<div class="path">{inline(first[2:-2])}</div>'
    if first.startswith('## '):
        return f'<h2>{inline(first[3:])}</h2>'
    if first.startswith('# '):
        return f'<h1>{inline(first[2:])}</h1>'
    if first.startswith('1. '):
        return '<ol>' + ''.join(f'<li>{inline(s.split(". ", 1)[1])}</li>' for s in lines) + '</ol>'
    if first.startswith('- '):
        return ''.join(item(key, label, arrow) for label, key in LINK.findall('\n'.join(lines)))
    return '<p>' + inline(' '.join(lines)) + '</p>'


def article(lang: str, key: str, group: str, labels: dict[str, Any]) -> str:
    parts = page(lang, f'{key}.md').strip().split('\n\n')
    body = '\n'.join(block(p.splitlines(), labels['arrow']) for p in parts if '](README.md)' not in p)
    return (f'<article id="{key}"><a class="back" href="#home">{labels["features"]} ↑</a>'
            f'<div class="tag">{escape(group)}</div>\n{body}\n</article>')


def render(lang: str) -> str:
    labels = LANGUAGES[lang]
    intro, *groups = page(lang, 'README.md').split('\n## ')
    nav, sections, articles = [], [], []
    for n, group in enumerate(groups, 1):
        heading, pages = group.split('\n', 1)
        nav.append(f'<a href="#g{n}">{escape(heading)}</a>')
        links = []
        for label, key in LINK.findall(pages):
            links.append(item(key, label, labels['arrow']))
            articles.append(article(lang, key, heading, labels))
        sections.append(f'<section id="g{n}"><h2><small>{n:02}</small>{escape(heading)}</h2>'
                        + '\n'.join(links) + '</section>')
    fields = dict(labels, language=lang, description=inline(intro.strip().split('\n\n')[-1]),
                  articles='\n'.join(articles), nav=''.join(nav), sections='\n'.join(sections))
    return re.sub(r'\{\{(\w+)\}\}', lambda m: fields[m[1]], read(ROOT / 'guide.template.html'))


def output(lang: str) -> Path:
    return GUIDE / f'Bunny_Guide_{lang.upper()}.html'


if __name__ == '__main__':
    for language in LANGUAGES:
        for target, text in pages(language).items():
            target.parent.mkdir(exist_ok=True)
            target.write_text(text, encoding='utf-8', newline='\n')
        output(language).write_text(render(language), encoding='utf-8', newline='\n')
