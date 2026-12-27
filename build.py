#!/usr/bin/env python3
"""Build the anatomy quiz site data from one or more Anki .apkg files
(image occlusion, "image + typing", or basic cards with a picture on the front and the answer on the back).

usage: python3 build.py deck.apkg [other.apkg[=Top deck name] ...] out_dir
       keep the first deck first: saved progress is tied to card order
       "other.apkg=Technion Cards" renames that export's top-level deck
       "other.apkg=Top deck::Stomach::New name" puts it inside another export's deck
needs: pip install zstandard pillow
writes: out_dir/data.json and out_dir/img/*.webp
optional: kinds.json next to build.py marks each image as
          C cadaver/specimen photo, D drawing, B bone, R radiology, L living person
optional: moves.json next to build.py moves cards to another deck (path below the top deck):
          {"<image id>": ["deck", "subdeck"]}               every card of an image, or
          {"<image id>|answer": ["deck", "subdeck"]}        just that one card
optional: fixes.json next to build.py corrects answers:
          {"old answer": "new answer"} for every card, or
          {"<image id>|old answer": "new answer"} for one image (image id = img/<id>.webp), or
          {"<image id>|old answer#2": "new answer"} for only the 2nd card with that answer on the image;
          null instead of a new answer removes the card from the quiz
optional: arrows.json next to build.py draws arrows on the pictures of basic cards:
          {"<image id>|old answer": [[tip x, tip y, tail x, tail y], ...]}, as shares of the width and height
"""
import sys, os, re, json, io, zipfile, sqlite3, tempfile, collections, html, hashlib, glob
import zstandard
from PIL import Image, ImageDraw

MAX_W = 1600
QUALITY = 66

*inputs, out = sys.argv[1:]
if not inputs: sys.exit(__doc__)
IMG = os.path.join(out, 'img')
os.makedirs(IMG, exist_ok=True)
for f in glob.glob(os.path.join(IMG, '*.webp')): os.remove(f)  # drop images from older builds
dctx = zstandard.ZstdDecompressor()

def unz(b):
    return dctx.stream_reader(io.BytesIO(b)).read() if b[:4] == b'\x28\xb5\x2f\xfd' else b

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
# ---- notes / cards ----
src_re = re.compile(r'src="([^"]+)"')
el_re = re.compile(r'<(rect|ellipse|polygon|path|text)\b(.*?)(?:/>|>(.*?)</\1>)', re.S)
RED = ('#ff7e7e',)  # target colour in "image + typing" cards
def parse_svg(svg):
    s = svg.decode('utf8', 'replace') if isinstance(svg, bytes) else svg
    m = re.search(r'<svg[^>]*\bwidth="([\d.]+)"[^>]*\bheight="([\d.]+)"', s)
    v = re.search(r'<svg[^>]*\bviewBox="[\d.]+ [\d.]+ ([\d.]+) ([\d.]+)"', s)
    W, H = (float(m.group(1)), float(m.group(2))) if m else ((float(v.group(1)), float(v.group(2))) if v else (0, 0))
    shapes = []
    for tag, attrs, inner in el_re.findall(s):
        a = dict(re.findall(r'([\w:-]+)="([^"]*)"', attrs))
        sid = a.get('id', '')
        target = 'qshape' in a.get('class', '') or a.get('fill', '').lower() in RED
        if tag == 'rect' and 'transform' not in a:
            g = [round(float(a.get(k, 0)), 1) for k in ('x', 'y', 'width', 'height')]
        else:
            keep = {k: v for k, v in a.items() if k not in ('fill', 'stroke', 'class', 'id') and v != 'null'}
            g = '<%s %s%s' % (tag, ' '.join('%s="%s"' % kv for kv in keep.items()),
                              ('>%s</%s>' % (inner, tag)) if inner else '/>')
        shapes.append((sid, g, target))
    return (W, H, shapes)

def clean(x):
    x = re.sub(r'<br\s*/?>', ' / ', x)
    x = re.sub(r'<[^>]+>', '', x)
    x = html.unescape(x).replace('\xa0', ' ')
    return re.sub(r'\s+', ' ', x).strip(' /')

FIXES = {}
fp = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fixes.json')
if os.path.exists(fp): FIXES = json.load(open(fp, encoding='utf8'))
fixed = 0

decks = {}       # deck id -> path; ids from the 2nd export on are "<n>:<id>" so they never clash
deck_root = {}   # deck id -> index of its export
groups = {}      # (export, image) -> group index
group_list = []  # {img, src, w, h, shapes:[geom], ids:{sid:idx}}
cards = []
readers = []
for n, arg in enumerate(inputs):
    apkg, _, rename = arg.partition('=')
    zf = zipfile.ZipFile(apkg)
    names = zf.namelist()
    dbp = os.path.join(tempfile.mkdtemp(), 'col.db')
    src = 'collection.anki21b' if 'collection.anki21b' in names else ('collection.anki21' if 'collection.anki21' in names else 'collection.anki2')
    open(dbp, 'wb').write(unz(zf.read(src)))
    db = sqlite3.connect(dbp)
    mraw = unz(zf.read('media'))
    try:
        media = {k: v for k, v in json.loads(mraw).items()}
    except Exception:
        media = {}
        for idx, (f, v) in enumerate(pb_fields(mraw)):
            media[str(idx)] = [x for ff, x in pb_fields(v) if ff == 1][0].decode()
    name2key = {v: k for k, v in media.items()}
    readers.append(lambda name, zf=zf, name2key=name2key: unz(zf.read(name2key[name])))
    try:
        dl = [(did, name.split('\x1f')) for did, name in db.execute('select id,name from decks')]
    except sqlite3.OperationalError:
        dl = [(int(did), d['name'].split('::')) for did, d in json.loads(db.execute('select decks from col').fetchone()[0]).items()]
    did_map = {}
    for did, path in dl:
        if path[0] == 'Default' and len(path) == 1 and n: continue
        if rename and path[0] != 'Default': path = rename.split('::') + path[1:]
        key = did if n == 0 else '%d:%d' % (n, did)
        did_map[did] = key; decks[key] = path; deck_root[key] = n
    svg_cache = {}
    rows = db.execute('select n.id, n.flds, c.did from notes n join cards c on c.nid=n.id order by c.did, n.id').fetchall()
    for nid, flds, did in rows:
        F = flds.split('\x1f')
        if did not in did_map: continue
        if len(F) == 2 and src_re.search(F[0]):   # basic card: picture (arrow or numbers drawn on it) + typed answer
            img = tuple(src_re.findall(F[0]))
            ans, _, note = clean(F[1]).partition(' - ')
            if not re.search(r'[\u0590-\u05ff]', note): ans, note = clean(F[1]), ''   # split off only a Hebrew explanation
            gk = (n, img, ans)   # one picture per card, since each card has its own arrow
            if gk not in groups:
                groups[gk] = len(group_list)
                group_list.append({'img': img, 'src': n, 'w': 0, 'h': 0, 'shapes': [], 'ids': {}})
            c = {'g': groups[gk], 'a': ans, 'q': [], 't': []}
            hint = clean(src_re.sub('', F[0]))
            if hint: c['h'] = 'מספר %s בתמונה' % hint if hint.isdigit() else hint
            if note: c['e'] = note
            cards.append((did_map[did], c))
            continue
        if len(F) < 6: continue
        typed = len(F) >= 11 and '<svg' in F[9] and src_re.search(F[1])   # "image + typing" card type
        if typed:
            img = src_re.findall(F[1]); q = None
        else:
            img = src_re.findall(F[2]); q = src_re.findall(F[4])
            if not q: continue
            q = q[0]
        if not img: continue
        img = img[0]
        if (n, img) not in groups:
            groups[(n, img)] = len(group_list)
            group_list.append({'img': img, 'src': n, 'w': 0, 'h': 0, 'shapes': [], 'ids': {}})
        G = group_list[groups[(n, img)]]
        if typed: W, H, shapes = parse_svg(F[9])
        else:
            if q not in svg_cache: svg_cache[q] = parse_svg(readers[n](q))
            W, H, shapes = svg_cache[q]
        G['w'], G['h'] = W or G['w'], H or G['h']
        qi, ti = [], []
        for sid, g, target in shapes:
            key = sid or json.dumps(g)
            if key not in G['ids']:
                G['ids'][key] = len(G['shapes']); G['shapes'].append(g)
            qi.append(G['ids'][key])
            if target: ti.append(G['ids'][key])
        c = {'g': groups[(n, img)], 'a': clean(F[3]), 'q': qi, 't': ti}
        if typed:
            alt = [clean(x) for x in F[4].split('|')] + [clean(F[8])]
            alt = [x for x in dict.fromkeys(alt) if x and x != c['a']]
            if alt: c['x'] = alt                                   # other accepted answers
            hint = ' · '.join(x for x in ['עמ׳ ' + clean(F[12]) if clean(F[12]) else '', clean(F[6])] if x)
            if hint: c['h'] = hint                                 # shown while answering
            if clean(F[7]): c['e'] = clean(F[7])                   # explanation, shown after checking
        else:
            if clean(F[1]): c['h'] = clean(F[1])
            if clean(F[5]): c['f'] = clean(F[5])
            if not c['a'] and c.get('f') and not re.search(r'items/answers|[\u0590-\u05ff]', c['f']):
                c['a'] = c.pop('f')  # answer was typed into the Footer field
        cards.append((did_map[did], c))
    print(apkg, '->', ', '.join(sorted({p[0] for k, p in decks.items() if deck_root[k] == n and p[0] != 'Default'})), flush=True)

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
ARROWS = {}
ap = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'arrows.json')
if os.path.exists(ap): ARROWS = json.load(open(ap, encoding='utf8'))
arrows = 0
first_answer = {c['g']: c['a'] for _, c in cards}   # basic cards: one answer per picture
def draw_arrow(im, spec, color='#4d94ff', edge='#ffffff'):
    if im.width < 900: im = im.resize((im.width * 2, im.height * 2), Image.LANCZOS)   # small scans: keeps the arrow sharp
    S = 4   # drawn 4 times larger on a mask, then scaled down, for smooth edges
    W, H = im.size
    x, y, u, v = spec[0] * W, spec[1] * H, spec[2] * W, spec[3] * H
    d = ((u - x) ** 2 + (v - y) ** 2) ** .5
    dx, dy = (u - x) / d, (v - y) / d
    t = max(3, ((W * W + H * H) ** .5) * .006)   # line thickness
    head, half, rim = t * 4, t * 1.9, t * .45
    for col, g in ((edge, rim), (color, 0)):
        m = Image.new('L', (W * S, H * S), 0)
        D = ImageDraw.Draw(m)
        p = lambda along, side: ((x + dx * along - dy * side) * S, (y + dy * along + dx * side) * S)
        D.polygon([p(head * .8, t / 2 + g), p(d + g, t / 2 + g), p(d + g, -t / 2 - g), p(head * .8, -t / 2 - g)], fill=255)
        D.polygon([p(-g * 1.5, 0), p(head + g, half + g * 1.6), p(head + g, -half - g * 1.6)], fill=255)
        im.paste(col, (0, 0), m.resize((W, H), Image.LANCZOS))
    return im

for k, gi in enumerate(order):
    G = group_list[gi]
    basic = isinstance(G['img'], tuple)
    ims = [Image.open(io.BytesIO(readers[G['src']](x))).convert('RGB') for x in (G['img'] if basic else [G['img']])]
    im = ims[0]
    if len(ims) > 1:   # several pictures on one card: stack them
        im = Image.new('RGB', (max(x.width for x in ims), sum(x.height for x in ims) + 12 * (len(ims) - 1)), 'white')
        y = 0
        for x in ims: im.paste(x, ((im.width - x.width) // 2, y)); y += x.height + 12
    if not G['w']: G['w'], G['h'] = im.size
    if basic:
        for spec in ARROWS.get(os.path.splitext(G['img'][0])[0] + '|' + first_answer.get(gi, ''), []): im = draw_arrow(im, spec); arrows += 1
    if im.width > MAX_W:
        im = im.resize((MAX_W, round(im.height * MAX_W / im.width)), Image.LANCZOS)
    o = io.BytesIO(); im.save(o, 'WEBP', quality=QUALITY, method=5)
    b = o.getvalue()
    h = hashlib.sha1(b).hexdigest()[:12]
    name = 'img/%s.webp' % h
    if basic: id_loc[gi], kind_loc[gi] = os.path.splitext(G['img'][0])[0], 'C'   # id = picture's name in Anki; these decks hold no drawings
    else:
        id_loc[gi] = known_id(h, b)
        kind_loc[gi] = KINDS[id_loc[gi]][0] if id_loc[gi] in KINDS else None
    with open(os.path.join(out, name), 'wb') as fh: fh.write(b)
    img_loc[gi] = name
    if k % 200 == 0: print('images', k, '/', len(order), flush=True)

SIDE = re.compile(r'\b(left|right|l|r)\b', re.I)
nth = collections.Counter()
before = {}  # card -> answer before its correction, so moves.json entries still match
removed = set()  # these stay in the card list, in no deck, so the other cards keep their numbers and saved progress
for i, (did, c) in enumerate(cards):  # answer corrections (one card first, then one image, then global)
    old, k = c['a'], id_loc[c['g']] + '|' + c['a']
    before[i] = old
    nth[c['g'], old] += 1
    kn = '%s#%d' % (k, nth[c['g'], old])
    if FIXES.get(kn, FIXES.get(k, '')) is None: removed.add(i); continue
    if kn in FIXES: c['a'] = FIXES[kn]; fixed += 1
    elif k in FIXES: c['a'] = FIXES[k]; fixed += 1
    elif old in FIXES: c['a'] = FIXES[old]; fixed += 1
    side = re.match(r'(left|right)\b', c['a'], re.I)
    if side and not SIDE.search(old) and c.get('x'):   # the correction added a side: the other accepted answers need it too
        c['x'] = [x if SIDE.search(x) else side.group(1) + ' ' + x[0].lower() + x[1:] for x in c['x']]
        c['x'] = list(dict.fromkeys(c['x']))

# ---- moves: every card of an image goes to another deck ----
MOVES = {}
mp = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'moves.json')
if os.path.exists(mp): MOVES = json.load(open(mp, encoding='utf8'))
by_path = {(deck_root[did], tuple(p[1:])): did for did, p in decks.items() if p[0] != 'Default'}  # path below each export's top deck
moved, bad = 0, set()
for k, (did, c) in enumerate(cards):
    h = id_loc[c['g']]
    m = MOVES.get(h + '|' + c['a']) or MOVES.get(h + '|' + before[k]) or MOVES.get(h)   # one card first, then the whole image
    if m:
        t = by_path.get((deck_root[did], tuple(m)))
        if t is None: bad.add(' > '.join(m)); continue
        cards[k] = (t, c); moved += 1
bad = {b for b in bad if not any(' > '.join(k[1]) == b for k in by_path)}  # warn only if no export has that deck
if MOVES: print('cards moved:', moved, ('| deck not found: ' + ', '.join(bad)) if bad else '')

# ---- deck tree ----
deck_cards = collections.defaultdict(list)
for i, (did, c) in enumerate(cards):
    if i not in removed: deck_cards[did].append(i)
deck_out = []
for did, path in sorted(decks.items(), key=lambda kv: [p.lower() for p in kv[1]]):
    deck_out.append({'id': did, 'path': path, 'cards': deck_cards.get(did, [])})


data = {
    'decks': deck_out,
    'groups': [{'w': G['w'], 'h': G['h'], 's': G['shapes'], 'u': img_loc[gi], **({'k': kind_loc[gi]} if kind_loc.get(gi) else {})} for gi, G in enumerate(group_list)],
    'cards': [c for _, c in cards],
}
roots = sorted({p[0] for p in decks.values() if p[0] != 'Default'})
data['title'] = roots[0] if len(roots) == 1 else ('Anatomy Pins' if roots else 'Anki')
with open(os.path.join(out, 'data.json'), 'w', encoding='utf8') as fh:
    json.dump(data, fh, ensure_ascii=False, separators=(',', ':'))
print('cards', len(cards), 'groups', len(group_list), 'images', len(set(img_loc.values())))
if FIXES: print('answers corrected:', fixed)
if ARROWS: print('arrows drawn:', arrows)
if removed: print('cards removed:', len(removed))
if KINDS:
    miss = sum(1 for gi in img_loc if not kind_loc.get(gi))
    print('image kinds:', dict(collections.Counter(v for v in kind_loc.values() if v)), '| unlabelled:', miss)
