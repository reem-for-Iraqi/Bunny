# Bunny 1.0

## دليل المستخدم · User guides

| اللغة · Language | الفهرس · Features | البداية · First steps | الأوامر · Commands |
|---|---|---|---|
| العربية | [دليل الاستخدام](docs/guide/ar/README.md) | [ابدأ من هنا](docs/guide/ar/intro.md) | [دليل الأوامر](docs/guide/ar/commands.md) |
| English | [User guide](docs/guide/en/README.md) | [Get started](docs/guide/en/intro.md) | [Command reference](docs/guide/en/commands.md) |

للتحميل والبحث دون إنترنت افتح ملف HTML في المتصفح. Download the HTML file and open it in a browser to search offline.

[Bunny_Guide_AR.html](docs/guide/Bunny_Guide_AR.html) · [Bunny_Guide_EN.html](docs/guide/Bunny_Guide_EN.html)

## التشغيل السريع · Quick start

فك الضغط في مجلد خاص بحسابك أولًا. على Windows افتح `Start.cmd` بنقرتين. على Ubuntu أو Debian افتح الطرفية داخل المجلد ونفّذ `bash start.sh`. استخدم الملف نفسه في كل تشغيل واترك النافذة مفتوحة. يطلب المثبّت موافقتك إذا احتاج تثبيت بايثون من مدير حزم النظام. عند ظهور حقول الإعدادات اختر العربية أو الإنجليزية. اكتب `نعم` لإنشاء المفتاح والقاعدة فقط للتثبيت الجديد. لا تبدأ نسخة ثانية على البيانات نفسها.

Extract to a private folder first. Double-click `Start.cmd` on Windows or run `bash start.sh` from the project directory on Ubuntu or Debian. Use the same launcher each time and keep the window open. The launcher checks Python 3.11–3.15, offers to install Python through WinGet or apt if needed, and installs pinned dependencies in `.venv`. Confirm a fresh installation only for a new empty setup.

- يتطلب التثبيت التلقائي WinGet على Windows أو إصدارًا يوفر بايثون مدعومًا مثل Ubuntu 24.04 وDebian 12 أو 13. لا تشغّل البوت بصلاحيات المدير. عند الترقية استعد الإعدادات والمفتاح والبيانات الأصلية أولًا.
- Automatic installation needs WinGet or compatible system packages. Use a standard user account. Restore your original configuration, key and data before upgrades.
- هذان المشغّلان يستخدمان ربط الحساب محليًا فقط. لا ترسل رموز تسجيل الدخول أو كلمات المرور في المحادثة. / These launchers only support local account linking. Never send codes or passwords in chat.
- لفحص البيئة فقط دون تشغيل البوت / Check dependencies without starting Bunny with `Start.cmd --check` or `bash start.sh --check`.

## التثبيت والتشغيل · Installation and operations

[دليل التشغيل بالعربية](docs/operations-ar.md) · [English operations guide](docs/operations-en.md)

خدمة لإدارة جلسات تيليجرام والقوائم والعمليات. راجع إعداد رفض نقل الملكية قبل التشغيل. يتيح هذا الإعداد حذف محادثة للجميع نهائيًا فقط عند التحقق من أن العدد لا يتجاوز خمسة. يتوقف الحذف عند تعذّر التحقق بعد ثلاث محاولات.

Telegram session and list management service. Review transfer protection before starting. It can permanently delete a chat for everyone only after confirming at most five members. An unknown count after three attempts blocks deletion.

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

[GitHub Actions](../../actions/workflows/ci.yml)

افتح التشغيل الناجح ثم نزّل **container** خلال سبعة أيام. فك ضغط الملف ونفّذ الأوامر التالية من مجلد المشروع بعد وضع image.tar فيه. ارجع إلى دليل التشغيل لتهيئة بياناتك. صورة الاختبار مبنية لنظام Linux على معالجات amd64.

Download **container** from a successful run within seven days. Extract image.tar and load it from the repository root on Linux amd64. Use the matching guide to initialize or restore state.

~~~sh
docker load -i image.tar
export BUNNY_IMAGE=bunny:check
~~~

To keep this image across terminal sessions, set BUNNY_IMAGE=bunny:check in .env. Select the downloaded image instead of running the local build steps.

لاستمرار استخدام الصورة بعد إغلاق الطرفية، أضف BUNNY_IMAGE=bunny:check إلى ملف الإعدادات وتجاوز خطوة البناء المحلي.

## v1.0 · الإصدار الرسمي الأول

[Release downloads · تنزيل الإصدار](../../releases/tag/v1.0)

For the original v1.0 archive, use the Compose file and settings from that release. For current installations, follow the operations guide above.

لأرشيف الإصدار الأول استخدم ملف Compose والإعدادات المرفقة بذلك الإصدار. للتثبيت الحالي اتبع دليل التشغيل أعلاه.

~~~sh
sha256sum -c SHA256SUMS
docker load -i Bunny-v1.0-linux-amd64.tar.gz
~~~

[الإعدادات المتقدمة](docs/guide/ar/advanced.md)

[Advanced settings](docs/guide/en/advanced.md)
