#!/usr/bin/env python3
"""tg_post.sh: announce a build in your Telegram groups.

  ./tg_post.sh                      list the ROMs and their posts
  ./tg_post.sh axion                official release post
  ./tg_post.sh axion -p build       newest build on pixeldrain (--beta: from test/)
  ./tg_post.sh lunaris              newest build in the Lunaris OTA repo
  ./tg_post.sh groups               groups the bot can post and pin in

  -d, --device <name>   lemonade (default) or lemonadep
  --to <a,b>            groups to post in, instead of asking (name, @username, id, main)
  --test                send it only to you, in the bot's private chat
  --dry-run             show the post, send nothing
  -e                    edit the message in $EDITOR first
  -y                    do not ask; posts in the ROM's first group unless --to is given
  --no-pin              do not pin the post
  -p <post>             which [section] of post.ini;  -o is short for -p official
  -m <file>             another message file
  --notes "text"        fills {notes}
  --vanilla, --beta, --url <link>, --md5 <sum>      for the pixeldrain post
  --official-dir <path>                             official_devices checkout

  Own message (HTML), "-" reads it from stdin:
  ./tg_post.sh axion --text "<b>Hi</b>" [--button "Changelog|https://example.com|blue"]

Every ROM has a folder in release/telegram/: post.ini (groups, buttons, colours), message files and
the banner. A new ROM is a new folder.
Placeholders: {device} {model} {version} {romtype} {date} {longdate} {filename} {size} {url} {hash}
{hashname} {changelog} {changes} {notes} {variant} {beta} {recovery}; official also {url2} {size2} {hash2}.

Needs TG_BOT_TOKEN and TG_CHAT_ID in scripts/.env; TG_OWNER_ID for --test, PIXELDRAIN_API_KEY for
pixeldrain. The other groups come from the bot's own list (what /groups shows): read directly on the
bot's machine, or over ssh when BOT_SSH is set (e.g. BOT_SSH="-i ~/.ssh/key user@host"), and kept in
release/telegram/groups.json for when that machine is off.
"""
import argparse, base64, configparser, datetime, hashlib, html, json, os, re, shlex, subprocess, sys, tempfile
import email.utils, urllib.error, urllib.parse, urllib.request, uuid

HERE = os.path.dirname(os.path.realpath(__file__))
REPO = os.path.dirname(HERE)
ROMS = os.path.join(HERE, "telegram")
CACHE = os.path.join(ROMS, "groups.json")
BOT_GROUPS = "~/.config/axbot/groups.json"
LUNARIS_OTA = "https://raw.githubusercontent.com/LunarisAOSP-Oneplus9Series/OTA/refs/heads/op9"
PD = "https://pixeldrain.com/api"
COLOURS = {"green": "success", "blue": "primary", "red": "danger"}
MODELS = {"lemonade": "OnePlus 9", "lemonadep": "OnePlus 9 Pro"}


def die(msg):
    sys.exit(f"error: {msg}")


def load_env():
    """scripts/.env, read by bash because its values may be quoted."""
    f = os.path.join(REPO, ".env")
    if os.path.exists(f):
        out = subprocess.run(["bash", "-c", 'set -a; . "$1"; env -0', "_", f], capture_output=True, text=True).stdout
        os.environ.update(l.split("=", 1) for l in out.split("\0") if "=" in l)


def web(url, headers=None, timeout=20):
    """Open a page. Tries 3 times, because some mobile networks drop connections at random."""
    for left in (2, 1, 0):
        try:
            return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "curl/8", **(headers or {})}), timeout=timeout)
        except urllib.error.HTTPError:
            raise
        except OSError:
            if not left:
                raise


def fetch(url, headers=None):
    with web(url, headers) as r:
        return r.read()


# ---- Telegram ----
class TgError(Exception):
    pass


def tg(method, photo=None, **fields):
    """One Bot API call. The token never shows up in `ps` or in an error."""
    b = uuid.uuid4().hex
    body = b"".join(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode() for k, v in fields.items())
    if photo:
        body += (f'--{b}\r\nContent-Disposition: form-data; name="photo"; filename="banner.png"\r\n'
                 "Content-Type: image/png\r\n\r\n").encode() + open(photo, "rb").read() + b"\r\n"
    req = urllib.request.Request(f"https://api.telegram.org/bot{os.environ['TG_BOT_TOKEN']}/{method}", body and body + f"--{b}--\r\n".encode() or None,
                                 {"Content-Type": f"multipart/form-data; boundary={b}"})
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            return json.load(r)["result"]
    except urllib.error.HTTPError as e:
        raise TgError(json.loads(e.read() or b"{}").get("description", f"HTTP {e.code}")) from None
    except OSError as e:
        raise TgError(f"no connection ({type(e).__name__})") from None


def bot_groups():
    """The bot's own group list -> {id: title}: this machine, else ssh, else the saved copy."""
    raw = None
    if os.path.exists(os.path.expanduser(BOT_GROUPS)):
        raw = open(os.path.expanduser(BOT_GROUPS)).read()
    elif os.environ.get("BOT_SSH"):
        ssh = [os.path.expanduser(a) for a in shlex.split(os.environ["BOT_SSH"])]
        r = subprocess.run(["ssh", "-o", "ConnectTimeout=6", *ssh, f"cat {BOT_GROUPS}"], stdout=subprocess.PIPE, text=True)
        raw = r.stdout if r.returncode == 0 else None
        if raw is None:
            print("note: the bot's machine did not answer, using the saved group list", file=sys.stderr)
    if raw:
        groups = {i: g.get("title") or i for i, g in json.loads(raw).items()}
        json.dump(groups, open(CACHE, "w"), ensure_ascii=False, indent=1)
        return groups
    return json.load(open(CACHE)) if os.path.exists(CACHE) else {}


def chat_info(cid, me, main=False):
    """What the bot may do in a chat, asked from Telegram itself."""
    c = {"id": str(cid), "main": main, "title": str(cid), "username": "", "post": False, "pin": False, "why": ""}
    try:
        d = tg("getChat", chat_id=cid)
        c.update(id=str(d["id"]), title=d.get("title") or str(cid), username=d.get("username") or "")
        m = tg("getChatMember", chat_id=cid, user_id=me)
        admin = m["status"] == "administrator"
        c["post"] = m["status"] == "creator" or (m.get("can_post_messages", False) if admin and d["type"] == "channel"
                    else admin or (m["status"] in ("member", "restricted") and m.get("can_send_messages", True)
                                   and d.get("permissions", {}).get("can_send_messages", True)))
        c["pin"] = m["status"] == "creator" or bool(m.get("can_pin_messages") or (d["type"] == "channel" and m.get("can_edit_messages")))
        c["why"] = "" if c["post"] else f"bot is {m['status']}, may not post"
    except TgError as e:
        c["why"] = str(e)
    return c


def matches(c, want):
    w = want.strip().lower()
    return bool(w) and ((w == "main" and c["main"]) or w == c["id"] or w.lstrip("@") == c["username"].lower() or w in c["title"].lower())


def show_chats(chats):
    for n, c in enumerate(chats, 1):
        can = ("post + pin" if c["pin"] else "post, no pin right") if c["post"] else "!! " + c["why"]
        print(f"  {n}) {c['title']}" + (f"  @{c['username']}" if c["username"] else "") + f"  [{can}]")


def find_chats(wanted, chats, me):
    """Names from --to or post.ini -> (chats, names that fit nothing). @names and ids work without the bot's list."""
    out, missing = [], []
    for w in filter(None, (x.strip() for x in wanted.split(","))):
        hit = [c for c in chats if matches(c, w)]
        if not hit and re.fullmatch(r"@\w+|-?\d+", w):
            c = chat_info(w, me)
            hit = [c] if c["post"] else []
        out += [c for c in hit if c["id"] not in [o["id"] for o in out]]
        if not hit:
            missing.append(w)
    return out, missing


# ---- where the build details come from; each returns the placeholder values ----
def size_text(n):
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024 or u == "GB":
            return f"{n:.2f} {u}" if u != "B" else f"{n} B"
        n /= 1024


def date_values(d):
    sfx = "th" if 11 <= d.day <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(d.day % 10, "th")
    return {"date": f"{d:%Y-%m-%d}", "longdate": f"{d.day}{sfx} {d:%B %Y}"}


def utc_day(ts):
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).date()


def iso_ts(s):
    return datetime.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def rom_type(name):
    return "OFFICIAL" if "-OFFICIAL" in name and "UNOFFICIAL" not in name else "UNOFFICIAL"


def src_official(a):
    dirs = [a.official_dir] if a.official_dir else [f"{REPO}/../vendor/official_devices", f"{REPO}/../official_devices"]
    root = next((d for d in dirs if os.path.isdir(f"{d}/OTA")), None) or die("official_devices not found (pass --official-dir <path>)")

    def man(flavor):
        try:
            return json.load(open(f"{root}/OTA/{flavor}/{a.device}.json"))["response"][0]
        except (OSError, ValueError, LookupError) as e:
            die(f"OTA/{flavor}/{a.device}.json: {e}")
    g, v = man("GMS"), man("VANILLA")
    try:
        m = re.search(r"Build Date: (\d+)/(\d+)/(\d+)", open(f"{root}/OTA/CHANGELOG/{a.device}.txt").read())
    except OSError:
        m = None
    day = datetime.date(int(m[3]), int(m[2]), int(m[1])) if m else utc_day(g["datetime"])
    return dict(date_values(day), version=g["version"], romtype=g["romtype"], filename=g["filename"], hashname="MD5",
                url=g["url"], size=size_text(g["size"]), hash=g["id"], url2=v["url"], size2=size_text(v["size"]), hash2=v["id"])


def src_lunaris(a):
    try:
        r = json.loads(fetch(f"{LUNARIS_OTA}/{a.device}.json"))["response"][0]
        log = fetch(f"{LUNARIS_OTA}/changelogs/{a.device}.txt").decode()
    except (OSError, ValueError, LookupError) as e:
        die(f"Lunaris OTA repo, {a.device}: {e}")
    return dict(date_values(utc_day(r["timestamp"])), version=r["version"], romtype=rom_type(r["filename"]), filename=r["filename"],
                hashname="MD5", hash=r["md5"], url=r["download"], size=size_text(r["size"]), changes=newest_changes(log))


def newest_changes(log):
    """The newest entry of a changelog file, without its title, date and heading."""
    lines = [l.rstrip() for l in re.split(r"^={5,}\s*$", log, flags=re.M)[0].splitlines()]
    lines = [l for l in lines if not re.fullmatch(r"\s*|Changelog|Device Changelog|\d+/\d+/\d+", l)]
    return "\n".join(re.sub(r"^[-*] ", "• ", l) for l in lines)


def src_pixeldrain(a):
    return from_url(a) if a.url else newest_zip(a)


def zip_values(name, size, ts, url, hashname, hashv):
    v = re.search(r"axion-([\d.]+)", name) or re.search(r"FFICIAL-([\d.]+)-", name)
    base = re.match(r"(https?://pixeldrain\.\w+/api/filesystem/[^/]+/.+)/[^/]+$", url)
    return dict(date_values(utc_day(ts)), version=v[1] if v else "?", romtype=rom_type(name), filename=name, size=size_text(size),
                url=url, hashname=hashname, hash=hashv, recovery=recovery_link(base[1] + "/recovery") if base else "")


def recovery_link(folder):
    """The recovery folder by its own share id: a path under the ROM's share would let visitors browse up."""
    try:
        d = json.loads(fetch(folder + "?stat"))
        rid = d["path"][d["base_index"]].get("id")
    except (OSError, ValueError, LookupError):
        rid = None
    if not rid:
        print("note: no Recovery button, the folder is missing or not shared", file=sys.stderr)
    return f"https://pixeldrain.com/d/{rid}" if rid else ""


def newest_zip(a):
    key = os.environ.get("PIXELDRAIN_API_KEY") or die("set PIXELDRAIN_API_KEY in scripts/.env (or pass --url)")
    auth = {"Authorization": "Basic " + base64.b64encode(f":{key}".encode()).decode()}
    get = lambda p, q="?stat": fetch(f"{PD}/filesystem/{urllib.parse.quote(p)}{q}", auth)
    try:
        top = json.loads(get("me/Axion"))
        folder = "test"
        if not a.beta:
            xs = [c["name"] for c in json.loads(get(f"me/Axion/{a.device}"))["children"] if c["type"] == "dir" and re.fullmatch(r"\d+\.x", c["name"])]
            folder = max(xs, key=lambda n: int(n.split(".")[0])) if xs else die(f"no N.x folder in Axion/{a.device}")
        zs = [c for c in json.loads(get(f"me/Axion/{a.device}/{folder}"))["children"] if c["type"] == "file"
              and re.fullmatch(rf"axion-.*-{re.escape(a.device)}\.zip", c["name"]) and ("-VANILLA-" in c["name"]) == a.vanilla]
    except (OSError, ValueError, LookupError) as e:
        die(f"pixeldrain: {e}")
    if not zs:
        die(f"no {'VANILLA' if a.vanilla else 'GMS'} {a.device} zip in Axion/{a.device}/{folder}")
    z = max(zs, key=lambda c: ((re.search(r"-(\d{8,14})-", c["name"]) or [0, ""])[1][:8], c.get("created", "")))
    try:
        hn, hv = "MD5", get(f"me/Axion/{a.device}/{folder}/{z['name']}.md5", "").decode().split()[0]
    except (OSError, IndexError):
        hn, hv = "SHA256", z.get("sha256_sum") or z["hash_sha256"]
    if a.md5:
        hn, hv = "MD5", a.md5
    url = f"{PD}/filesystem/{top['path'][top['base_index']]['id']}/{a.device}/{folder}/{urllib.parse.quote(z['name'])}"
    return zip_values(z["name"], z["file_size"], iso_ts(z.get("modified") or z["created"]), url, hn, hv)


def from_url(a):
    """--url: describe the file the link points to."""
    name = urllib.parse.unquote(a.url.rsplit("/", 1)[-1].split("?")[0])
    pd = re.match(r"https?://pixeldrain\.\w+/(?:api/(filesystem)/|(?:u|api/file)/)", a.url)
    if pd:
        try:
            j = json.loads(fetch(a.url.replace("/u/", "/api/file/", 1) + ("?stat" if pd[1] else "/info")))
            j = j["path"][j["base_index"]] if pd[1] else j
            name = j.get("name", name)
            hn, hv = ("MD5", a.md5) if a.md5 else ("SHA256", j.get("sha256_sum") or j["hash_sha256"])
            try:  # our own OTA file holds the MD5 when it describes this zip
                m = json.load(open(f"{REPO}/OTA/{'VANILLA' if a.vanilla else 'GMS'}/{a.device}.json"))["response"][-1]
                if not a.md5 and m.get("filename") == name:
                    hn, hv = "MD5", m["id"]
            except (OSError, ValueError, LookupError):
                pass
            return zip_values(name, j.get("file_size", j.get("size")), iso_ts(j.get("modified") or j["date_upload"]), a.url, hn, hv)
        except (OSError, ValueError, LookupError) as e:
            print(f"note: pixeldrain did not describe the file ({e}), asking the server directly", file=sys.stderr)
    try:  # a ranged GET, because some hosts refuse HEAD
        with web(a.url, {"Range": "bytes=0-0"}) as r:
            size = int(r.headers["Content-Range"].rsplit("/", 1)[1])
            ts = email.utils.parsedate_to_datetime(r.headers["Last-Modified"]).timestamp()
        if not a.md5:
            print(f"hashing {name} for its MD5 (pass --md5 to skip)...", file=sys.stderr)
            with web(a.url, timeout=60) as r:
                a.md5 = hashlib.file_digest(r, "md5").hexdigest()
    except (OSError, TypeError, ValueError) as e:
        die(f"cannot read size and date from {a.url} ({e})")
    return zip_values(name, size, ts, a.url, "MD5", a.md5)


SOURCES = {"official": src_official, "lunaris": src_lunaris, "pixeldrain": src_pixeldrain}


# ---- building the post ----
def fill(text, vals, esc=True):
    """Replace {placeholders} in one pass, so a value can never be taken for a placeholder."""
    return re.sub(r"\{(\w+)\}", lambda m: (html.escape(str(vals[m[1]])) if esc else str(vals[m[1]])) if m[1] in vals else m[0], text)


def parse_buttons(text, vals):
    rows = []
    for line in filter(str.strip, text.splitlines()):
        row = []
        for spec in line.split(" ;; "):
            p = [fill(x.strip(), vals, esc=False) for x in spec.split("|")]
            if len(p) not in (2, 3) or (len(p) == 3 and p[2] and p[2] not in COLOURS):
                die(f"button '{spec.strip()}': write it as Label | link | green, blue or red")
            if p[1]:
                row.append({"text": p[0], "url": p[1], **({"style": COLOURS[p[2]]} if len(p) == 3 and p[2] else {})})
        if row:
            rows.append(row)
    return rows


def visible_len(msg):
    """Length the way Telegram counts it: the text without tags, in UTF-16 units."""
    return len(html.unescape(re.sub(r"<[^>]+>", "", msg)).encode("utf-16-le")) // 2


def link_state(url):
    try:
        with web(url, {"Range": "bytes=0-0"}, 8) as r:
            return "OK" if r.status in (200, 206) else f"!! HTTP {r.status}"
    except urllib.error.HTTPError as e:
        return f"!! HTTP {e.code}, the button will not work"
    except OSError:
        return "no answer from this network, open it yourself to check"


def send(chat, msg, rows, banner, pin):
    extra = {"reply_markup": json.dumps({"inline_keyboard": rows})} if rows else {}
    if banner:
        r = tg("sendPhoto", photo=banner, chat_id=chat["id"], caption=msg, parse_mode="HTML", **extra)
    else:
        r = tg("sendMessage", chat_id=chat["id"], text=msg, parse_mode="HTML", link_preview_options='{"is_disabled":true}', **extra)
    out = f"sent to {chat['title']}, message {r['message_id']}"
    if pin:
        try:  # the bot's /builds reads the main group's newest pin
            tg("pinChatMessage", chat_id=chat["id"], message_id=r["message_id"], disable_notification="true")
            out += ", pinned"
        except TgError as e:
            out += f", NOT pinned ({e}): the bot needs the 'Pin messages' right"
    print(out)


def read_rom(rom):
    c = configparser.ConfigParser(interpolation=None, comment_prefixes=("#",), inline_comment_prefixes=None)
    if not c.read(os.path.join(ROMS, rom, "post.ini"), encoding="utf-8"):
        die(f"no ROM '{rom}'. There is: {', '.join(rom_names())}")
    return c


def rom_names():
    return sorted(d for d in os.listdir(ROMS) if os.path.exists(os.path.join(ROMS, d, "post.ini")))


def selftest():
    assert fill("{a} {b} {c}", {"a": "<{b}>", "b": 1}) == "&lt;{b}&gt; 1 {c}"
    v = {"url": "https://x/a?b&c", "none": ""}
    assert parse_buttons("\nA | {url} | green ;; B | {none}\nC | {none}", v) == [[{"text": "A", "url": "https://x/a?b&c", "style": "success"}]]
    assert visible_len("<b>a&amp;b</b>😀") == 5
    assert newest_changes("Changelog\n1/2/2026\n\nDevice Changelog\n- a\n\nKnown issues:\n- b\n=========\n- old\n") == "• a\nKnown issues:\n• b"
    assert date_values(datetime.date(2026, 12, 12))["longdate"] == "12th December 2026"
    c = {"id": "-1", "title": "Lunaris OP9", "username": "lun", "main": False}
    assert matches(c, "lunaris") and matches(c, "@lun") and not matches(c, "main") and not matches(c, " ")
    for rom in rom_names():
        cfg = read_rom(rom)
        for s in cfg.sections()[1:]:
            assert cfg[s]["source"] in SOURCES and os.path.exists(os.path.join(ROMS, rom, cfg[s]["message"])), (rom, s)
            parse_buttons(cfg[s]["buttons"], {})
        assert cfg["rom"]["default"] in cfg
    print("selftest ok")


def main():
    p = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    p.add_argument("rom", nargs="?")
    p.add_argument("-d", "--device", default="lemonade", choices=list(MODELS))
    for f in ("--to", "-m", "--notes", "--url", "--md5", "--text", "--button", "--official-dir"):
        p.add_argument(f, default=None)
    for f in ("--test", "--dry-run", "-e", "-y", "--no-pin", "--vanilla", "--beta", "-o", "--selftest"):
        p.add_argument(f, action="store_true")
    p.add_argument("-p", dest="post")
    p.add_argument("-h", "--help", action="store_true")
    a = p.parse_args()
    if a.help:
        return print(__doc__.strip())
    if a.selftest:
        return selftest()
    if not a.rom:
        for rom in rom_names():
            c = read_rom(rom)
            posts = [s + (" (default)" if s == c["rom"]["default"] else "") for s in c.sections() if s != "rom"]
            print(f"{rom:10} posts: {', '.join(posts)}\n{'':10} groups: {c['rom'].get('chats', '')}")
        return print("\n./tg_post.sh <rom> --dry-run shows the post, -h all options")

    load_env()
    if not (os.environ.get("TG_BOT_TOKEN") and os.environ.get("TG_CHAT_ID")):
        die("set TG_BOT_TOKEN and TG_CHAT_ID in scripts/.env (see .env.example)")
    cfg = read_rom(a.rom) if a.rom != "groups" else None
    if a.test and not os.environ.get("TG_OWNER_ID"):
        die("--test needs TG_OWNER_ID in scripts/.env")

    # the post itself
    if cfg:
        here = os.path.join(ROMS, a.rom)
        if a.text is not None:
            msg = sys.stdin.read() if a.text == "-" else a.text
            if a.text == "-":
                try:  # the questions below need the keyboard, not the finished pipe
                    sys.stdin = open("/dev/tty")
                except OSError:
                    a.y or a.dry_run or die("with --text - and no terminal, add -y")
            rows, banner, release = parse_buttons(a.button or "", {}), None, False
        else:
            name = a.post or ("official" if a.o else "build" if (a.beta or a.url or a.vanilla) and "build" in cfg else cfg["rom"]["default"])
            if name not in cfg or name == "rom":
                die(f"{a.rom} has no post '{name}'")
            s, release = cfg[name], True
            vals = {"device": a.device, "model": MODELS[a.device], "notes": a.notes or "", "beta": "BETA " if a.beta else "", "recovery": "",
                    "variant": "VANILLA (No Google Apps)" if a.vanilla else "GAPPS (Google Apps Included)", "changes": ""}
            vals.update(SOURCES[s["source"]](a))
            vals["changelog"] = fill(s.get("changelog", ""), vals, esc=False)
            f = a.m or os.path.join(here, s["message"])
            msg = fill(open(f, encoding="utf-8").read(), vals)
            rows = parse_buttons(s.get("buttons", ""), vals)
            banner = os.path.join(here, s["banner"]) if s.get("banner") else None
        if a.e:
            with tempfile.NamedTemporaryFile("w+", suffix=".html", encoding="utf-8") as t:
                t.write(msg); t.flush()
                subprocess.run([*shlex.split(os.environ.get("EDITOR", "vi")), t.name], check=True)
                msg = open(t.name, encoding="utf-8").read()
        msg = "\n".join(l.rstrip() for l in msg.strip().splitlines()) or die("empty message")
        n = visible_len(msg)
        if n > 4096:
            die(f"the message has {n} characters, Telegram allows 4096")
        if banner and not os.path.exists(banner):
            print(f"note: {banner} is missing, posting without an image", file=sys.stderr)
            banner = None
        note = ""
        if banner and n > 1024:
            banner, note = None, f"  !! left out: {n} characters, Telegram allows 1024 under an image"
        names = {v: k for k, v in COLOURS.items()}
        print(f"================ {cfg['rom']['name']} post ================\n{msg}\n{'-' * 50}")
        print(f"image:   {os.path.relpath(banner, HERE) if banner else 'none'}{note}")
        for row in rows:
            for b in row:
                print(f"button:  [{b['text']}] {names.get(b.get('style'), 'no colour')} -> {b['url']}  ({link_state(b['url'])})")
        if release and sum(map(len, rows)) == 1:
            print("pinned:  one button, so Telegram shows it in the pinned bar")
        if a.dry_run:
            return print("--dry-run: nothing sent")
        if a.test:
            return send({"id": os.environ["TG_OWNER_ID"], "title": "your private chat"}, msg, rows, banner, release and not a.no_pin)

    # where to post it
    try:
        me = tg("getMe")["id"]
    except TgError as e:
        die(f"bot token: {e}")
    chats = [chat_info(os.environ["TG_CHAT_ID"], me, main=True)]
    chats += [c for c in (chat_info(i, me) for i in bot_groups()) if c["id"] != chats[0]["id"]]
    if not cfg:
        return show_chats(chats)
    if a.to:
        picked, missing = find_chats(a.to, chats, me)
        if missing:
            die(f"no group fits: {', '.join(missing)} (./tg_post.sh groups lists them)")
    else:
        own, missing = find_chats(cfg["rom"].get("chats", ""), chats, me)
        if missing:
            print(f"note: the bot's list has no group for: {', '.join(missing)}")
        if a.y:
            picked = own[:1]
        else:
            print(f"Groups for {cfg['rom']['name']}:")
            show_chats(own)
            ans = input("Post where? Numbers like 1,2, 'all', 'more' for every group, Enter to stop: ").strip().lower()
            if ans == "more":
                own = chats
                show_chats(own)
                ans = input("Post where? Numbers like 1,2, Enter to stop: ").strip().lower()
            if not ans:
                return print("stopped, nothing sent")
            nums = range(1, len(own) + 1) if ans == "all" else [int(x) if x.isdigit() else 0 for x in re.split(r"[ ,]+", ans)]
            if not all(1 <= x <= len(own) for x in nums):
                die("not a number from the list, nothing sent")
            picked = [own[x - 1] for x in dict.fromkeys(nums)]
    bad = [c for c in picked if not c["post"]]
    if bad:
        die("cannot post in " + ", ".join(f"{c['title']} ({c['why']})" for c in bad))
    if not picked:
        die("no group to post in; use --to")
    if not a.y and input(f"Send to {', '.join(c['title'] for c in picked)}? [y/N] ").strip().lower() != "y":
        return print("stopped, nothing sent")
    failed = 0
    for c in picked:
        try:
            send(c, msg, rows, banner, release and not a.no_pin)
        except TgError as e:
            failed = 1
            print(f"NOT sent to {c['title']}: {e}", file=sys.stderr)
    sys.exit(failed)


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        sys.exit("\nstopped, nothing more sent")
    except TgError as e:
        die(f"Telegram: {e}")
