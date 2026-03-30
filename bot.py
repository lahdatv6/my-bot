import logging, os, re, asyncio, signal, sys, threading, json
from http.server import HTTPServer, BaseHTTPRequestHandler
import httpx
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, BotCommand
from telegram.ext import ApplicationBuilder, ContextTypes, MessageHandler, CommandHandler, filters, CallbackQueryHandler
from telegram.error import Conflict, NetworkError, TimedOut

logging.basicConfig(level=logging.INFO)

class LocalDB:
    def __init__(self, filename='database.json'):
        self.filename = filename
        if os.path.exists(self.filename):
            try:
                with open(self.filename, 'r', encoding='utf-8') as f:
                    self.data = json.load(f)
            except: self.data = {}
        else: self.data = {}
    def get(self, key, default=None): return self.data.get(key, default)
    def __getitem__(self, key): return self.data.get(key)
    def __setitem__(self, key, value):
        self.data[key] = value
        with open(self.filename, 'w', encoding='utf-8') as f:
            json.dump(self.data, f, ensure_ascii=False, indent=4)
    def keys(self): return self.data.keys()
    def __delitem__(self, key):
        if key in self.data:
            del self.data[key]
            with open(self.filename, 'w', encoding='utf-8') as f:
                json.dump(self.data, f, ensure_ascii=False, indent=4)

db = LocalDB()

class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")

def start_health_server():
    port = int(os.environ.get("PORT", 8080))
    def run():
        httpd = HTTPServer(('0.0.0.0', port), HealthHandler)
        httpd.serve_forever()
    threading.Thread(target=run, daemon=True).start()

# ── خريطة عكسية: group_id → worker_uid ──
GROUP_TO_WORKER = {}   # يُملأ بعد تعريف WORKERS (أسفل)

# حالة انتظار مدخل الخصم: {group_chat_id: uid}
pending_deductions = {}

# حالة انتظار خصم في الجروب العام
pending_admin_deduction = False

# حالة انتظار إضافة مبلغ في الجروب العام
pending_admin_add = False

# حالة انتظار خصم في جروب أبو وردي
pending_wardi_deduction = False

# حالة انتظار إضافة نقاط للمخزن: {chat_id: {'uid': uid, 'srv': key, 'label': label}}
pending_custody_add = {}

# حالة انتظار سحب نقاط من المخزن: {chat_id: {'uid': uid, 'srv': key, 'label': label}}
pending_custody_remove = {}

# حالة خصم يدوي بخطوتين: {chat_id: {'uid': uid, 'step': 'amount'|'reason', 'amount': float}}
pending_deduct_step = {}

# مجموعة (chat_id, message_id) للرسائل المعالجة — لمنع التكرار المزدوج
processed_messages = set()

# مجموعة callback_query_id المعالجة — لمنع تكرار callbacks (تأكيد / تراجع)
processed_callbacks = set()

# جروب أبو سعود العام — يستقبل كل إيصالات العمال
ADMIN_GROUP_ID = -1003803368309

# جروب أبو وردي وأبو العز — نظام مستقل بخزنة ومخزن خاص
ABOU_WARDI_GROUP_ID = -1003785042793
ABOU_WARDI_OWNER_ID = 8412282122   # صاحب الجروب — يُقرأ حسابه الشخصي أيضاً

WORKERS = {
    1062337898: {"name": "أحمد الحماطي", "group": -1003221600280},
    6219102740: {"name": "أمين الحماطي", "group": -1003504555117},
    5423134568: {"name": "محمد منير",    "group": -1003779057465},
    1426253253: {"name": "طه",            "group": -1003723842645},
    857492707:  {"name": "صلاح",          "group": -1003888913270},
    8270215782: {"name": "جواد",          "group": -1003777276939},
    7356581068: {"name": "صفوت",          "group": -1003737530468},
    6673262691: {"name": "أحمد ياسين",   "group": -1003629656178},
}
# خريطة عكسية: group_id → worker_uid
GROUP_TO_WORKER.update({v['group']: uid for uid, v in WORKERS.items()})

# سعر النقطة لكل نوع اشتراك
PRICES = {
    'uni':      12.5,
    'hulk':     20.0,
    'world':    12.5,
    'ibo1':     25.0,
    'ibo_life': 50.0,
}

PATTERNS = {
    'uni':      (r'(\d+)\s*(يونيفرس|يونفرس)',     'يونيفرس'),
    'hulk':     (r'(\d+)\s*هولك',                  'هولك'),
    'world':    (r'(\d+)\s*(وورد كوب|وورد|ورد)',   'وورد كوب'),
    'ibo1':     (r'(\d+)\s*(ايبو سنه|ايبو سنة|سنه ايبو|سنة ايبو)', 'ايبو سنة'),
    'ibo_life': (r'(\d+)\s*(ايبو مدى|مدى الحياة|مدى)', 'ايبو مدى الحياة'),
}

# الترتيب مهم: ibo_life قبل ibo1 لتفادي التداخل
# كل نمط يدعم: الاختصار الإنجليزي، العربي، ومختلف التهجئات والمسافات
LINE2 = [
    ('ibo_life', 'ايبو مدى الحياة', 50.0,
     r'(\d+)\s*(?:2\s*ibo\b|ibo\s*2\b|ibo_life|ايبو\s*مد[ىي](?:\s*الحياة)?|مد[ىي]\s*(?:الحياة\s*)?(?:ايبو)?|مدى)'),
    ('ibo1',     'ايبو سنة',        25.0,
     r'(\d+)\s*(?:1\s*ibo\b|ibo\s*1\b|ibo1|ايبو\s*سن[هة]|سن[هة]\s*(?:ايبو)?|ايبو\s*(?:سنو?يه?|year))'),
    ('hulk',     'هولك',            20.0,
     r'(\d+)\s*(?:hu(?:lk)?\b|هولك|هلك)'),
    ('uni',      'يونيفرس',         12.5,
     r'(\d+)\s*(?:un(?:i(?:verse)?)?\b|يونفرس|يونيفرس|يونفرز)'),
    ('world',    'وورد كوب',        12.5,
     r'(\d+)\s*(?:wo(?:rld)?\b|وورد\s*(?:كوب)?|ورد)'),
    # ايبو بدون تحديد → سنة (افتراضي)
    ('ibo1',     'ايبو سنة',        25.0,
     r'(\d+)\s*(?:ibo\b|ايبو)'),
]

def parse_receipt_lines(text):
    """
    يحلّل الرسالة ويدعم اشتراكات متعددة في رسالة واحدة:
      'both'   → مبلغ + اشتراك أو أكثر
      'points' → اشتراكات فقط بلا مبلغ
      'amount' → مبلغ فقط بلا اشتراكات
    يُعيد {'val', 'subs': [...], 'mode'} أو None.
    كل عنصر في subs: {'count', 'key', 'label', 'price'}
    """
    lines = [l.strip() for l in text.strip().splitlines() if l.strip()]
    if not lines:
        return None

    val  = None
    subs = []

    for line in lines:
        # محاولة مطابقة اشتراك في هذا السطر (مرنة — تجاهل حالة الأحرف والمسافات)
        matched = False
        for key, label, price, pat in LINE2:
            m = re.search(pat, line, re.IGNORECASE | re.UNICODE)
            if m:
                subs.append({'count': int(m.group(1)),
                             'key': key, 'label': label, 'price': price})
                matched = True
                break  # اشتراك واحد لكل سطر

        if not matched:
            # السطر بدون سيرفر
            # إذا لم يحتوِ على حروف عربية → رقم مبلغ
            has_arabic = bool(re.search(r'[\u0600-\u06FF]', line))
            nums = re.findall(r'\d+\.?\d*', line)
            if nums and val is None and not has_arabic:
                val = float(nums[0])

    if val is None and not subs:
        return None

    if val is not None and subs:
        mode = 'both'
    elif subs:
        mode = 'points'
    else:
        mode = 'amount'

    return {'val': val or 0.0, 'subs': subs, 'mode': mode}

EMPTY = lambda uid: {
    'total': 0.0, 'subs_cost': 0.0, 'deductions': [],
    # عدادات المبيعات (المُباعة فعلياً)
    'uni': 0, 'hulk': 0, 'world': 0, 'ibo1': 0, 'ibo_life': 0,
    # عدادات العهدة (إجمالي المضاف للمخزن)
    'c_uni': 0, 'c_hulk': 0, 'c_world': 0, 'c_ibo1': 0, 'c_ibo_life': 0,
    'name': WORKERS.get(uid, {}).get('name', 'موظف'),
}

# خريطة السيرفرات: key → (label, price)
SUBS_MAP = [
    ('uni',      'يونيفرس',         12.5),
    ('hulk',     'هولك',            20.0),
    ('world',    'وورد كوب',        12.5),
    ('ibo1',     'ايبو سنة',        25.0),
    ('ibo_life', 'ايبو مدى الحياة', 50.0),
]

def get_ded_list(acc):
    """يُعيد قائمة الخصومات مع توافق البيانات القديمة (float)."""
    raw = acc.get('deductions', [])
    if isinstance(raw, (int, float)):
        return [{'amount': float(raw), 'reason': '—'}] if float(raw) > 0 else []
    return [d for d in list(raw) if d.get('amount', 0) > 0]

def get_ded_total(acc):
    """يُعيد إجمالي الخصومات كـ float."""
    return sum(d['amount'] for d in get_ded_list(acc))

SEP = "────────────────"

def calc(total, subs_cost, deductions=0.0):
    """الحساب الكامل: إجمالي → ضريبة → عمولة → نقاط → خصومات = المستحق"""
    tax       = total * 0.15
    after_tax = total - tax
    comm      = after_tax * 0.025
    net       = after_tax - comm
    final     = net - subs_cost - deductions
    return tax, comm, net, final

def build_settlement_text(acc, is_done=False):
    """
    تقرير التصفية بالتنسيق الجديد المطلوب:
    👤 الجروب → 💰 إجمالي → ─── → 🏦 ضريبة → 💸 عمولة → ─── → 🖥 سيرفرات → ───
    → 📊 جرد عهدة → ─── → ➖ خصومات → ─── → ✅ الصافي النهائي
    """
    total      = float(acc.get('total', 0.0))
    ded_list   = get_ded_list(acc)
    deductions = get_ded_total(acc)
    name       = acc.get('name', 'موظف')

    # ── الحسبة بالترتيب الدقيق ──
    tax        = total * 0.15
    after_tax  = total - tax
    comm       = after_tax * 0.025
    after_comm = after_tax - comm

    # ── تفصيل تكلفة السيرفرات المباعة ──
    subs_lines = []
    subs_total = 0.0
    for key, label, price in SUBS_MAP:
        qty = int(acc.get(key, 0))
        if qty > 0:
            subtotal = qty * price
            subs_total += subtotal
            subs_lines.append(f"   {label} × {qty} = {subtotal:.2f} ر.س")

    # ── الصافي النهائي ──
    final = after_comm - subs_total - deductions

    lines = [
        f"👤 الجروب: {name}",
        f"💰 إجمالي الإيصالات: {total:.2f} ر.س",
        SEP,
        f"🏦 ضريبة الحساب البنكي (15%): -{tax:.2f} ر.س",
        f"💸 عمولة التحويل (2.5%): -{comm:.2f} ر.س",
        SEP,
        f"🖥 تكلفة السيرفرات بالتفصيل:",
    ]
    if subs_lines:
        lines += subs_lines
    else:
        lines.append("   لا توجد سيرفرات مسجّلة")
    lines.append(f"   الإجمالي: -{subs_total:.2f} ر.س")
    lines.append(SEP)

    # ── جرد رصيد النقاط (العهدة) ──
    custody_lines = []
    for key, label, _ in SUBS_MAP:
        added     = int(acc.get(f'c_{key}', 0))
        sold      = int(acc.get(key, 0))
        remaining = max(0, added - sold)
        if added > 0 or sold > 0:
            custody_lines.append(f"   {label}: مضاف ({added}) — متبقي عهدة ({remaining})")
    if custody_lines:
        lines.append(f"📊 جرد رصيد النقاط:")
        lines += custody_lines
        lines.append(SEP)

    # ── الخصومات اليدوية ──
    if ded_list:
        lines.append("➖ الخصومات اليدوية:")
        for d in ded_list:
            lines.append(f"   {d['amount']:.2f} ر.س | السبب: {d['reason']}")
        lines.append(SEP)

    lines.append(f"✅ الصافي النهائي المطلوب: {final:.2f} ر.س")
    if is_done:
        lines.append("🔄 تم إصفار الحساب كلياً")

    return "\n".join(lines), final

def get_acc(uid):
    base = EMPTY(uid)
    data = db.get(f"v31_w_{uid}")
    if data:
        base.update(dict(data))
    return base

# ── مساعدا قاعدة البيانات غير المتزاملة ──
async def db_get(key, default=None):
    """قراءة async من قاعدة البيانات حتى لا تُجمّد حلقة الأحداث."""
    return await asyncio.to_thread(db.get, key, default)

async def db_set(key, value):
    """كتابة async في قاعدة البيانات."""
    def _write():
        db[key] = value
    await asyncio.to_thread(_write)

# أزرار جروب العامل
def worker_kb(uid):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📦 إضافة للمخزن",  callback_data=f"custody_{uid}"),
         InlineKeyboardButton("➖ خصم",            callback_data=f"subprompt_{uid}")],
        [InlineKeyboardButton("💳 تصفية الحساب",  callback_data=f"ask_{uid}"),
         InlineKeyboardButton("↩️ تراجع",          callback_data=f"undo_{uid}")]
    ])

# لوحة اختيار السيرفر عند إضافة نقاط للمخزن
def custody_kb(uid):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("يونيفرس",         callback_data=f"csrv_uni_{uid}"),
         InlineKeyboardButton("هولك",             callback_data=f"csrv_hulk_{uid}")],
        [InlineKeyboardButton("وورد كوب",         callback_data=f"csrv_world_{uid}"),
         InlineKeyboardButton("ايبو سنة",         callback_data=f"csrv_ibo1_{uid}")],
        [InlineKeyboardButton("ايبو مدى الحياة", callback_data=f"csrv_ibo_life_{uid}")],
        [InlineKeyboardButton("🔙 إلغاء",         callback_data=f"cancel_{uid}")]
    ])

# لوحة اختيار السيرفر عند سحب نقاط من المخزن
def remove_custody_kb(uid):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("يونيفرس",         callback_data=f"cremove_uni_{uid}"),
         InlineKeyboardButton("هولك",             callback_data=f"cremove_hulk_{uid}")],
        [InlineKeyboardButton("وورد كوب",         callback_data=f"cremove_world_{uid}"),
         InlineKeyboardButton("ايبو سنة",         callback_data=f"cremove_ibo1_{uid}")],
        [InlineKeyboardButton("ايبو مدى الحياة", callback_data=f"cremove_ibo_life_{uid}")],
        [InlineKeyboardButton("🔙 إلغاء",         callback_data=f"cancel_{uid}")]
    ])

# أزرار تأكيد التصفية
def confirm_kb(uid):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ تأكيد التصفية",  callback_data=f"confirm_{uid}")],
        [InlineKeyboardButton("✏️ رجوع للتعديل",   callback_data=f"back_{uid}"),
         InlineKeyboardButton("🔙 إلغاء",           callback_data=f"cancel_{uid}")]
    ])

# أزرار الجروب العام
def admin_kb():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ إضافة مبلغ",       callback_data="admin_add"),
         InlineKeyboardButton("➖ خصم مبلغ",         callback_data="admin_sub")],
        [InlineKeyboardButton("🗑️ حذف الإيصال",      callback_data="admin_delete"),
         InlineKeyboardButton("💳 تصفية كامل الجروب", callback_data="admin_ask")]
    ])

# أزرار تأكيد تصفية الجروب العام
def admin_confirm_kb():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ تأكيد تصفية الجروب", callback_data="admin_confirm")],
        [InlineKeyboardButton("🔙 إلغاء",               callback_data="admin_cancel")]
    ])

# أزرار جروب أبو وردي
def wardi_kb():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("➖ خصم",       callback_data="wardi_sub"),
         InlineKeyboardButton("💳 تصفية",     callback_data="wardi_ask")]
    ])

def wardi_confirm_kb():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ تأكيد التصفية", callback_data="wardi_confirm")],
        [InlineKeyboardButton("🔙 إلغاء",          callback_data="wardi_cancel")]
    ])

START_TEXT = """
👋 أهلاً بك في نظام أبو سعود

📋 طريقة تسجيل الإيصالات:

🔹 نقاط فقط (بدون مبلغ):
أرسل العدد ثم نوع السيرفر مباشرةً:
  5 يونيفرس
  2 هولك
  3 ايبو سنة

🔹 مبلغ فقط (بدون نقاط):
أرسل الرقم وحده:
  150

🔹 مبلغ مع نقاط (في رسالة واحدة):
  150
  5 يونيفرس
  2 هولك

🔹 الاختصارات المقبولة:
  un أو uni = يونيفرس
  wo أو world = وورد كوب
  hu أو hulk = هولك
  1 ibo = ايبو سنة
  2 ibo = ايبو مدى الحياة

📌 الأوامر:
/kashf — كشف حسابك الكامل
/inventory — رصيد مخزنك الحالي
/total — إجمالي مبيعاتك
/help  — هذه الرسالة
"""

async def handle_msg(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid     = update.effective_user.id
    chat_id = update.effective_chat.id
    text    = update.message.text or update.message.caption or ""
    photo   = update.message.photo[-1].file_id if update.message.photo else None

    # ── منع التكرار — مفتاح فريد (chat_id, message_id) ──
    msg_key = (chat_id, update.message.message_id)
    if msg_key in processed_messages:
        return
    processed_messages.add(msg_key)
    if len(processed_messages) > 2000:
        processed_messages.clear()

    global pending_admin_deduction, pending_admin_add, pending_wardi_deduction

    # ── معالجة إضافة مبلغ يدوي للجروب العام ──
    if chat_id == ADMIN_GROUP_ID and pending_admin_add:
        pending_admin_add = False
        nums   = re.findall(r'\d+\.?\d*', text)
        amount = float(nums[0]) if nums else 0.0
        if amount <= 0:
            await update.message.reply_text("⚠️ مبلغ غير صحيح، أعد المحاولة.")
            pending_admin_add = True
            return
        old_bank = float(db.get("v31_bank", 0.0))
        new_bank = old_bank + amount
        await db_set("v31_bank", new_bank)
        await db_set("v31_bank_undo", {'delta': amount, 'uid': None})
        await update.message.reply_text(
            f"💰 الجديد: {amount:.2f} ر.س\n"
            f"✅ إجمالي الخزنة: {new_bank:.2f} ر.س\n"
            f"{SEP}",
            reply_markup=admin_kb()
        )
        return

    # ══════════════════════════════════════════════════════
    # جروب أبو وردي وأبو العز — نظام مستقل
    # ══════════════════════════════════════════════════════
    if chat_id == ABOU_WARDI_GROUP_ID:
        # ── انتظار خصم ──
        if pending_wardi_deduction:
            pending_wardi_deduction = False
            nums   = re.findall(r'\d+\.?\d*', text)
            amount = float(nums[0]) if nums else 0.0
            reason = re.sub(r'\d+\.?\d*', '', text).strip() or "—"
            if amount <= 0:
                await update.message.reply_text("⚠️ مبلغ غير صحيح، أعد المحاولة.")
                pending_wardi_deduction = True
                return
            old_ded = float(db.get("v31_wardi_deductions", 0.0))
            await db_set("v31_wardi_deductions", old_ded + amount)
            await update.message.reply_text(
                f"🔻 تم تسجيل خصم مالي: {amount:.2f} ر.س | السبب: {reason}\n"
                f"📊 إجمالي الخصومات: {old_ded + amount:.2f} ر.س"
            )
            return

        # ── قراءة الإيصال (نص أو صورة أو محوَّل) ──
        # نستخرج أي رقم من النص بغض النظر عن المصدر
        nums = re.findall(r'\d+\.?\d*', text)
        amount = float(nums[0]) if nums else 0.0
        if amount <= 0:
            return   # تجاهل الرسائل بلا مبلغ

        old_total = float(db.get("v31_wardi_total", 0.0))
        new_total = old_total + amount
        await db_set("v31_wardi_total", new_total)
        await update.message.reply_text(
            f"💰 الجديد: {amount:.2f} ر.س\n"
            f"✅ إجمالي الخزنة: {new_total:.2f} ر.س\n"
            f"{SEP}",
            reply_markup=wardi_kb()
        )
        return
    # ══════════════════════════════════════════════════════

    # ── معالجة رد خصم الجروب العام ──
    if chat_id == ADMIN_GROUP_ID and pending_admin_deduction:
        pending_admin_deduction = False
        nums   = re.findall(r'\d+\.?\d*', text)
        amount = float(nums[0]) if nums else 0.0
        reason = re.sub(r'\d+\.?\d*', '', text).strip() or "—"
        if amount <= 0:
            await update.message.reply_text("⚠️ مبلغ غير صحيح، أعد المحاولة.")
            pending_admin_deduction = True
            return
        old_ded = float(db.get("v31_admin_deductions", 0.0))
        await db_set("v31_admin_deductions", old_ded + amount)
        await update.message.reply_text(
            f"✅ تم الخصم العام\n"
            f"💸 المخصوم: {amount:.2f}  |  السبب: {reason}\n"
            f"📊 إجمالي الخصومات: {old_ded + amount:.2f}"
        )
        return

    # ── معالجة رد الخصم من جروب العامل ──
    if chat_id in pending_deductions:
        target_uid = pending_deductions.pop(chat_id)
        nums = re.findall(r'\d+\.?\d*', text)
        amount = float(nums[0]) if nums else 0.0
        reason = re.sub(r'\d+\.?\d*', '', text).strip() or "—"

        if amount <= 0:
            await update.message.reply_text("⚠️ لم أتعرف على مبلغ صحيح، أعد المحاولة.")
            pending_deductions[chat_id] = target_uid
            return

        acc          = get_acc(target_uid)
        name         = WORKERS[target_uid]['name']
        worker_group = WORKERS[target_uid]['group']

        # ── حفظ نسخة للتراجع قبل الخصم ──
        await db_set(f"v31_undo_{target_uid}", {'acc': dict(acc), 'bank_delta': 0.0})

        # ── إضافة الخصم مع سببه للقائمة التراكمية ──
        ded_list = get_ded_list(acc)
        ded_list.append({'amount': amount, 'reason': reason})
        acc['deductions'] = ded_list
        await db_set(f"v31_w_{target_uid}", acc)

        total_ded = get_ded_total(acc)

        # ── رسالة التأكيد بالتنسيق المطلوب ──
        notif = (
            f"✅ تم الخصم\n"
            f"👤 الموظف: {name}\n"
            f"{SEP}\n"
            f"💰 المخصوم: {amount:.2f}  |  السبب: {reason}\n"
            f"📊 إجمالي الخصومات: {total_ded:.2f}"
        )

        # ── إرسال الإشعار لجروب العامل دائماً (مرة واحدة فقط) ──
        if chat_id == worker_group:
            await update.message.reply_text(notif)
        else:
            try:
                await context.bot.send_message(chat_id=worker_group, text=notif)
            except Exception as e:
                print(f"⚠️ خطأ إشعار جروب العامل: {e}")
            if chat_id != ADMIN_GROUP_ID:
                await update.message.reply_text(notif)
        # إشعار الموظف في الخاص
        try:
            await context.bot.send_message(chat_id=target_uid, text=notif)
        except Exception:
            pass
        return

    # ── خصم يدوي بخطوتين (/deduct) ──
    if chat_id in pending_deduct_step:
        info = pending_deduct_step[chat_id]
        step = info['step']
        target_uid = info['uid']
        name_w     = WORKERS[target_uid]['name']
        wgroup     = WORKERS[target_uid]['group']

        if step == 'amount':
            nums = re.findall(r'\d+\.?\d*', text)
            amount = float(nums[0]) if nums else 0.0
            if amount <= 0:
                await update.message.reply_text("⚠️ أدخل مبلغاً صحيحاً أكبر من صفر:")
                return
            pending_deduct_step[chat_id]['amount'] = amount
            pending_deduct_step[chat_id]['step']   = 'reason'
            await update.message.reply_text(f"✅ المبلغ: {amount:.2f} ر.س\nأدخل سبب الخصم:")
            return

        elif step == 'reason':
            amount = float(info['amount'])
            reason = text.strip() or "—"
            pending_deduct_step.pop(chat_id)

            acc      = get_acc(target_uid)
            ded_list = get_ded_list(acc)
            ded_list.append({'amount': amount, 'reason': reason})
            acc['deductions'] = ded_list
            await db_set(f"v31_undo_{target_uid}", {'acc': dict(acc), 'bank_delta': 0.0})
            await db_set(f"v31_w_{target_uid}", acc)
            total_ded = get_ded_total(acc)

            notif = (
                f"➖ تم خصم يدوي\n"
                f"👤 الموظف: {name_w}\n"
                f"{SEP}\n"
                f"💰 المخصوم: {amount:.2f} ر.س | السبب: {reason}\n"
                f"📊 إجمالي الخصومات: {total_ded:.2f} ر.س"
            )
            await update.message.reply_text(notif)
            # إشعار جروب العامل
            if chat_id != wgroup:
                try:
                    await context.bot.send_message(chat_id=wgroup, text=notif)
                except Exception:
                    pass
            # إشعار الموظف في الخاص
            try:
                await context.bot.send_message(chat_id=target_uid, text=notif)
            except Exception:
                pass
            return

    # ── معالجة إدخال عدد نقاط المخزن ──
    if chat_id in pending_custody_add:
        info       = pending_custody_add.pop(chat_id)
        target_uid = info['uid']
        srv_key    = info['srv']
        srv_label  = info['label']
        nums       = re.findall(r'\d+', text)
        qty        = int(nums[0]) if nums else 0
        if qty <= 0:
            await update.message.reply_text("⚠️ أدخل عدداً صحيحاً أكبر من صفر، أعد المحاولة.")
            pending_custody_add[chat_id] = info
            return
        acc = get_acc(target_uid)
        ckey = f'c_{srv_key}'
        acc[ckey] = int(acc.get(ckey, 0)) + qty
        await db_set(f"v31_w_{target_uid}", acc)
        sold      = int(acc.get(srv_key, 0))
        total_add = int(acc.get(ckey, 0))
        remaining = max(0, total_add - sold)
        notif = (
            f"📦 تم إضافة للمخزن\n"
            f"👤 {WORKERS[target_uid]['name']}\n"
            f"{SEP}\n"
            f"🖥️  {srv_label}: +{qty} نقطة\n"
            f"   إجمالي المضاف: {total_add}  |  المتبقي عهدة: {remaining}"
        )
        await update.message.reply_text(notif, reply_markup=worker_kb(target_uid))
        # إشعار الموظف في الخاص
        try:
            await context.bot.send_message(chat_id=target_uid, text=notif)
        except Exception:
            pass
        return

    # ── معالجة سحب نقاط من المخزن ──
    if chat_id in pending_custody_remove:
        info       = pending_custody_remove.pop(chat_id)
        target_uid = info['uid']
        srv_key    = info['srv']
        srv_label  = info['label']
        nums       = re.findall(r'\d+', text)
        qty        = int(nums[0]) if nums else 0
        if qty <= 0:
            await update.message.reply_text("⚠️ أدخل عدداً صحيحاً أكبر من صفر، أعد المحاولة.")
            pending_custody_remove[chat_id] = info
            return
        acc  = get_acc(target_uid)
        ckey = f'c_{srv_key}'
        current_added = int(acc.get(ckey, 0))
        sold          = int(acc.get(srv_key, 0))
        new_added     = max(0, current_added - qty)
        acc[ckey]     = new_added
        await db_set(f"v31_undo_{target_uid}", {'acc': dict(acc), 'bank_delta': 0.0})
        await db_set(f"v31_w_{target_uid}", acc)
        remaining = max(0, new_added - sold)
        notif = (
            f"📤 تم سحب نقاط من المخزن\n"
            f"👤 {WORKERS[target_uid]['name']}\n"
            f"{SEP}\n"
            f"🖥️  {srv_label}: -{qty} نقطة\n"
            f"   إجمالي المضاف الآن: {new_added}  |  المتبقي عهدة: {remaining}"
        )
        await update.message.reply_text(notif, reply_markup=worker_kb(target_uid))
        # إشعار الموظف في الخاص
        try:
            await context.bot.send_message(chat_id=target_uid, text=notif)
        except Exception:
            pass
        return

    # فقط الشات الخاص مع البوت
    if chat_id < 0:
        return

    if uid not in WORKERS:
        await update.message.reply_text(
            f"أنت غير مسجّل في النظام.\nمعرّفك: {uid}"
        )
        return

    name         = WORKERS[uid]['name']
    worker_group = WORKERS[uid]['group']

    # ── تحليل الرسالة (ثلاثة أوضاع) ──
    parsed = parse_receipt_lines(text)

    # ── إذا كانت صورة بدون كابشن صحيح → أرسلها للجروب فقط بدون معالجة مالية ──
    if parsed is None and photo:
        photo_caption = text.strip() or "📎 إيصال"
        try:
            await context.bot.send_photo(chat_id=worker_group, photo=photo,
                                         caption=f"👤 {name}\n{photo_caption}")
            await context.bot.send_photo(chat_id=ADMIN_GROUP_ID, photo=photo,
                                         caption=photo_caption)
        except Exception as e:
            print(f"⚠️ خطأ إرسال صورة بدون بيانات: {e}")
        await update.message.reply_text(
            "📎 تم إرسال الصورة للجروب.\n\n"
            "لتسجيل يمكنك إرسال:\n"
            "• مبلغ فقط: 150\n"
            "• نقاط فقط: 1 هولك\n"
            "• الاثنين معاً:\n  150\n  1 هولك"
        )
        return

    # ── لا أرقام ولا كلمات معروفة ──
    if parsed is None:
        await update.message.reply_text(
            "⚠️ لم أتعرف على الرسالة.\n\n"
            "الصيغ المقبولة:\n"
            "• مبلغ فقط: 150\n"
            "• نقاط فقط: 1 هولك\n"
            "• الاثنين معاً:\n  150\n  1 هولك\n\n"
            "الاختصارات: un يونيفرس | wo وورد | hu هولك\n"
            "1 ibo ايبو سنة | 2 ibo ايبو مدى"
        )
        return

    mode = parsed['mode']
    val  = parsed['val']
    subs = parsed['subs']   # قائمة: [{'count','key','label','price'}, ...]

    # ── فحص رصيد المخزن قبل تسجيل أي إيصال (منع البيع على المكشوف) ──
    data = get_acc(uid)
    if subs:
        short_items = []
        for s in subs:
            added_so_far = int(data.get(f'c_{s["key"]}', 0))
            sold_so_far  = int(data.get(s['key'], 0))
            remaining    = added_so_far - sold_so_far
            if remaining < s['count']:
                short_items.append(
                    f"   • {s['label']}: متبقي ({max(0, remaining)}) — مطلوب ({s['count']})"
                )
        if short_items:
            shortage_text = "\n".join(short_items)
            await update.message.reply_text(
                f"⛔ لا يمكن تسجيل الإيصال — الرصيد غير كافٍ في المخزن:\n"
                f"{shortage_text}\n\n"
                f"يرجى التواصل مع الإدارة لإضافة نقاط أولاً."
            )
            return

    # ── حفظ نسخة للتراجع قبل أي تعديل ──
    old_total = float(data['total'])
    await db_set(f"v31_undo_{uid}", {'acc': dict(data), 'bank_delta': val})

    # ── تراكم المبلغ ──
    if mode in ('both', 'amount'):
        data['total'] = old_total + val

    # ── تراكم عدادات المبيعات (يُخصم تلقائياً من رصيد العهدة عند العرض) ──
    receipt_subs = 0.0
    for s in subs:
        data[s['key']]  = int(data.get(s['key'], 0)) + s['count']
        receipt_subs   += s['count'] * s['price']

    if mode in ('both', 'amount'):
        data['subs_cost'] = float(data.get('subs_cost', 0.0)) + receipt_subs

    # رصيد العهدة = max(0, c_{key} - {key}) يُحسب دائماً عند العرض
    await db_set(f"v31_w_{uid}", data)

    # ── الخزنة العامة: تتحدث فقط عند وجود مبلغ ──
    bank = float(db.get("v31_bank", 0.0))
    if mode in ('both', 'amount'):
        bank += val
        await db_set("v31_bank", bank)
        # ── حفظ آخر إيصال للتراجع منه في الجروب العام ──
        await db_set("v31_bank_undo", {'delta': val, 'uid': uid})
    new_total = data['total']

    # ── سطر ملخص الاشتراكات للرسائل ──
    subs_summary = "، ".join(f"{s['count']} {s['label']}" for s in subs) if subs else ""

    # ── بناء نصوص الرسائل بحسب الوضع ──
    if mode == 'amount':
        w_text = (
            f"👤 {name}\n"
            f"{SEP}\n"
            f"💰 المبلغ الجديد: {val:.2f} ر.س\n"
            f"📈 المجموع المالي التراكمي: {new_total:.2f} ر.س\n"
            f"{SEP}"
        )
        a_text = (
            f"💰 الجديد: {val:.2f} ر.س\n"
            f"✅ إجمالي الخزنة: {bank:.2f} ر.س\n"
            f"{SEP}"
        )
        send_to_admin = True

    elif mode == 'points':
        subs_lines = "\n".join(f"   • {s['count']} نقطة {s['label']}" for s in subs)
        w_text = (
            f"👤 {name}\n"
            f"{SEP}\n"
            f"✅ النقاط المسجّلة:\n{subs_lines}\n"
            f"📈 المجموع المالي التراكمي: {new_total:.2f} ر.س\n"
            f"{SEP}"
        )
        a_text        = ""
        send_to_admin = False

    else:  # both
        subs_lines = "\n".join(f"   • {s['count']} نقطة {s['label']}" for s in subs)
        w_text = (
            f"👤 {name}\n"
            f"{SEP}\n"
            f"💰 المبلغ الجديد: {val:.2f} ر.س\n"
            f"✅ النقاط المسجّلة:\n{subs_lines}\n"
            f"📈 المجموع المالي التراكمي: {new_total:.2f} ر.س\n"
            f"{SEP}"
        )
        a_text = (
            f"💰 الجديد: {val:.2f} ر.س\n"
            f"✅ إجمالي الخزنة: {bank:.2f} ر.س\n"
            f"{SEP}"
        )
        send_to_admin = True

    # 1) رد على العامل في شاته الخاص مع الأزرار
    await update.message.reply_text(w_text, reply_markup=worker_kb(uid))

    # 2) جروب العامل الخاص: صورة + نص كامل + أزرار
    try:
        if photo:
            await context.bot.send_photo(chat_id=worker_group, photo=photo,
                                         caption=w_text, reply_markup=worker_kb(uid))
        else:
            await context.bot.send_message(chat_id=worker_group, text=w_text,
                                           reply_markup=worker_kb(uid))
    except Exception as e:
        print(f"⚠️ خطأ في جروب العامل {name}: {e}")

    # 3) الجروب العام: إيصال مالي + أزرار التحكم
    if send_to_admin:
        try:
            if photo:
                await context.bot.send_photo(chat_id=ADMIN_GROUP_ID,
                                             photo=photo, caption=a_text,
                                             reply_markup=admin_kb())
            else:
                await context.bot.send_message(chat_id=ADMIN_GROUP_ID, text=a_text,
                                               reply_markup=admin_kb())
        except Exception as e:
            print(f"⚠️ خطأ في الجروب العام: {e}")

async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    # ── أول سطر: أجب فوراً لإزالة "التحميل" من الزر ──
    await query.answer()

    # ── منع تكرار المعالجة (409 أو ضغطتين سريعتين) ──
    cb_id = query.id
    if cb_id in processed_callbacks:
        return
    processed_callbacks.add(cb_id)
    if len(processed_callbacks) > 1000:
        processed_callbacks.clear()

    data  = query.data
    parts = data.split("_")
    uid   = int(parts[-1]) if parts[-1].isdigit() else None
    acc   = get_acc(uid) if uid else {}

    if data.startswith("ask_"):
        preview_txt, _ = build_settlement_text(acc, is_done=False)
        txt = preview_txt + f"\n{SEP}\n⚠️ هل تريد تصفية الحساب؟"
        await query.message.reply_text(txt, reply_markup=confirm_kb(uid))

    elif data.startswith("confirm_"):
        done_txt, _ = build_settlement_text(acc, is_done=True)
        # ── تصفية مالية فقط — المخزون يبقى كما هو ──
        # نحتفظ بـ c_* (المضاف) وعدادات المبيعات لاستمرار تتبع المخزون بعد التصفية
        settlement_reset = {
            'total':      0.0,
            'subs_cost':  0.0,
            'deductions': [],
        }
        new_acc = {**acc, **settlement_reset}
        new_acc['name'] = acc.get('name', str(uid))
        await db_set(f"v31_w_{uid}", new_acc)
        await query.edit_message_text(done_txt)
        try:
            await context.bot.send_message(chat_id=uid, text=done_txt)
        except Exception:
            pass

    elif data.startswith("undo_"):
        undo = db.get(f"v31_undo_{uid}")
        if not undo or not undo.get('acc'):
            await query.message.reply_text("❌ لا توجد عملية سابقة للتراجع عنها.")
            return
        prev_acc   = dict(undo['acc'])
        bank_delta = float(undo.get('bank_delta', 0.0))
        # ── استعادة الحساب كاملاً (يشمل عدادات المبيعات → يُعيد النقاط لمتبقي عهدة) ──
        await db_set(f"v31_w_{uid}", prev_acc)
        # ── خصم الفرق من الخزنة العامة ──
        if bank_delta > 0:
            current_bank = float(db.get("v31_bank", 0.0))
            await db_set("v31_bank", max(0.0, current_bank - bank_delta))
        await db_set(f"v31_undo_{uid}", {})
        w_name    = prev_acc.get('name', WORKERS.get(uid, {}).get('name', str(uid)))
        new_total = float(prev_acc.get('total', 0.0))
        new_bank  = float(db.get("v31_bank", 0.0))
        await query.edit_message_text(
            f"↩️ تم التراجع — تم استرداد الإيصال\n"
            f"👤 {w_name}\n"
            f"{SEP}\n"
            f"📈 المجموع التراكمي: {new_total:.2f} ر.س\n"
            f"💰 إجمالي الخزنة: {new_bank:.2f} ر.س",
            reply_markup=worker_kb(uid)
        )

    elif data.startswith("back_"):
        await query.edit_message_text("✏️ تم الإلغاء — الحساب لم يتغير.")

    elif data.startswith("cancel_"):
        await query.edit_message_reply_markup(reply_markup=None)

    elif data.startswith("addprompt_"):
        await query.message.reply_text("تواصل مع الإدارة لإضافة مبلغ.")

    # ── إضافة نقاط للمخزن: اختيار السيرفر ──
    elif data.startswith("custody_"):
        if uid and uid in WORKERS:
            await query.message.reply_text(
                f"📦 إضافة للمخزن — {WORKERS[uid]['name']}\n"
                f"اختر نوع السيرفر:",
                reply_markup=custody_kb(uid)
            )
        else:
            await query.message.reply_text("خطأ: العامل غير موجود.")

    # ── اختيار سيرفر محدد → انتظار العدد ──
    elif data.startswith("csrv_"):
        # صيغة: csrv_{key}_{uid} — لكن key قد يحوي _
        # نفصل من اليمين: آخر جزء = uid، ما قبله = key
        inner   = data[5:]  # أزل "csrv_"
        rsplit  = inner.rsplit("_", 1)
        srv_key = rsplit[0]
        c_uid   = int(rsplit[1]) if len(rsplit) == 2 and rsplit[1].isdigit() else uid
        srv_label = dict((k, l) for k, l, _ in SUBS_MAP).get(srv_key, srv_key)
        if c_uid and c_uid in WORKERS:
            group_chat_id = query.message.chat_id
            pending_custody_add[group_chat_id] = {
                'uid': c_uid, 'srv': srv_key, 'label': srv_label
            }
            acc = get_acc(c_uid)
            sold    = int(acc.get(srv_key, 0))
            added   = int(acc.get(f'c_{srv_key}', 0))
            remaining = max(0, added - sold)
            await query.message.reply_text(
                f"📦 {srv_label}\n"
                f"   مضاف حتى الآن: {added}  |  مُباع: {sold}  |  متبقي: {remaining}\n\n"
                f"أدخل عدد النقاط المراد إضافتها للمخزن:"
            )
        else:
            await query.message.reply_text("خطأ: العامل غير موجود.")

    # ── سحب نقاط من المخزن: اختيار السيرفر ──
    elif data.startswith("cremove_"):
        inner   = data[8:]   # أزل "cremove_"
        rsplit  = inner.rsplit("_", 1)
        srv_key = rsplit[0]
        c_uid   = int(rsplit[1]) if len(rsplit) == 2 and rsplit[1].isdigit() else uid
        srv_label = dict((k, l) for k, l, _ in SUBS_MAP).get(srv_key, srv_key)
        if c_uid and c_uid in WORKERS:
            group_chat_id = query.message.chat_id
            pending_custody_remove[group_chat_id] = {
                'uid': c_uid, 'srv': srv_key, 'label': srv_label
            }
            acc       = get_acc(c_uid)
            added     = int(acc.get(f'c_{srv_key}', 0))
            sold      = int(acc.get(srv_key, 0))
            remaining = max(0, added - sold)
            await query.message.reply_text(
                f"📤 سحب من المخزن — {srv_label}\n"
                f"   مضاف حالياً: {added}  |  مُباع: {sold}  |  متبقي: {remaining}\n\n"
                f"أدخل عدد النقاط المراد سحبها من المخزن:"
            )
        else:
            await query.message.reply_text("خطأ: العامل غير موجود.")

    elif data.startswith("subprompt_"):
        if uid and uid in WORKERS:
            group_chat_id = query.message.chat_id
            pending_deductions[group_chat_id] = uid
            await query.message.reply_text(
                f"✏️ خصم من حساب {WORKERS[uid]['name']}\n"
                f"أدخل مبلغ الخصم والسبب:\n"
                f"مثال: 50 سلفة"
            )
        else:
            await query.message.reply_text("خطأ: العامل غير موجود.")

    # ── Callbacks الجروب العام ──
    elif data == "admin_add":
        global pending_admin_add
        pending_admin_add = True
        await query.message.reply_text(
            "➕ إضافة مبلغ للخزنة العامة\n"
            "أدخل المبلغ المراد إضافته:"
        )

    elif data == "admin_delete":
        undo = db.get("v31_bank_undo")
        if not undo or not undo.get('delta'):
            await query.message.reply_text("❌ لا يوجد إيصال سابق لحذفه.")
            return
        delta    = float(undo['delta'])
        last_uid = undo.get('uid')
        # خصم المبلغ من الخزنة
        cur_bank = float(db.get("v31_bank", 0.0))
        new_bank = max(0.0, cur_bank - delta)
        await db_set("v31_bank", new_bank)
        # استعادة حساب العامل إن وُجد
        if last_uid and last_uid in WORKERS:
            prev = db.get(f"v31_undo_{last_uid}")
            if prev and prev.get('acc'):
                await db_set(f"v31_w_{last_uid}", dict(prev['acc']))
                await db_set(f"v31_undo_{last_uid}", {})
        await db_set("v31_bank_undo", {})
        await query.edit_message_text(
            f"🗑️ تم حذف الإيصال الأخير\n"
            f"{SEP}\n"
            f"المبلغ المُستَرَد: {delta:.2f} ر.س\n"
            f"✅ إجمالي الخزنة الآن: {new_bank:.2f} ر.س",
            reply_markup=admin_kb()
        )

    elif data == "admin_sub":
        global pending_admin_deduction
        pending_admin_deduction = True
        await query.message.reply_text(
            "✏️ خصم عام من الجروب\n"
            "أدخل مبلغ الخصم والسبب:\n"
            "مثال: 200 مصاريف"
        )

    elif data == "admin_ask":
        bank      = float(db.get("v31_bank", 0.0))
        admin_ded = float(db.get("v31_admin_deductions", 0.0))
        tax13     = bank * 0.13
        after_tax = bank - tax13
        final     = after_tax - admin_ded
        ded_line  = f"💸 خصومات: -{admin_ded:.2f}\n" if admin_ded > 0 else ""
        txt = (f"💰 إجمالي الخزنة: {bank:.2f}\n"
               f"⚖️ ضريبة 13%: -{tax13:.2f}\n"
               f"________________\n"
               f"{ded_line}"
               f"💎 المستحق الكلي: {final:.2f}\n"
               f"________________\n"
               f"⚠️ هل تريد تصفية كامل الجروب؟")
        await query.message.reply_text(txt, reply_markup=admin_confirm_kb())

    elif data == "admin_confirm":
        bank      = float(db.get("v31_bank", 0.0))
        admin_ded = float(db.get("v31_admin_deductions", 0.0))
        tax13     = bank * 0.13
        after_tax = bank - tax13
        final     = after_tax - admin_ded
        await db_set("v31_bank", 0.0)
        await db_set("v31_admin_deductions", 0.0)
        ded_line = f"💸 الخصومات: -{admin_ded:.2f}\n" if admin_ded > 0 else ""
        done = (f"🏁 تمت تصفية الجروب العام\n"
                f"________________\n"
                f"💰 الإجمالي الكلي: {bank:.2f}\n"
                f"⚖️ ضريبة 13%: -{tax13:.2f}\n"
                f"{ded_line}"
                f"💎 المستحق الكلي: {final:.2f}\n"
                f"🔄 الخزنة الآن: صفر")
        await query.edit_message_text(done)

    elif data == "admin_cancel":
        await query.edit_message_reply_markup(reply_markup=None)

    # ══════════════════════════════════════════════════════
    # Callbacks جروب أبو وردي
    # ══════════════════════════════════════════════════════
    elif data == "wardi_sub":
        global pending_wardi_deduction
        pending_wardi_deduction = True
        await query.message.reply_text(
            "➖ خصم من حساب أبو وردي\n"
            "أدخل المبلغ والسبب:\n"
            "مثال: 200 مصاريف"
        )

    elif data == "wardi_ask":
        total = float(db.get("v31_wardi_total", 0.0))
        ded   = float(db.get("v31_wardi_deductions", 0.0))
        tax   = total * 0.13
        net   = total - tax - ded
        ded_line = f"🔻 الخصومات: -{ded:.2f} ر.س\n" if ded > 0 else ""
        txt = (
            f"💰 إجمالي الخزنة: {total:.2f} ر.س\n"
            f"⚖️ ضريبة 13%: -{tax:.2f} ر.س\n"
            f"{SEP}\n"
            f"{ded_line}"
            f"💎 الصافي النهائي: {net:.2f} ر.س\n"
            f"{SEP}\n"
            f"⚠️ هل تريد تصفية حساب أبو وردي؟"
        )
        await query.message.reply_text(txt, reply_markup=wardi_confirm_kb())

    elif data == "wardi_confirm":
        total = float(db.get("v31_wardi_total", 0.0))
        ded   = float(db.get("v31_wardi_deductions", 0.0))
        tax   = total * 0.13
        net   = total - tax - ded
        await db_set("v31_wardi_total", 0.0)
        await db_set("v31_wardi_deductions", 0.0)
        ded_line = f"🔻 الخصومات: -{ded:.2f} ر.س\n" if ded > 0 else ""
        done = (
            f"🏁 تمت تصفية حساب أبو وردي\n"
            f"{SEP}\n"
            f"💰 الإجمالي: {total:.2f} ر.س\n"
            f"⚖️ ضريبة 13%: -{tax:.2f} ر.س\n"
            f"{ded_line}"
            f"💎 الصافي: {net:.2f} ر.س\n"
            f"🔄 الخزنة الآن: صفر"
        )
        await query.edit_message_text(done)

    elif data == "wardi_cancel":
        await query.edit_message_reply_markup(reply_markup=None)

async def cmd_inventory(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/inventory — رصيد المخزون الحالي (بدون تصفية)"""
    chat_id = update.effective_chat.id
    uid     = update.effective_user.id

    # حدد الموظف: إما العامل نفسه من الخاص، أو من جروبه
    if uid in WORKERS:
        target_uid = uid
    elif chat_id in GROUP_TO_WORKER:
        target_uid = GROUP_TO_WORKER[chat_id]
    else:
        await update.message.reply_text("⚠️ هذا الجروب غير مرتبط بأي عامل.")
        return

    acc   = get_acc(target_uid)
    name  = acc.get('name', 'موظف')
    lines = [f"📦 رصيد المخزون — {name}", SEP]
    has_any = False
    for key, label, _ in SUBS_MAP:
        added     = int(acc.get(f'c_{key}', 0))
        sold      = int(acc.get(key, 0))
        remaining = max(0, added - sold)
        if added > 0 or sold > 0:
            lines.append(f"   {label}: مضاف ({added}) — مُباع ({sold}) — متبقي عهدة ({remaining})")
            has_any = True
    if not has_any:
        lines.append("   لا توجد نقاط مضافة للمخزن حتى الآن.")
    await update.message.reply_text("\n".join(lines))


async def cmd_deduct(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/deduct — خصم يدوي بخطوتين (مبلغ ثم سبب)"""
    global pending_deduct_step
    chat_id = update.effective_chat.id
    uid     = update.effective_user.id

    # تحديد الموظف من السياق
    if chat_id in GROUP_TO_WORKER:
        target_uid = GROUP_TO_WORKER[chat_id]
    elif uid in WORKERS:
        target_uid = uid
    else:
        await update.message.reply_text("⚠️ هذا الجروب غير مرتبط بأي عامل.")
        return

    pending_deduct_step[chat_id] = {'uid': target_uid, 'step': 'amount', 'amount': 0.0}
    await update.message.reply_text(
        f"➖ خصم يدوي — {WORKERS[target_uid]['name']}\n"
        f"أدخل مبلغ الخصم:"
    )


async def cmd_add_points(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/add_points — إضافة نقاط للمخزن"""
    chat_id = update.effective_chat.id
    uid     = update.effective_user.id

    if chat_id in GROUP_TO_WORKER:
        target_uid = GROUP_TO_WORKER[chat_id]
    elif uid in WORKERS:
        target_uid = uid
    else:
        await update.message.reply_text("⚠️ هذا الجروب غير مرتبط بأي عامل.")
        return

    await update.message.reply_text(
        f"📦 إضافة نقاط للمخزن — {WORKERS[target_uid]['name']}\n"
        f"اختر نوع السيرفر:",
        reply_markup=custody_kb(target_uid)
    )


async def cmd_remove_points(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/remove_points — سحب نقاط من المخزن (تصحيح خطأ)"""
    chat_id = update.effective_chat.id
    uid     = update.effective_user.id

    if chat_id in GROUP_TO_WORKER:
        target_uid = GROUP_TO_WORKER[chat_id]
    elif uid in WORKERS:
        target_uid = uid
    else:
        await update.message.reply_text("⚠️ هذا الجروب غير مرتبط بأي عامل.")
        return

    await update.message.reply_text(
        f"📤 سحب نقاط من المخزن — {WORKERS[target_uid]['name']}\n"
        f"اختر نوع السيرفر:",
        reply_markup=remove_custody_kb(target_uid)
    )


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(START_TEXT)

async def cmd_kashf(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if uid not in WORKERS:
        await update.message.reply_text("أنت غير مسجّل في النظام.")
        return
    acc = get_acc(uid)
    txt, _ = build_settlement_text(acc, is_done=False)
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("💳 تصفية الحساب", callback_data=f"ask_{uid}")]
    ])
    await update.message.reply_text(txt, reply_markup=kb)

async def cmd_total(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if uid not in WORKERS:
        await update.message.reply_text("أنت غير مسجّل في النظام.")
        return
    acc = get_acc(uid)
    await update.message.reply_text(
        f"👤 {acc['name']}\n✅ المجموع: {acc['total']:.2f}"
    )

async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(START_TEXT)

async def cmd_admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """يُظهر أزرار إدارة الجروب العام — يعمل فقط من ADMIN_GROUP_ID"""
    chat_id  = update.effective_chat.id
    admin_id = int(os.environ.get('ADMIN_TELEGRAM_ID', 0))
    uid      = update.effective_user.id
    if chat_id != ADMIN_GROUP_ID and uid != admin_id:
        return
    bank      = float(db.get("v31_bank", 0.0))
    admin_ded = float(db.get("v31_admin_deductions", 0.0))
    await update.message.reply_text(
        f"🏦 إجمالي الخزنة الحالي: {bank:.2f}\n"
        f"💸 الخصومات العامة: {admin_ded:.2f}",
        reply_markup=admin_kb()
    )

async def cmd_khasm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/khasm [المبلغ] [السبب] — خصم فوري في أي جروب"""
    chat_id  = update.effective_chat.id
    uid      = update.effective_user.id
    admin_id = int(os.environ.get('ADMIN_TELEGRAM_ID', 0))
    args     = context.args  # القائمة بعد الأمر

    # فقط الأدمن أو صاحب الجروب
    if uid != admin_id and uid != ABOU_WARDI_OWNER_ID:
        return

    # استخراج المبلغ والسبب
    raw    = " ".join(args) if args else ""
    nums   = re.findall(r'\d+\.?\d*', raw)
    amount = float(nums[0]) if nums else 0.0
    reason = re.sub(r'\d+\.?\d*', '', raw).strip() or "—"

    if amount <= 0:
        await update.message.reply_text(
            "⚠️ الصيغة الصحيحة:\n/khasm [المبلغ] [السبب]\nمثال: /khasm 300 سلفة"
        )
        return

    # ── جروب أبو وردي ──
    if chat_id == ABOU_WARDI_GROUP_ID:
        old = float(db.get("v31_wardi_deductions", 0.0))
        await db_set("v31_wardi_deductions", old + amount)
        await update.message.reply_text(
            f"🔻 تم تسجيل خصم مالي: {amount:.2f} ر.س | السبب: {reason}\n"
            f"📊 إجمالي الخصومات: {old + amount:.2f} ر.س"
        )
        return

    # ── الجروب العام ──
    if chat_id == ADMIN_GROUP_ID:
        old = float(db.get("v31_admin_deductions", 0.0))
        await db_set("v31_admin_deductions", old + amount)
        await update.message.reply_text(
            f"🔻 تم تسجيل خصم مالي: {amount:.2f} ر.س | السبب: {reason}\n"
            f"📊 إجمالي الخصومات: {old + amount:.2f} ر.س"
        )
        return

    # ── جروب عامل ──
    if chat_id in GROUP_TO_WORKER:
        target_uid = GROUP_TO_WORKER[chat_id]
        acc        = get_acc(target_uid)
        ded_list   = get_ded_list(acc)
        ded_list.append({'amount': amount, 'reason': reason})
        acc['deductions'] = ded_list
        await db_set(f"v31_undo_{target_uid}", {'acc': dict(acc), 'bank_delta': 0.0})
        await db_set(f"v31_w_{target_uid}", acc)
        await update.message.reply_text(
            f"🔻 تم تسجيل خصم مالي: {amount:.2f} ر.س | السبب: {reason}\n"
            f"📊 إجمالي خصومات {acc['name']}: {get_ded_total(acc):.2f} ر.س"
        )
        return

    await update.message.reply_text("⚠️ هذا الجروب غير مدعوم لأمر الخصم.")


async def cmd_sifr(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """تصفير جميع الحسابات — يعمل فقط من الجروب العام أو الأدمن"""
    chat_id = update.effective_chat.id
    uid     = update.effective_user.id
    admin_id = int(os.environ.get('ADMIN_TELEGRAM_ID', 0))
    if chat_id != ADMIN_GROUP_ID and uid != admin_id:
        return
    # إصفار كل العمال
    for wid in WORKERS:
        await db_set(f"v31_w_{wid}", {**EMPTY(wid), 'name': WORKERS[wid]['name']})
    # إصفار الخزنة والخصومات العامة
    await db_set("v31_bank", 0.0)
    await db_set("v31_admin_deductions", 0.0)
    await update.message.reply_text(
        "🔄 تم تصفير جميع الحسابات\n"
        "✅ بدأت حسبة جديدة من الصفر"
    )

def kill_existing_polling(token: str, delete_webhook: bool = True):
    """طرد أي جلسة polling موازية قبل البدء — متزامن (sync)."""
    base = f"https://api.telegram.org/bot{token}"
    try:
        with httpx.Client(timeout=15) as client:
            if delete_webhook:
                client.post(f"{base}/deleteWebhook", json={"drop_pending_updates": True})
            # drain any active polling session
            client.post(f"{base}/getUpdates", json={"timeout": 0, "offset": -1})
            import time; time.sleep(2)
            r = client.post(f"{base}/getUpdates", json={"timeout": 0, "offset": -1})
            if r.status_code == 200:
                logging.info("✅ المسار خالٍ — جاهز للـ polling")
            else:
                logging.warning(f"⚠️ kill: status={r.status_code}, انتظار إضافي...")
                time.sleep(3)
    except Exception as e:
        logging.warning(f"⚠️ kill_existing_polling: {e}")


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    err = context.error
    if isinstance(err, Conflict):
        logging.warning("⚠️ 409 Conflict — جلسة أخرى تعمل، إعادة المحاولة بعد 5 ثواني...")
        await asyncio.sleep(5)
    elif isinstance(err, (NetworkError, TimedOut)):
        logging.warning(f"⚠️ خطأ شبكة: {err} — إعادة المحاولة...")
        await asyncio.sleep(3)
    else:
        logging.error(f"خطأ غير متوقع: {err}")


async def main():
    token = os.environ.get("BOT_TOKEN")
    if not token:
        logging.error("❌ BOT_TOKEN is missing!")
        return
    application = ApplicationBuilder().token(token).build()
    application.add_handler(CommandHandler("start", cmd_start))
    application.add_handler(CommandHandler("kashf", cmd_kashf))
    application.add_handler(CommandHandler("inventory", cmd_inventory))
    application.add_handler(CommandHandler("total", cmd_total))
    application.add_handler(CommandHandler("help", cmd_help))
    application.add_handler(CommandHandler("admin", cmd_admin))
    application.add_handler(CallbackQueryHandler(callback_handler))
    application.add_handler(MessageHandler(filters.ALL & (~filters.COMMAND), handle_msg))
    start_health_server()
    print("🚀 Bot is live on Render!")
    await application.run_polling(drop_pending_updates=True)

if __name__ == '__main__':
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
