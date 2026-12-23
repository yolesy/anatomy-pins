#!/usr/bin/env python3
"""Build the anatomy quiz site data from an Anki Image-Occlusion .apkg.

usage: python3 build.py deck.apkg out_dir
needs: pip install zstandard pillow
writes: out_dir/data.json and out_dir/img/*.webp
optional: kinds.json next to build.py marks each image as
          C cadaver/specimen photo, D drawing, B bone, R radiology, L living person
optional: moves.json next to build.py moves every card of an image to another deck:
          {"<image id>": ["deck", "subdeck"]}  (path below the top deck)
optional: fixes.json next to build.py corrects answers:
          {"old answer": "new answer"} for every card, or
          {"<image id>|old answer": "new answer"} for one image (image id = img/<id>.webp)
"""
import sys, os, re, json, io, zipfile, sqlite3, tempfile, collections, html, hashlib, glob
import zstandard
from PIL import Image

MAX_W = 1600
QUALITY = 66

apkg, out = sys.argv[1], sys.argv[2]
IMG = os.path.join(out, 'img')
os.makedirs(IMG, exist_ok=True)
for f in glob.glob(os.path.join(IMG, '*.webp')): os.remove(f)  # drop images from older builds
zf = zipfile.ZipFile(apkg)
dctx = zstandard.ZstdDecompressor()

def unz(b):
    return dctx.stream_reader(io.BytesIO(b)).read() if b[:4] == b'\x28\xb5\x2f\xfd' else b

# ---- collection ----
names = zf.namelist()
tmp = tempfile.mkdtemp()
dbp = os.path.join(tmp, 'col.db')
src = 'collection.anki21b' if 'collection.anki21b' in names else ('collection.anki21' if 'collection.anki21' in names else 'collection.anki2')
open(dbp, 'wb').write(unz(zf.read(src)))
db = sqlite3.connect(dbp)

# ---- media map (protobuf in new format, JSON in old) ----
def varint(b, i):
    r = s = 0
    while True:
        x = b[i]; i += 1; r |= (x & 0x7f) << s; s += 7
        if x < 0x80: return r, i
def pb_fields(b):
    i = 0; out_ = []
    while i < len(b):
        k, i = varint(b, i); f, t = k >> 3, k & 7
        if t == 0: v, i = varint(b, i)
        elif t == 2:
            l, i = varint(b, i); v = b[i:i+l]; i += l
        elif t == 5: v = b[i:i+4]; i += 4
        elif t == 1: v = b[i:i+8]; i += 8
        else: raise ValueError(t)
        out_.append((f, v))
    return out_
mraw = unz(zf.read('media'))
try:
    media = {k: v for k, v in json.loads(mraw).items()}
except Exception:
    media = {}
    for idx, (f, v) in enumerate(pb_fields(mraw)):
        media[str(idx)] = [x for ff, x in pb_fields(v) if ff == 1][0].decode()
name2key = {v: k for k, v in media.items()}
def media_bytes(name):
    return unz(zf.read(name2key[name]))

# ---- decks ----
decks = {}
try:
    for did, name in db.execute('select id,name from decks'):
        decks[did] = name.split('\x1f')
except sqlite3.OperationalError:
    for did, d in json.loads(db.execute('select decks from col').fetchone()[0]).items():
        decks[int(did)] = d['name'].split('::')

# ---- notes / cards ----
src_re = re.compile(r'src="([^"]+)"')
el_re = re.compile(r'<(rect|ellipse|polygon|path|text)\b(.*?)(?:/>|>(.*?)</\1>)', re.S)
svg_cache = {}
def parse_svg(name):
    if name in svg_cache: return svg_cache[name]
    s = media_bytes(name).decode('utf8', 'replace')
    m = re.search(r'<svg[^>]*\bwidth="([\d.]+)"[^>]*\bheight="([\d.]+)"', s)
    W, H = (float(m.group(1)), float(m.group(2))) if m else (0, 0)
    shapes = []
    for tag, attrs, inner in el_re.findall(s):
        a = dict(re.findall(r'([\w:-]+)="([^"]*)"', attrs))
        sid = a.get('id', '')
        target = 'qshape' in a.get('class', '')
        if tag == 'rect' and 'transform' not in a:
            g = [round(float(a.get(k, 0)), 1) for k in ('x', 'y', 'width', 'height')]
        else:
            keep = {k: v for k, v in a.items() if k not in ('fill', 'stroke', 'class', 'id') and v != 'null'}
            g = '<%s %s%s' % (tag, ' '.join('%s="%s"' % kv for kv in keep.items()),
                              ('>%s</%s>' % (inner, tag)) if inner else '/>')
        shapes.append((sid, g, target))
    svg_cache[name] = (W, H, shapes)
    return svg_cache[name]

def clean(x):
    x = re.sub(r'<br\s*/?>', ' / ', x)
    x = re.sub(r'<[^>]+>', '', x)
    x = html.unescape(x).replace('\xa0', ' ')
    return re.sub(r'\s+', ' ', x).strip(' /')

FIXES = {}
fp = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fixes.json')
if os.path.exists(fp): FIXES = json.load(open(fp, encoding='utf8'))
fixed = 0

rows = db.execute('select n.id, n.flds, c.did from notes n join cards c on c.nid=n.id order by c.did, n.id').fetchall()
groups = {}      # image -> group index
group_list = []  # {img, w, h, shapes:[geom], ids:{sid:idx}}
cards = []
for nid, flds, did in rows:
    F = flds.split('\x1f')
    img = src_re.findall(F[2]); q = src_re.findall(F[4])
    if not img or not q: continue
    img = img[0]; q = q[0]
    if img not in groups:
        groups[img] = len(group_list)
        group_list.append({'img': img, 'w': 0, 'h': 0, 'shapes': [], 'ids': {}})
    G = group_list[groups[img]]
    W, H, shapes = parse_svg(q)
    G['w'], G['h'] = W or G['w'], H or G['h']
    qi, ti = [], []
    for sid, g, target in shapes:
        key = sid or json.dumps(g)
        if key not in G['ids']:
            G['ids'][key] = len(G['shapes']); G['shapes'].append(g)
        qi.append(G['ids'][key])
        if target: ti.append(G['ids'][key])
    c = {'g': groups[img], 'a': clean(F[3]), 'q': qi, 't': ti}
    if clean(F[1]): c['h'] = clean(F[1])
    if clean(F[5]): c['f'] = clean(F[5])
    if not c['a'] and c.get('f') and not re.search(r'items/answers|[\u0590-\u05ff]', c['f']):
        c['a'] = c.pop('f')  # answer was typed into the Footer field
    cards.append((did, c))

# ---- image kinds (for the "cadavers only" filter) ----
def dhash(b):
    im = Image.open(io.BytesIO(b)).convert('L').resize((17, 16), Image.BILINEAR); p = im.tobytes()
    return int(''.join('1' if p[r*17+c] > p[r*17+c+1] else '0' for r in range(16) for c in range(16)), 2)
KINDS = {}
kp = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'kinds.json')
if os.path.exists(kp):
    KINDS = {h: (k, int(d, 16)) for h, (k, d) in json.load(open(kp)).items()}
def known_id(h, b):
    # the id this image had when kinds.json was made; if it was re-encoded slightly differently, match by look
    if h in KINDS or not KINDS: return h
    x = dhash(b)
    best = min(KINDS.items(), key=lambda kv: bin(kv[1][1] ^ x).count('1'))
    return best[0] if bin(best[1][1] ^ x).count('1') <= 12 else h
kind_loc, id_loc = {}, {}

# ---- images -> one webp file each, named by content hash (safe to cache) ----
img_loc = {}
order = []
seen = set()
for did, c in cards:
    if c['g'] not in seen: seen.add(c['g']); order.append(c['g'])
for k, gi in enumerate(order):
    G = group_list[gi]
    im = Image.open(io.BytesIO(media_bytes(G['img'])))
    im = im.convert('RGB')
    if not G['w']: G['w'], G['h'] = im.size
    if im.width > MAX_W:
        im = im.resize((MAX_W, round(im.height * MAX_W / im.width)), Image.LANCZOS)
    o = io.BytesIO(); im.save(o, 'WEBP', quality=QUALITY, method=5)
    b = o.getvalue()
    h = hashlib.sha1(b).hexdigest()[:12]
    name = 'img/%s.webp' % h
    id_loc[gi] = known_id(h, b)
    kind_loc[gi] = KINDS[id_loc[gi]][0] if id_loc[gi] in KINDS else None
    with open(os.path.join(out, name), 'wb') as fh: fh.write(b)
    img_loc[gi] = name
    if k % 200 == 0: print('images', k, '/', len(order), flush=True)

for did, c in cards:  # answer corrections (image-specific first, then global)
    k = id_loc[c['g']] + '|' + c['a']
    if k in FIXES: c['a'] = FIXES[k]; fixed += 1
    elif c['a'] in FIXES: c['a'] = FIXES[c['a']]; fixed += 1

# ---- moves: every card of an image goes to another deck ----
MOVES = {}
mp = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'moves.json')
if os.path.exists(mp): MOVES = json.load(open(mp, encoding='utf8'))
root = sorted({p[0] for p in decks.values() if p[0] != 'Default'})
by_path = {tuple(p[1:]): did for did, p in decks.items() if root and p[0] == root[0]}
moved, bad = 0, set()
for k, (did, c) in enumerate(cards):
    h = id_loc[c['g']]
    if h in MOVES:
        t = by_path.get(tuple(MOVES[h]))
        if t is None: bad.add(' > '.join(MOVES[h])); continue
        cards[k] = (t, c); moved += 1
if MOVES: print('cards moved:', moved, ('| deck not found: ' + ', '.join(bad)) if bad else '')

# ---- deck tree ----
deck_cards = collections.defaultdict(list)
for i, (did, c) in enumerate(cards):
    deck_cards[did].append(i)
deck_out = []
for did, path in sorted(decks.items(), key=lambda kv: [p.lower() for p in kv[1]]):
    deck_out.append({'id': did, 'path': path, 'cards': deck_cards.get(did, [])})


data = {
    'decks': deck_out,
    'groups': [{'w': G['w'], 'h': G['h'], 's': G['shapes'], 'u': img_loc[gi], **({'k': kind_loc[gi]} if kind_loc.get(gi) else {})} for gi, G in enumerate(group_list)],
    'cards': [c for _, c in cards],
}
roots = sorted({p[0] for p in decks.values() if p[0] != 'Default'})
data['title'] = roots[0] if roots else 'Anki'
with open(os.path.join(out, 'data.json'), 'w', encoding='utf8') as fh:
    json.dump(data, fh, ensure_ascii=False, separators=(',', ':'))
print('cards', len(cards), 'groups', len(group_list), 'images', len(set(img_loc.values())))
if FIXES: print('answers corrected:', fixed)
if KINDS:
    miss = sum(1 for gi in img_loc if not kind_loc.get(gi))
    print('image kinds:', dict(collections.Counter(v for v in kind_loc.values() if v)), '| unlabelled:', miss)
