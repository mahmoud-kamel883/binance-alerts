# لوحة تحكم بوت الإشارات (Cloudflare Worker)

Worker صغير بيشغّل أزرار لوحة التحكم في تيليجرام. بيقرأ `config.json` و`state.json`
و`history.json` من الريبو، وبيحفظ زرار الإيقاف المؤقت في KV. مش بينشر حاجة في القناة.

## نشر أول مرة

1. حساب Cloudflare مجاني (من غير كارت).
2. تثبيت wrangler: `npm i -g wrangler` ثم `wrangler login`.
3. `wrangler kv namespace create PANEL` — حط الـ id اللي بيرجع في `wrangler.toml`.
4. `wrangler deploy` — بيرجع رابط زي `https://signals-panel.<account>.workers.dev`.
5. الأسرار:
   - `wrangler secret put BOT_TOKEN` (توكن البوت من BotFather)
   - `wrangler secret put WEBHOOK_SECRET` (أي نص عشوائي طويل، بيتحط في مسار الويب هوك)
6. ربط الويب هوك:
   `curl "https://api.telegram.org/bot<TOKEN>/setWebhook?url=https://signals-panel.<account>.workers.dev/tg/<SECRET>"`
7. في إعدادات الريبو على GitHub: Actions → Variables → `PANEL_STATE_URL` =
   `https://signals-panel.<account>.workers.dev/state`
   (البوت بيسألها قبل ما يبعت أي إشارة جديدة؛ لو مش متاحة بيكمل عادي).
8. `ALLOWED_ID` في `wrangler.toml` = الـ id الرقمي بتاع صاحب الحساب، وبعدها `wrangler deploy` تاني.

## الأزرار

| زرار | بيعرض إيه |
|---|---|
| 📊 حالة النظام | شغال/متوقف، آخر تشغيل، إشارات النهاردة من الحد اليومي، آخر إشارة |
| 📈 آخر الإشارات | آخر 5 إشارات: دخول، أعلى مستوى، من إمتى |
| 🏆 النتائج الأسبوعية | قائمة أسابيع (السبت → الجمعة، بتوقيت القاهرة)، وكل أسبوع لوحده |
| 🔥 الصفقات المفتوحة | الصفقات اللي لسه في الـ48 ساعة: أعلى مستوى، فاضل كام ساعة |
| ⏸️ إيقاف/▶️ تشغيل | إيقاف الإشارات الجديدة فقط، متابعة الأهداف بتكمل |
| 🔎 حلل عملة الآن | تكتب اسم العملة، يرد بشروط البوت الأربعة (نجح/فشل مع الأرقام)، الأهداف والستوب من السعر الحالي، وقراءة أوسع: الاتجاه 1h و4h والموقع في مدى 7 أيام |
| ⚙️ الإعدادات | الحد اليومي، الشروط، الاختراق، الأهداف، الستوب، العملات |

## اختياري: تعبئة الأيام اللي فاتت

`python3 backfill.py` بيطبع، و`python3 backfill.py --write` بيكتب، تقدير للـ7 أيام الأخيرة
من الـ IDs الموجودة في `state.json` (سعر الدخول ~= إغلاق شمعة الساعة، وموسوم `approx`).

## الاختبار محليًا

`node --check worker.js` و`node test_worker.mjs` (بيشتغل بـ fetch متظاهر، مش بيتصل بتيليجرام).
