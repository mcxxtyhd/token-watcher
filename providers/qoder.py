"""Qoder Credits provider (阿里通义 Agentic Coding 平台).

Qoder has no api_key mechanism for usage queries: the two quota endpoints
require the browser-encrypted `qoder_session_cookie`, which cannot be
replayed from Python (bound to browser fingerprint; curl gets 401).

Approach: a dedicated Chrome instance that we own.
- spawn `chrome.exe --remote-debugging-port=<port> --user-data-dir=<profile>`
  (Chrome 136+ forbids debugging on the default profile, so the profile dir
  MUST be a dedicated one next to config.json)
- talk raw CDP over websocket (only `Runtime.evaluate` is needed; no
  Playwright -- keeps the packaged exe small)
- evaluate a fetch() in the qoder.com page origin so cookies ride along

First login (and re-login every ~8 days when the session cookie expires)
happens in a visible window opened by `open_login_window()`; the cookie
persists in the dedicated profile.

Endpoints:
- /api/v2/me/usages/big_model_credits             -> plan_quota + nextResetAt(ms)
- /api/v1/me/organization-shared-usages/big_model_credits -> shared_quota
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import requests

from .base import ProviderBase, ProviderSnapshot, QuotaLevel, register_provider
from .volcengine_cdp import LoginWindowOpen, ProfileBusy

_log = logging.getLogger("qoder")

V2_API = "https://qoder.com/api/v2/me/usages/big_model_credits"
V1_API = "https://qoder.com/api/v1/me/organization-shared-usages/big_model_credits"

DEFAULT_PORT = 9333

# Chrome's process singleton: only ONE Chrome at a time may run on the
# shared qoder_profile user-data-dir. fetch() (background thread),
# open_login_window() (UI thread, button click) and the settings dialog's
# auto-close thread can all try to spawn/close Chrome concurrently. Without
# serialization, two overlapping start/stop sequences race for the
# singleton: whichever Chrome starts second just forwards its command line
# to the first and exits, so its debug port never opens -- the "browser
# flashes and dies" failure. Every start/stop sequence on this profile
# holds this lock (own lock: the qoder profile is independent of the
# volcengine profile, which has its own in volcengine_cdp).
_PROFILE_LOCK = threading.Lock()
# Per-instance locks keyed by profile dir: multi-account means multiple
# independent Chrome profiles, and one account's fetch must not serialize
# against another's. profile_op(profile_dir=None) still uses the single
# legacy lock so callers without a provider identity serialize correctly.
_PROFILE_LOCKS: dict[str, threading.Lock] = {}
_PROFILE_LOCKS_GUARD = threading.Lock()
_MIGRATE_LOCK = threading.Lock()
_PROFILE_NAME_LEGACY = "qoder_profile"


def _lock_for(profile_dir: Path | None) -> threading.Lock:
    if profile_dir is None:
        return _PROFILE_LOCK
    key = str(profile_dir)
    with _PROFILE_LOCKS_GUARD:
        lock = _PROFILE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PROFILE_LOCKS[key] = lock
        return lock


@contextmanager
def profile_op(profile_dir: Path | None = None, timeout: float = 0.0):
    """Serialize Chrome start/stop sequences on ONE qoder profile dir.

    ``profile_dir=None`` (default) holds the legacy single lock, so callers
    that don't know their profile (settings auto-close thread, tests) still
    serialize against everything.

    ``timeout=0`` (default) never blocks: contention raises ProfileBusy
    immediately, which fetch() maps to a skipped cycle. Callers that act
    on a user click (open_login_window) may pass a small timeout so a
    brief in-flight fetch doesn't fail the click outright.
    """
    lock = _lock_for(profile_dir)
    if not lock.acquire(timeout=timeout):
        raise ProfileBusy("浏览器配置正被其他操作使用，请稍后重试")
    try:
        yield
    finally:
        lock.release()

# JS executed via CDP: wait until the tab has landed on qoder.com (target
# creation is racy), then fetch both endpoints and return status+body.
_EVAL_FETCH = """
(async () => {
  const urls = ["__V2__", "__V1__"];
  const t0 = Date.now();
  while (!location.href.startsWith("https://qoder.com") && Date.now() - t0 < 15000) {
    await new Promise(r => setTimeout(r, 200));
  }
  if (!location.href.startsWith("https://qoder.com")) {
    return [{status: -1, body: {error: "navigation timeout"}}];
  }
  const out = [];
  for (const u of urls) {
    try {
      const r = await fetch(u, {credentials: "include",
        headers: {"bx-v": "2.5.35", "accept": "application/json"}});
      out.push({status: r.status, body: await r.json()});
    } catch (e) {
      out.push({status: -1, body: {error: String(e)}});
    }
  }
  return out;
})()
""".replace("__V2__", V2_API).replace("__V1__", V1_API)

_CHROME_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]


def _config_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def _find_browser() -> str | None:
    import shutil

    for name in ("chrome", "chrome.exe", "msedge", "msedge.exe"):
        p = shutil.which(name)
        if p:
            return p
    for cand in _CHROME_CANDIDATES:
        if Path(cand).exists():
            return cand
    return None


class QoderCdp:
    """Minimal CDP client: one page target + Runtime.evaluate."""

    def __init__(self, port: int, profile_dir: Path | None = None):
        self.port = port
        self.base = f"http://127.0.0.1:{port}"
        # The Chrome user-data-dir this instance owns. Callers with a
        # provider identity pass their instance dir; the default is the
        # legacy fixed dir (settings probe / auto-close / cleanup).
        self._profile_dir = (
            profile_dir if profile_dir is not None else _legacy_profile_dir()
        )

    def is_alive(self, timeout: float = 2) -> bool:
        # ``timeout`` param keeps the signature compatible with
        # volcengine_cdp.close_browser, which polls this with a short
        # timeout (a refused loopback connection can take seconds to raise
        # on machines where security software intercepts loopback traffic).
        try:
            r = requests.get(f"{self.base}/json/version", timeout=timeout)
            return r.status_code == 200
        except requests.RequestException:
            return False

    def is_headless(self) -> bool:
        """Whether the Chrome on this port is our headless helper (vs the
        user's VISIBLE login window).

        --headless=new identifies as HeadlessChrome / HeadlessEdg in the
        /json/version User-Agent. Unknown (request failed / odd UA) -> False,
        the conservative answer: the caller then treats the browser as the
        user's window and never kills it.
        """
        try:
            v = requests.get(f"{self.base}/json/version", timeout=3).json()
        except (requests.RequestException, ValueError):
            return False
        ua = v.get("User-Agent") or ""
        return "HeadlessChrome" in ua or "HeadlessEdg" in ua

    def has_session_cookie(self) -> bool:
        """Non-intrusive login check: ask the existing browser (no new tab,
        no navigation) whether the qoder session cookie is present.

        Called from the settings dialog's poll loop. The whole point of
        avoiding `fetch()` here is to NOT steal focus from the user's login
        window -- opening a new tab or navigating to qoder.com both pop the
        Chrome window to the foreground on Windows.
        """
        try:
            tabs = requests.get(f"{self.base}/json/list", timeout=3).json()
        except requests.RequestException:
            return False
        if not tabs:
            return False
        # Reuse the user's existing tab (usually qoder.com/account/usage)
        # instead of /json/new'ing a new one. About:blank is fine for the
        # cookie query -- Network.getCookies is origin-scoped, not page-scoped.
        target = next((t for t in tabs if t.get("type") == "page"), tabs[0])
        ws_url = target.get("webSocketDebuggerUrl")
        if not ws_url:
            return False
        try:
            from websockets.sync.client import connect
        except ImportError:
            return False
        try:
            with connect(ws_url, open_timeout=5, close_timeout=3) as ws:
                self._send(ws, 1, "Network.enable")
                self._send(
                    ws, 2, "Network.getCookies",
                    urls=["https://qoder.com"],
                )
                deadline = time.time() + 5
                while time.time() < deadline:
                    msg = json.loads(ws.recv(timeout=5))
                    if msg.get("id") == 2:
                        cookies = msg.get("result", {}).get("cookies", [])
                        return any(
                            c.get("name") == "qoder_session_cookie"
                            for c in cookies
                        )
        except Exception:
            return False
        return False

    def spawn(self, headless: bool = True) -> None:
        """Start a dedicated Chrome with the debug port. No-op if alive."""
        if self.is_alive():
            return
        exe = _find_browser()
        if not exe:
            raise RuntimeError("未找到 Chrome/Edge，请安装 Chrome 后重试")
        args = [
            exe,
            f"--remote-debugging-port={self.port}",
            f"--user-data-dir={self._profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
        ]
        if headless:
            args.append("--headless=new")
        args.append("about:blank")
        subprocess.Popen(
            args,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if headless else 0,
        )
        for _ in range(50):  # wait up to ~10s for the debug port
            if self.is_alive():
                return
            time.sleep(0.2)
        raise RuntimeError("Chrome 调试端口启动超时")

    def eval_fetch(self) -> list[dict]:
        """Open a tab on qoder.com, evaluate the fetch, return results.

        The tab is created on about:blank and navigated explicitly; we then
        poll `location.href` until the qoder.com execution context is live.
        Evaluating during navigation fails with "execution context destroyed"
        (each poll is a fresh short evaluate, so a mid-navigation swap just
        fails that one poll and retries) -- running the fetch promise blindly
        right after /json/new races the navigation and loses.
        """
        # Newer Chrome requires PUT for /json/new.
        r = requests.put(f"{self.base}/json/new?about:blank", timeout=10)
        if r.status_code != 200:
            r = requests.get(f"{self.base}/json/new?about:blank", timeout=10)
        r.raise_for_status()
        target = r.json()
        ws_url = target["webSocketDebuggerUrl"]
        target_id = target["id"]
        try:
            from websockets.sync.client import connect
        except ImportError as e:
            raise RuntimeError("缺少 websockets 依赖 (pip install websockets)") from e

        try:
            with connect(ws_url, open_timeout=10, close_timeout=5) as ws:
                self._send(ws, 1, "Runtime.enable")
                self._send(ws, 2, "Page.enable")
                # Navigate straight to the settled locale URL. The SPA does a
                # client-side redirect / -> /zh, and evaluating during that
                # redirect kills the promise with "Inspected target navigated
                # or closed" (reproduced on the second account). Landing on
                # /zh skips that hop entirely.
                self._send(ws, 3, "Page.navigate", url="https://qoder.com/zh")
                msg_id = 4
                deadline = time.time() + 30
                ready = False
                while time.time() < deadline and not ready:
                    self._send(
                        ws, msg_id, "Runtime.evaluate",
                        expression="location.href", returnByValue=True,
                    )
                    reply = self._recv_for(ws, msg_id)
                    # CDP evaluate replies nest: {result: {result: RemoteObject}}.
                    res = ((reply or {}).get("result") or {}).get("result", {})
                    if res.get("type") == "string" and res.get("value", "").startswith("https://qoder.com"):
                        ready = True
                    else:
                        time.sleep(0.3)
                        msg_id += 1
                if not ready:
                    raise RuntimeError("qoder.com 页面加载超时")
                # Run the fetch promise, retrying across a mid-eval SPA
                # navigation (the page can still reload once after settling).
                # A navigation-destroyed context is transient; the page is
                # stable moments later and the retry lands. Without this, a
                # redirect race turns into a permanent red ball.
                for attempt in range(3):
                    msg_id += 1
                    self._send(
                        ws, msg_id, "Runtime.evaluate",
                        expression=_EVAL_FETCH,
                        awaitPromise=True,
                        returnByValue=True,
                    )
                    deadline = time.time() + 40
                    while time.time() < deadline:
                        msg = json.loads(ws.recv(timeout=40))
                        if msg.get("id") != msg_id:
                            continue
                        result = msg.get("result", {}).get("result", {})
                        if result.get("type") == "object" and "value" in result:
                            return result["value"]
                        err = msg.get("error") or {}
                        if ("navigated or closed" in str(err.get("message", ""))
                                and attempt < 2):
                            _log.info("eval raced a page navigation; retrying")
                            time.sleep(1.0)  # let the SPA settle
                            break
                        raise RuntimeError(f"CDP 返回异常: {err or msg.get('result')}")
                    else:
                        # No reply within the deadline: stop retrying.
                        break
        finally:
            # Closing mid-navigation can fail silently and leave a zombie tab
            # that piles up across cycles; retry until it is actually gone.
            for _ in range(3):
                try:
                    requests.get(f"{self.base}/json/close/{target_id}", timeout=5)
                except requests.RequestException:
                    pass
                time.sleep(0.3)
                try:
                    tabs = requests.get(f"{self.base}/json/list", timeout=3).json()
                except requests.RequestException:
                    break
                if not any(t.get("id") == target_id for t in tabs):
                    break
        raise RuntimeError("CDP 求值超时")

    @staticmethod
    def _send(ws, msg_id: int, method: str, **params) -> None:
        ws.send(json.dumps({"id": msg_id, "method": method, "params": params}))

    @staticmethod
    def _recv_for(ws, msg_id: int, timeout: float = 10) -> dict | None:
        """Read messages until the reply for `msg_id` arrives.

        Returns None instead of raising when the evaluate itself errored or
        timed out -- callers treat that as "not ready yet" and retry.
        """
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                msg = json.loads(ws.recv(timeout=timeout))
            except Exception:
                return None
            if msg.get("id") == msg_id:
                return msg
        return None


def _legacy_profile_dir() -> Path:
    """The pre-multi-account fixed profile dir. QoderCdp instances built
    without a provider identity (settings probe / auto-close / app-quit
    cleanup) resolve here; a real provider's fetch/login migrates it to
    its own instance dir on first use (see _profile_dir)."""
    return _config_dir() / _PROFILE_NAME_LEGACY


def _profile_dir(provider_id: str) -> Path:
    """Chrome user-data-dir for ONE provider instance: qoder_profile_<id>.

    Per-instance dirs let multiple Qoder accounts (same provider type) live
    side by side with independent logins. The pre-multi-account single
    `qoder_profile` dir is migrated (renamed) to the first instance dir
    that asks for it, so existing users keep their session cookie with no
    manual step. Rename is an O(1) metadata op on NTFS; if it fails (an
    orphan Chrome or antivirus holds the dir) the caller falls back to the
    legacy dir for this session and the next run retries.
    """
    d = _config_dir()
    target = d / f"qoder_profile_{provider_id}"
    if target.exists():
        return target
    legacy = _legacy_profile_dir()
    if legacy.exists():
        with _MIGRATE_LOCK:
            # A background fetch and a settings probe may race the first
            # migration; re-check under the lock.
            if not target.exists() and legacy.exists():
                try:
                    legacy.rename(target)
                    return target
                except OSError:
                    _log.warning("qoder profile migration failed; "
                                 "using legacy dir for this session")
            # Migration failed or another thread finished it: prefer the
            # legacy dir when it still exists (it holds this install's
            # login), otherwise fall through to a fresh instance dir.
            if legacy.exists():
                return legacy
    target.mkdir(parents=True, exist_ok=True)
    return target


def open_login_window(port: int = DEFAULT_PORT,
                      profile_dir: Path | None = None) -> None:
    """Open a visible Chrome on qoder.com for (re)login.

    Called from the settings dialog; the session cookie written by the login
    persists in the dedicated profile for headless fetches.

    ``profile_dir``: the provider instance's own user-data-dir. None -> the
    legacy fixed dir (callers without a provider identity).

    The fetch path keeps a HEADLESS helper Chrome on the debug port; opening
    a tab there would be invisible, so close it first (Browser.close flushes
    cookies to disk) and launch a visible window in its place.

    Holds profile_op across close+spawn: a concurrent fetch() spawning
    headless Chrome in the same instant would race this window for the
    profile's singleton lock, and one of the two Chromes would die -- either
    the window flashes and closes (user locked out of re-login) or the
    fetch times out. A brief block is fine (user click).
    """
    cdp = QoderCdp(port, profile_dir)
    exe = _find_browser()
    if not exe:
        raise RuntimeError("未找到 Chrome/Edge")
    with profile_op(profile_dir=cdp._profile_dir, timeout=5.0):
        if cdp.is_alive():
            if not close_browser(cdp):
                # Browser wouldn't die: spawning the visible window now
                # would just forward to the zombie and flash-close.
                raise RuntimeError(
                    "端口上的浏览器未能关闭，请稍后重试"
                )
        cdp._profile_dir.mkdir(parents=True, exist_ok=True)
        subprocess.Popen(
            [
                exe,
                f"--remote-debugging-port={port}",
                f"--user-data-dir={cdp._profile_dir}",
                "--no-first-run",
                "--no-default-browser-check",
                "https://qoder.com/account/usage",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if cdp.is_alive(timeout=0.5):
                return
            time.sleep(0.2)
    raise RuntimeError("登录窗口启动超时")


def close_browser(cdp: QoderCdp, settle: float = 0.8) -> bool:
    """Gracefully close the Chrome owning the debug port via CDP.

    Mirrors providers.volcengine_cdp.close_browser so the two providers have
    the same auto-close contract: Browser.close flushes the cookie profile
    to disk before the process dies (matters when a login just happened in
    a visible window), and we wait for the port to free up before the
    caller respawns on the same user-data-dir.

    Returns True if the Chrome is gone (and the caller can respawn). Callers
    that need the profile lock treat False as "retry later" instead of
    spawning a new Chrome that would forward to the zombie and time out.

    ``settle``: grace period AFTER the port dies but BEFORE the caller may
    respawn on the same profile. The port dying does not mean the process
    is gone -- it may still be releasing the user-data-dir singleton lock
    and flushing the last cookie writes. A Chrome spawned in that window
    forwards its command line to the dying process and exits, so its debug
    port never opens (the "spawn timeout" failure). Pass settle=0 only for
    teardown (app quit), never before a respawn.

    NOTE: can wait up to ~10s for the port to free up, so only call from
    a background thread -- never from the UI thread.
    """
    try:
        info = requests.get(f"{cdp.base}/json/version", timeout=5).json()
        ws_url = info.get("webSocketDebuggerUrl")
        if ws_url:
            from websockets.sync.client import connect

            with connect(ws_url, open_timeout=5, close_timeout=5) as ws:
                ws.send(json.dumps({"id": 1, "method": "Browser.close"}))
    except Exception:
        pass
    # Wait for the port to actually free up before relaunching. Short
    # liveness timeout -- a long one explodes this loop's wall-clock time
    # on machines where loopback connect() is slow to raise.
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if not cdp.is_alive(timeout=0.5):
            time.sleep(settle)
            return True
        time.sleep(0.2)
    return False


@register_provider
class QoderProvider(ProviderBase):
    type_name = "qoder"

    def fetch(self) -> ProviderSnapshot:
        port = int(self.credentials.get("cdp_port", DEFAULT_PORT))
        # This instance's own profile dir -- multiple accounts of the same
        # type must never share a Chrome user-data-dir (separate logins).
        cdp = QoderCdp(port, profile_dir=_profile_dir(self.provider_id))
        # The whole close-window / spawn-headless / fetch sequence must be
        # atomic with respect to open_login_window(): Chrome's process
        # singleton means overlapping spawn sequences kill one of the two
        # Chromes ("browser flashes and dies"). ProfileBusy -> skip cycle.
        try:
            with profile_op(profile_dir=cdp._profile_dir):
                if cdp.is_alive(timeout=0.5):
                    if cdp.is_headless():
                        # Leftover headless helper: reuse it -- eval_fetch
                        # opens a fresh invisible tab, so there is no focus
                        # stealing and no reason to kill/respawn Chrome
                        # every cycle (mirrors volcengine, which also only
                        # ever closes the visible login window).
                        pass
                    elif cdp.has_session_cookie():
                        # The VISIBLE login window after a completed login:
                        # auto-close it (so the user isn't staring at a
                        # Chrome we'd otherwise steal focus onto) and go
                        # back to the headless helper for the fetch.
                        if not close_browser(cdp):
                            # Window didn't die: spawning headless would
                            # just forward to the zombie. Skip this cycle.
                            raise LoginWindowOpen("登录窗口未能自动关闭")
                        cdp.spawn(headless=True)
                    else:
                        # The user's visible login window is open and they
                        # are mid-login. Killing it here re-locked them out
                        # of re-login (the "browser opened then instantly
                        # closed" bug). Skip the cycle; the settings
                        # dialog's cookie probe auto-closes the window on
                        # login, and a fetch after that runs the real data.
                        raise LoginWindowOpen("Qoder 登录窗口打开中")
                else:
                    cdp.spawn(headless=True)
                results = cdp.eval_fetch()
        except ProfileBusy as e:
            raise LoginWindowOpen("Qoder 浏览器操作进行中") from e
        if not results:
            raise RuntimeError("Qoder 返回为空")

        for res in results:
            if res.get("status") == 401:
                raise RuntimeError("Qoder 登录已过期,请在设置中重新登录")

        v2 = results[0].get("body") or {}
        v1 = (results[1].get("body") or {}) if len(results) > 1 else {}
        plan = (v2.get("plan_quota") or {}).get("quota_summary") or {}
        shared = (v1.get("shared_quota") or {}).get("quota_summary") or {}
        reset_ms = v2.get("nextResetAt")
        reset_s = int(reset_ms / 1000) if isinstance(reset_ms, (int, float)) else None

        levels: list[QuotaLevel] = []
        # Org-shared pool first: it is the actively-consumed quota once the
        # personal plan runs dry (ball defaults to levels[0]).
        # Levels render as percentages so the ball keeps its 80%/95% warning
        # colors; we compute percent from used/limit ourselves (server's
        # usage_percentage is rounded to whole numbers, so without this the
        # 6000-credit pool only updates once every ~60 credits consumed).
        # The exact credit numbers go to extra_lines.
        def pct(used: int | None, limit: int | None) -> float:
            if not used or not limit:
                return 0.0
            return round(used / limit * 100, 2)

        if shared.get("limit_value"):
            levels.append(
                QuotaLevel(
                    level="addon",
                    label="组织池",
                    used_percent=pct(shared.get("used_value"),
                                       shared.get("limit_value")),
                    reset_timestamp=reset_s,
                )
            )
        if plan.get("limit_value"):
            levels.append(
                QuotaLevel(
                    level="plan",
                    label="套餐",
                    used_percent=pct(plan.get("used_value"),
                                       plan.get("limit_value")),
                    reset_timestamp=reset_s,
                )
            )
        if not levels:
            raise RuntimeError("Qoder 未返回配额数据")

        extra: list[str] = []
        if plan.get("limit_value"):
            extra.append(
                f"套餐 {plan['used_value']:,} / {plan['limit_value']:,}"
                f" · 剩 {plan.get('remaining_value', 0):,}"
            )
        if shared.get("limit_value"):
            extra.append(
                f"组织池 {shared['used_value']:,} / {shared['limit_value']:,}"
                f" · 剩 {shared.get('remaining_value', 0):,}"
            )
        pool = v1.get("organization_pool")
        if isinstance(pool, dict) and pool.get("limit_value"):
            extra.append(
                f"组织总池 {pool['used_value']:,} / {pool['limit_value']:,}"
            )

        return ProviderSnapshot(
            provider_id=self.provider_id,
            ok=True,
            error="",
            levels=levels,
            extra_lines=extra,
        )
