# Telyx 1.6

[دليل التشغيل بالعربية](docs/operations-ar.md) · [English operations guide](docs/operations-en.md)

خدمة لإدارة جلسات تيليجرام والقوائم والعمليات. راجع إعداد رفض نقل الملكية قبل التشغيل. يتيح هذا الإعداد حذف محادثة للجميع نهائيًا حتى عند تعذّر تحديد عدد الأعضاء مرتين.

Telegram session and list management service. Review transfer protection before starting. It can permanently delete a chat for everyone even when two member counts fail.

| Path | الغرض | Purpose |
|---|---|---|
| handlers/ | الأوامر والواجهات | Commands and UI |
| managers/ | الجلسات والمهام | Sessions and tasks |
| database/ | التخزين والترحيل | Storage and migrations |
| utils/ | الرسائل والسجلات | Messages and logging |
| tests/ | محاكاة دون حسابات حقيقية | Offline regression and stress tests |
| docker/ | التهيئة وفحص الاستمرارية | Startup and persistence checks |
| .github/workflows/ | الاختبار والبناء والنشر | CI and container publishing |

## Local checks · الفحص المحلي

Use a clean checkout with Python 3.12. استخدم نسخة منفصلة عن بيانات التشغيل.

~~~sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements-dev.txt
python -m pip check
ruff check --select F,E722 .
python -W error -m unittest discover -s tests
pip-audit --no-deps --disable-pip -r requirements.lock
python -m tests.stress_delete
~~~
