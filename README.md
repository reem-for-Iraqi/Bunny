# Bunny 1.0

## دليل المستخدم · User guides

| اللغة · Language | الفهرس · Features | البداية · First steps | الأوامر · Commands |
|---|---|---|---|
| العربية | [دليل الاستخدام](docs/guide/ar/README.md) | [ابدأ من هنا](docs/guide/ar/intro.md) | [دليل الأوامر](docs/guide/ar/commands.md) |
| English | [User guide](docs/guide/en/README.md) | [Get started](docs/guide/en/intro.md) | [Command reference](docs/guide/en/commands.md) |

للتحميل والبحث دون إنترنت افتح ملف HTML في المتصفح. Download the HTML file and open it in a browser to search offline.

[Bunny_Guide_AR.html](docs/guide/Bunny_Guide_AR.html) · [Bunny_Guide_EN.html](docs/guide/Bunny_Guide_EN.html)

## التثبيت والتشغيل · Installation and operations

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
python -W error -m tests.soak --seconds 120
~~~

## Docker image · صورة التشغيل

[GitHub Actions](https://github.com/reem-for-Iraqi/Telyx/actions/workflows/ci.yml)

افتح التشغيل الناجح ثم نزّل **container** خلال سبعة أيام. فك ضغط الملف ونفّذ الأوامر التالية من مجلد المشروع بعد وضع image.tar فيه. ارجع إلى دليل التشغيل لتهيئة بياناتك. صورة الاختبار مبنية لنظام Linux على معالجات amd64.

Download **container** from a successful run within seven days. Extract image.tar and load it from the repository root on Linux amd64. Use the matching guide to initialize or restore state.

~~~sh
docker load -i image.tar
export TELYX_IMAGE=telyx:check
~~~

To keep this image across terminal sessions, set TELYX_IMAGE=telyx:check in .env. Select the downloaded image instead of running the local build steps.

لاستمرار استخدام الصورة بعد إغلاق الطرفية، أضف TELYX_IMAGE=telyx:check إلى ملف الإعدادات وتجاوز خطوة البناء المحلي.

## v1.0 · الإصدار الرسمي الأول

[Release downloads · تنزيل الإصدار](https://github.com/reem-for-Iraqi/Telyx/releases/tag/v1.0)

For this release set TELYX_IMAGE=ghcr.io/reem-for-iraqi/telyx:v1.0 in .env. The release archive is tagged v1.0. The temporary CI artifact above uses the check tag.

لتثبيت الإصدار المحدد أضف TELYX_IMAGE=ghcr.io/reem-for-iraqi/telyx:v1.0 في ملف الإعدادات. صورة الإصدار الدائمة تحمل وسم v1.0، وصورة الاختبار المؤقتة تحمل وسم check.

~~~sh
sha256sum -c SHA256SUMS
docker load -i Bunny-v1.0-linux-amd64.tar.gz
~~~

[الإعدادات المتقدمة](docs/guide/ar/advanced.md)

[Advanced settings](docs/guide/en/advanced.md)
