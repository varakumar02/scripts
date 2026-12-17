#!/usr/bin/env python3
"""axbot -- AxionOS OP9 Telegram bot (runs on the Pi, long-polls getUpdates).

Stdlib only. Reads TG_BOT_TOKEN, TG_CHAT_ID, TG_OWNER_ID from scripts/.env.

Access: the bot only acts in TG_CHAT_ID and in the owner's PM; it leaves any other
chat it is added to. "Owner" is the user id TG_OWNER_ID and nothing else -- being
admin/creator of a chat grants nothing, and anonymous-admin / send-as-channel
messages (sender_chat set) never count as the owner.

Custom commands (/addcmd) run `bash -c "<line>" <name> <args...>`: chat arguments
only ever arrive as positional $1.., never spliced into the line. Each run gets a
fresh directory in $OUT (also the cwd); files left there are sent back.

  python3 bot/axbot.py             # run
  python3 bot/axbot.py --selftest  # checks for the parsing/permission logic
"""
import base64, datetime, html, json, os, random, re, shlex, shutil, subprocess, sys, threading, time, uuid
import urllib.error, urllib.parse, urllib.request, zoneinfo
import keybox_cmd      # /fetch_keybox lives in its own module; this file only wires it in

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE = os.path.expanduser("~/.config/axbot/commands.json")
LATEST = os.path.expanduser("~/.config/axbot/latest.json")
BUGS = os.path.expanduser("~/.config/axbot/bugs.json")
WEEKLY = os.path.expanduser("~/.config/axbot/weekly.json")      # ISO week of the last weekly post
WEEKLY_AT = (0, 10)          # (weekday, hour) in IST the weekly storage post goes out from: Monday 10:00
RESTARTED = os.path.expanduser("~/.config/axbot/restarted.json")   # set by /update, read once at start
GROUPS = os.path.expanduser("~/.config/axbot/groups.json")   # extra groups the bot was added to, owner-configured
RUNS = os.path.expanduser("~/.cache/axbot/runs")
LOGS = os.path.expanduser("~/.cache/axbot/logs")
PD_API = "https://pixeldrain.com/api/"
PD_FOLDER = "Axion"         # the release folder otauploader.sh uploads into, under /me
RAW = "https://raw.githubusercontent.com/varakumar02/scripts/aox/"
KEEP_POSTS = 3        # release posts remembered per device, so a deleted one falls back to the previous
DEVICES = {"lemonade": "OnePlus 9", "lemonadep": "OnePlus 9 Pro"}
MAX_UPLOAD = 50 * 1024 * 1024    # Bot API sendDocument limit
TIMEOUT = 30 * 60
BUTTONS_TTL = 60          # delete an unanswered /fetch_keybox button prompt after this many seconds
BUILTIN_OWNER = {"sh", "post", "post!", "status", "addcmd", "delcmd", "setbuild", "update", "resolve", "storage",
                 "groups", "group"}
BUILTIN_PUBLIC = {"start", "notes", "builds", "changelog", "cmds", "ping", "bug", "bugs", "editbug", "fetch_keybox"}
NAME_RE = re.compile(r"^[a-z0-9_]{1,32}$")


def load_env(path):
    env = {}
    try:
        for line in open(path):
            m = re.match(r"^\s*([A-Z_][A-Z0-9_]*)=(.*)$", line)
            if m:
                env[m[1]] = m[2].strip().strip("'\"")
    except FileNotFoundError:
        pass
    return env


# ---- pure logic (covered by --selftest) -------------------------------------

def parse_command(text, me):
    """'/cmd@bot a b' -> ('cmd', 'a b', addressed); None if not a command or aimed at another bot.
    addressed = the command named this bot explicitly (@me)."""
    m = re.match(r"/(\S*)\s*(.*)", text or "", re.S)
    if not m:
        return None
    name, _, target = m[1].partition("@")
    if target and target.lower() != me.lower():
        return None
    return name.lower(), m[2].strip(), bool(target)


def post_device(text):
    """Device of a tg_post.sh release post, from its #<device> tag (tg_message.txt)."""
    m = re.search(r"#(lemonadep?)\b", text or "")
    return m and m[1]


# The whole reply to any wrong command: one of these, at random.
MEH = ("😑", "👍", "😒", "😫", "😩", "🫨", "😬", "🥱", "🫪", "🥴", "😵\u200d💫", "😵")
DENIED = "⛔ <b>Access Denied</b>"
BUG_USAGE = ("🐛 <b>How to report a bug</b>\n"
             "<code>/bug what's wrong</code>\n"
             "or reply <code>/bug</code> (with an optional note) to a message or log to link it.\n"
             "Reply <code>/bug 3</code> to another message to add its link to bug #3.")
EDITBUG_USAGE = ("✏️ <b>How to edit a bug</b>\n"
                 "<code>/editbug 3 the new text</code>\n"
                 "or reply <code>/editbug 3</code> to a message to use its text.\n"
                 "Bug numbers are in /bugs.")
OFFLINE = "😴 I was offline when you sent this, here you go:"
STALE_AFTER = 120     # seconds; an older command was queued by Telegram while the bot was down
NO_ARGS = {"notes", "changelog", "cmds", "status", "ping", "storage"}

# descriptions for Telegram's "/" menu; names Telegram can't take (post!) stay out of it
MENU_DESC = {
    "builds": "Newest builds", "bug": "Report a bug", "bugs": "Open bugs", "editbug": "Edit a bug report",
    "changelog": "Latest changelog", "ping": "Is the bot alive", "cmds": "Custom commands", "notes": "All commands",
    "fetch_keybox": "Fetch a keybox",
    "status": "Pi status", "sh": "Run a shell command", "post": "Dry-run a release post", "setbuild": "Mark a release post",
    "update": "Pull and restart the bot", "resolve": "Resolve bugs", "storage": "Storage report",
    "addcmd": "Add a custom command", "delcmd": "Remove a custom command",
    "groups": "List configured groups", "group": "Configure a group's commands",
}


def menus(cmds):
    """{tier: [BotCommand]} for setMyCommands; each tier includes the ones below it."""
    item = lambda n, d: {"command": n, "description": d[:256] or n}
    custom = lambda access: [item(n, c.get("caption") or "Custom command") for n, c in sorted(cmds.items()) if c["access"] == access]
    public = [item(n, MENU_DESC[n]) for n in sorted(BUILTIN_PUBLIC - {"start"})] + custom("public")
    admin = public + custom("admin")
    owner = admin + [item(n, MENU_DESC[n]) for n in sorted(BUILTIN_OWNER) if NAME_RE.match(n)] + custom("owner")
    return {"public": public, "admin": admin, "owner": owner}


def tg_len(text):
    """Length as Telegram counts a parse_mode=HTML caption: tags dropped, entities decoded, UTF-16 units."""
    return len(html.unescape(re.sub(r"<[^>]+>", "", text)).encode("utf-16-le")) // 2


def parse_mode_for(text):
    """HTML when the text has Telegram HTML tags, else legacy Markdown (*bold* _italic_ `code` [t](url))."""
    if re.search(r"</?(b|i|u|s|code|pre|a|strong|em|ins|del|strike|tg-spoiler|blockquote)\b[^>]*>", text, re.I):
        return "HTML"
    return "Markdown"


def chat_allowed(chat_id, group_id, owner_id):
    return chat_id in (group_id, owner_id)


def group_allows(groups, chat_id, group_id, owner_id, name):
    """Whether command `name` may be handled in `chat_id`. The main group and the owner's PM are
    unrestricted (access tiers still apply downstream); an extra group only runs the commands the
    owner listed for it, and only while it is enabled."""
    if chat_id in (group_id, owner_id):
        return True
    g = groups.get(str(chat_id))
    return bool(g) and g.get("enabled") and name in g.get("cmds", [])


def is_owner(msg, owner_id):
    return bool(owner_id) and "sender_chat" not in msg and msg.get("from", {}).get("id") == owner_id


def split_args(rest):
    try:
        return shlex.split(rest)
    except ValueError:
        return rest.split()


class Registry:
    def __init__(self, path):
        self.path = path
        try:
            self.cmds = json.load(open(path))
        except (FileNotFoundError, ValueError):
            self.cmds = {}

    def save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        json.dump(self.cmds, open(tmp, "w"), indent=1)
        os.replace(tmp, self.path)

    def add(self, name, access, line, caption=""):
        if not NAME_RE.match(name) or name in BUILTIN_OWNER | BUILTIN_PUBLIC:
            return "name must be [a-z0-9_]{1,32} and not a built-in"
        if access not in ("public", "admin", "owner"):
            return "access must be public, admin or owner"
        if not line:
            return "empty command line"
        self.cmds[name] = {"access": access, "cmd": line, **({"caption": caption} if caption else {})}
        self.save()

    def remove(self, name):
        if self.cmds.pop(name, None) is None:
            return "no such command"
        self.save()


# ---- Telegram ----------------------------------------------------------------

class BugBook:
    """Open bugs in `path` ({"next": id, "bugs": [...]}, oldest first); a resolved bug moves out to
    `path` with -resolved (a plain list), so the open file only ever holds open bugs."""

    def __init__(self, path):
        self.path, self.done_path = path, path.replace(".json", "-resolved.json")
        self.d = load_json(path, {"next": 1, "bugs": []})

    def save(self):
        dump_json(self.path, self.d)

    def add(self, text, by, uid, chat, msg, links=(), title=None):
        b = {"id": self.d["next"], "text": text, "by": by, "uid": uid, "chat": chat, "msg": msg,
             "title": title, "links": list(links), "date": int(time.time()), "resolved": None}
        self.d["next"] += 1
        self.d["bugs"].append(b)
        self.save()
        return b

    def get(self, i, chat=None):
        """Open bug #i; with `chat`, only if it was filed in that chat."""
        return next((b for b in self.d["bugs"] if b["id"] == i and chat in (None, b["chat"])), None)

    def listed(self, resolved, chat=None):
        """Open bugs (plus resolved ones); with `chat`, only that chat's."""
        bugs = self.d["bugs"] + (load_json(self.done_path, []) if resolved else [])
        return [b for b in bugs if chat in (None, b["chat"])]

    def resolve(self, ids, chat=None):
        """Move bugs to the resolved file -> (moved bugs, [ids not open]). Ids are never reused.
        With `chat`, bugs filed in other chats are left alone and reported as not open."""
        moved = [b for b in self.d["bugs"] if b["id"] in ids and chat in (None, b["chat"])]
        for b in moved:
            b["resolved"] = int(time.time())
        if moved:
            dump_json(self.done_path, load_json(self.done_path, []) + moved)   # archive first: a crash
            self.d["bugs"] = [b for b in self.d["bugs"] if b not in moved]     # in between duplicates,
            self.save()                                                        # never loses a bug
        return moved, [i for i in ids if i not in {b["id"] for b in moved}]


def load_json(path, default):
    try:
        return json.load(open(path))
    except (FileNotFoundError, ValueError):
        return default


def dump_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    json.dump(data, open(path + ".tmp", "w"), indent=1)
    os.replace(path + ".tmp", path)


def size(n):
    """Decimal units, as pixeldrain shows them."""
    for unit in ("B", "KB", "MB", "GB"):
        if abs(n) < 1000:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.2f} {unit}"
        n /= 1000
    return f"{n:.2f} TB"


RULE = "━━━━━━━━━━━━━━━━━━━━━━"
IST = zoneinfo.ZoneInfo("Asia/Kolkata")
CHART = "https://quickchart.io/chart?w=1400&h=700&bkg=white&c="     # Chart.js config in, PNG out


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def pct(part, whole):
    return f"{100 * part / whole:.1f}%" if whole > 0 else "n/a"


def storage_text(u, folder_bytes, folder_files, now, title, period):
    """Pixeldrain caption, laid out like the group's existing dashboard post. `period` is
    [(label, bytes)] for transfer lines specific to this report (the weekly one's "this week").
    The folder's free space is the filesystem's: Axion lives in the filesystem, under its limit.
    file_count counts classic /u/ uploads only, which sit outside the filesystem."""
    sub = u["subscription"]
    cap, used = sub["storage_space"], u["storage_space_used"]
    fs_cap, fs_used = sub["filesystem_storage_limit"], u["filesystem_storage_used"]
    tx_cap, tx_used = sub["monthly_transfer_cap"], u["monthly_transfer_used"]   # pixeldrain: rolling ~30 days
    left = lambda c, n: "unlimited left (n/a)" if c < 0 else f"{size(c - n)} left ({pct(n, c)})"
    when = datetime.datetime.fromtimestamp(now, IST)
    return "\n".join([
        f"📊 <b>Pixeldrain {html.escape(sub['name'])} — {title}</b>", RULE,
        f"🗄️ Storage: {size(used)} used, {left(cap, used)}",
        f"📂 {PD_FOLDER}: {size(folder_bytes)} · {folder_files} files · {size(fs_cap - fs_used)} free",
        *(f"📥 Transfer ({label}): {size(n)}" for label, n in period),
        f"📥 Transfer (last 30 days): {size(tx_used)} used, {left(tx_cap, tx_used)}",
        f"🔢 Uploads outside folders: {u['file_count']} files",
        "",
        f"🕐 Updated {when.day}/{when.month}/{when.year}, {when.strftime('%I:%M:%S %p').lower()} IST"])


def utc_day(t):
    """Start of t's UTC day: pixeldrain's daily buckets begin at UTC midnight."""
    return t - t % 86400


def chart_url(series, title, fmt):
    """QuickChart URL for a pixeldrain transfer series: x labels in IST as `fmt`, values in GB."""
    labels = [datetime.datetime.fromisoformat(t.replace("Z", "+00:00")).astimezone(IST).strftime(fmt).lower()
              for t in series["timestamps"]]
    cfg = {"type": "line", "data": {"labels": labels, "datasets": [{
        "label": title, "data": [round(a / 1e9, 3) for a in series["amounts"]],
        "borderColor": "#7c3aed", "backgroundColor": "rgba(124,58,237,0.2)", "borderWidth": 4,
        "pointRadius": 0, "fill": True, "lineTension": 0}]},
        "options": {"scales": {"yAxes": [{"ticks": {"beginAtZero": True}}]}}}
    return CHART + urllib.parse.quote(json.dumps(cfg, separators=(",", ":")))


def span(sec):
    sec = int(sec)
    return f"{sec // 86400}d {sec % 86400 // 3600}h {sec % 3600 // 60}m"


def light(ok, ms, word=False):
    """🟢 under 1.5 s, 🟡 slower, 🔴 failed; word=True spells the state out like ONLINE."""
    dot = "🔴" if not ok else "🟢" if ms < 1500 else "🟡"
    if word:
        return f"{dot} " + ("OFFLINE" if not ok else "ONLINE" if ms < 1500 else "SLOW")
    return f"{dot} {ms}ms" if ok else f"{dot} unreachable"


def pi_health():
    """Pi uptime, SoC temperature, RAM/disk use and load from /proc and /sys; missing ones are None."""
    h = {"disk": round(100 * (lambda d: d.used / d.total)(shutil.disk_usage("/"))), "load": os.getloadavg()[0]}
    try:
        h["uptime"] = float(open("/proc/uptime").read().split()[0])
        mem = dict(l.split(":") for l in open("/proc/meminfo"))
        tot, avail = (int(mem[k].split()[0]) for k in ("MemTotal", "MemAvailable"))
        h["mem"] = round(100 * (tot - avail) / tot)
    except (OSError, KeyError, ValueError):
        h.setdefault("mem", "?")
    try:
        h["temp"] = int(open("/sys/class/thermal/thermal_zone0/temp").read()) / 1000
    except (OSError, ValueError):
        pass
    return h


def pack(groups, head, limit=3900):
    """[(header, [bug lines])] -> messages under Telegram's 4096; a header always travels with a bug,
    and a group that continues in the next message gets its header repeated."""
    out, cur = [], head + "\n"
    for header, lines in groups:
        hdr, has = "\n" + header + "\n", False
        for line in lines:
            if len(cur) + (0 if has else len(hdr)) + len(line) + 1 > limit:
                out.append(cur)
                cur, has = "", False
            cur += ("" if has else hdr) + line + "\n"
            has = True
    out.append(cur)
    return [m.strip() for m in out]


def bug_ids(rest):
    """'3 #5, 7' -> [3, 5, 7]; None if anything else is in there."""
    toks = [t.lstrip("#") for t in re.split(r"[\s,]+", rest) if t]
    return [int(t) for t in toks] if toks and all(t.isdigit() for t in toks) else None


def msg_link(m):
    """t.me link to message m; None in a PM (no link exists)."""
    c = m.get("chat", {})
    if c.get("username"):
        return f"https://t.me/{c['username']}/{m['message_id']}"
    cid = str(c.get("id", ""))
    return f"https://t.me/c/{cid[4:]}/{m['message_id']}" if cid.startswith("-100") else None


class Bot:
    def __init__(self, env):
        self.token = env["TG_BOT_TOKEN"]
        self.group = int(env["TG_CHAT_ID"])
        self.owner = int(env.get("TG_OWNER_ID") or 0)
        self.reg = Registry(STATE)
        self.bugs = BugBook(BUGS)
        self.started = time.time()
        try:
            self.latest = json.load(open(LATEST))
        except (FileNotFoundError, ValueError):
            self.latest = {}
        # {device: [message ids, newest first]}; older files kept one bare id per device
        self.latest = {d: v if isinstance(v, list) else [v] for d, v in self.latest.items()}
        self.last_pin = None
        self.groups = load_json(GROUPS, {})      # {str(chat_id): {title, enabled, cmds}}
        self.me = self.api("getMe")["username"]
        self.title = self.api("getChat", chat_id=self.group).get("title", "the group")
        self.pd_key = env.get("PIXELDRAIN_API_KEY", "")

    def api(self, method, files=None, http_timeout=60, **params):
        url = f"https://api.telegram.org/bot{self.token}/{method}"
        params = {k: (json.dumps(v) if isinstance(v, (dict, list)) else str(v)) for k, v in params.items() if v is not None}
        if files:
            boundary = uuid.uuid4().hex
            body = b""
            for k, v in params.items():
                body += f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
            for k, path in files.items():
                body += (f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"; '
                         f'filename="{os.path.basename(path)}"\r\nContent-Type: application/octet-stream\r\n\r\n').encode()
                body += open(path, "rb").read() + b"\r\n"
            body += f"--{boundary}--\r\n".encode()
            req = urllib.request.Request(url, body, {"Content-Type": f"multipart/form-data; boundary={boundary}"})
        else:
            req = urllib.request.Request(url, urllib.parse.urlencode(params).encode())
        try:
            d = json.load(urllib.request.urlopen(req, timeout=http_timeout))
        except urllib.error.HTTPError as e:
            d = json.load(e)
        if not d.get("ok"):
            raise RuntimeError(f"{method}: {d.get('description')}")
        return d["result"]

    def say(self, chat, text, reply=None, pre=False):
        text = text or "(no output)"
        if pre:
            text = "<pre>" + html.escape(text[-3500:]) + "</pre>"
        try:
            self.api("sendMessage", chat_id=chat, text=text, parse_mode="HTML",
                     disable_web_page_preview="true", reply_to_message_id=reply,
                     allow_sending_without_reply="true")
        except RuntimeError as e:
            print("say:", e, file=sys.stderr)

    # -- update loop

    def cmd_desc(self, name):
        """Menu description for a command name (built-in or custom)."""
        c = self.reg.cmds.get(name)
        return MENU_DESC.get(name) or (c and (c.get("caption") or "Custom command")) or name

    def save_groups(self):
        dump_json(GROUPS, self.groups)

    def sync_menu(self):
        """Telegram's "/" menu shows each person only what they may run: everyone the public list, group
        admins the admin list, the owner everything (in the group and in PM). Each extra group shows only
        the commands the owner chose for it."""
        m = menus(self.reg.cmds)
        scopes = [({"type": "default"}, "public"),
                  ({"type": "chat_administrators", "chat_id": self.group}, "admin"),
                  ({"type": "chat_member", "chat_id": self.group, "user_id": self.owner}, "owner"),
                  ({"type": "chat", "chat_id": self.owner}, "owner")]
        for scope, tier in scopes:
            if self.owner or tier != "owner":
                try:
                    self.api("setMyCommands", commands=m[tier], scope=scope)
                except RuntimeError as e:
                    print("setMyCommands:", e, file=sys.stderr, flush=True)
        for gid, g in self.groups.items():
            scope = {"type": "chat", "chat_id": int(gid)}
            try:
                if g.get("enabled") and g.get("cmds"):
                    cmds = [{"command": n, "description": self.cmd_desc(n)[:256] or n}
                            for n in g["cmds"] if NAME_RE.match(n)]
                    self.api("setMyCommands", commands=cmds, scope=scope)
                else:
                    self.api("deleteMyCommands", scope=scope)
            except RuntimeError as e:
                print("setMyCommands(group):", e, file=sys.stderr, flush=True)

    def run(self):
        self.offset = None
        self.sync_menu()
        self.announce_restart()
        print(f"@{self.me} up; group {self.group}, owner {self.owner or 'UNSET'}", flush=True)
        while True:
            try:
                self.track_pin()
                if self.weekly_due(time.time()):
                    self.weekly_report()
                ups = self.api("getUpdates", http_timeout=45, timeout=25, offset=self.offset,
                               allowed_updates=["message", "my_chat_member", "callback_query"])
            except Exception as e:
                print("getUpdates:", e, file=sys.stderr, flush=True)
                time.sleep(5)
                continue
            for u in ups:
                self.offset = u["update_id"] + 1
                try:
                    self.handle(u)
                except Exception as e:
                    print("handle:", repr(e), file=sys.stderr, flush=True)

    def announce_restart(self):
        """After /update's restart: reply under that /update message with the commit now running."""
        r = load_json(RESTARTED, None)
        if not r:
            return
        head = subprocess.run(["git", "-C", REPO, "log", "-1", "--format=%h %s"], capture_output=True, text=True).stdout.strip()
        try:
            self.api("sendMessage", chat_id=r["chat"], text=f"🟢 Back up on <code>{html.escape(head)}</code>",
                     parse_mode="HTML", reply_to_message_id=r["mid"], allow_sending_without_reply="true")
        except Exception as e:                       # network not up yet: keep the marker for the next start
            return print("restart announcement not sent:", e, file=sys.stderr, flush=True)
        os.remove(RESTARTED)

    def track_pin(self):
        """Remember the group's newest pinned release post per device (tg_post.sh pins each one).
        ponytail: only the newest pin is visible through getChat, checked every <=25 s, so two release
        posts pinned within one poll keep only the second; post them a minute apart."""
        pin = self.api("getChat", chat_id=self.group).get("pinned_message")
        if not pin or pin["message_id"] == self.last_pin:
            return
        self.last_pin = pin["message_id"]
        self.remember(pin)

    def remember(self, post, dev=None):
        """Put `post` first in its device's list of the last KEEP_POSTS release posts -> device,
        or None if it names none."""
        dev = dev or post_device(post.get("text") or post.get("caption"))
        ids = self.latest.get(dev, [])
        if dev and ids[:1] != [post["message_id"]]:
            self.save_posts(dev, [post["message_id"], *(i for i in ids if i != post["message_id"])])
            print(f"latest {dev} posts: {self.latest[dev]}", flush=True)
        return dev

    def save_posts(self, dev, ids):
        self.latest[dev] = ids[:KEEP_POSTS]
        os.makedirs(os.path.dirname(LATEST), exist_ok=True)
        tmp = LATEST + ".tmp"
        json.dump(self.latest, open(tmp, "w"))
        os.replace(tmp, LATEST)

    def notify_owner(self, text):
        if self.owner:
            self.say(self.owner, text)

    def register_group(self, chat, title):
        """Record a newly-seen extra group (disabled, no commands) and tell the owner how to set it up."""
        if str(chat) in self.groups:
            return
        self.groups[str(chat)] = {"title": title or str(chat), "enabled": False, "cmds": []}
        self.save_groups()
        self.sync_menu()
        print(f"registered new group {chat} {title!r}", flush=True)
        self.notify_owner(
            f"➕ Added to <b>{html.escape(title or str(chat))}</b> (<code>{chat}</code>).\n"
            f"I answer nothing there yet. In this chat:\n"
            f"<code>/group {chat} cmds builds changelog ping</code> to pick commands, then "
            f"<code>/group {chat} on</code>.\nManage with /groups.")

    def on_membership(self, chat, mcm):
        """my_chat_member: the bot was added to or removed from a chat."""
        if chat in (self.group, self.owner):
            return
        status = (mcm.get("new_chat_member") or {}).get("status")
        title = mcm.get("chat", {}).get("title")
        if status in ("left", "kicked"):
            if self.groups.pop(str(chat), None) is not None:
                self.save_groups()
                self.sync_menu()
                self.notify_owner(f"➖ Removed from <b>{html.escape(title or str(chat))}</b> (<code>{chat}</code>).")
            return
        if status in ("member", "administrator", "restricted"):
            self.register_group(chat, title)

    def on_callback(self, cq):
        """Inline-button tap. Only the /fetch_keybox buttons exist; run the chosen source where that
        command is allowed."""
        cqid = cq.get("id")
        data = cq.get("data") or ""
        m = cq.get("message") or {}
        chat = (m.get("chat") or {}).get("id")
        mid = m.get("message_id")
        if chat is None or not data.startswith(keybox_cmd.PREFIX):
            return self.api("answerCallbackQuery", callback_query_id=cqid)
        if not group_allows(self.groups, chat, self.group, self.owner, "fetch_keybox"):
            return self.api("answerCallbackQuery", callback_query_id=cqid, text="Not available here")
        source = data[len(keybox_cmd.PREFIX):]
        self.api("answerCallbackQuery", callback_query_id=cqid, text=f"Fetching {source}…")
        self.drop_message(chat, mid)               # remove the buttons now that a source is picked
        threading.Thread(target=keybox_cmd.fetch, args=(self, chat, None, source, REPO), daemon=True).start()

    def handle(self, u):
        cq = u.get("callback_query")
        if cq:
            return self.on_callback(cq)
        msg = u.get("message") or u.get("my_chat_member")
        if not msg:
            return
        chat = msg["chat"]["id"]
        private = msg["chat"]["type"] == "private"
        if "my_chat_member" in u:                 # added to / removed from a chat
            return self.on_membership(chat, msg)
        if chat not in (self.group, self.owner) and str(chat) not in self.groups:
            # an extra group the bot was added to while offline (no my_chat_member seen): register it,
            # tell the owner, and stay silent until the owner enables it from their PM. A stranger's PM
            # is ignored.
            if not private:
                self.register_group(chat, msg["chat"].get("title"))
            else:
                print(f"ignored PM from {chat}", flush=True)
            return
        if "pinned_message" in msg and chat == self.group:     # a person pinned something
            self.remember(msg["pinned_message"])
        if chat == self.group:
            for m in msg.get("new_chat_members", []):
                if not m.get("is_bot"):
                    self.say(chat, f"Welcome, {html.escape(m.get('first_name', ''))}! "
                                   "Newest builds: /builds · commands: /notes · found a bug? /bug")
        parsed = parse_command(msg.get("text"), self.me)
        if not parsed:
            return
        name, rest, addressed = parsed
        if not group_allows(self.groups, chat, self.group, self.owner, name):
            return      # extra group: this command is not enabled here, stay silent
        owner = is_owner(msg, self.owner)
        print(f"chat {chat} from {msg.get('from', {}).get('id')}{' (owner)' if owner else ''}: /{name}", flush=True)
        mid = msg["message_id"]
        custom = self.reg.cmds.get(name)
        # sent while the bot was down (Telegram queues updates for 24 h): say so before the late answer
        will_answer = name in BUILTIN_OWNER | BUILTIN_PUBLIC or custom or addressed or private
        if will_answer and time.time() - msg.get("date", time.time()) > STALE_AFTER:
            self.say(chat, OFFLINE, mid)
        if name in BUILTIN_OWNER or (custom and custom["access"] == "owner"):
            if not owner:
                return self.say(chat, DENIED, mid)
        elif custom and custom["access"] == "admin":
            if not (owner or self.is_admin(msg)):
                return self.say(chat, DENIED, mid)
        elif name not in BUILTIN_PUBLIC and not custom:
            # unknown: answer in PM or when aimed at us; a bare /foo in the group may be another bot's
            if addressed or msg["chat"]["type"] == "private":
                self.meh(chat, mid)
            return
        if name in NO_ARGS and rest:
            return self.meh(chat, mid)
        if custom:
            who = f"{msg.get('from', {}).get('id')} (@{msg.get('from', {}).get('username')})"
            return threading.Thread(target=self.run_custom, daemon=True,
                                    args=(chat, mid, name, custom, split_args(rest), who)).start()
        try:
            getattr(self, "cmd_" + name.replace("!", "_now"))(chat, mid, rest, owner, msg)
        except Exception as e:
            print(f"/{name}: {e!r}", file=sys.stderr, flush=True)
            self.meh(chat, mid, str(e) if owner else None)

    def is_admin(self, msg):
        """Admin (or creator) of OUR group -- never of whatever chat the message came from. A message
        sent as the group itself (anonymous admin) can only come from one of its admins."""
        if "sender_chat" in msg:
            return msg["sender_chat"]["id"] == self.group
        return self.group_status(msg.get("from", {}).get("id")) in ("creator", "administrator")

    def group_status(self, uid):
        try:
            return self.api("getChatMember", chat_id=self.group, user_id=uid)["status"]
        except RuntimeError:
            return "left"

    def meh(self, chat, mid, why=None):
        """Wrong command: a random MEH emoji; the owner also gets the reason."""
        self.say(chat, random.choice(MEH) + (f" {html.escape(why)}" if why else ""), mid)

    # -- running things

    def spawn(self, chat, mid, argv, cwd=None):
        threading.Thread(target=self.execute, args=(chat, mid, argv, cwd), daemon=True).start()

    def run_argv(self, argv, cwd):
        """Run argv with a fresh $OUT dir -> (ok, output text, out dir)."""
        out = os.path.join(RUNS, time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6])
        os.makedirs(out)
        try:
            p = subprocess.run(argv, cwd=cwd or out, env={**os.environ, "OUT": out}, stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=TIMEOUT)
            ok, text = p.returncode == 0, p.stdout.decode(errors="replace") + ("" if p.returncode == 0 else f"\n[exit {p.returncode}]")
        except subprocess.TimeoutExpired as e:
            ok, text = False, (e.stdout or b"").decode(errors="replace") + f"\n[killed after {TIMEOUT}s]"
        return ok, text, out

    def send_file(self, chat, path, reply=None, caption=None):
        self.api("sendDocument", files={"document": path}, http_timeout=600, chat_id=chat, caption=caption,
                 reply_to_message_id=reply, allow_sending_without_reply="true")

    def send_fmt(self, method, field, text, **kw):
        """sendMessage/sendDocument with `field` as HTML or Markdown (see parse_mode_for); Telegram
        rejects broken markup outright, so retry it as plain text rather than lose the post."""
        if not text:
            return self.api(method, **kw)
        try:
            return self.api(method, **kw, **{field: text, "parse_mode": parse_mode_for(text)})
        except RuntimeError as e:
            if "parse entities" not in str(e):
                raise
            return self.api(method, **kw, **{field: text})

    def execute(self, chat, mid, argv, cwd=None):
        """Owner built-ins (/sh /status /post): output and files go back to the chat."""
        _, text, out = self.run_argv(argv, cwd)
        self.say(chat, text, mid, pre=True)
        keep = False
        for root, _, names in os.walk(out):
            for n in sorted(names):
                f = os.path.join(root, n)
                if os.path.getsize(f) > MAX_UPLOAD:
                    keep = True
                    self.say(chat, f"{html.escape(n)}: over 50 MB, left on the Pi at <code>{html.escape(f)}</code>", mid)
                    continue
                try:
                    self.send_file(chat, f, mid)
                except Exception as e:
                    self.say(chat, f"upload {html.escape(n)} failed: {html.escape(str(e))}", mid)
        if not keep:
            shutil.rmtree(out, ignore_errors=True)

    def run_custom(self, chat, mid, name, cmd, args, who):
        """Custom command: $OUT is posted; the output only in a PM (the owner's), never in the group. $OUT/tg_message.txt (HTML) is the post
        text, else the /addcmd "## ..." template expanded now; the other files go out with it, and with
        no other file the text is posted alone. Any failure -> "Failed to retrieve" in the chat, full
        log as a file to the owner's PM."""
        ok, text, out = self.run_argv(["bash", "-c", cmd["cmd"], name, *args], None)
        caption = None
        try:
            caption = open(os.path.join(out, "tg_message.txt"), errors="replace").read().strip()
            os.remove(os.path.join(out, "tg_message.txt"))
        except FileNotFoundError:
            pass
        if ok and not caption and cmd.get("caption"):
            # unquoted heredoc: $1.., $OUT, $(...) expand; chat args are only ever values, never re-parsed
            p = subprocess.run(["bash", "-c", f"cat <<__AXCAP__\n{cmd['caption']}\n__AXCAP__", name, *args],
                               cwd=out, env={**os.environ, "OUT": out}, capture_output=True, text=True, timeout=60)
            caption = p.stdout.strip()
        files = sorted(os.path.join(r, n) for r, _, ns in os.walk(out) for n in ns)
        problem = None if ok else "command failed"
        if ok and not files and not caption:
            problem = "finished but left no file in $OUT"
        big = [f for f in files if os.path.getsize(f) > MAX_UPLOAD]
        if ok and big:
            problem = "over 50 MB, left on the Pi: " + ", ".join(big)
        if not problem:
            try:
                # caption limit is 1024 as Telegram counts it (parsed text, UTF-16); longer -> own message
                if caption and (not files or tg_len(caption) > 1024):
                    self.send_fmt("sendMessage", "text", caption[:4096], chat_id=chat,
                                   reply_to_message_id=mid, allow_sending_without_reply="true",
                                   disable_web_page_preview="true")
                    caption = None
                for f in files:
                    self.send_fmt("sendDocument", "caption", caption, files={"document": f}, http_timeout=600,
                                   chat_id=chat, reply_to_message_id=mid, allow_sending_without_reply="true")
            except Exception as e:
                problem = f"posting failed: {e}"
        if not big:
            shutil.rmtree(out, ignore_errors=True)
        if chat != self.group:                      # PM: the owner also sees what the command printed
            self.say(chat, text, mid, pre=True)
        if not problem:
            return
        self.say(chat, "Failed to retrieve", mid)
        os.makedirs(LOGS, exist_ok=True)
        log = os.path.join(LOGS, f"{name}-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:4]}.log")
        with open(log, "w") as fh:
            fh.write(f"command: /{name} {shlex.join(args)}\nby: {who}\nchat: {chat}\nline: {cmd['cmd']}\n"
                     f"problem: {problem}\n\n--- output ---\n{text}")
        try:
            self.send_file(self.owner, log, caption=f"/{name} failed: {problem}"[:1024])
        except Exception as e:
            print(f"failure log {log} not sent to owner: {e}", file=sys.stderr, flush=True)

    # -- built-ins (public)

    def cmd_start(self, chat, mid, rest, owner, msg):
        self.cmd_notes(chat, mid, rest, owner, msg)

    def notes_text(self, owner, admin):
        """Command list in the style of Rose's /notes: names only, admin/owner ones in their own block."""
        custom = lambda access: [n for n, c in sorted(self.reg.cmds.items()) if c["access"] == access]
        block = lambda names: [f" - /{n}" for n in names]
        lines = [f"List of commands in {html.escape(self.title)}:",
                 *block(["builds", "bug", "bugs", "editbug", "changelog", "ping", "cmds", "notes", "fetch_keybox",
                         *custom("public")])]
        if admin and custom("admin"):
            lines += ["", "[Admin only]", *block(custom("admin"))]
        if owner:
            lines += ["", "[Owner only]", *block(["status", "sh", "post", "post!", "setbuild", "update", "bugs all",
                                                  "resolve", "storage", "addcmd", "delcmd", "groups", "group",
                                                  *custom("owner")])]
        return "\n".join(lines + ["", "You can run these by tapping them, or by typing /command"])

    def cmd_notes(self, chat, mid, rest, owner, msg):
        # in the group the owner gets the admin view; the full list only in the owner's PM
        full = owner and chat != self.group
        self.say(chat, self.notes_text(full, owner or self.is_admin(msg)), mid)

    def cmd_builds(self, chat, mid, rest, owner, msg):
        rest = rest.lower()
        if rest and rest not in DEVICES:
            return self.meh(chat, mid)
        self.track_pin()
        for d in [rest] if rest else DEVICES:
            if not self.show_post(chat, d):
                self.say(chat, f"No {DEVICES[d]} ({d}) release posted yet.", mid)

    def show_post(self, chat, dev):
        """Point at the newest of dev's remembered posts that still exists: a reply to it in the group,
        a forward of it in a PM. Deleted ones ("... not found") are dropped. -> False if none is left."""
        ids = list(self.latest.get(dev, []))
        while ids:
            try:
                if chat == self.group:
                    self.api("sendMessage", chat_id=chat, text=f"⬆️ Latest {DEVICES[dev]} ({dev}) build",
                             reply_to_message_id=ids[0], allow_sending_without_reply="false")
                else:
                    self.api("forwardMessage", chat_id=chat, from_chat_id=self.group, message_id=ids[0])
                break
            except RuntimeError as e:
                if "not found" not in str(e):
                    raise
                print(f"{dev} post {ids[0]} is gone: {e}", flush=True)
                ids.pop(0)
        if ids != self.latest.get(dev, []):
            self.save_posts(dev, ids)
        return bool(ids)

    def cmd_ping(self, chat, mid, rest, owner, msg):
        threading.Thread(target=lambda: self.say(chat, self.ping_text(), mid), daemon=True).start()

    def cmd_fetch_keybox(self, chat, mid, rest, owner, msg):
        """No argument: show the source buttons. With one (auto/spectre/yuri/tricky/integrity): fetch it."""
        if rest:
            threading.Thread(target=keybox_cmd.fetch, args=(self, chat, mid, rest, REPO), daemon=True).start()
            return
        r = self.api("sendMessage", chat_id=chat, text="🔑 <b>Fetch a keybox</b> — pick a source:",
                     parse_mode="HTML", reply_to_message_id=mid, allow_sending_without_reply="true",
                     reply_markup=keybox_cmd.keyboard())
        bmid = r.get("message_id") if isinstance(r, dict) else None
        if bmid is not None:                       # drop the buttons if nobody picks within a minute
            t = threading.Timer(BUTTONS_TTL, self.drop_message, args=(chat, bmid))
            t.daemon = True
            t.start()

    def drop_message(self, chat, mid):
        try:
            self.api("deleteMessage", chat_id=chat, message_id=mid)
        except RuntimeError:
            pass                                   # already gone (picked, or too old to delete)

    def timed(self, fn):
        """-> (ok, milliseconds) for one call of fn."""
        t = time.monotonic()
        try:
            fn()
            ok = True
        except Exception:
            ok = False
        return ok, int((time.monotonic() - t) * 1000)

    def ping_text(self):
        tg_ok, tg_ms = self.timed(lambda: self.api("getMe"))
        pd_ok, pd_ms = self.timed(lambda: urllib.request.urlopen(PD_API + "misc/cluster_speed", timeout=15).read())
        pi = pi_health()
        return "\n".join([
            "📊 <b>Bot Server Status</b>", RULE,
            f"🤖 Bot: 🟢 ONLINE · up {span(time.time() - self.started)}",
            f"🍓 Pi 4: up {span(pi['uptime'])}" if pi.get("uptime") is not None else "🍓 Pi 4: up ?",
            f"🌡 Temp: {pi['temp']:.1f}°C" if pi.get("temp") is not None else "🌡 Temp: ?",
            f"🧠 RAM: {pi['mem']}% · 🗄 Disk: {pi['disk']}% · ⚙️ Load: {pi['load']:.2f}",
            f"⚡️ Telegram: {light(tg_ok, tg_ms)}",
            "",
            "📊 <b>Download Server Status</b>", RULE,
            "🌐 Host: https://pixeldrain.com",
            f"🚦 Status: {light(pd_ok, pd_ms, word=True)}",
            f"⚡️ Latency: {pd_ms}ms" if pd_ok else "⚡️ Latency: —"])

    def cmd_bug(self, chat, mid, rest, owner, msg):
        """/bug <text>; as a reply also links the replied message (only that one, not its own reply chain).
        Reply /bug <id> [note] to attach another message to an open bug."""
        reply = msg.get("reply_to_message")
        link = reply and msg_link(reply)
        num, _, note = rest.partition(" ")
        if num.lstrip("#").isdigit():                               # attach to an existing bug
            b = self.bugs.get(int(num.lstrip("#")), self.bug_scope(chat, msg))
            if not reply:
                return self.say(chat, BUG_USAGE, mid)
            if not b:
                return self.say(chat, f"No open bug <b>#{html.escape(num.lstrip('#'))}</b>. See /bugs for the numbers.", mid)
            if not self.may_edit(owner, msg, b):
                return self.say(chat, DENIED, mid)
            if link:
                b.setdefault("links", []).append(link)
            if note.strip():
                b["text"] = (b["text"] + " · " + note.strip())[:1000]
            self.bugs.save()
            return self.say(chat, f"🔗 Added to bug\n{self.bug_line(b)}", mid)
        reply = reply or {}
        text = rest or reply.get("text") or reply.get("caption") or reply.get("document", {}).get("file_name") \
            or ("(see message)" if link else "")
        if not text.strip():
            return self.say(chat, BUG_USAGE, mid)
        f = msg.get("from", {})
        by = "@" + f["username"] if f.get("username") else f.get("first_name", "someone")
        b = self.bugs.add(text.strip()[:1000], by, f.get("id"), chat, mid, [link] if link else [],
                          msg["chat"].get("title"))
        self.say(chat, f"🐛 Bug <b>#{b['id']}</b> logged, thanks!", mid)

    def may_edit(self, owner, msg, b):
        """Reporter (not as a channel/anonymous admin), admins and owner may change a bug."""
        uid = msg.get("from", {}).get("id")
        return owner or ("sender_chat" not in msg and uid == b.get("uid")) or self.is_admin(msg)

    def bug_scope(self, chat, msg):
        """Chat whose bugs a command may touch: the chat it runs in, so every group has its own list.
        None (every chat's bugs) only in the owner's PM."""
        return None if chat == self.owner and msg["chat"]["type"] == "private" else chat

    def group_label(self, b):
        """Where a bug was filed, for the owner's overview: 'Personal' (owner's PM), the group's title, else its id."""
        c = b["chat"]
        if c == self.owner:
            return "Personal"
        return self.groups.get(str(c), {}).get("title") or b.get("title") or ("Main group" if c == self.group else str(c))

    def bug_line(self, b, tag=False):
        # emoji only to tell resolved ones apart in /bugs all; open bugs are plain lines
        links = b.get("links", [])
        refs = " ".join(f'<a href="{html.escape(l)}">{"msg" if len(links) == 1 else i}</a>' for i, l in enumerate(links, 1))
        return (f"{'✅ ' if b['resolved'] else ''}<b>#{b['id']}</b> {html.escape(b['text'])} — <i>{html.escape(b['by'])}</i>"
                + (f" · 🔗 {refs}" if refs else "")
                + (f" · 📁 {html.escape(self.group_label(b))}" if tag else ""))

    def cmd_bugs(self, chat, mid, rest, owner, msg):
        """In a group: that group's open bugs. In the owner's PM: every chat's bugs, grouped by where they
        were filed. /bugs all adds resolved ones (owner); in the PM /bugs [all] <id or part of a title> filters."""
        pm = self.bug_scope(chat, msg) is None
        words = rest.split()
        every = bool(words) and words[0].lower() == "all"
        if every:
            if not owner:
                return self.say(chat, DENIED, mid)
            words = words[1:]
        query = " ".join(words)
        if query and not pm:
            return self.meh(chat, mid, "usage: /bugs, or /bugs all")
        bugs = self.bugs.listed(every, None if pm else chat)
        if query:
            q = query.lower()
            bugs = [b for b in bugs if q in str(b["chat"]) or q in self.group_label(b).lower()]
        title = "All bugs" if every else "Open bugs"
        if not bugs:
            if query:
                return self.say(chat, f"✨ No {'bugs' if every else 'open bugs'} for <i>{html.escape(query)}</i>.", mid)
            return self.say(chat, "✨ No open bugs." if not every else "✨ No bugs reported yet.", mid)
        head = f"🐛 <b>{title}</b> · {len(bugs)}"
        if pm:                                                      # owner overview: one block per chat
            by_chat = {}
            for b in reversed(bugs):                                # newest first inside each chat
                by_chat.setdefault(b["chat"], []).append(b)
            order = sorted(by_chat, key=lambda c: (c != self.group, c != self.owner, self.group_label(by_chat[c][0]).lower()))
            blocks = [(f"📁 <b>{html.escape(self.group_label(by_chat[c][0]))}</b> <code>{c}</code> · {len(by_chat[c])}",
                       [self.bug_line(b) for b in by_chat[c]]) for c in order]
            for i, text in enumerate(pack(blocks, head)):
                self.say(chat, text, mid if i == 0 else None)
            return
        lines = [self.bug_line(b) for b in reversed(bugs)]           # newest first
        text, shown = head + "\n\n", 0
        for line in lines:                                          # stay under Telegram's 4096
            if len(text) + len(line) > 3900:
                break
            text, shown = text + line + "\n", shown + 1
        if shown < len(lines):
            text += f"…and {len(lines) - shown} older"
        self.say(chat, text, mid)

    def cmd_editbug(self, chat, mid, rest, owner, msg):
        """Reporter, admins and owner may rewrite a bug: /editbug <id> <text>, or as a reply (its text)."""
        num, _, text = rest.partition(" ")
        reply = msg.get("reply_to_message") or {}
        text = text.strip() or reply.get("text") or reply.get("caption") or ""
        if not num.lstrip("#").isdigit() or not text.strip():
            return self.say(chat, EDITBUG_USAGE, mid)
        b = self.bugs.get(int(num.lstrip("#")), self.bug_scope(chat, msg))
        if not b:
            return self.say(chat, f"No open bug <b>#{html.escape(num.lstrip('#'))}</b>. See /bugs for the numbers.", mid)
        if not self.may_edit(owner, msg, b):
            return self.say(chat, DENIED, mid)
        b["text"] = text.strip()[:1000]
        self.bugs.save()
        self.say(chat, f"✏️ Bug updated\n{self.bug_line(b)}", mid)

    def cmd_changelog(self, chat, mid, rest, owner, msg):
        try:
            text = urllib.request.urlopen(RAW + "OTA/GMS/changelogs_op9.txt", timeout=20).read().decode()
        except Exception as e:
            text = f"unavailable ({e})"
        self.say(chat, html.escape(text[:4000]), mid)

    def cmds_text(self, owner, admin):
        rows = [f"/{n}" + (f" – {c['access']}: <code>{html.escape(c['cmd'])}</code>" if owner else "")
                + (f" ## {html.escape(c['caption'])}" if owner and c.get("caption") else "")
                for n, c in sorted(self.reg.cmds.items())
                if owner or c["access"] == "public" or (c["access"] == "admin" and admin)]
        return "\n".join(rows) or "no custom commands."

    def cmd_cmds(self, chat, mid, rest, owner, msg):
        full = owner and chat != self.group             # command lines and owner commands: owner's PM only
        self.say(chat, self.cmds_text(full, owner or self.is_admin(msg)), mid)

    # -- built-ins (owner)

    def cmd_status(self, chat, mid, rest, owner, msg):
        self.spawn(chat, mid, ["bash", "-c", "uptime; vcgencmd measure_temp 2>/dev/null; free -h; df -h / | tail -1; "
                                             "systemctl is-active axbot 2>/dev/null"])

    def cmd_sh(self, chat, mid, rest, owner, msg):
        if not rest:
            return self.meh(chat, mid, "usage: /sh <command>")
        self.spawn(chat, mid, ["bash", "-c", rest], cwd=os.path.expanduser("~"))

    def cmd_post(self, chat, mid, rest, owner, msg):
        self.spawn(chat, mid, [os.path.join(REPO, "release/tg_post.sh"), "--dry-run", *split_args(rest)], cwd=REPO)

    def cmd_post_now(self, chat, mid, rest, owner, msg):
        self.spawn(chat, mid, [os.path.join(REPO, "release/tg_post.sh"), "-y", *split_args(rest)], cwd=REPO)

    def cmd_addcmd(self, chat, mid, rest, owner, msg):
        line, _, caption = rest.partition(" ## ")
        parts = line.split(None, 2)
        err = (self.reg.add(*(parts + [""] * (3 - len(parts))), caption.strip()) if len(parts) >= 2
               else "usage: /addcmd <name> <public|admin|owner> <command line> [## caption]")
        self.meh(chat, mid, err) if err else (self.sync_menu(), self.say(chat, f"added /{parts[0]} ({parts[1]})", mid))

    def cmd_setbuild(self, chat, mid, rest, owner, msg):
        post = msg.get("reply_to_message")
        if not post or chat != self.group:
            return self.meh(chat, mid, "reply /setbuild to a release post in the group")
        if rest and rest.lower() not in DEVICES:
            return self.meh(chat, mid, "device must be lemonade or lemonadep")
        dev = self.remember(post, rest.lower() or None)
        if not dev:
            return self.meh(chat, mid, "that post has no #lemonade / #lemonadep tag; add the device: /setbuild lemonade")
        self.say(chat, f"✅ /builds {dev} now points to this post", post["message_id"])

    def cmd_update(self, chat, mid, rest, owner, msg):
        """git pull the scripts checkout; on new commits run the selftest of the new code and exit so
        systemd (Restart=always) starts it. A failing selftest puts the checkout back where it was."""
        git = lambda *a: subprocess.run(["git", "-C", REPO, *a], capture_output=True, text=True)
        old = git("rev-parse", "HEAD").stdout.strip()
        p = git("pull", "--ff-only", "-q")
        if p.returncode:
            return self.say(chat, "😬 <b>Update failed</b> (git pull):\n" + f"<pre>{html.escape((p.stderr or p.stdout)[-1500:])}</pre>", mid)
        new = git("log", "-1", "--format=%h %s").stdout.strip()
        if git("rev-parse", "HEAD").stdout.strip() == old:
            return self.say(chat, f"👍 Already up to date: <code>{html.escape(new)}</code>", mid)
        t = subprocess.run([sys.executable, os.path.abspath(__file__), "--selftest"], cwd=REPO,
                           capture_output=True, text=True, timeout=300)
        if t.returncode:
            git("reset", "-q", "--keep", old)
            return self.say(chat, f"😬 <b>Update rejected</b>, selftest of <code>{html.escape(new)}</code> failed; "
                                  f"still on <code>{old[:7]}</code>:\n<pre>{html.escape((t.stderr or t.stdout)[-1500:])}</pre>", mid)
        self.say(chat, f"✅ Updated <code>{old[:7]}</code> → <code>{html.escape(new)}</code>, restarting…", mid)
        print(f"/update {old[:7]} -> {new}, exiting for systemd to restart", flush=True)
        self.api("getUpdates", offset=self.offset, timeout=0)    # confirm this /update, or it runs again
        dump_json(RESTARTED, {"chat": chat, "mid": mid})
        os._exit(0)

    def cmd_resolve(self, chat, mid, rest, owner, msg):
        ids = bug_ids(rest)
        if not ids:
            return self.meh(chat, mid, "usage: /resolve <id> [id…]")
        pm = self.bug_scope(chat, msg) is None                      # PM: any chat's bug; a group: only its own
        changed, skipped = self.bugs.resolve(ids, None if pm else chat)
        for b in changed:                                           # tell the chat it was filed in, under the report
            more = "" if b["chat"] == chat else "\n" + html.escape(b["text"])
            self.say(b["chat"], f"✅ Bug <b>#{b['id']}</b> resolved" + more, b["msg"])
        out = ("✅ <b>Resolved</b>\n" + "\n".join(self.bug_line(b, pm) for b in changed)) if changed else ""
        if skipped:
            out += ("\n" if out else "") + "⚠️ Skipped, no open bug: " + ", ".join(f"#{i}" for i in skipped)
        self.say(chat, out, mid)

    def pd_get(self, path):
        auth = "Basic " + base64.b64encode((":" + self.pd_key).encode()).decode()
        req = urllib.request.Request(PD_API + urllib.parse.quote(path, safe="/?=&"), headers={"Authorization": auth})
        return json.load(urllib.request.urlopen(req, timeout=30))

    def folder_size(self, path):
        """-> (bytes, files) under path; pixeldrain stores no directory totals. Only ?stat, never a download."""
        total = files = 0
        for c in self.pd_get(f"filesystem/{path}?stat").get("children", []):
            if c["type"] == "dir":
                t, f = self.folder_size(c["path"].lstrip("/"))
                total, files = total + t, files + f
            else:
                total, files = total + c["file_size"], files + 1
        return total, files

    def cmd_storage(self, chat, mid, rest, owner, msg):
        if not self.pd_key:
            return self.meh(chat, mid, "PIXELDRAIN_API_KEY is not set in .env")
        threading.Thread(target=self.storage_report, args=(chat, mid), daemon=True).start()

    def pd_report(self, days_back):
        """-> (user, folder bytes, folder files, now, daily series over the last `days_back` UTC days)."""
        u = self.pd_get("user")
        used, files = self.folder_size("me/" + PD_FOLDER)
        now = time.time()
        daily = self.pd_get(f"user/time_series/transfer_paid?start={iso(utc_day(now) - days_back * 86400)}"
                            f"&end={iso(now)}&interval=1440")
        return u, used, files, now, daily

    def storage_report(self, chat, mid):
        try:
            u, used, files, now, month = self.pd_report(29)        # today and the 29 days before
        except Exception as e:
            return self.meh(chat, mid, f"pixeldrain: {e}")
        text = storage_text(u, used, files, now, "Dashboard", [])
        try:
            self.api("sendPhoto", photo=chart_url(month, "Bandwidth (GB) — last 30 days", "%d %b"), caption=text,
                     parse_mode="HTML", chat_id=chat, reply_to_message_id=mid, allow_sending_without_reply="true")
        except Exception as e:                      # chart service down: the numbers still go out
            print("storage chart failed:", e, file=sys.stderr, flush=True)
            self.say(chat, text, mid)

    def weekly_due(self, now):
        """True once per ISO week, from WEEKLY_AT (Monday 10:00 IST) on; catches up later that week if
        the Pi was off. The first run only records the current week, so an update never posts at once."""
        t = datetime.datetime.fromtimestamp(now, IST)
        week = "%d-W%02d" % t.isocalendar()[:2]
        last = load_json(WEEKLY, {}).get("week")
        if last is None:
            dump_json(WEEKLY, {"week": week})
            return False
        return week != last and (t.weekday(), t.hour) >= WEEKLY_AT

    def weekly_report(self):
        """Weekly storage post in the group: the last 7 UTC days' transfer and its daily chart."""
        try:
            u, used, files, now, week = self.pd_report(6)
            text = storage_text(u, used, files, now, "Weekly Report", [("this week", sum(week["amounts"]))])
            try:
                self.api("sendPhoto", chat_id=self.group, photo=chart_url(week, "Bandwidth (GB) — this week", "%a %d %b"),
                         caption=text, parse_mode="HTML")
            except RuntimeError as e:
                print("weekly chart failed:", e, file=sys.stderr, flush=True)
                self.say(self.group, text)
        except Exception as e:                      # pixeldrain down: tried again next poll
            return print("weekly report failed:", e, file=sys.stderr, flush=True)
        t = datetime.datetime.fromtimestamp(now, IST)
        dump_json(WEEKLY, {"week": "%d-W%02d" % t.isocalendar()[:2]})

    def cmd_delcmd(self, chat, mid, rest, owner, msg):
        err = self.reg.remove(rest) if rest else "usage: /delcmd <name>"
        self.meh(chat, mid, err) if err else (self.sync_menu(), self.say(chat, f"removed /{rest}", mid))

    def cmd_groups(self, chat, mid, rest, owner, msg):
        """List the extra groups the bot is in and how each is configured (owner's PM only)."""
        if msg["chat"]["type"] != "private":
            return self.say(chat, "Configure groups in my DM.", mid)
        if not self.groups:
            return self.say(chat, "No extra groups yet. Add me to a group and it shows up here.", mid)
        lines = ["<b>Groups</b>"]
        for gid, g in self.groups.items():
            state = "🟢 on" if g.get("enabled") else "⚪ off"
            cmds = html.escape(" ".join(g.get("cmds", [])) or "(none)")
            lines.append(f"\n<b>{html.escape(g.get('title') or gid)}</b> <code>{gid}</code> — {state}\n  {cmds}")
        avail = sorted((BUILTIN_PUBLIC - {"start"}) | set(self.reg.cmds))
        lines.append("\nPick from: <code>" + html.escape(" ".join(avail)) + "</code>")
        lines.append("<code>/group &lt;id&gt; cmds builds ping</code> · <code>/group &lt;id&gt; on|off|leave</code>")
        self.say(chat, "\n".join(lines), mid)

    def cmd_group(self, chat, mid, rest, owner, msg):
        """Configure one extra group (owner's PM only): /group <id> on|off|leave|cmds <names...>."""
        if msg["chat"]["type"] != "private":
            return self.say(chat, "Configure groups in my DM.", mid)
        args = split_args(rest)
        if len(args) < 2:
            return self.say(chat, "<code>/group &lt;id&gt; on|off|leave|cmds &lt;names...&gt;</code> — see /groups", mid)
        gid, action, rest_args = args[0], args[1].lower(), args[2:]
        g = self.groups.get(gid)
        if not g:
            return self.say(chat, f"No group <code>{html.escape(gid)}</code>. See /groups.", mid)
        if action == "leave":
            try:
                self.api("leaveChat", chat_id=int(gid))
            except (RuntimeError, ValueError) as e:
                return self.say(chat, f"leave failed: {html.escape(str(e))}", mid)
            del self.groups[gid]
            self.save_groups()
            self.sync_menu()
            return self.say(chat, f"Left and forgot <code>{html.escape(gid)}</code>.", mid)
        if action == "on":
            g["enabled"] = True
        elif action == "off":
            g["enabled"] = False
        elif action == "cmds":
            known = (BUILTIN_PUBLIC | BUILTIN_OWNER | set(self.reg.cmds)) - {"start"}
            bad = [c for c in rest_args if c not in known]
            if bad:
                return self.say(chat, "Unknown command(s): <code>" + html.escape(" ".join(bad)) + "</code>", mid)
            g["cmds"] = rest_args
        else:
            return self.say(chat, "Use on, off, leave or cmds.", mid)
        self.save_groups()
        self.sync_menu()
        state = "on" if g.get("enabled") else "off"
        self.say(chat, f"<b>{html.escape(g.get('title') or gid)}</b> — {state}, commands: "
                       f"<code>{html.escape(' '.join(g.get('cmds', [])) or '(none)')}</code>", mid)


def selftest():
    m = menus({"a": {"access": "admin", "cmd": "x"}, "o": {"access": "owner", "cmd": "y", "caption": "cap"}})
    names = lambda t: [c["command"] for c in m[t]]
    assert "a" not in names("public") and "a" in names("admin") and "update" not in names("admin")
    assert "post!" not in names("owner") and {"update", "a", "o"} <= set(names("owner"))
    assert all(NAME_RE.match(c["command"]) and 0 < len(c["description"]) <= 256 for c in m["owner"])
    assert set(MENU_DESC) >= (BUILTIN_PUBLIC | BUILTIN_OWNER) - {"start", "post!"}
    assert parse_command("/notes", "axbot") == ("notes", "", False)
    assert parse_command("/builds\nlemonade", "axbot") == ("builds", "lemonade", False)
    assert parse_command("/", "axbot") == ("", "", False) and parse_command("/@axbot", "axbot") == ("", "", True)
    assert parse_mode_for("*Status:* ok") == "Markdown" and parse_mode_for("<b>x</b> 1 < 2") == "HTML"
    assert parse_mode_for('<a href="u">t</a>') == "HTML" and parse_mode_for("a <b c") == "Markdown"
    assert len(MEH) == 12 and len(set(MEH)) == 12
    assert post_device("for Oneplus 9 Pro (lemonadep)\n#A16 #lemonadep #Axion") == "lemonadep"
    assert post_device("for Oneplus 9 (lemonade)\n#A16 #lemonade #Axion") == "lemonade"
    assert not post_device("rules: no lemonade talk") and not post_device(None)
    assert parse_command("/Builds@AxBot lemonadep", "axbot") == ("builds", "lemonadep", True)
    assert parse_command("/builds@otherbot", "axbot") is None
    assert parse_command("hello", "axbot") is None
    assert parse_command("/post! --beta", "axbot") == ("post!", "--beta", False)
    assert chat_allowed(-100, -100, 7) and chat_allowed(7, -100, 7) and not chat_allowed(-200, -100, 7)
    # extra-group gating: main group + owner PM unrestricted; a listed+enabled extra group runs only its own cmds
    G = {"-200": {"enabled": True, "cmds": ["ping", "builds"]}, "-300": {"enabled": False, "cmds": ["ping"]}}
    assert group_allows(G, -100, -100, 7, "sh") and group_allows(G, 7, -100, 7, "sh")      # main group / PM: any
    assert group_allows(G, -200, -100, 7, "ping") and not group_allows(G, -200, -100, 7, "sh")  # only listed
    assert not group_allows(G, -300, -100, 7, "ping")     # disabled group: nothing
    assert not group_allows(G, -400, -100, 7, "ping")     # unknown group: nothing
    # /fetch_keybox source resolving + buttons
    assert keybox_cmd.resolve("") == "auto" and keybox_cmd.resolve("ADDON") == "tricky"
    assert keybox_cmd.resolve("specter") == "spectre" and keybox_cmd.resolve("integrity") == "integrity"
    assert keybox_cmd.resolve("nope") is None
    _kb = keybox_cmd.keyboard()["inline_keyboard"]
    _btn = [b["callback_data"] for row in _kb for b in row]
    assert _btn == ["kb:auto", "kb:spectre", "kb:yuri", "kb:tricky", "kb:integrity"]
    assert is_owner({"from": {"id": 7}}, 7)
    assert not is_owner({"from": {"id": 8}}, 7)
    assert not is_owner({"from": {"id": 7}, "sender_chat": {"id": -100}}, 7)
    assert not is_owner({"from": {"id": 0}}, 0)   # TG_OWNER_ID unset -> nobody is owner
    assert split_args('a "b c"') == ["a", "b c"] and split_args('a "b') == ["a", '"b']
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        r = Registry(os.path.join(d, "x", "c.json"))
        assert r.add("hello", "public", "echo hi") is None
        assert r.add("sh", "public", "x") and r.add("Bad-Name", "public", "x") and r.add("ok", "root", "x")
        assert r.add("adm", "admin", "x") is None and r.remove("adm") is None
        assert Registry(r.path).cmds == {"hello": {"access": "public", "cmd": "echo hi"}}
        assert r.add("hello", "owner", "echo bye", "cap $1") is None and r.cmds["hello"]["caption"] == "cap $1"
        assert r.add("hello", "owner", "echo bye") is None and "caption" not in r.cmds["hello"]
        assert r.remove("hello") is None and r.remove("hello")
        # /notes and /cmds: each role sees exactly what it may run, in the group and in a PM alike
        b = Bot.__new__(Bot)
        b.group, b.me, b.title, b.reg, out = -100, "axbot", "Axion & co", Registry(os.path.join(d, "h.json")), []
        b.groups = {}
        for n, acc in (("pub", "public"), ("adm", "admin"), ("own", "owner")):
            b.reg.add(n, acc, "true")
        b.say = lambda chat, text, reply=None, pre=False: out.append((chat, text))
        # (owner, admin, chat) -> what the reply may name; the owner's PM is the only full list
        cases = ((False, False, -100, {"/pub"}), (False, True, -100, {"/pub", "/adm"}),
                 (True, True, -100, {"/pub", "/adm"}), (True, True, 7, {"/pub", "/adm", "/own"}))
        for cmd in (b.cmd_notes, b.cmd_cmds):
            for owner, admin, chat, sees in cases:
                b.is_admin = lambda msg, a=admin: a
                out.clear()
                cmd(chat, 1, "", owner, {"from": {"id": 5}})
                assert len(out) == 1 and out[0][0] == chat, out
                assert {c for c in ("/pub", "/adm", "/own") if c in out[0][1]} == sees, (owner, chat, out)
                assert ("/sh" in out[0][1]) == (chat == 7 and cmd == b.cmd_notes), out
                assert ("<code>" in out[0][1]) == (chat == 7 and cmd == b.cmd_cmds), out
                assert ("[Admin only]" in out[0][1]) == (admin and cmd == b.cmd_notes), out
        # denied vs unknown, through handle()
        b.owner, b.reg.cmds["own"]["cmd"] = 7, "true"
        b.is_admin = lambda msg: msg["from"]["id"] == 6
        b.meh = lambda chat, mid, why=None: out.append((chat, "MEH"))
        for uid, text, want in ((5, "/update", DENIED), (6, "/update", DENIED), (5, "/sh ls", DENIED), (5, "/own", DENIED), (5, "/adm", DENIED), (6, "/own", DENIED),
                                (6, "/addcmd x public y", DENIED), (5, "/nope@axbot", "MEH"), (5, "/builds x", "MEH"),
                                (5, "/notes me", "MEH")):
            out.clear()
            b.handle({"message": {"message_id": 1, "chat": {"id": -100, "type": "supergroup"},
                                  "from": {"id": uid}, "text": text}})
            assert out == [(-100, want)], (text, out)
        # release posts: /setbuild by reply, pins by people, device from #tag
        global LATEST
        LATEST = os.path.join(d, "latest.json")
        b.latest, b.me = {}, "axbot"
        post = {"message_id": 40, "caption": "New build for Oneplus 9 (lemonade)\n#A16 #lemonade #Axion"}
        out.clear()
        b.handle({"message": {"message_id": 41, "chat": {"id": -100, "type": "supergroup"}, "from": {"id": 7},
                              "text": "/setbuild", "reply_to_message": post}})
        assert b.latest == {"lemonade": [40]} and out[0][0] == -100 and "✅" in out[0][1], out
        b.handle({"message": {"message_id": 42, "chat": {"id": -100, "type": "supergroup"}, "from": {"id": 6},
                              "pinned_message": {"message_id": 30, "text": "x #lemonadep"}}})
        assert json.load(open(LATEST)) == {"lemonade": [40], "lemonadep": [30]}
        out.clear()       # not owner / no reply / untagged without device
        for uid, extra in ((5, {"reply_to_message": post}), (7, {}), (7, {"reply_to_message": {"message_id": 9, "text": "hi"}})):
            b.handle({"message": {"message_id": 43, "chat": {"id": -100, "type": "supergroup"}, "from": {"id": uid},
                                  "text": "/setbuild", **extra}})
        assert out == [(-100, DENIED), (-100, "MEH"), (-100, "MEH")] and b.latest == {"lemonade": [40], "lemonadep": [30]}, out
        # a command older than STALE_AFTER gets the offline note first; a fresh one, or one the bot
        # would not answer (bare unknown /foo in the group), does not
        b.api = lambda method, **kw: None
        for age, text, want in ((600, "/notes", [OFFLINE, "x"]), (5, "/notes", ["x"]), (600, "/foo", [])):
            out.clear()
            b.cmd_notes = lambda chat, mid, rest, owner, msg: out.append((chat, "x"))
            b.handle({"message": {"message_id": 1, "chat": {"id": -100, "type": "supergroup"}, "from": {"id": 5},
                                  "date": int(time.time()) - age, "text": text}})
            assert [t for _, t in out] == want, (age, text, out)
        del b.cmd_notes
        # bugs: file, list, edit (reporter/admin/owner), owner-only all/resolve, reporter told on resolve
        global BUGS
        BUGS = os.path.join(d, "bugs.json")
        b.bugs, b.meh = BugBook(BUGS), lambda chat, mid, why=None: out.append((chat, "MEH"))
        def send(uid, text, mid=1, chat=-100, **extra):
            out.clear()
            b.handle({"message": {"message_id": mid, "chat": {"id": chat, "type": "supergroup" if chat < 0 else "private"},
                                  "from": {"id": uid, "username": f"u{uid}"}, "text": text, **extra}})
            return [t for _, t in out]
        assert send(5, "/bug camera <b>crash</b>", 10) == ["🐛 Bug <b>#1</b> logged, thanks!"]
        assert send(6, "/bug", 11, reply_to_message={"message_id": 9, "text": "wifi drops"})[0].startswith("🐛 Bug <b>#2</b>")
        assert send(5, "/bug") == [BUG_USAGE] and send(5, "/bug   ") == [BUG_USAGE] and send(5, "/bug 2 x") == [BUG_USAGE]
        g = {"id": -1001234567890, "type": "supergroup"}
        doc = {"message_id": 40, "chat": g, "document": {"file_name": "logcat.txt"},
               "reply_to_message": {"message_id": 39, "chat": g, "text": "older"}}
        assert send(5, "/bug ringtone drops", 12, reply_to_message=doc)[0].startswith("🐛 Bug <b>#3</b>")
        assert b.bugs.get(3)["text"] == "ringtone drops" and b.bugs.get(3)["links"] == ["https://t.me/c/1234567890/40"]
        assert send(5, "/bug", 13, reply_to_message={"message_id": 41, "chat": g, "document": {"file_name": "dmesg.txt"}})[0].startswith("🐛 Bug <b>#4</b>")
        assert b.bugs.get(4)["text"] == "dmesg.txt"
        o = send(5, "/bug #3 after a call", 14, reply_to_message={"message_id": 42, "chat": {**g, "username": "axg"}, "text": "x"})[0]
        assert o.startswith("🔗") and b.bugs.get(3)["links"][1] == "https://t.me/axg/42" and b.bugs.get(3)["text"] == "ringtone drops · after a call", o
        assert '<a href="https://t.me/c/1234567890/40">1</a> <a href="https://t.me/axg/42">2</a>' in o
        assert send(8, "/bug 3", reply_to_message={"message_id": 43, "chat": g}) == [DENIED]
        assert send(5, "/bug 99", reply_to_message={"message_id": 43, "chat": g})[0].startswith("No open bug <b>#99")
        assert send(5, "/bug x", 15, reply_to_message={"message_id": 44, "chat": {"id": 5, "type": "private"}})[0].startswith("🐛")
        assert b.bugs.get(5)["links"] == []                                                       # PM: no link
        assert 'msg</a>' in b.bug_line(b.bugs.get(4)) and "🔗" not in b.bug_line({"id": 9, "text": "old", "by": "@a", "resolved": None})
        b.bugs.resolve([3, 4, 5])
        o = send(5, "/bugs")[0]
        assert "#2</b> wifi drops — <i>@u6</i>" in o and o.startswith("🐛 <b>Open bugs</b> · 2") and "camera &lt;b&gt;crash" in o and o.index("#2") < o.index("#1"), o
        assert send(5, "/bugs all") == [DENIED] and send(5, "/resolve 1") == [DENIED] and send(5, "/bugs 1") == ["MEH"]
        b.is_admin = lambda msg: msg.get("from", {}).get("id") == 6
        assert send(5, "/editbug 1 camera crash at 4K60")[0].startswith("✏️ Bug updated\n<b>#1</b> camera crash at 4K60")
        assert b.bugs.get(1)["text"] == "camera crash at 4K60"
        assert send(6, "/editbug #1", reply_to_message={"message_id": 3, "text": "by admin"})[0].startswith("✏️")
        assert send(8, "/editbug 1 hijack") == [DENIED] and b.bugs.get(1)["text"] == "by admin"
        assert send(5, "/editbug 1") == [EDITBUG_USAGE] and send(5, "/editbug x y") == [EDITBUG_USAGE]
        assert send(5, "/editbug") == [EDITBUG_USAGE] and send(5, "/editbug 99 x")[0].startswith("No open bug <b>#99")
        assert send(5, "/reopen 1") == []      # removed
        o = send(7, "/resolve #1, 9 1")
        assert o[0] == "✅ Bug <b>#1</b> resolved" and out[0][0] == -100 and "<b>Resolved</b>\n✅ <b>#1</b> by admin" in o[1] and "#9" in o[1], o
        assert "#1" not in send(5, "/bugs")[0] and "#1" in send(7, "/bugs all")[0]
        assert "Skipped, no open bug: #1" in send(7, "/resolve 1")[0]
        assert [x["id"] for x in load_json(BUGS, {})["bugs"]] == [2]                 # open file: open only
        assert [x["id"] for x in load_json(BUGS.replace(".json", "-resolved.json"), [])] == [3, 4, 5, 1]
        assert send(5, "/editbug 1 too late")[0].startswith("No open bug <b>#1")                              # resolved: not editable
        assert send(7, "/resolve") == ["MEH"] and send(7, "/resolve one") == ["MEH"]
        assert BugBook(BUGS).d["next"] == 6 and bug_ids("3 #5,7") == [3, 5, 7] and bug_ids("3 x") is None
        # per-group bugs: every chat has its own list; only the owner's PM sees and resolves all of them
        b.groups = {"-200": {"title": "Beta <crew>", "enabled": True, "cmds": ["bug", "bugs", "editbug", "resolve"]}}
        assert send(5, "/bug beta crash", 20, chat=-200)[0].startswith("🐛 Bug <b>#6</b>") and b.bugs.get(6)["chat"] == -200
        assert send(5, "/bug second beta", 21, chat=-200)[0].startswith("🐛 Bug <b>#7</b>")
        o = send(5, "/bugs", chat=-200)[0]
        assert o.startswith("🐛 <b>Open bugs</b> · 2") and "#6" in o and "#7" in o and "wifi" not in o, o
        o = send(5, "/bugs")[0]                                           # the main group never sees beta's
        assert "#2</b> wifi" in o and "#6" not in o and "#7" not in o and o.startswith("🐛 <b>Open bugs</b> · 1"), o
        assert send(5, "/editbug 2 hijack", chat=-200)[0].startswith("No open bug <b>#2")        # another group's id
        assert send(5, "/bug 2 x", 22, chat=-200, reply_to_message={"message_id": 3, "chat": g})[0].startswith("No open bug <b>#2")
        assert b.bugs.get(2)["text"] == "wifi drops" and send(5, "/bugs all", chat=-200) == [DENIED]
        assert send(5, "/resolve 6", chat=-200) == [DENIED]
        o = send(7, "/resolve 2 7", chat=-200)                            # in a group: only its own bugs
        assert o[0] == "✅ Bug <b>#7</b> resolved" and "Skipped, no open bug: #2" in o[1] and "📁" not in o[1], o
        assert b.bugs.get(2) and not b.bugs.get(7)
        assert send(7, "/bugs all", chat=-200)[0].startswith("🐛 <b>All bugs</b> · 2") and "#2" not in send(7, "/bugs all", chat=-200)[0]
        assert send(7, "/bug my own note", 30, chat=7)[0].startswith("🐛 Bug <b>#8</b>")
        o = send(7, "/bugs", chat=7)                                      # owner PM: everything, grouped
        t = o[0]
        assert len(o) == 1 and t.startswith("🐛 <b>Open bugs</b> · 3"), o
        assert t.index("Main group") < t.index("Personal") < t.index("Beta &lt;crew&gt;") and "<code>-200</code>" in t, t
        assert t.index("#2</b>") < t.index("#8</b>") < t.index("#6</b>")
        assert "#6" in send(7, "/bugs beta", chat=7)[0] and "#2" not in send(7, "/bugs beta", chat=7)[0]
        assert "#6" in send(7, "/bugs -200", chat=7)[0] and "#8" in send(7, "/bugs personal", chat=7)[0]
        assert send(7, "/bugs nothing", chat=7) == ["✨ No open bugs for <i>nothing</i>."]
        assert send(7, "/bugs 1", chat=-100) == ["MEH"] and send(5, "/bugs all x", chat=-100) == [DENIED]
        assert send(7, "/editbug 6 beta crash on boot", chat=7)[0].startswith("✏️") and b.bugs.get(6)["text"] == "beta crash on boot"
        o = send(7, "/resolve 6 8 2", chat=7)                             # PM: resolves anywhere, each chat is told
        assert out[0] == (-100, "✅ Bug <b>#2</b> resolved\nwifi drops"), out
        assert out[1] == (-200, "✅ Bug <b>#6</b> resolved\nbeta crash on boot") and out[2] == (7, "✅ Bug <b>#8</b> resolved"), out
        assert all(x in o[3] for x in ("📁 Main group", "📁 Beta &lt;crew&gt;", "📁 Personal")), o
        assert send(7, "/bugs", chat=7) == ["✨ No open bugs."] and "✅ <b>#6</b>" in send(7, "/bugs all", chat=7)[0]
        for i in range(40):                                               # a long overview splits into several messages
            b.bugs.add("long " * 40 + str(i), "@u7", 7, 7, 50 + i)
        o = send(7, "/bugs", chat=7)
        assert len(o) >= 2 and all(len(t) < 4096 and "Personal" in t for t in o), [len(t) for t in o]
        b.groups = {}
        b.started = time.time() - 90061
        assert span(90061) == "1d 1h 1m" and send(5, "/ping x") == ["MEH"]
        assert light(True, 300) == "🟢 300ms" and light(True, 2000, True) == "🟡 SLOW" and light(False, 9, True) == "🔴 OFFLINE"
        h = pi_health()
        assert 0 <= h["disk"] <= 100 and h["load"] >= 0
        assert send(5, "/help") == []           # renamed to /notes; bare unknown in the group stays quiet
        # /update's restart marker: announced once, then gone
        global RESTARTED
        RESTARTED = os.path.join(d, "restarted.json")
        out.clear()
        dump_json(RESTARTED, {"chat": 7, "mid": 99})
        b.api = lambda method, **kw: (_ for _ in ()).throw(OSError("network down"))
        b.announce_restart()
        assert out == [] and os.path.exists(RESTARTED), out                     # kept for the next start
        b.api = lambda method, **kw: out.append((kw["chat_id"], kw["text"]))
        b.announce_restart(); b.announce_restart()
        assert len(out) == 1 and out[0][0] == 7 and out[0][1].startswith("🟢 Back up on <code>") and not os.path.exists(RESTARTED), out
        # /storage: folder total walks subdirectories via ?stat, figures from /api/user
        assert size(999) == "999 B" and size(31_860_000_000) == "31.86 GB" and size(4e12) == "4.00 TB"
        tree = {"filesystem/me/Axion?stat": [{"type": "dir", "path": "/me/Axion/lemonade"}, {"type": "file", "file_size": 600}],
                "filesystem/me/Axion/lemonade?stat": [{"type": "file", "file_size": 2_000_000_000}, {"type": "file", "file_size": 400}]}
        user = {"subscription": {"name": "Pro", "storage_space": -1, "filesystem_storage_limit": 2_000_000_000_000,
                                 "monthly_transfer_cap": 4_000_000_000_000},
                "storage_space_used": 130_670_000_000, "filesystem_storage_used": 83_000_000_000,
                "monthly_transfer_used": 619_000_000_000, "file_count": 56}
        series = {"timestamps": ["2026-11-01T22:00:00Z", "2026-11-01T23:00:00Z"], "amounts": [0, 2_800_000_000]}
        b.pd_get = lambda path: user if path == "user" else series if "time_series" in path else {"children": tree[path]}
        assert b.folder_size("me/Axion") == (2_000_001_000, 3)
        t = storage_text(user, 2_000_001_000, 3, 1788500000, "Dashboard", [])
        for want in ("Pixeldrain Pro — Dashboard", "130.67 GB used, unlimited left (n/a)", "Axion: 2.00 GB · 3 files · 1.92 TB free",
                     "Transfer (last 30 days): 619.00 GB used, 3.38 TB left (15.5%)", "Uploads outside folders: 56 files", "IST"):
            assert want in t, (want, t)
        assert "Filesystem" not in t and "this month" not in t
        assert "Transfer (this week): 2.80 GB" in storage_text(user, 1, 1, 1788500000, "Weekly Report", [("this week", 2.8e9)])
        cfg = json.loads(urllib.parse.unquote(chart_url(series, "t", "%I:%M %p")[len(CHART):]))
        assert cfg["data"]["labels"] == ["03:30 am", "04:30 am"] and cfg["data"]["datasets"][0]["data"] == [0, 2.8]
        photos = []
        b.api = lambda method, **kw: photos.append((method, kw["chat_id"], kw["photo"][:len(CHART)], kw["caption"][:12]))
        b.storage_report(7, 1)
        assert photos == [("sendPhoto", 7, CHART, "📊 <b>Pixeldr")], photos
        out.clear()       # chart failing still sends the numbers
        b.api = lambda method, **kw: (_ for _ in ()).throw(RuntimeError("Bad Request: wrong file"))
        b.storage_report(7, 1)
        assert out and "Dashboard" in out[0][1], out
        # weekly post: first run only records the week; due once a week from Monday 10:00 IST
        global WEEKLY
        WEEKLY = os.path.join(d, "weekly.json")
        mon9, mon10, wed = (datetime.datetime(2026, 11, 9, h, tzinfo=IST).timestamp() for h in (9, 10, 0))
        wed += 2 * 86400
        assert not b.weekly_due(mon10) and load_json(WEEKLY, {}) == {"week": "2026-W46"}
        dump_json(WEEKLY, {"week": "2026-W40"})
        assert not b.weekly_due(mon9) and b.weekly_due(mon10) and b.weekly_due(wed)
        posted = []
        b.api = lambda method, **kw: posted.append((method, kw["chat_id"], "Weekly Report" in kw["caption"]))
        b.weekly_report()
        assert posted == [("sendPhoto", -100, True)] and load_json(WEEKLY, {})["week"] != "2026-W40", posted
        assert utc_day(86400 * 3 + 500) == 86400 * 3
        # history: newest first, max KEEP_POSTS, re-adding moves to front; deleted posts fall through
        for i in (41, 42, 43, 41):
            b.remember({"message_id": i, "text": "#lemonade"})
        assert b.latest["lemonade"] == [41, 43, 42], b.latest
        gone = {41, 43}
        def api(method, **kw):
            if kw.get("reply_to_message_id", kw.get("message_id")) in gone:
                raise RuntimeError("Bad Request: message to be replied not found")
            out.append((method, kw["chat_id"], kw.get("reply_to_message_id", kw.get("message_id"))))
        b.api, b.track_pin = api, lambda: None
        out.clear()
        b.cmd_builds(-100, 1, "lemonade", True, {})
        assert out == [("sendMessage", -100, 42)] and b.latest["lemonade"] == [42], out
        assert json.load(open(LATEST))["lemonade"] == [42]
        out.clear(); gone.add(42)
        b.cmd_builds(7, 1, "lemonade", True, {})
        assert out == [(7, "No OnePlus 9 (lemonade) release posted yet.")] and b.latest["lemonade"] == [], out
        # PMs: owner only, anyone else ignored without a reply
        out.clear()
        b.api = lambda method, **kw: out.append((method, kw.get("chat_id")))
        b.handle({"message": {"message_id": 1, "chat": {"id": 5, "type": "private"}, "from": {"id": 5}, "text": "/notes"}})
        assert out == [], out
        # admin = admin of our group only
        b = Bot.__new__(Bot)
        b.group, status = -100, {}
        b.api = lambda method, **kw: {"status": status.get(kw["user_id"], "left")}
        status.update({1: "administrator", 2: "creator", 3: "member"})
        assert b.is_admin({"from": {"id": 1}}) and b.is_admin({"from": {"id": 2}})
        assert not b.is_admin({"from": {"id": 3}}) and not b.is_admin({"from": {"id": 4}})
        assert b.is_admin({"from": {"id": 1087968824}, "sender_chat": {"id": -100}})
        assert not b.is_admin({"from": {"id": 136817688}, "sender_chat": {"id": -200}})
        # custom command runner, Telegram stubbed out
        global RUNS, LOGS
        RUNS, LOGS = os.path.join(d, "runs"), os.path.join(d, "logs")
        b = Bot.__new__(Bot)
        b.owner, b.group, calls = 7, -100, []

        def api(method, files=None, **kw):
            if kw.get("parse_mode") and "<bad" in (kw.get("text") or kw.get("caption") or ""):
                raise RuntimeError("Bad Request: can't parse entities")
            f = files and files["document"]
            calls.append((method, kw.get("chat_id"), f and os.path.basename(f), f and open(f).read(),
                          kw.get("caption") or kw.get("text"), kw.get("parse_mode")))
        b.api = api
        b.say = lambda chat, text, reply=None, pre=False: calls.append(("say", chat, text))
        mk = 'echo noise; echo "$1" > "$OUT/r.txt"'
        b.run_custom(-100, 1, "t", {"cmd": mk, "caption": "for $1: $(ls) \"q\""}, ["$(id)"], "u")
        assert calls == [("sendDocument", -100, "r.txt", "$(id)\n", 'for $(id): r.txt "q"', "Markdown")], calls
        calls.clear()     # in a PM the printed output follows the files
        b.run_custom(7, 1, "t", {"cmd": mk}, ["x"], "u")
        assert [c[0] for c in calls] == ["sendDocument", "say"] and "noise" in calls[1][2], calls
        calls.clear()     # $OUT/tg_message.txt wins over the template and is not uploaded itself
        b.run_custom(-100, 1, "t", {"cmd": mk + '; echo "<b>made $1</b>" > tg_message.txt', "caption": "tmpl"}, ["x"], "u")
        assert calls == [("sendDocument", -100, "r.txt", "x\n", "<b>made x</b>", "HTML")] and not os.listdir(RUNS), calls
        calls.clear()     # text only -> one message; broken HTML -> sent plain
        b.run_custom(-100, 1, "t", {"cmd": 'echo "<b><bad html" > "$OUT/tg_message.txt"'}, [], "u")
        assert calls == [("sendMessage", -100, None, None, "<b><bad html", None)], calls
        calls.clear()     # Markdown file -> parse_mode Markdown
        b.run_custom(-100, 1, "t", {"cmd": 'echo "*Status:* 🟢🟢🟢" > "$OUT/tg_message.txt"'}, [], "u")
        assert calls == [("sendMessage", -100, None, None, "*Status:* 🟢🟢🟢", "Markdown")], calls
        calls.clear()     # caption over 1024 -> message first, then the file uncaptioned
        b.run_custom(-100, 1, "t", {"cmd": mk + '; printf "%02000d" 0 > tg_message.txt'}, ["x"], "u")
        assert [c[0] for c in calls] == ["sendMessage", "sendDocument"] and calls[1][4] is None, calls
        calls.clear()
        b.run_custom(-100, 1, "t", {"cmd": mk}, ["x"], "u")
        assert calls[0][4] is None, calls
        for line in ("echo boom; exit 3", "echo done"):          # failing command / no file left
            calls.clear()
            b.run_custom(-100, 1, "t", {"cmd": line}, [], "u")
            assert calls[0] == ("say", -100, "Failed to retrieve") and calls[1][:2] == ("sendDocument", 7), calls
        logs = [open(os.path.join(LOGS, n)).read() for n in os.listdir(LOGS)]
        assert len(logs) == 2 and any("boom" in t and "[exit 3]" in t for t in logs)
        assert not os.listdir(RUNS)
    # argv form keeps chat args out of the command line
    p = subprocess.run(["bash", "-c", 'printf "%s|" "$@"', "n", "$(id)", "; rm -rf /"], capture_output=True, text=True)
    assert p.stdout == "$(id)|; rm -rf /|", p.stdout
    print("selftest ok")


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        selftest()
    else:
        Bot(load_env(os.path.join(REPO, ".env"))).run()
