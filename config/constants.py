"""Configuration constants and message templates.

Only "free" constants live at module scope. Anything that *requires* an
environment variable (most importantly the bot token) is exposed through a
getter so that simply importing this module never raises — keeping tests,
linters, and tooling happy.
"""

from __future__ import annotations

import os

from dotenv import load_dotenv

# Load variables from a local .env if present. Safe to call when no file
# exists; it just becomes a no-op.
load_dotenv()


# ---------------------------------------------------------------------------
# Environment-driven configuration
# ---------------------------------------------------------------------------


def get_bot_token() -> str:
    """Return the Telegram bot token, raising if it's missing.

    Kept as a function (rather than a module-level constant) so that
    `import config.constants` never crashes when the env var is unset.
    """
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN is not set (in .env or the deployment's environment)."
        )
    return token


def get_port() -> int:
    """Return the HTTP port for the webhook / health-check server."""
    return int(os.environ.get("PORT", "8080"))


# Optional values — safe to evaluate at import time because they default to
# None / False when the variable is absent.
WEBHOOK_URL: str | None = os.environ.get("WEBHOOK_URL") or os.environ.get("RENDER_EXTERNAL_URL")
WEBHOOK_SECRET: str | None = os.environ.get("WEBHOOK_SECRET_TOKEN")
IS_RENDER: bool = bool(os.environ.get("RENDER"))


# ---------------------------------------------------------------------------
# Playlist extraction
# ---------------------------------------------------------------------------

# Hard cap on how many videos we ever pull from a single playlist.
MAX_PLAYLIST_RESULTS = 500

# Cache extracted playlists for half an hour so repeated requests for the
# same link don't re-hit YouTube.
PLAYLIST_CACHE_TTL_SECONDS = 1800
PLAYLIST_CACHE_MAXSIZE = 100

# Regex used to detect a playlist link inside an arbitrary text message.
YOUTUBE_PLAYLIST_PATTERN = r"(?:https?://)?(?:www\.)?youtube\.com/playlist\?list=([a-zA-Z0-9_-]+)"


# ---------------------------------------------------------------------------
# Range-selection UI
# ---------------------------------------------------------------------------

# Below this many videos, send them all immediately; above it, show the
# user a keyboard so they can pick a 50-video chunk.
RANGE_SIZE = 50
MAX_RANGES_PER_ROW = 3

# The "all videos" shortcut button is only sensible up to a point — past
# that, we force the user to chunk.
ENABLE_ALL_VIDEOS_OPTION = True
ALL_VIDEOS_OPTION_THRESHOLD = 200


# ---------------------------------------------------------------------------
# Audio conversion (playlist → m4a files)
# ---------------------------------------------------------------------------

# Telegram bots may upload files up to 50 MB; leave headroom for safety.
MAX_AUDIO_FILE_BYTES = 48 * 1024 * 1024

# Per-track guards so one stuck download can't kill a whole invocation.
AUDIO_DOWNLOAD_TIMEOUT_SECONDS = 90
# Without a serverless time limit (GitHub Actions, local): room for a slow
# download plus the re-encode of a multi-hour track.
AUDIO_LONG_TIMEOUT_SECONDS = 900
# Tracks downloaded/re-encoded ahead while the current one uploads (still
# sent strictly in order). GitHub runners have 4 cores and the disk.
AUDIO_PREFETCH_TRACKS = 3
AUDIO_UPLOAD_TIMEOUT_SECONDS = 60

# Serverless work chaining: stop STARTING new tracks once this much of
# the invocation has elapsed. Budget + download timeout + upload timeout
# must stay below vercel.json's maxDuration (300 s), so the track in
# flight when the budget runs out can still finish safely.
AUDIO_BATCH_TIME_BUDGET_SECONDS = 140

# Pause between audio sends (flood control) and the bail-out threshold
# when downloads fail back-to-back (e.g. YouTube rate-limiting the host).
AUDIO_SEND_DELAY_SECONDS = 1.0
AUDIO_MAX_CONSECUTIVE_FAILURES = 5

# A Netscape cookies.txt for YouTube is a few KB; anything bigger than
# this is not a cookie file.
MAX_COOKIE_FILE_BYTES = 256 * 1024


# ---------------------------------------------------------------------------
# Video speed change (any video sent to the bot → faster copy)
# ---------------------------------------------------------------------------

# Speeds offered as buttons under every received video, in order.
VIDEO_SPEED_OPTIONS = (1.1, 1.2, 1.25, 1.3, 1.4, 1.5, 1.6, 1.7, 1.75, 1.8, 1.9, 2.0)
VIDEO_SPEEDS_PER_ROW = 4

# Plain Bot API hard limits (getFile download / bot upload). Without
# MTProto credentials these cap which videos the bot can process.
BOT_API_MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024
BOT_API_MAX_UPLOAD_BYTES = 50 * 1024 * 1024

# With MTProto (TELEGRAM_API_ID / TELEGRAM_API_HASH set) bots may move
# files up to 2 GB; leave headroom.
MTPROTO_MAX_FILE_BYTES = 1990 * 1024 * 1024

# Serverless /tmp is ~512 MB and must hold the input AND the output, so
# inputs above this are refused on Vercel instead of failing midway.
SERVERLESS_MAX_VIDEO_BYTES = 240 * 1024 * 1024

# Video jobs re-encode the picture (car-compatible, up to 1080p30), which
# takes minutes for long clips. Vercel functions stop at 300 s, so jobs
# whose output is longer than this go to GitHub Actions instead.
SERVERLESS_MAX_ENCODE_SECONDS = 8 * 60
# Guards against a hung ffmpeg; fits inside the 120-minute workflow.
VIDEO_SPEED_TIMEOUT_SECONDS = 6600
VIDEO_TRANSFER_TIMEOUT_SECONDS = 1800

# Endpoint that runs one speed job on Vercel (see api/index.py).
SPEED_ENDPOINT_PATH = "/api/speed"

# /merge: clips collected per merge, and the endpoint that runs a merge
# on Vercel (see api/index.py).
MERGE_MIN_CLIPS = 2
MERGE_MAX_CLIPS = 30
MERGE_ENDPOINT_PATH = "/api/merge"


def get_mtproto_credentials() -> tuple[int, str] | None:
    """Return ``(api_id, api_hash)`` from my.telegram.org, if configured."""
    api_id = os.environ.get("TELEGRAM_API_ID")
    api_hash = os.environ.get("TELEGRAM_API_HASH")
    if not api_id or not api_hash:
        return None
    try:
        return int(api_id), api_hash
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Outbound send pacing (stay under Telegram's flood limits)
# ---------------------------------------------------------------------------

# Pause briefly after every Nth message in a batch.
MESSAGE_DELAY_BATCH_SIZE = 3
MESSAGE_DELAY_SECONDS = 0.3


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

LOGGING_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"


# ---------------------------------------------------------------------------
# User-facing message templates (Arabic)
# ---------------------------------------------------------------------------


class Messages:
    """Centralised user-facing strings.

    Wording is preserved verbatim from the previous release so users see no
    change in voice or tone.
    """

    # — Welcome / help —
    WELCOME_MSG = (
        "🎵 أهلاً وسهلاً بك، أيها الكريم، في خدمة استخراج كنوز اليوتيوب الموسيقية!\n\n"
        "تفضل بإرسال رابط قائمة التشغيل التي تود استخراج محتوياتها، "
        "وسيكون لي الشرف في تقديم جميع الفيديوهات إليك بأجمل ترتيب."
    )
    # HTML (not Markdown): command names such as /merge_done contain "_".
    HELP_MSG = (
        "📋 <b>دليل استخدام البوت</b>\n\n"
        "🎵 <b>قوائم تشغيل يوتيوب</b>\n"
        "أرسل رابط قائمة تشغيل، مثل:\n"
        "<code>https://www.youtube.com/playlist?list=PLxxx</code>\n"
        "ثم اختر ما تريد:\n"
        "• 📋 روابط المقاطع: كل فيديو برابطه بالترتيب مع العنوان والقناة "
        "(القوائم الكبيرة تُقسَّم إلى أزرار، 50 فيديو لكل زر)\n"
        "• 🎧 ملفات صوتية: كل مقطع ملف m4a بالترتيب، بجودة عالية وحجم يناسب تيليجرام\n\n"
        "📥 <b>تنزيل مقطع من يوتيوب</b>\n"
        "أرسل رابط أي مقطع (أو Shorts)، ثم اختر الجودة (1080p إلى 360p)، "
        "وإن شئت أضف القص والتسريع والضغط، فتصلك نتيجة واحدة نهائية جاهزة.\n\n"
        "🎬 <b>أدوات الفيديو</b>\n"
        "أرسل أي مقطع فيظهر لك:\n"
        "• ⚡ تسريع المقطع: من ×1.1 إلى ×2\n"
        "• ✂️ اقتطاع جزء: اكتب البداية والنهاية، مثل <code>34:00 37:20</code>\n"
        "• 🗜️ ضغط الحجم: أصغر بنحو 80٪، أو «ضغط أقصى» أصغر بنحو 90٪\n"
        "• 🎯 ضغط ذكي: يقيس المقطع ويختار أصغر حجم تبقى فيه الصورة كالأصل تقريباً\n"
        "اختر عملية أو أكثر معاً ثم «▶️ ابدأ»، فتصلك نتيجة واحدة نهائية. "
        "ومن الصف الأول تختار الجودة: 🚗 للسيارة (30 إطاراً) أو 💎 الجودة الأصلية "
        "(القص وحده دون أي إعادة ترميز).\n\n"
        "🎞️ <b>دمج عدة مقاطع في مقطع واحد</b>\n"
        "1️⃣ أرسل /merge\n"
        "2️⃣ أرسل المقاطع بالترتيب الذي تريده (من 2 إلى 30 مقطعاً)\n"
        "3️⃣ اضغط «✅ نفّذ الدمج» أو اكتب: نفذ\n"
        "4️⃣ اختر: 🚗 للسيارة مع انتقال، أو 💎 جودة أصلية مع انتقال، "
        "أو 🔒 دون أي تأثير (دمج مباشر بلا انتقال)\n\n"
        "⌨️ <b>الأوامر</b>\n"
        "/start — بدء البوت\n"
        "/help — هذا الدليل\n"
        "/merge — بدء دمج مقاطع\n"
        "/merge_done — تنفيذ الدمج\n"
        "/merge_cancel — إلغاء الدمج"
    )

    # — Progress —
    EXTRACTING_VIDEOS = (
        "🎵 جارٍ استكشاف كنوز قائمة التشغيل واستخراج محتوياتها الثمينة. "
        "نرجو منك التأني قليلاً، فإن الأعمال الجليلة تحتاج إلى وقت وعناية."
    )
    FOUND_VIDEOS_SENDING = (
        "✅ لقد وُفقنا في العثور على {} فيديو نفيس في هذه القائمة المباركة.\n"
        "والآن نشرع في تقديمها إليك، درة تلو الأخرى، بأحسن ترتيب..."
    )
    # — Links or audio: asked once per playlist link —
    PLAYLIST_CHOICE_PROMPT = "✅ وجدت {} مقطعاً في هذه القائمة.\n\nماذا تريد أن أرسل لك؟"
    CHOICE_LINKS_BUTTON = "📋 روابط المقاطع"
    CHOICE_AUDIO_BUTTON = "🎧 ملفات صوتية (m4a)"
    CHOSEN_LINKS = "✅ وجدت {} مقطعاً في هذه القائمة.\nاخترت: 📋 روابط المقاطع"
    CHOSEN_AUDIO = "✅ وجدت {} مقطعاً في هذه القائمة.\nاخترت: 🎧 ملفات صوتية (m4a)"
    SENDING_RANGE_VIDEOS = "🎵 جارٍ إرسال الفيديوهات من {} إلى {} من أصل {} فيديو..."

    # — Range-selection keyboard —
    RANGE_SELECTION_PROMPT = (
        "📋 تم استخراج {} فيديو من هذه القائمة المباركة.\n\n"
        "🎯 لسهولة التصفح والوصول السريع، تفضل باختيار النطاق المرغوب من الأزرار أدناه:"
    )
    RANGE_BUTTON_TEMPLATE = "{}-{}"
    ALL_VIDEOS_BUTTON = "📥 جميع الفيديوهات"
    NEXT_RANGE_PROMPT = (
        "🎯 لسهولة الوصول للمزيد من الفيديوهات، تفضل باختيار النطاق التالي من الأزرار أدناه:"
    )

    # — Completion —
    ALL_VIDEOS_SENT = "✅ تم بحمد الله تقديم جميع الفيديوهات الـ {} بأتم نجاح وأكمل صورة!"

    # — Audio conversion —
    CONVERT_TO_AUDIO_BUTTON = "🎧 تحويل الكل إلى ملفات صوتية (m4a)"
    AUDIO_CONVERSION_STARTED = (
        "🎧 بسم الله نبدأ! جارٍ تحويل {} مقطعاً إلى ملفات صوتية بصيغة m4a "
        "وإرسالها إليك تباعاً وبالترتيب.\n"
        "التحميل يستغرق بعض الوقت، فنرجو منك كريم الصبر..."
    )
    AUDIO_QUEUED = (
        "⏳ استلمنا طلبك! يبدأ تحويل القائمة إلى ملفات صوتية خلال دقيقة تقريباً، "
        "وتصلك الملفات تباعاً وبالترتيب."
    )
    AUDIO_ITEM_FAILED = "⚠️ نعتذر منك، تعذر تحويل المقطع رقم {}: {}\n🔗 {}"
    AUDIO_ALL_SENT = "✅ تم بحمد الله إرسال {} ملفاً صوتياً (من إجمالي {} مقطعاً في القائمة)!"
    AUDIO_RESUME_PROMPT = (
        "⏸️ توقف الإرسال مؤقتاً عند المقطع رقم {}. "
        "تفضل بالضغط على الزر أدناه لاستئناف الإرسال من حيث توقفنا:"
    )
    AUDIO_RESUME_BUTTON = "▶️ استئناف الإرسال"
    AUDIO_ABORTED_FAILURES = (
        "❌ توقفنا مؤقتاً بعد تعذر تحويل عدة مقاطع متتالية — قد يكون يوتيوب "
        "يقيد التحميل من خادمنا في الوقت الراهن. يمكنك التكرم بالمحاولة "
        "لاحقاً عبر زر الاستئناف أدناه:"
    )

    # — Per-user YouTube cookies —
    COOKIES_REQUIRED = (
        "🔐 لتحويل المقاطع إلى ملفات صوتية، يشترط يوتيوب تسجيل الدخول عند "
        "التحميل من خوادمنا.\n\n"
        "لمرة واحدة فقط: أرسل لي ملف الكوكيز الخاص بك (cookies.txt) هنا "
        "كمستند 📎، وسأحفظه مشفراً لحسابك وحدك ولن يستخدمه أحد سواك.\n\n"
        "طريقة الحصول عليه من متصفح كروم:\n"
        "1️⃣ سجّل الدخول إلى youtube.com (يُفضّل بحساب جوجل احتياطي وليس الأساسي)\n"
        "2️⃣ ثبّت الإضافة: Get cookies.txt LOCALLY\n"
        "3️⃣ وأنت في صفحة يوتيوب، افتح الإضافة واضغط Export\n"
        "4️⃣ أرسل الملف الناتج هنا، ثم اضغط زر التحويل من جديد"
    )
    COOKIES_SAVED = (
        "✅🔐 تم استلام ملف الكوكيز وحفظه مشفراً لحسابك وحدك.\n"
        "تفضل الآن بالضغط على زر التحويل 🎧 لبدء العمل!"
    )
    COOKIES_MESSAGE_DELETED_NOTE = "🗑️ كما حذفنا رسالتك التي تحوي الملف حفاظاً على خصوصيتك."
    COOKIES_INVALID = (
        "⚠️ الملف المرسل لا يبدو ملف كوكيز صالحاً بصيغة Netscape يخص يوتيوب. "
        "نرجو التأكد من تصديره عبر إضافة Get cookies.txt LOCALLY وأنت على "
        "موقع يوتيوب، ثم إرساله من جديد."
    )
    COOKIES_EXPIRED = (
        "🔐 يبدو أن صلاحية الكوكيز الخاصة بك قد انتهت أو رفضها يوتيوب. "
        "نرجو إرسال ملف cookies.txt جديد هنا كمستند 📎، ثم الضغط على زر "
        "الاستئناف أدناه:"
    )
    COOKIES_UNAVAILABLE = (
        "❌ نعتذر، خدمة حفظ الكوكيز غير مهيأة على الخادم في الوقت الراهن. "
        "نرجو إبلاغ مشغل البوت مشكورين."
    )

    # — Video speed change —
    SPEED_PROMPT = "⚡ تفضل باختيار السرعة التي تود تحويل المقطع إليها:"
    SPEED_BUTTON_TEMPLATE = "×{}"
    SPEED_ANSWER_STARTED = "⏳ بدأنا العمل على السرعة ×{}"
    SPEED_QUEUED = (
        "⏳ أرسلنا المقطع إلى خادم المعالجة لتحويله إلى السرعة ×{}. "
        "يبدأ العمل خلال دقيقة تقريباً، وقد تستغرق المقاطع الطويلة عدة دقائق..."
    )
    SPEED_DOWNLOADING = "📥 جارٍ تنزيل المقطع لتحويله إلى السرعة ×{}..."
    SPEED_PROCESSING = "⚙️ جارٍ تغيير سرعة المقطع إلى ×{}، وقد يستغرق ذلك عدة دقائق..."
    SPEED_UPLOADING = "📤 جارٍ رفع المقطع بالسرعة ×{}، المقاطع الطويلة تحتاج بعض الوقت..."
    SPEED_DONE_CAPTION = "⚡ السرعة ×{}"
    SPEED_FAILED = "❌ نعتذر، تعذر تغيير سرعة المقطع إلى ×{}. نرجو إعادة المحاولة."
    SPEED_SOURCE_MISSING = "❌ لم نعد نجد المقطع الأصلي، فلعله حُذف. نرجو إرساله من جديد."
    SPEED_TOO_LARGE = (
        "⚠️ حجم المقطع ({} ميجا) أكبر من الحد المسموح به حالياً ({} ميجا)، فلا يمكننا معالجته."
    )

    # — Video menu & trimming —
    # The message under every video. {} is VIDEO_MENU_CHOSEN or _NOTHING.
    VIDEO_MENU_PROMPT = (
        "🎬 ماذا تود أن تفعل بهذا المقطع؟\n"
        "اختر عملية أو أكثر، ثم اضغط «▶️ ابدأ» لتصلك نتيجة واحدة نهائية.\n\n"
        "{}\n\n"
        "🚗 للسيارة: 30 إطاراً بالضبط، جاهز لفلاشة USB على شاشة السيارة.\n"
        "💎 الجودة الأصلية: نفس دقة المقطع وعدد إطاراته."
    )
    VIDEO_MENU_NOTHING = "👇 لم تختر شيئاً بعد."
    VIDEO_MENU_CHOSEN = "✅ اخترت: {}"
    QUALITY_CAR_BUTTON = "🚗 للسيارة 30fps"
    QUALITY_ORIGINAL_BUTTON = "💎 الجودة الأصلية"
    QUALITY_TAG_CAR = "🚗 للسيارة (30 إطاراً)"
    QUALITY_TAG_ORIGINAL = "💎 بالجودة الأصلية"
    TRIM_ORIGINAL_NOTE = (
        "💎 سيُقص المقطع دون أي إعادة ترميز، فتبقى جودته مطابقة للأصل تماماً. "
        "قد يبدأ الجزء قبل التوقيت المطلوب بلحظات، لأن القص الخالي من أي فقد "
        "يبدأ من أقرب إطار مفتاحي."
    )
    MENU_TRIM_BUTTON = "✂️ اقتطاع جزء"
    MENU_TRIM_CHOSEN = "✂️ القص: {}"
    MENU_SPEED_BUTTON = "⚡ تسريع المقطع"
    MENU_SPEED_CHOSEN = "⚡ السرعة ×{}"
    MENU_CLEAR_BUTTON = "✖️ إلغاء"
    MENU_COMPRESS_BUTTON = "🗜️ ضغط (~80٪)"
    MENU_COMPRESS_MAX_BUTTON = "🗜️ ضغط أقصى (~90٪)"
    # Smart: the smallest size that still looks as good as the source (VMAF 90).
    MENU_COMPRESS_SMART_BUTTON = "🎯 ضغط ذكي: أصغر حجم بلا تشويش"
    MENU_GO_BUTTON = "▶️ ابدأ"
    MENU_BACK_BUTTON = "↩️ رجوع"
    # {0} is a hidden link that carries the video's details; keep it first.
    TRIM_PROMPT = (
        "{0} أرسل بداية ونهاية الجزء المطلوب، مثل:\n"
        "<code>34:00 37:20</code>\n"
        "ويمكنك ذكر الساعات أيضاً: <code>1:05:00 1:10:30</code>\n"
        "ولتقص من وقت معيّن حتى النهاية أرسل البداية فقط: <code>30:00</code>"
    )
    TRIM_PLACEHOLDER = "34:00 37:20"
    TRIM_INVALID = (
        "❌ لم نفهم التوقيت، فاكتب البداية ثم النهاية والنهاية بعد البداية، "
        "أو البداية وحدها للقص حتى النهاية."
    )
    TRIM_TO_END = "النهاية"
    TRIM_OUT_OF_RANGE = "❌ البداية بعد نهاية المقطع، فمدته {}."
    TRIM_QUEUED = (
        "⏳ المقطع كبير، لذا أرسلناه إلى خادم المعالجة لاقتطاع الجزء {}. "
        "يبدأ العمل خلال دقيقة تقريباً..."
    )
    TRIM_DOWNLOADING = "📥 جارٍ تنزيل المقطع لاقتطاع الجزء {}..."
    TRIM_PROCESSING = "⚙️ جارٍ اقتطاع الجزء {}، وقد يستغرق ذلك بضع دقائق..."
    TRIM_UPLOADING = "📤 جارٍ رفع الجزء {}..."
    TRIM_DONE_CAPTION = "✂️ {}"
    TRIM_FAILED = "❌ نعتذر، تعذر اقتطاع الجزء {}. نرجو إعادة المحاولة."

    # — Video compression —
    COMPRESS_ANSWER_STARTED = "⏳ بدأنا ضغط المقطع"
    COMPRESS_QUEUED = (
        "⏳ أرسلنا المقطع إلى خادم المعالجة لضغطه. "
        "يبدأ العمل خلال دقيقة تقريباً، وقد تستغرق المقاطع الطويلة عدة دقائق..."
    )
    COMPRESS_DOWNLOADING = "📥 جارٍ تنزيل المقطع لضغطه..."
    COMPRESS_PROCESSING = "⚙️ جارٍ ضغط المقطع بجودة عالية، وقد يستغرق ذلك بضع دقائق..."
    COMPRESS_UPLOADING = "📤 جارٍ رفع المقطع المضغوط..."
    COMPRESS_DONE_CAPTION = "🗜️ تم الضغط: {} ← {} ميجا (وفّرنا {}٪)"
    COMPRESS_DONE_CAPTION_NO_SAVING = "🗜️ تم الضغط: {} ← {} ميجا"
    COMPRESS_FAILED = "❌ نعتذر، تعذر ضغط المقطع. نرجو إعادة المحاولة."
    # Under each compressed result. {0} is a hidden link that carries the
    # original video's details; keep it first.
    COMPRESS_AGAIN_PROMPT = (
        "{0} تريد حجماً أصغر؟ يضغط البوت المقطع الأصلي من جديد إلى حجم أصغر "
        "بنحو 70٪ من هذا الناتج، دون أن تنزّل شيئاً. كلما صغر الحجم قلّت الجودة."
    )
    COMPRESS_AGAIN_BUTTON = "🗜️ أصغر مرة أخرى (~70٪)"

    # — Several operations in one job (the video message's "start") —
    COMBO_NO_SPEED_BUTTON = "بدون تسريع"
    COMBO_EMPTY = "اختر عملية واحدة على الأقل: القص أو السرعة أو الضغط."
    COMBO_ANSWER_STARTED = "⏳ بدأنا، وستصلك نتيجة واحدة نهائية"
    # {} lists the operations, e.g. "✂️ 30:00–النهاية + ⚡ ×1.2 + 🗜️ ضغط أقصى".
    COMBO_COMPRESS_LABEL = "🗜️ ضغط"
    COMBO_MAX_LABEL = "🗜️ ضغط أقصى"
    COMBO_SMART_LABEL = "🎯 ضغط ذكي"
    COMBO_QUEUED = (
        "⏳ أرسلنا المقطع إلى خادم المعالجة لتنفيذ: {}\n"
        "يبدأ العمل خلال دقيقة تقريباً، وقد تستغرق المقاطع الطويلة عدة دقائق..."
    )
    COMBO_DOWNLOADING = "📥 جارٍ تنزيل المقطع لتنفيذ: {}..."
    COMBO_PROCESSING = (
        "⚙️ جارٍ التنفيذ: {}\nبأسرع ترتيب، وبترميز واحد للمقطع كله، وقد يستغرق ذلك بضع دقائق..."
    )
    COMBO_UPLOADING = "📤 جارٍ رفع النتيجة: {}..."
    COMBO_DONE_CAPTION = "✅ {}"
    COMBO_SIZE_LINE = "📦 {} ← {} ميجا (أصغر بـ {}٪)"
    COMBO_SIZE_LINE_NO_SAVING = "📦 {} ← {} ميجا"
    COMBO_FAILED = "❌ نعتذر، تعذر تنفيذ: {}. نرجو إعادة المحاولة."

    # — Main keyboard (always shown under the message box) —
    KEYBOARD_MERGE = "🎞️ دمج مقاطع"
    KEYBOARD_MERGE_RUN = "✅ نفّذ الدمج"
    KEYBOARD_MERGE_CANCEL = "❌ إلغاء الدمج"
    KEYBOARD_HELP = "📋 المساعدة"
    KEYBOARD_PLACEHOLDER = "أرسل رابط قائمة تشغيل أو مقطع فيديو..."

    # — Merging clips (/merge) —
    MERGE_STARTED = (
        "🎞️ تم تفعيل وضع الدمج.\n\n"
        "أرسل الآن المقاطع التي تود دمجها بالترتيب الذي تريده (مقطعان على الأقل، "
        "وحتى {} مقطعاً)، وعند الانتهاء اضغط «✅ نفّذ الدمج» أو اكتب: نفذ\n\n"
        "سيُدمج الجميع في مقطع واحد مع انتقال تدريجي ناعم بين كل مقطع والذي يليه.\n"
        "للإلغاء: /merge_cancel"
    )
    MERGE_ADDED = "✅ أُضيف المقطع رقم {} إلى الدمج.\nأرسل المزيد، أو اضغط «نفّذ الدمج» عند الانتهاء."
    MERGE_RUN_BUTTON = "✅ نفّذ الدمج"
    MERGE_CANCEL_BUTTON = "❌ إلغاء"
    MERGE_NOT_ACTIVE = "ℹ️ لا يوجد دمج قيد الإعداد. ابدأ بالأمر /merge ثم أرسل المقاطع."
    MERGE_NEED_MORE = "⚠️ أرسل مقطعين على الأقل قبل تنفيذ الدمج (المضاف حتى الآن: {})."
    MERGE_FULL = "⚠️ وصلت إلى الحد الأقصى ({} مقطعاً)، فلم يُضف هذا المقطع. اضغط «نفّذ الدمج» الآن."
    MERGE_CANCELLED = "🗑️ تم إلغاء الدمج."
    MERGE_TOO_LARGE = (
        "⚠️ مجموع أحجام المقاطع ({} ميجا) أكبر من الحد المسموح به حالياً ({} ميجا)، فلا يمكننا دمجها."
    )
    MERGE_ANSWER_STARTED = "⏳ بدأنا دمج {} مقاطع"
    MERGE_QUEUED = (
        "⏳ أرسلنا المقاطع ({}) إلى خادم المعالجة لدمجها. "
        "يبدأ العمل خلال دقيقة تقريباً، وقد يستغرق الدمج عدة دقائق..."
    )
    MERGE_DOWNLOADING = "📥 جارٍ تنزيل المقطع {} من {}..."
    MERGE_PROCESSING = "⚙️ جارٍ دمج {} مقاطع، وقد يستغرق ذلك عدة دقائق..."
    MERGE_MODE_PROMPT = (
        "كيف تود دمج المقاطع ({})؟\n\n"
        "🚗 للسيارة: 30 إطاراً مع انتقال ناعم، جاهز لفلاشة USB على شاشة السيارة.\n\n"
        "💎 جودة أصلية مع انتقال: نفس الدقة وعدد الإطارات، بجودة لا تفرّقها العين عن الأصل.\n\n"
        "🔒 دون أي تأثير: دمج مباشر دون انتقال ودون إعادة ترميز، فتبقى كل لقطة مطابقة "
        "للأصل تماماً (يتطلب أن تكون المقاطع بنفس الصيغة)."
    )
    MERGE_MODE_CAR_BUTTON = "🚗 للسيارة + انتقال ناعم"
    MERGE_MODE_ORIGINAL_BUTTON = "💎 جودة أصلية + انتقال ناعم"
    MERGE_MODE_LOSSLESS_BUTTON = "🔒 دون أي تأثير (بلا انتقال)"
    MERGE_TAG_CAR = "🚗 للسيارة (30 إطاراً) مع انتقال ناعم"
    MERGE_TAG_ORIGINAL = "💎 بالجودة الأصلية مع انتقال ناعم"
    MERGE_TAG_LOSSLESS = "🔒 دون أي تأثير على الجودة"
    MERGE_TAG_LOSSLESS_FALLBACK = (
        "💎 بالجودة الأصلية دون انتقال (المقاطع بصيغ مختلفة، فتعذّر الدمج المباشر "
        "وأُعيد ترميزها بجودة لا تفرّقها العين)"
    )
    MERGE_UPLOADING = "📤 جارٍ رفع المقطع المدمج..."
    MERGE_DONE_CAPTION = "🎞️ دمج {} مقاطع — المدة {}"
    MERGE_FAILED = "❌ نعتذر، تعذر دمج المقاطع. نرجو إعادة المحاولة."

    # — YouTube video links: quality + operations, then one job —
    # {} is VIDEO_MENU_CHOSEN.
    YOUTUBE_MENU_PROMPT = (
        "📥 تنزيل من يوتيوب\n"
        "اختر الجودة، وإن شئت أضف القص أو التسريع أو الضغط، ثم اضغط «▶️ ابدأ» "
        "فتصلك نتيجة واحدة نهائية جاهزة.\n\n"
        "{}\n\n"
        "📺 الجودة «حتى»: إن لم تتوفر في المقطع نُزّل أعلى جودة أقل منها.\n"
        "🚗 للسيارة: 30 إطاراً بالضبط، جاهز لفلاشة USB على شاشة السيارة.\n"
        "💎 الجودة الأصلية: نفس دقة المقطع وعدد إطاراته."
    )
    YOUTUBE_MENU_DOWNLOAD = "📥 تنزيل {}p"
    # Download-only jobs; {} is the picked height.
    YOUTUBE_QUEUED = "⏳ استلمنا طلبك، وسيبدأ تنزيل المقطع ({}p) خلال دقيقة تقريباً..."
    YOUTUBE_DOWNLOADING = "📥 جارٍ تنزيل المقطع من يوتيوب ({}p)..."
    YOUTUBE_PROCESSING = "⚙️ جارٍ تجهيز المقطع ({}p)..."
    YOUTUBE_UPLOADING = "📤 جارٍ إرسال المقطع إليك ({}p)..."
    YOUTUBE_DONE_CAPTION = "📥 من يوتيوب — حتى {}p"
    # The details lines under every finished video (plain text).
    CAPTION_CHOICES = "⚙️ اختياراتك:"
    CAPTION_RESULT = "📊 النتيجة:"
    CAPTION_CHOICE_QUALITY = "📺 الجودة المطلوبة: حتى {}p"
    CAPTION_CHOICE_DOWNLOAD_ONLY = "📥 تنزيل فقط: المقطع كما هو من يوتيوب، بلا إعادة ترميز"
    CAPTION_CHOICE_TRIM = "✂️ القص: {}"
    CAPTION_CHOICE_SPEED = "⚡ السرعة: ×{}"
    CAPTION_CHOICE_COMPRESS = "🗜️ الضغط: {}"
    CAPTION_COMPRESS_STRONG = "عادي (توفير قرابة 80٪)"
    CAPTION_COMPRESS_MAX = "أقصى (توفير قرابة 90٪)"
    CAPTION_COMPRESS_SMART = "ذكي (أصغر حجم بجودة VMAF 90)"
    CAPTION_COMPRESS_AGAIN = "أصغر مرة أخرى (توفير قرابة {}٪ من الأصل)"
    CAPTION_CHOICE_FORMAT = "🎬 صيغة المخرج: {}"
    CAPTION_FORMAT_CAR = "🚗 للسيارة (H.264، 30 إطاراً/ث، حتى 1080p)"
    CAPTION_FORMAT_ORIGINAL = "💎 الجودة الأصلية (نفس الدقة والإطارات)"
    CAPTION_SIZES = "{} ← {} ميجا"
    CAPTION_SIZES_SAVED = "{} ← {} ميجا (أصغر بـ {}٪)"
    CAPTION_SIZE_DURATION = "📦 الحجم: {} · ⏱️ المدة: {}"
    CAPTION_YOUTUBE_SOURCE = "📥 المصدر من يوتيوب: {}"
    CAPTION_PICTURE = "🎞️ الصورة: {}"
    CAPTION_SOUND = "🔊 الصوت: {}"
    CAPTION_FILE = "📦 الحجم: {} ميجا · ⏱️ المدة: {}"
    CAPTION_FPS = "{} إطاراً/ث"
    CAPTION_KBPS = "{} كيلوبت/ث"
    CAPTION_STEREO = "ستيريو"
    CAPTION_MONO = "أحادي"
    CAPTION_SURROUND = "{} قنوات"
    YOUTUBE_FAILED = "❌ نعتذر، تعذر تنزيل المقطع ({}p). نرجو المحاولة مرة أخرى بعد قليل."
    # HTML; {} is YouTube's own reason.
    YOUTUBE_BLOCKED = (
        "❌ رفض يوتيوب التنزيل مؤقتاً. نرجو الضغط على «▶️ ابدأ» مرة أخرى بعد دقائق.\n<code>{}</code>"
    )
    YOUTUBE_UNAVAILABLE = (
        "❌ لا يمكن تنزيل هذا المقطع (قد يكون خاصاً أو محذوفاً أو بثاً مباشراً "
        "أو أكبر من 2 جيجا).\n<code>{}</code>"
    )

    # — Errors —
    FAILED_EXTRACT_PLAYLIST_ID = (
        "❌ يؤسفني أن أبلغك أنه لم يتسن لنا استخراج معرف قائمة التشغيل. "
        "نرجو منك التكرم بالتأكد من صحة رابط القائمة المرسل من موقع اليوتيوب."
    )
    FAILED_EXTRACT_VIDEOS_PRIVATE_EMPTY = (
        "❌ لقد واجهتنا صعوبة في استخراج محتويات هذه القائمة النبيلة. "
        "يبدو أنها قد تكون ذات طابع خاص أو خالية من المحتوى في الوقت الراهن."
    )
    PLAYLIST_DATA_NOT_FOUND = (
        "❌ لم نتمكن من العثور على بيانات قائمة التشغيل المطلوبة. "
        "نرجو منك مشكورين إعادة إرسال رابط القائمة مرة أخرى."
    )
    ERROR_OCCURRED_TRY_AGAIN = "❌ يؤسفني أن أعلمك بحدوث خطأ عارض. نرجو منك التكرم بإعادة المحاولة."
