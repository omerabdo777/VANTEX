# VANTEX Trading Bot

## الملفات
- main.py: التطبيق الرئيسي.
- setup_database.sql: قاعدة بيانات Supabase.
- requirements.txt: مكتبات Python.
- Dockerfile: إعداد Docker.
- render.yaml: إعداد Render.
- .env.example: متغيرات البيئة.
- .gitignore: حماية الأسرار.
- .dockerignore: استثناء الملفات غير الضرورية.

## قبل التشغيل
1. أنشئ مشروع Supabase.
2. نفّذ setup_database.sql في SQL Editor عند التثبيت الجديد فقط.
3. أنشئ بوت Telegram من BotFather.
4. أضف الأسرار في إعدادات الاستضافة.
5. لا ترفع BOT_TOKEN أو SUPABASE_SERVICE_ROLE_KEY إلى GitHub.

## متغيرات البيئة
- BOT_TOKEN
- ADMIN_ID
- BOT_NAME
- SUPABASE_URL
- SUPABASE_SERVICE_ROLE_KEY
- BOT_MODE
- PORT

## النشر على Nodaroo
1. ارفع الملفات إلى GitHub.
2. أنشئ Docker Deployment في Nodaroo.
3. اختر Dockerfile.
4. أضف متغيرات البيئة.
5. استخدم BOT_MODE=polling.
6. شغّل الحاوية.

## النشر على Render
1. اربط مستودع GitHub.
2. اختر New → Blueprint.
3. سيقرأ Render ملف render.yaml.
4. أدخل الأسرار المطلوبة.
5. انتظر اكتمال البناء.

تنبيه: الخطة المجانية في Render قد توقف الخدمة عند عدم النشاط، ولذلك لا تعتمد عليها للتشغيل المستمر.

## النقل بين المنصات
1. أوقف النسخة القديمة.
2. انشر نفس مستودع GitHub على المنصة الجديدة.
3. استخدم متغيرات البيئة نفسها.
4. شغّل نسخة واحدة فقط من البوت في polling.
5. تحقق من /health و /ready?deep=true.

## حالة النظام
- وضع SHADOW.
- لا توجد صفقات آلية.
- لا تُنشر إشارات Live.
- بيانات المستخدمين محفوظة في Supabase.
- لا تعتمد على ملفات الحاوية لتخزين البيانات الدائمة.

## التحقق
اجتازت اختبارات الوحدات المرجعية 87 اختباراً.
تم فحص صياغة main.py.

لم يتم بعد اختبار النشر الحي أو اتصال Telegram وSupabase أو بناء Docker فعلياً.
