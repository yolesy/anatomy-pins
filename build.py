#!/usr/bin/env python3
"""Build the anatomy quiz site data from an Anki Image-Occlusion .apkg.

usage: python3 build.py deck.apkg out_dir
needs: pip install zstandard pillow
"""
import sys, os, re, json, io, base64, zipfile, sqlite3, tempfile, collections, html
import zstandard
from PIL import Image

MAX_W = 1600
QUALITY = 66
PACK_LIMIT = 12_000_000  # bytes per image pack

apkg, out = sys.argv[1], sys.argv[2]
os.makedirs(os.path.join(out, 'packs'), exist_ok=True)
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

# ---- deck tree ----
deck_cards = collections.defaultdict(list)
for i, (did, c) in enumerate(cards):
    deck_cards[did].append(i)
deck_out = []
for did, path in sorted(decks.items(), key=lambda kv: [p.lower() for p in kv[1]]):
    deck_out.append({'id': did, 'path': path, 'cards': deck_cards.get(did, [])})

# ---- images -> webp packs ----
packs, cur, cur_size = [], [], 0
img_loc = {}
def flush():
    global cur, cur_size
    if not cur: return
    n = len(packs)
    arr = []
    for k, (gi, b) in enumerate(cur):
        arr.append(base64.b64encode(b).decode()); img_loc[gi] = [n, k]
    with open(os.path.join(out, 'packs', 'p%03d.json' % n), 'w') as fh:
        json.dump(arr, fh, separators=(',', ':'))
    packs.append('packs/p%03d.json' % n)
    cur, cur_size = [], 0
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
    if cur_size + len(b) > PACK_LIMIT: flush()
    cur.append((gi, b)); cur_size += len(b)
    if k % 200 == 0: print('images', k, '/', len(order), flush=True)
flush()

data = {
    'decks': deck_out,
    'groups': [{'w': G['w'], 'h': G['h'], 's': G['shapes'], 'i': img_loc[gi]} for gi, G in enumerate(group_list)],
    'cards': [c for _, c in cards],
    'packs': packs,
}
roots = sorted({p[0] for p in decks.values() if p[0] != 'Default'})
data['title'] = roots[0] if roots else 'Anki'
with open(os.path.join(out, 'data.json'), 'w', encoding='utf8') as fh:
    json.dump(data, fh, ensure_ascii=False, separators=(',', ':'))
print('cards', len(cards), 'groups', len(group_list), 'packs', len(packs))
