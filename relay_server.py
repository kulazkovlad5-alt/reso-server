#!/usr/bin/env python3
"""
Релей-сервер комнат + голоса для R.E.S.O. Mobile.
Только стандартная библиотека Python 3.9+, зависимостей нет.

Запуск:   python3 relay_server.py            (порт 8765, или переменная PORT)
Хостинг:  любой VPS / Render / Railway / Fly.io. Хостинг даёт wss:// сам —
          в игре: Настройки -> Сеть -> адрес сервера:  wss://имя-твоего-сервера
Локально: ws://IP-компьютера:8765
"""
import asyncio, base64, hashlib, json, os, random, struct

GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_PLAYERS = 6
MAX_MSG = 1 << 20
CODE_CHARS = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
rooms = {}


class Client:
    def __init__(self, writer):
        self.writer = writer
        self.room = None
        self.slot = 0
        self.name = "Игрок"
        self.color = 0
        self.accessory = 0
        self.ping = 0
        self.ip = writer.get_extra_info("peername")[0] if writer.get_extra_info("peername") else ""
        self.muted = False
        self.position = [0.0, 0.0, 0.0]
        self.rotation = 0.0

    async def send_frame(self, opcode, payload):
        n = len(payload)
        head = bytes([0x80 | opcode])
        if n < 126:
            head += bytes([n])
        elif n < 65536:
            head += bytes([126]) + struct.pack(">H", n)
        else:
            head += bytes([127]) + struct.pack(">Q", n)
        try:
            self.writer.write(head + payload)
            await self.writer.drain()
        except Exception:
            pass

    async def send_json(self, d):
        await self.send_frame(1, json.dumps(d, ensure_ascii=False).encode())


class Room:
    def __init__(self, code):
        self.code = code
        self.clients = {}   # slot -> Client
        self.host = 0
        self.public = False
        self.banned_ips = set()

    def free_slot(self):
        for s in range(1, MAX_PLAYERS + 1):
            if s not in self.clients:
                return s
        return 0

    async def broadcast_roster(self):
        msg = {"t": "roster", "host": self.host, "players": [
            {"id": s, "name": c.name, "color": c.color, "accessory": c.accessory, "ping": c.ping}
            for s, c in sorted(self.clients.items())]}
        for c in list(self.clients.values()):
            await c.send_json(msg)


def new_code():
    while True:
        code = "".join(random.choice(CODE_CHARS) for _ in range(5))
        if code not in rooms:
            return code


async def join_room(c, room):
    if c.ip in room.banned_ips:
        await c.send_json({"t": "error", "msg": "Доступ в эту комнату заблокирован"})
        return
    slot = room.free_slot()
    if not slot:
        await c.send_json({"t": "error", "msg": "Комната заполнена"})
        return
    c.room, c.slot = room, slot
    room.clients[slot] = c
    if len(room.clients) == 1:
        room.host = slot
    await c.send_json({"t": "room", "code": room.code, "id": slot, "host": room.host})
    await room.broadcast_roster()


async def leave_room(c):
    room = c.room
    if not room:
        return
    room.clients.pop(c.slot, None)
    c.room = None
    if not room.clients:
        rooms.pop(room.code, None)
        return
    if room.host == c.slot:
        room.host = min(room.clients)
    await room.broadcast_roster()


async def on_text(c, text):
    try:
        m = json.loads(text)
    except Exception:
        return
    t = m.get("t")
    if "name" in m:
        c.name = str(m["name"])[:20] or "Игрок"
    if "color" in m:
        c.color = int(m["color"]) % 16
    if "accessory" in m:
        c.accessory = max(0, min(4, int(m["accessory"])))
    if t == "create" and not c.room:
        room = Room(new_code())
        rooms[room.code] = room
        await join_room(c, room)
    elif t == "join" and not c.room:
        room = rooms.get(str(m.get("code", "")).upper())
        if room:
            await join_room(c, room)
        else:
            await c.send_json({"t": "error", "msg": "Комната не найдена"})
    elif t == "quick" and not c.room:
        open_rooms = [r for r in rooms.values() if r.public and r.free_slot()]
        if open_rooms:
            await join_room(c, random.choice(open_rooms))
        else:
            await c.send_json({"t": "error", "msg": "Нет открытых комнат — создай свою"})
    elif t == "public" and c.room and c.room.host == c.slot:
        c.room.public = bool(m.get("v"))
    elif t == "status" and c.room:
        c.ping = int(m.get("ping", 0))
        await c.room.broadcast_roster()
    elif t == "pos" and c.room:
        p = m.get("p", [0, 0, 0])
        if isinstance(p, list) and len(p) == 3:
            c.position = [max(-500.0, min(500.0, float(v))) for v in p]
            c.rotation = float(m.get("r", 0.0))
            packet = {"t": "pos", "id": c.slot, "p": c.position, "r": c.rotation}
            for other in list(c.room.clients.values()):
                if other is not c:
                    await other.send_json(packet)
    elif t == "chat" and c.room:
        text = str(m.get("text", "")).strip()[:180]
        if text:
            for other in list(c.room.clients.values()):
                await other.send_json({"t": "chat", "id": c.slot, "name": c.name, "text": text})
    elif t == "moderate" and c.room and c.room.host == c.slot:
        target_id = int(m.get("id", 0))
        target = c.room.clients.get(target_id)
        action = str(m.get("action", ""))
        if target and target is not c:
            if action == "mute":
                target.muted = bool(m.get("value", True))
                await target.send_json({"t": "notice", "msg": "Микрофон отключён владельцем комнаты" if target.muted else "Микрофон снова включён"})
            elif action in ("kick", "ban"):
                if action == "ban":
                    c.room.banned_ips.add(target.ip)
                await target.send_json({"t": "notice", "msg": "Ты заблокирован в комнате" if action == "ban" else "Тебя исключили из комнаты"})
                target.writer.close()
    elif t == "ping":
        await c.send_json({"t": "pong", "ts": m.get("ts", 0)})


async def read_exact(reader, n):
    return await reader.readexactly(n)


async def handle(reader, writer):
    c = Client(writer)
    try:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
        lines = head.decode("latin1").split("\r\n")
        request_parts = lines[0].split(" ")
        request_path = request_parts[1] if len(request_parts) > 1 else "/"
        hdr = {}
        for ln in lines[1:]:
            if ":" in ln:
                k, v = ln.split(":", 1)
                hdr[k.strip().lower()] = v.strip()
        key = hdr.get("sec-websocket-key")
        if not key:   # HTTP health-check и страница приглашения по ссылке
            if request_path.startswith("/join/"):
                code = request_path.rsplit("/", 1)[-1].split("?", 1)[0].upper()
                if not code or len(code) > 12 or not all(ch in CODE_CHARS for ch in code):
                    body = b"<html><meta charset=utf-8><title>R.E.S.O.</title><body style='background:#08090b;color:white;font:20px sans-serif;text-align:center;padding:15vh 8px'>Invalid invite link</body></html>"
                else:
                    html = """<!doctype html><html lang='ru'><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'><title>R.E.S.O. invite</title><body style='margin:0;background:#08090b;color:#eee;font:18px Arial;text-align:center;padding:14vh 20px'><h1 style='color:#d69a60;letter-spacing:5px'>R.E.S.O.</h1><p>Тебя пригласили в комнату</p><div style='font-size:42px;font-weight:bold;letter-spacing:8px;margin:28px'>""" + code + """</div><button onclick="navigator.clipboard.writeText('""" + code + """')" style='padding:14px 22px;background:#d69a60;border:0;border-radius:8px;font-size:17px'>СКОПИРОВАТЬ КОД</button><p style='opacity:.7'>Открой R.E.S.O. → «Присоединиться к другу» → вставь код.</p></body></html>"""
                    body = html.encode("utf-8")
                content_type = b"text/html; charset=utf-8"
            else:
                body = b"R.E.S.O. relay ok"
                content_type = b"text/plain; charset=utf-8"
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nContent-Type: " % len(body) + content_type + b"\r\nConnection: close\r\n\r\n" + body)
            await writer.drain()
            return
        acc = base64.b64encode(hashlib.sha1(key.encode() + GUID).digest()).decode()
        writer.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                      "Connection: Upgrade\r\nSec-WebSocket-Accept: %s\r\n\r\n" % acc).encode())
        await writer.drain()

        buf = b""
        mtype = 0
        while True:
            b1, b2 = await read_exact(reader, 2)
            fin, op = b1 & 0x80, b1 & 0x0F
            masked, n = b2 & 0x80, b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", await read_exact(reader, 2))[0]
            elif n == 127:
                n = struct.unpack(">Q", await read_exact(reader, 8))[0]
            if n > MAX_MSG:
                break
            mask = await read_exact(reader, 4) if masked else b""
            data = await read_exact(reader, n) if n else b""
            if masked:
                data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
            if op == 8:
                break
            if op == 9:
                await c.send_frame(10, data)
                continue
            if op == 10:
                continue
            if op in (1, 2):
                mtype, buf = op, data
            elif op == 0:
                buf += data
            if fin and op in (0, 1, 2):
                if mtype == 1:
                    await on_text(c, buf.decode("utf-8", "replace"))
                elif c.room and not c.muted:   # голос: добавляем номер отправителя и рассылаем остальным
                    pkt = bytes([c.slot]) + buf
                    for s, other in list(c.room.clients.items()):
                        if other is not c:
                            await other.send_frame(2, pkt)
                buf = b""
    except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError, OSError):
        pass
    finally:
        await leave_room(c)
        try:
            writer.close()
        except Exception:
            pass


async def main():
    port = int(os.environ.get("PORT", "8765"))
    server = await asyncio.start_server(handle, "0.0.0.0", port)
    print("relay listening on", port)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
