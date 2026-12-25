"""Alerts on your phone or computer, through the browser's own push service. What they say is encrypted between this server
and your device, so Apple or Google only pass it along. Needs the "cryptography" package (Ubuntu: python3-cryptography)."""
import base64, json, os, queue, struct, threading, time, urllib.error, urllib.request, zlib
from urllib.parse import urlsplit

try:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    READY = True
except ImportError:
    READY = False

HOSTS = ('push.apple.com', 'fcm.googleapis.com', 'push.services.mozilla.com', 'notify.windows.com')   # nothing else is ever contacted
b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b'=').decode()
unb64 = lambda s: base64.urlsafe_b64decode(s + '=' * (-len(s) % 4))


def raw(key):
    return key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def allowed(url):
    u = urlsplit(url)
    return u.scheme == 'https' and u.port in (None, 443) and any((u.hostname or '') == h or (u.hostname or '').endswith('.' + h) for h in HOSTS)


def seal(text, p256dh, auth, mine=None, salt=None):
    """Encrypt for one device, as RFC 8291 describes."""
    theirs, mine, salt = unb64(p256dh), mine or ec.generate_private_key(ec.SECP256R1()), salt or os.urandom(16)
    me = raw(mine.public_key())
    shared = mine.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), theirs))
    derive = lambda salt, key, info, n: HKDF(hashes.SHA256(), n, salt, info).derive(key)
    key = derive(unb64(auth), shared, b'WebPush: info\0' + theirs + me, 32)
    box = AESGCM(derive(salt, key, b'Content-Encoding: aes128gcm\0', 16)).encrypt(derive(salt, key, b'Content-Encoding: nonce\0', 12), text + b'\2', None)
    return salt + struct.pack('>IB', 4096, len(me)) + me + box


class Alerts:
    def __init__(self, data, gone):
        """gone(endpoint) is called when a device has turned alerts off."""
        self.ready, self.gone, self.q, self.last = READY, gone, queue.Queue(200), ''
        if not READY:
            return
        f = data / 'push.json'
        if not f.exists():
            k = ec.generate_private_key(ec.SECP256R1()).private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
            with os.fdopen(os.open(f, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as o:
                json.dump({'key': k.decode()}, o)
        self.key = serialization.load_pem_private_key(json.loads(f.read_text())['key'].encode(), None)
        self.public = b64(raw(self.key.public_key()))
        threading.Thread(target=self.loop, daemon=True).start()

    def token(self, url):
        u = urlsplit(url)
        part = b64(b'{"typ":"JWT","alg":"ES256"}') + '.' + b64(json.dumps({'aud': f'https://{u.netloc}', 'exp': int(time.time()) + 43200, 'sub': 'mailto:gridopia@example.com'}).encode())
        r, s = decode_dss_signature(self.key.sign(part.encode(), ec.ECDSA(hashes.SHA256())))
        return part + '.' + b64(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))

    def post(self, sub, body):
        req = urllib.request.Request(sub['endpoint'], body, {'Authorization': f"vapid t={self.token(sub['endpoint'])}, k={self.public}", 'Content-Encoding': 'aes128gcm',
                                                             'Content-Type': 'application/octet-stream', 'TTL': '86400', 'Urgency': 'high'}, method='POST')
        urllib.request.urlopen(req, timeout=15).close()

    def send(self, subs, title, text, page='', tag=''):
        for s in subs if self.ready else ():
            try:
                self.q.put_nowait((s, json.dumps({'title': title, 'body': text[:300], 'url': '/#' + page, 'tag': tag or title}).encode(), 0))
            except queue.Full:
                pass

    def loop(self):
        while True:
            sub, text, tries = self.q.get()
            try:
                self.post(sub, seal(text, sub['p256dh'], sub['auth']))
                self.last = ''
            except urllib.error.HTTPError as e:
                if e.code in (404, 410):
                    self.gone(sub['endpoint'])
                else:
                    self.last = f'the push service answered {e.code}: {e.read(200).decode(errors="replace")}'
            except (OSError, ValueError) as e:
                self.last = str(e)[:200]
                if tries < 3 and isinstance(e, OSError):
                    threading.Timer(20 * (tries + 1), self.q.put, ((sub, text, tries + 1),)).start()


def icon(n=360):
    """The app icon: three towers at night, one window lit."""
    k = n / 36
    boxes = [(6, 16, 8, 14, (125, 120, 112)), (14, 7, 9, 23, (165, 159, 149)), (23, 20, 7, 10, (125, 120, 112)), (16.5, 11.5, 4, 4, (245, 160, 80))]
    px = bytearray(bytes((15, 15, 16)) * (n * n))
    for x, y, w, h, c in boxes:
        x0, x1 = round(x * k), round((x + w) * k)
        for row in range(round(y * k), round((y + h) * k)):
            px[(row * n + x0) * 3:(row * n + x1) * 3] = bytes(c) * (x1 - x0)
    part = lambda t, d: struct.pack('>I', len(d)) + t + d + struct.pack('>I', zlib.crc32(t + d))
    lines = b''.join(b'\0' + bytes(px[r * n * 3:(r + 1) * n * 3]) for r in range(n))
    return b'\x89PNG\r\n\x1a\n' + part(b'IHDR', struct.pack('>IIBBBBB', n, n, 8, 2, 0, 0, 0)) + part(b'IDAT', zlib.compress(lines, 9)) + part(b'IEND', b'')


MANIFEST = json.dumps({'name': 'Gridopia', 'short_name': 'Gridopia', 'start_url': '/', 'scope': '/', 'display': 'standalone', 'background_color': '#0f0f10', 'theme_color': '#0f0f10',
                       'icons': [{'src': '/icon.png', 'sizes': '360x360', 'type': 'image/png'}]}).encode()
WORKER = b"""self.addEventListener('install',()=>self.skipWaiting());
self.addEventListener('activate',e=>e.waitUntil(self.clients.claim()));
self.addEventListener('push',e=>{const d=e.data.json();e.waitUntil(self.registration.showNotification(d.title,{body:d.body,tag:d.tag,icon:'/icon.png',data:d.url}))});
self.addEventListener('notificationclick',e=>{e.notification.close();const u=new URL(e.notification.data,self.location.origin).href;
 e.waitUntil(self.clients.matchAll({type:'window'}).then(l=>l[0]?l[0].focus().then(c=>c.navigate(u)).catch(()=>self.clients.openWindow(u)):self.clients.openWindow(u)))});
"""
