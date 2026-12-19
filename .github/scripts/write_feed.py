#!/usr/bin/env python3
"""Writes one feed file from a release's own assets, and refuses to write a bad one.

Environment:
  GH_TOKEN  token with contents:read on this repo (the workflow's GITHUB_TOKEN)
  TAG       release tag, e.g. build-2380
  FEED      latest.json or latest-beta.json
  GITHUB_REPOSITORY  owner/repo (set by Actions)

The gate runs before anything is committed, so a feed that fails never reaches main.
  1. versionCode is the code inside the APK's own manifest - the number Android compares -
     read from the downloaded bytes, never from a build number or a claim in the release text
  2. every field the app reads is present: versionCode, versionName, apkUrl, sha256, size
  3. versionCode is greater than the one the feed serves now: backwards fails, the same build
     is a no-op, and a feed already pointing at this build is not downloaded again
  4. sha256 and size come from hashing the downloaded bytes, checked against GitHub's digest
  5. patch fields are written only when the patch starts at the build the feed serves now, and
     patchFrom is that build's versionCode - the phone applies a patch only to the exact code
     it is running (lib/net/updater.dart, patchFor)
"""
import hashlib
import json
import os
import re
import struct
import sys
import urllib.request
import zipfile

TOKEN = os.environ['GH_TOKEN']
REPO = os.environ['GITHUB_REPOSITORY']
TAG = os.environ['TAG'].strip()
FEED = os.environ['FEED'].strip()
BRANCH = 'main'
# Set on the beta feed when a STABLE release also updates it: the beta feed may already be ahead of
# this release, and being ahead is the one case that is not a regression.
AHEAD_OK = os.environ.get('FEED_AHEAD_OK') == '1'

ARABIC = re.compile(r'[\u0600-\u06FF]')
BUILD_IN_URL = re.compile(r'/build-(\d+)/')


# ---------------------------------------------------------------- the APK's own manifest
def _pool(buf, off):
    count, _, flags, sstart, _ = struct.unpack_from('<IIIII', buf, off + 8)
    hsz = struct.unpack_from('<H', buf, off + 2)[0]
    utf8 = bool(flags & 0x100)
    out = []
    for i in range(count):
        p = off + sstart + struct.unpack_from('<I', buf, off + hsz + 4 * i)[0]
        if utf8:
            n = buf[p]; p += 1
            if n & 0x80:
                n = ((n & 0x7f) << 8) | buf[p]; p += 1
            p += 1  # byte length of the same string, unused
            if buf[p - 1] & 0x80:
                p += 1
            out.append(buf[p:p + n].decode('utf-8', 'replace'))
        else:
            n = struct.unpack_from('<H', buf, p)[0]; p += 2
            if n & 0x8000:
                n = ((n & 0x7fff) << 16) | struct.unpack_from('<H', buf, p)[0]; p += 2
            out.append(buf[p:p + 2 * n].decode('utf-16-le', 'replace'))
    return out


def manifest_attrs(apk_path):
    """The attributes of <manifest> in a compiled AndroidManifest.xml: no aapt, no SDK."""
    with zipfile.ZipFile(apk_path) as z:
        buf = z.read('AndroidManifest.xml')
    _, hsz, size = struct.unpack_from('<HHI', buf, 0)
    off, strings, resmap = hsz, [], []
    while off < size:
        t, h, s = struct.unpack_from('<HHI', buf, off)
        if t == 1:
            strings = _pool(buf, off)
        elif t == 0x180:
            resmap = list(struct.unpack_from('<%dI' % ((s - h) // 4), buf, off + h))
        elif t == 0x102:
            name_i = struct.unpack_from('<I', buf, off + h + 4)[0]
            if name_i < len(strings) and strings[name_i] == 'manifest':
                astart, asize, acount = struct.unpack_from('<HHH', buf, off + h + 8)
                out = {}
                for i in range(acount):
                    p = off + h + astart + i * asize
                    _, aname, _, _, _, dtype, data = struct.unpack_from('<IIIHBBI', buf, p)
                    val = strings[data] if dtype == 3 and data < len(strings) else data
                    key = strings[aname] if aname < len(strings) else ''
                    out[key] = val
                return out
        off += s
    return {}


# ---------------------------------------------------------------- github
def api(path):
    req = urllib.request.Request(
        'https://api.github.com/repos/%s/%s' % (REPO, path),
        headers={'Authorization': 'Bearer ' + TOKEN, 'Accept': 'application/vnd.github+json'})
    return json.load(urllib.request.urlopen(req))


def download_sha(url, name):
    path = '/tmp/' + name
    urllib.request.urlretrieve(url, path)
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for b in iter(lambda: f.read(1 << 20), b''):
            h.update(b)
    return h.hexdigest(), os.path.getsize(path), path


def current_feed():
    """The feed on main right now as a dict, or {} when there is none."""
    url = 'https://raw.githubusercontent.com/%s/%s/%s' % (REPO, BRANCH, FEED)
    try:
        with urllib.request.urlopen(url + '?cb=%d' % os.getpid()) as r:
            d = json.load(r)
            return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def fail(msg):
    print('FEED GATE FAILED: ' + msg, file=sys.stderr)
    sys.exit(1)


# ---------------------------------------------------------------- the release
rel = api('releases/tags/' + TAG)
apks = [a for a in rel['assets']
        if a['name'].startswith('habeda-') and a['name'].endswith('-signed.apk')]
if not apks:
    fail('no signed apk on %s' % TAG)
apk = apks[0]
build = int(apk['name'].split('-')[1])

old_feed = current_feed()
old = int(old_feed.get('versionCode') or 0)
served_build = BUILD_IN_URL.search(old_feed.get('apkUrl') or '')
if served_build and int(served_build.group(1)) == build:
    print('%s already serves %s (build %d, code %d); nothing to write'
          % (FEED, old_feed.get('versionName', ''), build, old))
    sys.exit(0)

apk_sha, apk_size, apk_path = download_sha(apk['browser_download_url'], apk['name'])
if apk.get('digest') and apk['digest'] != 'sha256:' + apk_sha:
    fail('GitHub says the uploaded bytes hash to %s, hashing them gives %s'
         % (apk['digest'], apk_sha))

attrs = manifest_attrs(apk_path)
try:
    code = int(attrs['versionCode'])
    vname = str(attrs['versionName'])
except (KeyError, TypeError, ValueError):
    fail('could not read versionCode/versionName out of the apk manifest (%r)' % (attrs,))
os.remove(apk_path)

body = rel.get('body') or ''
said = re.search(r'versionCode[^0-9]{0,6}(\d{3,})', body)
if said and int(said.group(1)) != code:
    fail('the release body says versionCode %s but the apk manifest says %d'
         % (said.group(1), code))
print('apk manifest: versionCode %d, versionName %s' % (code, vname))

if code < old:
    if AHEAD_OK:
        print('%s already serves %d, which is newer than %s (%d); left alone'
              % (FEED, old, TAG, code))
        sys.exit(0)
    fail('%s installs as %d but %s already serves %d - the feed would go backwards'
         % (TAG, code, FEED, old))
if code == old:
    print('%s already serves code %d; nothing to write' % (FEED, old))
    sys.exit(0)

# The changelog the player reads. The release body is the source, but a body written for the team
# (English, build notes, hashes) is not a changelog: those lines never go in front of a player.
lines = [l.strip('- ').strip() for l in body.splitlines() if l.strip()]
changelog = [l for l in lines if ARABIC.search(l)]
if not changelog:
    changelog = [str(x) for x in (old_feed.get('changelog') or [])]
    print('WARNING: %s has no Arabic changelog lines; carrying the changelog %s already had'
          % (TAG, FEED))

feed = {
    'versionCode': code,
    'versionName': vname,
    'apkUrl': apk['browser_download_url'],
    'sha256': apk_sha,
    'size': apk_size,
    'changelog': changelog,
}

# A patch applies to the build the feed serves now, so its patchFrom is that build's code - the
# code the phone is actually running.
patch = next((a for a in rel['assets']
              if a['name'].startswith('patch-') and a['name'].endswith('.hpatch')), None)
if patch:
    frm_build = int(patch['name'].replace('patch-', '').split('-')[0])
    if served_build and int(served_build.group(1)) == frm_build and old > 0:
        p_sha, p_size, p_path = download_sha(patch['browser_download_url'], patch['name'])
        os.remove(p_path)
        feed.update({'patchUrl': patch['browser_download_url'], 'patchFrom': old,
                     'patchSize': p_size, 'patchSha256': p_sha})
        print('patch %s starts at build %d, which %s serves as %d: written'
              % (patch['name'], frm_build, FEED, old))
    else:
        print('patch %s starts at build %d but %s serves build %s: left out, players get the '
              'full apk' % (patch['name'], frm_build, FEED,
                            served_build.group(1) if served_build else 'none'))

for k in ('versionCode', 'versionName', 'apkUrl', 'sha256', 'size'):
    if not feed.get(k):
        fail('field %s is missing' % k)

with open(FEED, 'w', encoding='utf-8') as f:
    json.dump(feed, f, ensure_ascii=False, indent=2)
    f.write('\n')
print('wrote %s: %d / %s / %d bytes / %s' % (FEED, code, vname, apk_size, apk_sha[:12]))
