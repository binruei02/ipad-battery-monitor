"""從 Jamf Pro 抓全校 iPad 電量，算出需要追蹤的平板，輸出成監控後台用的 data.json。

只用 Python 標準函式庫（GitHub Actions 不必安裝套件）。
帳密只從環境變數讀取：
  JAMF_URL               例：https://xxxx.jamfcloud.com
  JAMF_USER / JAMF_PASSWORD   （建議使用專用唯讀帳號）

  GCHAT_WEBHOOK          （選填）Google Chat 聊天室的 Webhook 網址，有新問題時推播



學校名稱、分車規則、判斷門檻都在專案根目錄的 config.json，其他學校只要改那個檔。

公開 data.json 僅輸出充電車代碼與電量資訊，不含 Jamf 使用者、裝置名稱或裝置 ID。
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

UTC = dt.timezone.utc
HISTORY_MAX = 80
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_config(path=None):
    """讀 config.json（學校名稱、分車、門檻），並設定下面會用到的全域值。"""
    global CFG, TPE, LOW, CRITICAL, NIGHT_FULL, STALE_HOURS, HISTORY_DAYS, NIGHT_START, NIGHT_END, CARTS, OTHER
    CFG = json.load(open(path or os.path.join(ROOT, "config.json"), encoding="utf-8"))
    th = CFG.get("thresholds", {})
    LOW = th.get("low", 50)                  # 低於這個百分比 → 需要追蹤
    CRITICAL = th.get("critical", 20)        # 低於這個百分比 → 危險
    NIGHT_FULL = th.get("nightFull", 80)     # 半夜還在充電車裡，電量應該要超過這個值
    STALE_HOURS = th.get("staleHours", 72)   # 超過這麼久沒回報 → 失聯
    HISTORY_DAYS = CFG.get("historyDays", 14)
    TPE = dt.timezone(dt.timedelta(hours=CFG.get("utcOffsetHours", 8)))  # 學校所在時區
    hm = lambda s: tuple(int(x) for x in s.split(":"))
    NIGHT_START = hm(CFG.get("night", {}).get("start", "00:00"))
    NIGHT_END = hm(CFG.get("night", {}).get("end", "07:30"))
    # 依 Jamf 使用者名稱（或裝置名稱）裡的代號分車
    CARTS = [(c["prefix"].upper(), c["label"], c.get("kind", "student")) for c in CFG.get("carts", [])]
    OTHER = CFG.get("otherLabel", "其他")
    return CFG


def log(*a):
    print(*a, file=sys.stderr, flush=True)


class NoJamfRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Jamf:
    def __init__(self, base: str):
        self.base = base.rstrip("/")
        self.token = None
        self.opener = urllib.request.build_opener(NoJamfRedirect())

    def _req(self, method, path, headers=None, data=None, timeout=60, raw=False):
        r = urllib.request.Request(self.base + path, method=method, headers=headers or {}, data=data)
        with self.opener.open(r, timeout=timeout) as resp:
            body = resp.read()
            if raw:
                return body
            return json.loads(body) if body else None

    def login(self):
        user = (os.environ.get("JAMF_USER") or "").strip()
        password = os.environ.get("JAMF_PASSWORD") or ""
        if not user or not password:
            raise SystemExit("請在 GitHub Actions Secrets 設定 JAMF_USER 與 JAMF_PASSWORD。")
        auth = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
        try:
            res = self._req("POST", "/api/v1/auth/token",
                            {"Authorization": "Basic " + auth, "Accept": "application/json"}, b"")
        except urllib.error.HTTPError as exc:
            hint = ""
            if exc.code in (401, 403):
                hint = " 請管理員確認這個帳號可使用 Jamf Pro API，並檢查站台的存取限制。"
            elif 300 <= exc.code < 400:
                hint = " 為了保護帳密，不跟隨重新導向；請確認 JAMF_URL 是 Jamf Pro 的直接網址。"
            raise SystemExit(f"Jamf Pro 帳密換取權杖失敗：HTTP {exc.code}。{hint}") from None
        self.token = res.get("token") if isinstance(res, dict) else None
        if not isinstance(self.token, str) or not self.token:
            raise SystemExit("Jamf Pro 未回傳 API 權杖，已停止更新。")
        log("已用 Jamf Pro 帳密取得短效權杖")

    def login_and_fetch(self):
        self.login()
        try:
            return self.mobile_devices()
        except urllib.error.HTTPError as exc:
            raise SystemExit(f"Jamf Pro API 讀取裝置失敗：HTTP {exc.code}，請檢查 Read Mobile Devices 權限。") from None

    def get(self, path):
        return self._req("GET", path, {"Authorization": "Bearer " + self.token, "Accept": "application/json"})

    def post(self, path, raw=False):
        return self._req("POST", path, {"Authorization": "Bearer " + self.token, "Accept": "application/json"}, b"", raw=raw)

    def logout(self):
        try:
            if self.token:
                self.post("/api/v1/auth/invalidate-token")
        except Exception:
            pass

    def mobile_devices(self):
        out, page = [], 0
        while True:
            d = self.get(f"/api/v2/mobile-devices/detail?section=GENERAL&section=HARDWARE"
                         f"&section=USER_AND_LOCATION&page={page}&page-size=200&sort=displayName%3Aasc")
            out += d["results"]
            if len(out) >= d["totalCount"] or not d["results"]:
                return out
            page += 1


def parse_time(s):
    if not s:
        return None
    try:
        value = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except (ValueError, TypeError, AttributeError):
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def iso(t):
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if t else None


def classify(username: str, name: str):
    for key in (username, name):
        key = (key or "").upper()
        for prefix, label, kind in CARTS:
            if re.search(rf"(^|[-_]){re.escape(prefix)}[-_]", key):
                m = re.search(r"-(\d+)\s*$", key)
                return prefix, label, kind, (int(m.group(1)) if m else None)
    return "OTHER", OTHER, "other", None


# Match only devices from the approved iPad 10 inventory.
PRO10_ASSETS = {
    "113AI-K-01": ("113AI-K", 1, False),
    "113AI-K-02": ("113AI-K", 2, False),
    "113AI-K-03": ("113AI-K", 3, False),
    "113AI-K-04": ("113AI-K", 4, False),
    "113AI-K-05": ("113AI-K", 5, False),
    "113AI-K-06": ("113AI-K", 6, False),
    "113AI-K-07": ("113AI-K", 7, False),
    "113AI-K-08": ("113AI-K", 8, False),
    "113AI-K-09": ("113AI-K", 9, False),
    "113AI-K-10": ("113AI-K", 10, False),
    "113AI-K-11": ("113AI-K", 11, False),
    "113AI-K-12": ("113AI-K", 12, False),
    "113AI-K-13": ("113AI-K", 13, False),
    "113AI-K-14": ("113AI-K", 14, False),
    "113AI-K-15": ("113AI-K", 15, False),
    "113AI-K-16": ("113AI-K", 16, False),
    "113AI-K-17": ("113AI-K", 17, False),
    "113AI-K-18": ("113AI-K", 18, False),
    "113AI-K-19": ("113AI-K", 19, False),
    "113AI-K-20": ("113AI-K", 20, False),
    "113AI-K-21": ("113AI-K", 21, False),
    "113AI-K-22": ("113AI-K", 22, False),
    "113AI-K-23": ("113AI-K", 23, False),
    "113AI-K-24": ("113AI-K", 24, False),
    "113AI-K-25": ("113AI-K", 25, False),
    "113AI-L-01": ("113AI-L", 1, False),
    "113AI-L-02": ("113AI-L", 2, False),
    "113AI-L-03": ("113AI-L", 3, False),
    "113AI-L-04": ("113AI-L", 4, False),
    "113AI-L-05": ("113AI-L", 5, False),
    "113AI-L-06": ("113AI-L", 6, False),
    "113AI-L-07": ("113AI-L", 7, False),
    "113AI-L-08": ("113AI-L", 8, False),
    "113AI-L-09": ("113AI-L", 9, False),
    "113AI-L-10": ("113AI-L", 10, False),
    "113AI-L-11": ("113AI-L", 11, False),
    "113AI-L-12": ("113AI-L", 12, False),
    "113AI-L-13": ("113AI-L", 13, False),
    "113AI-L-14": ("113AI-L", 14, False),
    "113AI-L-15": ("113AI-L", 15, False),
    "113AI-L-16": ("113AI-L", 16, False),
    "113AI-L-17": ("113AI-L", 17, False),
    "113AI-L-18": ("113AI-L", 18, False),
    "113AI-L-19": ("113AI-L", 19, False),
    "113AI-L-20": ("113AI-L", 20, False),
    "113AI-L-21": ("113AI-L", 21, False),
    "113AI-L-22": ("113AI-L", 22, False),
    "113AI-L-23": ("113AI-L", 23, False),
    "113AI-L-24": ("113AI-L", 24, False),
    "113AI-L-25": ("113AI-L", 25, False),
    "113AI-L-30-TEACHER": ("113AI-L", 30, True),
    "113AI-M-01": ("113AI-M", 1, False),
    "113AI-M-02": ("113AI-M", 2, False),
    "113AI-M-03": ("113AI-M", 3, False),
    "113AI-M-04": ("113AI-M", 4, False),
    "113AI-M-05": ("113AI-M", 5, False),
    "113AI-M-06": ("113AI-M", 6, False),
    "113AI-M-07": ("113AI-M", 7, False),
    "113AI-M-08": ("113AI-M", 8, False),
    "113AI-M-09": ("113AI-M", 9, False),
    "113AI-M-10": ("113AI-M", 10, False),
    "113AI-M-11": ("113AI-M", 11, False),
    "113AI-M-12": ("113AI-M", 12, False),
    "113AI-M-13": ("113AI-M", 13, False),
    "113AI-M-14": ("113AI-M", 14, False),
    "113AI-M-15": ("113AI-M", 15, False),
    "113AI-M-16": ("113AI-M", 16, False),
    "113AI-M-17": ("113AI-M", 17, False),
    "113AI-M-18": ("113AI-M", 18, False),
    "113AI-M-19": ("113AI-M", 19, False),
    "113AI-M-20": ("113AI-M", 20, False),
    "113AI-M-21": ("113AI-M", 21, False),
    "113AI-M-22": ("113AI-M", 22, False),
    "113AI-M-23": ("113AI-M", 23, False),
    "113AI-M-24": ("113AI-M", 24, False),
    "113AI-M-25": ("113AI-M", 25, False),
    "113AI-M-30-TEACHER": ("113AI-M", 30, True),
    "113AI-N-01": ("113AI-N", 1, False),
    "113AI-N-02": ("113AI-N", 2, False),
    "113AI-N-03": ("113AI-N", 3, False),
    "113AI-N-04": ("113AI-N", 4, False),
    "113AI-N-05": ("113AI-N", 5, False),
    "113AI-N-06": ("113AI-N", 6, False),
    "113AI-N-07": ("113AI-N", 7, False),
    "113AI-N-08": ("113AI-N", 8, False),
    "113AI-N-09": ("113AI-N", 9, False),
    "113AI-N-10": ("113AI-N", 10, False),
    "113AI-N-11": ("113AI-N", 11, False),
    "113AI-N-12": ("113AI-N", 12, False),
    "113AI-N-13": ("113AI-N", 13, False),
    "113AI-N-14": ("113AI-N", 14, False),
    "113AI-N-15": ("113AI-N", 15, False),
    "113AI-N-16": ("113AI-N", 16, False),
    "113AI-N-17": ("113AI-N", 17, False),
    "113AI-N-18": ("113AI-N", 18, False),
    "113AI-N-19": ("113AI-N", 19, False),
    "113AI-N-20": ("113AI-N", 20, False),
    "113AI-N-21": ("113AI-N", 21, False),
    "113AI-N-22": ("113AI-N", 22, False),
    "113AI-N-24": ("113AI-N", 24, False),
    "113AI-N-30-TEACHER": ("113AI-N", 30, True),
    "113THSD-A16": ("113THSD-A", 16, False),
    "113THSD-C23": ("113THSD-C", 23, False),
    "113THSD-C24": ("113THSD-C", 24, False),
    "113THSD-D26-TEACHER": ("113THSD-D", 26, True),
    "113THSD-F-TEACHER": ("113THSD-F", 99, True),
    "113THSD-G26-TEACHER": ("113THSD-G", 26, True),
    "113THSD-J04": ("113THSD-J", 4, False),
    "113THSD-J25": ("113THSD-J", 25, False),
    "113THSD-O18": ("113THSD-O", 18, False),
    "114THSD-P01": ("114THSD-P", 1, False),
    "114THSD-P02": ("114THSD-P", 2, False),
    "114THSD-P03": ("114THSD-P", 3, False),
    "114THSD-P04": ("114THSD-P", 4, False),
    "114THSD-P06": ("114THSD-P", 6, False),
    "114THSD-P07": ("114THSD-P", 7, False),
    "114THSD-P08": ("114THSD-P", 8, False),
    "114THSD-P09": ("114THSD-P", 9, False),
    "114THSD-P10": ("114THSD-P", 10, False),
    "114THSD-P12": ("114THSD-P", 12, False),
    "114THSD-P16": ("114THSD-P", 16, False),
    "115-A-T": ("115-A", 99, True),
    "115-A01": ("115-A", 1, False),
    "115-A02": ("115-A", 2, False),
    "115-A03": ("115-A", 3, False),
    "115-A04": ("115-A", 4, False),
    "115-A05": ("115-A", 5, False),
    "115-A06": ("115-A", 6, False),
    "115-A07": ("115-A", 7, False),
    "115-A08": ("115-A", 8, False),
    "115-A09": ("115-A", 9, False),
    "115-A10": ("115-A", 10, False),
    "115-A11": ("115-A", 11, False),
    "115-A12": ("115-A", 12, False),
    "115-A13": ("115-A", 13, False),
    "115-A14": ("115-A", 14, False),
    "115-A15": ("115-A", 15, False),
    "115-A16": ("115-A", 16, False),
    "115-A17": ("115-A", 17, False),
    "115-A18": ("115-A", 18, False),
    "115-A19": ("115-A", 19, False),
    "115-A20": ("115-A", 20, False),
    "115-A21": ("115-A", 21, False),
    "115-A22": ("115-A", 22, False),
    "115-A23": ("115-A", 23, False),
    "115-A24": ("115-A", 24, False),
    "115-B-T": ("115-B", 99, True),
    "115-B01": ("115-B", 1, False),
    "115-B02": ("115-B", 2, False),
    "115-B03": ("115-B", 3, False),
    "115-B04": ("115-B", 4, False),
    "115-B05": ("115-B", 5, False),
    "115-B06": ("115-B", 6, False),
    "115-B07": ("115-B", 7, False),
    "115-B08": ("115-B", 8, False),
    "115-B09": ("115-B", 9, False),
    "115-B10": ("115-B", 10, False),
    "115-B11": ("115-B", 11, False),
    "115-B12": ("115-B", 12, False),
    "115-B13": ("115-B", 13, False),
    "115-B14": ("115-B", 14, False),
    "115-B15": ("115-B", 15, False),
    "115-B16": ("115-B", 16, False),
    "115-B17": ("115-B", 17, False),
    "115-B18": ("115-B", 18, False),
    "115-B19": ("115-B", 19, False),
    "115-B20": ("115-B", 20, False),
    "115-B21": ("115-B", 21, False),
    "115-B22": ("115-B", 22, False),
    "115-B23": ("115-B", 23, False),
    "115-B24": ("115-B", 24, False),
    "115-C01": ("115-C", 1, False),
    "115-C02": ("115-C", 2, False),
    "115-C03": ("115-C", 3, False),
    "115-C04": ("115-C", 4, False),
    "115-C05": ("115-C", 5, False),
    "115-C06": ("115-C", 6, False),
    "115-C07": ("115-C", 7, False),
    "115-C08": ("115-C", 8, False),
    "115-C09": ("115-C", 9, False),
    "115-C10": ("115-C", 10, False),
    "115-C11": ("115-C", 11, False),
    "115-C12": ("115-C", 12, False),
    "115-C13": ("115-C", 13, False),
    "115-C14": ("115-C", 14, False),
    "115-C15": ("115-C", 15, False),
    "115-C16": ("115-C", 16, False),
    "115-C17": ("115-C", 17, False),
    "115-C18": ("115-C", 18, False),
    "115-C19": ("115-C", 19, False),
    "115-C20": ("115-C", 20, False),
    "115-C21": ("115-C", 21, False),
    "115-C22": ("115-C", 22, False),
    "115-C23": ("115-C", 23, False),
    "115-C24": ("115-C", 24, False),
    "115-D-T": ("115-D", 99, True),
    "115-D01": ("115-D", 1, False),
    "115-D02": ("115-D", 2, False),
    "115-D03": ("115-D", 3, False),
    "115-D04": ("115-D", 4, False),
    "115-D05": ("115-D", 5, False),
    "115-D06": ("115-D", 6, False),
    "115-D07": ("115-D", 7, False),
    "115-D08": ("115-D", 8, False),
    "115-D09": ("115-D", 9, False),
    "115-D10": ("115-D", 10, False),
    "115-D11": ("115-D", 11, False),
    "115-D12": ("115-D", 12, False),
    "115-D13": ("115-D", 13, False),
    "115-D14": ("115-D", 14, False),
    "115-D15": ("115-D", 15, False),
    "115-D16": ("115-D", 16, False),
    "115-D17": ("115-D", 17, False),
    "115-D18": ("115-D", 18, False),
    "115-D19": ("115-D", 19, False),
    "115-D20": ("115-D", 20, False),
    "115-D21": ("115-D", 21, False),
    "115-D22": ("115-D", 22, False),
    "115-D23": ("115-D", 23, False),
    "115-E-T": ("115-E", 99, True),
    "115-E01": ("115-E", 1, False),
    "115-E02": ("115-E", 2, False),
    "115-E03": ("115-E", 3, False),
    "115-E04": ("115-E", 4, False),
    "115-E05": ("115-E", 5, False),
    "115-E06": ("115-E", 6, False),
    "115-E07": ("115-E", 7, False),
    "115-E08": ("115-E", 8, False),
    "115-E09": ("115-E", 9, False),
    "115-E10": ("115-E", 10, False),
    "115-E11": ("115-E", 11, False),
    "115-E12": ("115-E", 12, False),
    "115-E13": ("115-E", 13, False),
    "115-E14": ("115-E", 14, False),
    "115-E15": ("115-E", 15, False),
    "115-E16": ("115-E", 16, False),
    "115-E17": ("115-E", 17, False),
    "115-E18": ("115-E", 18, False),
    "115-E19": ("115-E", 19, False),
    "115-E20": ("115-E", 20, False),
    "115-E21": ("115-E", 21, False),
    "115-ENG-H01": ("115-ENG-I", 1, False),
    "115-ENG-H02": ("115-ENG-I", 2, False),
    "115-ENG-H03": ("115-ENG-I", 3, False),
    "115-ENG-H04": ("115-ENG-I", 4, False),
    "115-ENG-H05": ("115-ENG-I", 5, False),
    "115-ENG-H06": ("115-ENG-I", 6, False),
    "115-ENG-H07": ("115-ENG-I", 7, False),
    "115-ENG-H08": ("115-ENG-I", 8, False),
    "115-ENG-H09": ("115-ENG-I", 9, False),
    "115-ENG-H10": ("115-ENG-I", 10, False),
    "115-ENG-H11": ("115-ENG-I", 11, False),
    "115-ENG-H12": ("115-ENG-I", 12, False),
    "115-ENG-H13": ("115-ENG-I", 13, False),
    "115-ENG-H14": ("115-ENG-I", 14, False),
    "115-ENG-H15": ("115-ENG-I", 15, False),
    "115-ENG-H16": ("115-ENG-I", 16, False),
    "115-ENG-H17": ("115-ENG-I", 17, False),
    "115-ENG-H18": ("115-ENG-I", 18, False),
    "115-ENG-H19": ("115-ENG-I", 19, False),
    "115-ENG-H20": ("115-ENG-I", 20, False),
    "115-ENG-H21": ("115-ENG-I", 21, False),
    "115-ENG-H22": ("115-ENG-I", 22, False),
    "115-ENG-H23": ("115-ENG-I", 23, False),
    "115-ENG-H24": ("115-ENG-I", 24, False),
    "115-ENG-H25": ("115-ENG-I", 25, False),
    "115-ENG-T": ("115-ENG-I", 99, True),
    "115-F-T": ("115-F", 99, True),
    "115-F01": ("115-F", 1, False),
    "115-F02": ("115-F", 2, False),
    "115-F03": ("115-F", 3, False),
    "115-F04": ("115-F", 4, False),
    "115-F05": ("115-F", 5, False),
    "115-F06": ("115-F", 6, False),
    "115-F07": ("115-F", 7, False),
    "115-F08": ("115-F", 8, False),
    "115-F09": ("115-F", 9, False),
    "115-F10": ("115-F", 10, False),
    "115-F11": ("115-F", 11, False),
    "115-F12": ("115-F", 12, False),
    "115-F13": ("115-F", 13, False),
    "115-F14": ("115-F", 14, False),
    "115-F15": ("115-F", 15, False),
    "115-F16": ("115-F", 16, False),
    "115-F17": ("115-F", 17, False),
    "115-F18": ("115-F", 18, False),
    "115-F19": ("115-F", 19, False),
    "115-F20": ("115-F", 20, False),
    "115-G-T": ("115-G", 99, True),
    "115-G01": ("115-G", 1, False),
    "115-G02": ("115-G", 2, False),
    "115-G03": ("115-G", 3, False),
    "115-G04": ("115-G", 4, False),
    "115-G05": ("115-G", 5, False),
    "115-G06": ("115-G", 6, False),
    "115-G07": ("115-G", 7, False),
    "115-G08": ("115-G", 8, False),
    "115-G09": ("115-G", 9, False),
    "115-G10": ("115-G", 10, False),
    "115-G11": ("115-G", 11, False),
    "115-G12": ("115-G", 12, False),
    "115-G13": ("115-G", 13, False),
    "115-G14": ("115-G", 14, False),
    "115-G15": ("115-G", 15, False),
    "115-G16": ("115-G", 16, False),
    "115-G17": ("115-G", 17, False),
    "115-G18": ("115-G", 18, False),
    "115-G19": ("115-G", 19, False),
    "115-G20": ("115-G", 20, False),
    "115-G21": ("115-G", 21, False),
    "115-H-T": ("115-H", 99, True),
    "115-H01": ("115-H", 1, False),
    "115-H02": ("115-H", 2, False),
    "115-H03": ("115-H", 3, False),
    "115-H04": ("115-H", 4, False),
    "115-H05": ("115-H", 5, False),
    "115-H06": ("115-H", 6, False),
    "115-H07": ("115-H", 7, False),
    "115-H08": ("115-H", 8, False),
    "115-H09": ("115-H", 9, False),
    "115-H10": ("115-H", 10, False),
    "115-H11": ("115-H", 11, False),
    "115-H12": ("115-H", 12, False),
    "115-H13": ("115-H", 13, False),
    "115-H14": ("115-H", 14, False),
    "115-H15": ("115-H", 15, False),
    "115-H16": ("115-H", 16, False),
    "115-H17": ("115-H", 17, False),
    "115-H18": ("115-H", 18, False),
    "115-H19": ("115-H", 19, False),
    "115-H20": ("115-H", 20, False),
    "115-H21": ("115-H", 21, False),
    "115-SCI-M01": ("115-SCI-M", 1, False),
    "115-SCI-M02": ("115-SCI-M", 2, False),
    "115-SCI-M03": ("115-SCI-M", 3, False),
    "115-SCI-M04": ("115-SCI-M", 4, False),
    "115-SCI-M05": ("115-SCI-M", 5, False),
    "115-SCI-M06": ("115-SCI-M", 6, False),
    "115-SCI-M07": ("115-SCI-M", 7, False),
    "115-SCI-M08": ("115-SCI-M", 8, False),
    "115-SCI-M09": ("115-SCI-M", 9, False),
    "115-SCI-M10": ("115-SCI-M", 10, False),
    "115-SCI-M11": ("115-SCI-M", 11, False),
    "115-SCI-M12": ("115-SCI-M", 12, False),
    "115-SCI-M13": ("115-SCI-M", 13, False),
    "115-SCI-M14": ("115-SCI-M", 14, False),
    "115-SCI-M15": ("115-SCI-M", 15, False),
    "115-SCI-M16": ("115-SCI-M", 16, False),
    "115-SCI-M17": ("115-SCI-M", 17, False),
    "115-SCI-M18": ("115-SCI-M", 18, False),
    "115-SCI-M19": ("115-SCI-M", 19, False),
    "115-SCI-M20": ("115-SCI-M", 20, False),
    "115-SCI-M21": ("115-SCI-M", 21, False),
    "115-SCI-M22": ("115-SCI-M", 22, False),
    "115-SCI-M23": ("115-SCI-M", 23, False),
    "115-SCI-M24": ("115-SCI-M", 24, False),
    "115-SCI-M25": ("115-SCI-M", 25, False),
    "115-SCI-M26": ("115-SCI-M", 26, False),
    "115-SCI-T": ("115-SCI-M", 99, True),
}
PRO10_GROUPS = sorted({group for group, _, _ in PRO10_ASSETS.values()})
PRO10_CLASS_LABELS = {
    "113AI-K": "601 班", "113AI-L": "602 班", "113AI-M": "603 班", "113AI-N": "604 班",
    "115-A": "101 班", "115-B": "102 班", "115-C": "103 班", "115-D": "104 班",
    "115-E": "201 班", "115-F": "202 班", "115-G": "203 班", "115-H": "204 班",
    "115-ENG-I": "英語教室", "115-SCI-M": "自然教室（中年級）",
}


MERGED_THSD_GROUPS = frozenset({"113THSD-A", "113THSD-C", "113THSD-D", "113THSD-F", "113THSD-G", "113THSD-J", "113THSD-O", "114THSD-P"})


def pro_cart_label(group):
    if group in MERGED_THSD_GROUPS:
        return "115-P"
    return PRO10_CLASS_LABELS.get(group, group)


def cart_display_order():
    rooms_last = ("115-ENG-I", "115-SCI-M")
    labels = [label for _, label, _ in CARTS]
    labels.extend(pro_cart_label(group) for group in PRO10_GROUPS if group not in rooms_last)
    labels.append(OTHER)
    labels.extend(pro_cart_label(group) for group in rooms_last if group in PRO10_GROUPS)
    order = list(dict.fromkeys(labels))
    grade_six = [f"{n} 班" for n in range(601, 605) if f"{n} 班" in order]
    if "204 班" in order:
        for label in grade_six:
            order.remove(label)
        after_204 = order.index("204 班") + 1
        order[after_204:after_204] = grade_six
    if "115-P" in order:
        order.remove("115-P")
        order.append("115-P")
    return order


def is_ipad10(hardware):
    values = (str(hardware.get(k) or "").strip() for k in ("model", "modelIdentifier", "modelNumber"))
    return any(re.fullmatch(r"iPad\s*\(?10(?:th)?\s*generation\)?(?:\s*\(?(?:Wi-Fi|Cellular|Wi-Fi\s*\+\s*Cellular)\)?)?", v, re.I)
               or v.upper() in {"A2696", "A2757", "A2777", "A3162"} for v in values)


def inventory_key(username: str, name: str, hardware=None):
    """Only known, exact cart-slot inventory labels can enter a public export."""
    slots = set()
    for value in (username, name):
        value = str(value or "").strip().upper()
        if hardware is not None and is_ipad10(hardware) and value in PRO10_ASSETS:
            group, slot, teacher = PRO10_ASSETS[value]
            slots.add((f"PRO10-{group}", pro_cart_label(group), "teacher" if teacher else "other", slot))
        for prefix, label, kind in CARTS:
            match = re.fullmatch(rf"(?:(?:115)?MTES[-_])?{re.escape(prefix)}[-_]([0-9]{{1,3}})", value)
            if match and 1 <= int(match.group(1)) <= 99:
                slots.add((prefix, label, kind, int(match.group(1))))
    return next(iter(slots)) if len(slots) == 1 else None


def public_inventory(devs):
    """Reject unmatched, conflicting, and duplicate positions without logging raw names."""
    bins = {}
    for x in devs:
        g, ul = x.get("general") or {}, x.get("userAndLocation") or {}
        if g.get("managed") is not True:
            continue
        key = inventory_key(ul.get("username"), g.get("displayName"), x.get("hardware") or {})
        if key is not None:
            bins.setdefault(key, []).append(x)
    return [(k, records[0]) for k, records in bins.items() if len(records) == 1]


def is_night(t: dt.datetime):
    hm = t.astimezone(TPE).timetuple()[3:5]
    if NIGHT_START <= NIGHT_END:
        return NIGHT_START <= hm < NIGHT_END
    return hm >= NIGHT_START or hm < NIGHT_END  # 例如 22:00～06:00 跨過午夜


def night_date(t: dt.datetime):
    """這筆回報屬於哪一晚：跨午夜的時段（例如 22:00～06:00）算到隔天。"""
    local = t.astimezone(TPE)
    if NIGHT_START > NIGHT_END and local.timetuple()[3:5] >= NIGHT_START:
        local += dt.timedelta(days=1)
    return local.strftime("%Y-%m-%d")


def charged_since(hist, since_iso, rise=2):
    """從某次回報之後，電量有沒有比途中最低點高出 rise% 以上（代表有接上充電）。"""
    t0 = parse_time(since_iso)
    low = None
    for t, b in hist:
        if parse_time(t) < t0:
            continue
        if low is not None and b >= low + rise:
            return True
        low = b if low is None else min(low, b)
    return False


def build(devs, prev, now):
    prev_by_id = {str(d["id"]): d for d in prev.get("devices", [])}
    cutoff = now - dt.timedelta(days=HISTORY_DAYS)
    out = []
    for (cart, cart_label, kind, slot), x in public_inventory(devs):
        g, h = x.get("general") or {}, x.get("hardware") or {}
        did = f"{cart}-{slot:02d}"
        bat = h.get("batteryLevel")
        if not isinstance(bat, (int, float)) or isinstance(bat, bool) or not 0 <= bat <= 100:
            bat = None
        rep = parse_time(g.get("lastInventoryUpdateDate"))

        previous_device = prev_by_id.get(did)
        # 群組更名時沿用同一台設備的歷史電量。
        if previous_device is None and cart == "PRO10-115-ENG-I":
            previous_device = prev_by_id.get(f"PRO10-115-ENG-H-{slot:02d}")
            if previous_device is None and slot == 99:
                previous_device = prev_by_id.get("PRO10-115-ENG-99")
        if previous_device is None and did == "PRO10-115-SCI-M-99":
            previous_device = prev_by_id.get("PRO10-115-SCI-99")
        hist = [list(p) for p in (previous_device or {}).get("history", [])]
        if rep and bat is not None and all(p[0] != iso(rep) for p in hist):
            hist.append([iso(rep), bat])
        # 依時間排好：Jamf 偶爾會把「回報時間」倒回比較舊的一筆，不排序的話最新一筆會算錯
        uniq = {p[0]: p for p in hist if parse_time(p[0]) and parse_time(p[0]) >= cutoff}  # 同一時間只留一筆
        hist = sorted(uniq.values(), key=lambda p: parse_time(p[0]))[-HISTORY_MAX:]

        flags = []
        night_of = None  # 「半夜沒充飽」是哪一晚（台灣日期），每晚各提醒一次
        age_h = (now - rep).total_seconds() / 3600 if rep else None
        if bat is not None:
            if bat < CRITICAL:
                flags.append("critical")
            elif bat < LOW:
                flags.append("low")
        if age_h is None or age_h > STALE_HOURS:
            flags.append("stale")
        if kind == "student":
            # 半夜（預設 00:00–07:30）回報時電量還不到 80% → 很可能整晚沒充到電
            recent_night = [p for p in hist if is_night(parse_time(p[0]))
                            and (now - parse_time(p[0])).total_seconds() < 20 * 3600]
            # 但之後若已回升到 80% 以上，或半夜之後電量開始往上升（線重新插好、有在充），就不必再追
            if recent_night and recent_night[-1][1] < NIGHT_FULL and hist[-1][1] < NIGHT_FULL \
                    and not charged_since(hist, recent_night[-1][0]):
                flags.append("night")
                night_of = night_date(parse_time(recent_night[-1][0]))
            # 跟「至少 2 小時前」的那次回報比：兩次都低於 50%，而且沒有回升
            # （回報間隔不固定，所以找「至少 2 小時前」的那一筆來比，不只比相鄰兩次）
            if len(hist) >= 2:
                t2, b2 = parse_time(hist[-1][0]), hist[-1][1]
                older = [p for p in hist[:-1] if (t2 - parse_time(p[0])).total_seconds() >= 2 * 3600]
                if older:
                    b1 = older[-1][1]
                    if b1 < LOW and b2 < LOW and b2 <= b1 + 2:
                        flags.append("persist")
        trend = None
        if len(hist) >= 2 and rep and hist[-1][0] == iso(rep):
            trend = hist[-1][1] - hist[-2][1]

        name = did
        slot_label = None
        if cart.startswith("PRO10-"):
            group = cart.removeprefix("PRO10-")
            if group in MERGED_THSD_GROUPS:
                slot_label = f"{group.rsplit('-', 1)[1]}{slot:02d}"
            name = f"{cart_label} {slot_label or f'{slot:02d}'} 號"
            if kind == "teacher":
                name += "（教師機）"
        out.append({
            "id": did, "name": name, "cart": cart, "cartLabel": cart_label,
            "displayName": str(g.get("displayName") or "").strip() or None,
            "serialNumber": str(h.get("serialNumber") or g.get("serialNumber") or "").strip() or None,
            "kind": kind, "slot": slot, "battery": bat,
            **({"slotLabel": slot_label} if slot_label else {}),
            "reportedAt": iso(rep), "trend": trend,
            "flags": flags, "nightOf": night_of, "history": hist,
        })
    return out


def summarize(devices):
    s = {"total": len(devices)}
    for f in ("critical", "low", "night", "persist", "stale"):
        s[f] = sum(1 for d in devices if f in d["flags"])
    s["needCheck"] = sum(1 for d in devices if d["kind"] == "student" and "stale" not in d["flags"] and
                         any(f in d["flags"] for f in ("critical", "low", "night", "persist")))
    return s


ALERT_FLAGS = ("critical", "night", "persist")


def alert_tags(d):
    """這台現在要通知的標記；「半夜沒充飽」帶上是哪一晚，例如 night@2026-11-27。"""
    tags = {f for f in d["flags"] if f in ALERT_FLAGS and f != "night"}
    if "night" in d["flags"]:
        tags.add("night@" + (d.get("nightOf") or ""))
    return tags


def notify(devices, prev, now, *, allow_webhook=True):
    """同一台平板出現「新的」問題標記才推播。

    alerted 記的是每台「已經通知過的標記」，例如 {"123": "critical,night@2026-11-27"}。
    平板每小時回報一次也不會重複通知；某個標記解除後又出現，才會再通知。
    「半夜沒充飽」每晚各算一次：前一晚通知過、隔天半夜還是沒充飽，會再提醒一次。
    """
    hook = os.environ.get("GCHAT_WEBHOOK") if allow_webhook else None
    by_id = {d["id"]: d for d in devices}
    known = {}
    for k, v in prev.get("alerted", {}).items():
        d = by_id.get(k)
        if not d:
            continue
        cur = alert_tags(d)
        if re.match(r"\d{4}-", str(v)):
            # 舊格式（記回報時間）：當作現在的標記都通知過了，避免改版後一次重推；
            # 「連續低電量」是這版才修好的判斷，第一次出現仍要通知
            known[k] = cur - {"persist"}
        else:
            old = set(filter(None, str(v).split(",")))
            if "night" in old:  # 沒有日期的舊寫法：當作這一晚已經通知過
                old = (old - {"night"}) | {t for t in cur if t.startswith("night@")}
            known[k] = old & cur  # 已解除的標記拿掉，之後再出現會再通知
    fresh = []
    for d in devices:
        if (d["kind"] == "student" and d["reportedAt"] and "stale" not in d["flags"]
                and alert_tags(d) - known.get(d["id"], set())):
            fresh.append(d)
    if hook and fresh:
        reason = {"critical": "電量危險", "night": "半夜沒充飽", "persist": "連續低電量"}
        batch = sorted(fresh, key=lambda d: (d["cart"], d["slot"] or 0))[:30]
        lines = [f"🔋 *平板電量警示*（{now.astimezone(TPE):%m/%d %H:%M}）本次列出 {len(batch)} 台需要檢查的平板："]
        for d in batch:
            tags = "、".join(reason[f] for f in d["flags"] if f in reason)
            lines.append(f"• {d['cartLabel']} {d['slot'] or ''} 號（{d['name']}）{d['battery']}%｜{tags}")
        site = os.environ.get("SITE_URL")
        if site:
            lines.append(f"👉 監控後台：{site}")
        try:
            req = urllib.request.Request(hook, method="POST", data=json.dumps({"text": chr(10).join(lines)}).encode(),
                                         headers={"Content-Type": "application/json; charset=UTF-8"})
            urllib.request.urlopen(req, timeout=20).read()
            for d in batch:  # 只記實際列出的平板；其餘留待下一輪推播
                known[d["id"]] = known.get(d["id"], set()) | alert_tags(d)
            log(f"已推播 {len(batch)} 台，另有 {len(fresh) - len(batch)} 台待下次推播")
        except Exception as e:  # 推播失敗不影響後台更新
            log("推播失敗：", type(e).__name__)
    # 只保留還有問題標記的平板，避免紀錄無限長大
    return {k: ",".join(sorted(v)) for k, v in known.items() if v}


def load_previous(path):
    """讀取並檢查上一輪資料；損壞或缺失時停止，避免以空資料覆蓋歷史。"""
    with open(path, encoding="utf-8") as f:
        prev = json.load(f)
    if not isinstance(prev, dict) or not parse_time(prev.get("generatedAt")):
        raise ValueError("上一輪資料缺少有效的產生時間")
    devices, alerted = prev.get("devices"), prev.get("alerted")
    if not isinstance(devices, list) or not isinstance(alerted, dict):
        raise ValueError("上一輪資料缺少裝置清單或通知狀態")
    if any(not isinstance(d, dict) or "id" not in d or not isinstance(d.get("history"), list) for d in devices):
        raise ValueError("上一輪裝置紀錄格式不正確")
    return prev


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--prev", default="prev.json")
    ap.add_argument("--out", default="site/data.json")
    ap.add_argument("--config", default=None, help="預設是專案根目錄的 config.json")
    a = ap.parse_args()
    load_config(a.config)
    try:
        prev = load_previous(a.prev)
    except (OSError, ValueError, TypeError) as e:
        raise SystemExit(f"無法使用上一輪資料，為保護紀錄已停止更新：{e}") from e
    now = dt.datetime.now(UTC)
    first_deployment = prev.get("generatedAt") == "1970-01-01T00:00:00Z"
    url = (os.environ.get("JAMF_URL") or "").strip()
    parsed = urllib.parse.urlsplit(url)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise SystemExit("JAMF_URL 請使用 Jamf Pro 的 HTTPS 站台根網址，不含 /api。")
    jamf = Jamf(url)
    try:
        devs = jamf.login_and_fetch()
    finally:
        jamf.logout()
    last_cmd = parse_time(prev.get("inventoryCommandAt"))

    devices = build(devs, prev, now)
    if not devices:
        raise SystemExit("沒有可公開的設備代碼，已停止，不會以空資料覆蓋歷史。")
    log(f"符合公開代碼：{len(devices)} 台；未輸出：{len(devs) - len(devices)} 台")
    data = {
        "generatedAt": iso(now),
        "school": CFG.get("school", {}),
        "thresholds": {"low": LOW, "critical": CRITICAL, "nightFull": NIGHT_FULL, "staleHours": STALE_HOURS,
                       "nightStart": "%02d:%02d" % NIGHT_START, "nightEnd": "%02d:%02d" % NIGHT_END},
        "carts": cart_display_order(),
        "summary": summarize(devices),
        "devices": devices,
        "alerted": notify(devices, prev, now, allow_webhook=not first_deployment),
        "inventoryCommandAt": iso(last_cmd),
    }
    os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    log("完成：", json.dumps(data["summary"], ensure_ascii=False))


if __name__ == "__main__":
    main()
