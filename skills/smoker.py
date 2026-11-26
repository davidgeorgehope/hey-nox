"""SmartHQ client for the GE Profile indoor smoker. Used by smoker_status.sh / smoker_lock.sh.

Writes the control-lock ERD as 01 (locked) or 02 (unlocked). GE's enum is not a
boolean, so 00 is invalid. Verifies lock changes with a fresh GET, not the SDK
cache, because a successful POST can be acknowledged and then ignored.

Env: SMARTHQ_USERNAME / SMARTHQ_PASSWORD in ~/.config/hey-nox/smarthq.env (or the
environment). Optional SMARTHQ_REGION (default US), SMARTHQ_ENV path override.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

ENV_PATH = Path(os.environ.get("SMARTHQ_ENV", Path.home() / ".config/hey-nox/smarthq.env"))
HOST = "api.brillion.geappliances.com"
LOCK_ERD = "0x0004"
COOK_ERD = "0x9400"
LOCKED, UNLOCKED = "01", "02"

STATES = {0: "off", 1: "awaiting start", 2: "cooking", 3: "keeping warm"}
MODES = {0: "none", 1: "custom", 2: "keep warm", 3: "brisket", 4: "pork rib",
         5: "pork butt", 6: "wings", 7: "chicken", 8: "salmon"}
SUBS = {0: "off", 1: "awaiting start", 2: "preheating", 3: "building smoke",
        4: "smoking", 5: "clearing smoke", 6: "cooking", 7: "smoke paused",
        8: "almost ready", 9: "cooking complete", 10: "keeping warm",
        11: "preheat complete"}
COOKING_SUBS = {2, 3, 4, 5, 6, 7, 8, 11}


def load_env(path: Path = ENV_PATH) -> dict[str, str]:
    env = {}
    if path.is_file():
        for line in path.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    env.setdefault("SMARTHQ_USERNAME", os.environ.get("SMARTHQ_USERNAME", ""))
    env.setdefault("SMARTHQ_PASSWORD", os.environ.get("SMARTHQ_PASSWORD", ""))
    env.setdefault("SMARTHQ_REGION", os.environ.get("SMARTHQ_REGION", "US"))
    return env


def decode_cook(raw: str | None) -> dict:
    if not raw:
        return {"raw": raw, "state": "unknown", "mode": "unknown", "sub": "unknown",
                "target_f": None, "minutes": None, "smoke": None, "busy": False}
    b = bytes.fromhex(raw)
    state, mode, sub = b[0], b[1], b[8] if len(b) > 8 else 0
    return {
        "raw": raw,
        "state": STATES.get(state, f"state {state}"),
        "state_code": state,
        "mode": MODES.get(mode, f"mode {mode}"),
        "sub": SUBS.get(sub, f"sub {sub}"),
        "sub_code": sub,
        "target_f": int.from_bytes(b[2:4], "big") if len(b) >= 4 else None,
        "minutes": int.from_bytes(b[4:6], "big") if len(b) >= 6 else None,
        "smoke": b[7] if len(b) > 7 else None,
        "busy": state in (2, 3) or sub in COOKING_SUBS,
    }


def lock_label(raw: str | None) -> str:
    if raw == LOCKED:
        return "locked"
    if raw == UNLOCKED:
        return "unlocked"
    return "unknown"


def _hours(minutes: int | None) -> str | None:
    if minutes is None:
        return None
    if minutes % 60 == 0 and minutes >= 60:
        h = minutes // 60
        return f"{h} hour" if h == 1 else f"{h} hours"
    return f"{minutes} minutes"


def speak_status(cook: dict, lock_raw: str | None) -> str:
    lock = lock_label(lock_raw)
    lock_bit = f" Controls are {lock}." if lock != "unknown" else ""
    if cook["state"] == "unknown":
        return f"I can see the smoker, but I didn't get a cook status.{lock_bit}".strip()
    if cook["state"] == "off" and cook["sub"] in ("off", "unknown"):
        bits = []
        if cook["mode"] not in ("none", "unknown"):
            bits.append(f"last set to {cook['mode']}")
        if cook["target_f"]:
            bits.append(f"{cook['target_f']} degrees")
        extra = f" It's {', '.join(bits)}." if bits else ""
        return f"The smoker's off.{extra}{lock_bit}".strip()
    phase = cook["sub"] if cook["sub"] not in ("off", "unknown") else cook["state"]
    parts = [f"The smoker's {phase}"]
    if cook["mode"] not in ("none", "unknown"):
        parts.append(f"on {cook['mode']}")
    if cook["target_f"]:
        parts.append(f"at {cook['target_f']} degrees")
    dur = _hours(cook["minutes"])
    if dur and cook["minutes"]:
        parts.append(f"for {dur}")
    if cook["smoke"]:
        parts.append(f"smoke level {cook['smoke']}")
    head, *rest = parts
    text = head + ((", " + ", ".join(rest)) if rest else "") + "." + lock_bit
    return text.replace(" on none", "")


def speak_lock_result(*, want: str, got: str | None, cook: dict, posted: bool) -> tuple[str, int]:
    already = got == want
    label = "lock" if want == LOCKED else "unlock"
    adj = "locked" if want == LOCKED else "unlocked"
    if already and posted is False:
        return f"The smoker's already {adj}.", 0
    if got == want:
        return f"The smoker's {adj}.", 0
    why = ""
    if cook.get("busy"):
        phase = cook.get("sub") or cook.get("state") or "cooking"
        why = f" It's {phase} right now, and the lock usually won't take while a cook is running."
    elif cook.get("state") == "awaiting start":
        why = " It's sitting at awaiting start, which may be blocking the lock."
    elif cook.get("state") == "off":
        why = " It's off, so this isn't a mid-cook block — it just didn't take the command."
    if posted:
        return (f"The smoker didn't accept the {label}. I sent the command and the cloud said it "
                f"succeeded, but the controls are still {lock_label(got)}.{why}"), 1
    return f"The smoker didn't accept the {label}. The write didn't go through.{why}", 1


def _boolish(v: str | None) -> bool | None:
    if v is None or v == "":
        return None
    s = str(v).strip().lower()
    if s in ("1", "true", "yes", "lock", "locked", "on"):
        return True
    if s in ("0", "false", "no", "unlock", "unlocked", "off"):
        return False
    return None


class _Client:
    def __init__(self, username: str, password: str, region: str):
        self.username = username
        self.password = password
        self.region = region
        self.gets: dict[str, dict] = {}
        self.pubs: list[tuple[str, str]] = []
        self.posts: dict[str, dict] = {}
        self._appliance = None
        self._ge = None
        self._session = None
        self._task = None
        self._sdk = None

    async def __aenter__(self):
        from gehomesdk import GeWebsocketClient
        import aiohttp
        self._session = aiohttp.ClientSession()
        self._sdk = GeWebsocketClient(self.username, self.password, self.region)
        orig = self._sdk._process_message

        async def pm(message):
            try:
                d = json.loads(message)
                body = d.get("body") or {}
                if d.get("kind") == "publish#erd" or body.get("kind") == "publish#erd":
                    erd = (body.get("erd") or d.get("erd") or "").upper()
                    val = body.get("value") or d.get("value")
                    if erd and val is not None:
                        self.pubs.append((erd, val))
                        self.gets[erd] = {"value": val, "time": body.get("time"), "source": "publish"}
                bid = str(d.get("id") or "")
                if "setErd" in bid:
                    self.posts[bid] = {"code": d.get("code"), "body": body, "success": d.get("success")}
                if bid.startswith("rd-") or bid.endswith("allErd"):
                    if body.get("kind") == "appliance#erdListEntry":
                        erd = (body.get("erd") or "").upper()
                        self.gets[erd] = {"value": body.get("value"), "time": body.get("time"),
                                          "source": "get", "ok": d.get("code") == 200}
                    elif body.get("kind") == "appliance#erdList":
                        for it in body.get("items") or []:
                            self.gets[(it.get("erd") or "").upper()] = {
                                "value": it.get("value"), "time": it.get("time"), "source": "list"}
                    elif d.get("code") == 400:
                        self.gets[bid] = {"ok": False, "reason": body.get("reason")}
            except Exception:
                pass
            return await orig(message)

        self._sdk._process_message = pm
        self._task = asyncio.create_task(self._sdk.async_get_credentials_and_run(self._session))
        t0 = time.monotonic()
        while time.monotonic() - t0 < 25:
            if self._sdk.appliances and all(a.initialized for a in self._sdk.appliances.values()):
                break
            await asyncio.sleep(0.3)
        if not self._sdk.appliances:
            raise RuntimeError("Couldn't find the smoker on SmartHQ.")
        self._appliance = list(self._sdk.appliances.values())[0]
        await asyncio.sleep(0.5)
        return self

    async def __aexit__(self, *exc):
        try:
            if self._sdk:
                await self._sdk.disconnect()
        finally:
            if self._session:
                await self._session.close()
            if self._task:
                self._task.cancel()

    async def get(self, erd: str, wait: float = 4.0) -> str | None:
        erd = erd.upper().replace("0X", "0x")
        key = erd.upper()
        self.gets.pop(key, None)
        mac = self._appliance.mac_addr
        await self._sdk._send_dict({
            "kind": "websocket#api", "action": "api", "host": HOST, "method": "GET",
            "path": f"/v1/appliance/{mac}/erd/{erd}", "id": f"rd-{erd}",
        })
        t0 = time.monotonic()
        while time.monotonic() - t0 < wait:
            if key in self.gets:
                return self.gets[key].get("value")
            await asyncio.sleep(0.15)
        return self.gets.get(key, {}).get("value")

    async def set_raw(self, erd: str, value: str) -> bool:
        erd = erd.upper().replace("0X", "0x")
        mac = self._appliance.mac_addr
        req_id = f"{mac}-setErd-{erd}-nox"
        self.posts.pop(req_id, None)
        body = {
            "kind": "appliance#erdListEntry",
            "userId": self._sdk.user_id,
            "applianceId": mac,
            "erd": erd,
            "value": value,
            "ackTimeout": 10,
            "delay": 0,
        }
        await self._sdk._send_dict({
            "kind": "websocket#api", "action": "api", "host": HOST, "method": "POST",
            "path": f"/v1/appliance/{mac}/erd/{erd}",
            "id": req_id,
            "body": body,
        })
        t0 = time.monotonic()
        while time.monotonic() - t0 < 6:
            if req_id in self.posts:
                rec = self.posts[req_id]
                ok = rec.get("success") is True or rec.get("code") == 200
                return bool(ok)
            await asyncio.sleep(0.15)
        return False

    async def wait_lock(self, want: str, seconds: float = 12.0) -> str | None:
        t0 = time.monotonic()
        while time.monotonic() - t0 < seconds:
            for erd, val in self.pubs:
                if erd.upper() == LOCK_ERD.upper() and val == want:
                    return val
            await asyncio.sleep(0.2)
        return await self.get(LOCK_ERD)


async def cmd_status() -> int:
    env = load_env()
    if not env["SMARTHQ_USERNAME"] or not env["SMARTHQ_PASSWORD"]:
        print("I can't reach the smoker: the SmartHQ login isn't set up.")
        return 1
    try:
        async with _Client(env["SMARTHQ_USERNAME"], env["SMARTHQ_PASSWORD"], env["SMARTHQ_REGION"]) as c:
            lock, cook_raw = await c.get(LOCK_ERD), await c.get(COOK_ERD)
            print(speak_status(decode_cook(cook_raw), lock))
            return 0
    except Exception as e:
        print(f"I couldn't reach the smoker: {e}.")
        return 1


async def cmd_lock(want_locked: bool) -> int:
    env = load_env()
    if not env["SMARTHQ_USERNAME"] or not env["SMARTHQ_PASSWORD"]:
        print("I can't reach the smoker: the SmartHQ login isn't set up.")
        return 1
    want = LOCKED if want_locked else UNLOCKED
    try:
        async with _Client(env["SMARTHQ_USERNAME"], env["SMARTHQ_PASSWORD"], env["SMARTHQ_REGION"]) as c:
            lock_before, cook_raw = await c.get(LOCK_ERD), await c.get(COOK_ERD)
            cook = decode_cook(cook_raw)
            if lock_before == want:
                print(speak_lock_result(want=want, got=lock_before, cook=cook, posted=False)[0])
                return 0
            c.pubs.clear()
            posted = await c.set_raw(LOCK_ERD, want)
            got = await c.wait_lock(want) if posted else None
            if got != want:
                got = await c.get(LOCK_ERD)
            text, code = speak_lock_result(want=want, got=got, cook=cook, posted=posted)
            print(text)
            return code
    except Exception as e:
        print(f"I couldn't change the smoker lock: {e}.")
        return 1


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = (argv[0] if argv else "status").lower()
    if cmd == "status":
        return asyncio.run(cmd_status())
    if cmd in ("lock", "unlock"):
        return asyncio.run(cmd_lock(cmd == "lock"))
    if cmd == "set":
        flag = _boolish(os.environ.get("NOX_ARG_LOCK"))
        if flag is None and len(argv) > 1:
            flag = _boolish(argv[1])
        if flag is None:
            print("I need to know whether to lock or unlock the smoker.")
            return 1
        return asyncio.run(cmd_lock(flag))
    print(f"Unknown smoker command: {cmd}.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
