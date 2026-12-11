#!/usr/bin/env python3
"""BytePlus CDN 只讀檢查：不送出任何清除，只呼叫 List／Describe API。

回答四個問題，作為「BytePlus 依環境精準清除」設計的依據：
  1. 帳號下每個網域的 PrimaryOrigin，能不能對應到各環境的 S3 bucket
  2. ListCdnDomains 的 PrimaryOrigin 篩選是完全比對、前綴比對、包含比對，還是被忽略
  3. 刷新額度的實際值（DescribeContentQuota）
  4. 最近 7 天目錄刷新（refresh_dir）的每日用量

任何「結果可能不完整或無法判定」的情況都會印出原因並讓 exit code 非零，
避免把不完整的資料當成結論。

輸出原則（Actions log 可能被很多人看到）：
  - 只印診斷需要、而且已知安全的值（網域、origin 主機、狀態、時間、數字）
  - 結構不明的資料只印欄位名稱與型別，不印值
  - 網址一律去掉 query；BytePlus 的 AK／SK 用 ::add-mask:: 遮蔽

用法：PYTHONPATH=<publish_tools 目錄> python byteplus_inspect.py
憑證沿用 byteplus_cdn_purge.py 的讀法（BYTEPLUS_CDN_API_CREDENTIALS 等環境變數）。
"""

import collections
import datetime as dt
import json
import re
import sys
import time
import uuid
from urllib.parse import urlsplit

import requests

from byteplus_cdn_purge import BytePlusCDNClient, _resolve_byteplus_credentials

# 只允許讀取類 API；任何 Submit／Update／Delete 都會在送出前被擋下
READ_ONLY_ACTIONS = {"ListCdnDomains", "DescribeContentQuota", "DescribeContentTasks"}
LIST_KEYS = ("Data", "Domains", "Tasks", "Items", "List", "Records", "TaskList", "DomainList")
PAGE_SIZE = 100
MAX_PAGES = 30  # 安全上限：資料異常多時不無限翻頁，超過就標示不完整
TASK_LOOKBACK_DAYS = 7
CLOCK_SKEW = 300  # 判斷「晚於查詢結束時間」時容許的時鐘誤差（秒）
TZ_TW = dt.timezone(dt.timedelta(hours=8))

# 各環境 S3 bucket（對照 setup-branch-env 的 S3_URL；dev 與 main 共用 download-5gdev）
ENV_BUCKETS = {
    "download-5gdev": "dev/main",
    "download-5gdemo": "demo",
    "download-5guat": "uat",
    "download-5gstage": "stage",
    "download-5g": "prod",
}
# virtual-hosted／website 端點：<bucket>.s3.amazonaws.com、<bucket>.s3.<region>.amazonaws.com、
# <bucket>.s3-<region>.amazonaws.com、<bucket>.s3-website[.-]<region>.amazonaws.com
S3_VHOST = re.compile(r"^(?P<bucket>[a-z0-9.-]+?)\.s3(?:[.-][a-z0-9-]+)*\.amazonaws\.com(?:\.cn)?$")
# path-style：s3.<region>.amazonaws.com/<bucket>
S3_PATH_HOST = re.compile(r"^s3(?:[.-][a-z0-9-]+)*\.amazonaws\.com(?:\.cn)?$")
URL_QUERY = re.compile(r"((?:[a-z][a-z0-9+.-]*:)?//[^\s?#\"']*)[?#][^\s\"']*", re.I)
URL_USERINFO = re.compile(r"((?:[a-z][a-z0-9+.-]*:)?//)[^\s/@\"']+@", re.I)
SENSITIVE_KEY = re.compile(r"key|secret|token|passw|credential|auth|sign|cookie", re.I)
NON_DIR_TASK_TYPES = {"refresh_file", "refresh_url", "refresh_regex", "file", "url", "regex", "preload"}

DIR_TASK_TYPES = {"refresh_dir", "dir"}
STATUS_KEYS = ("Status", "TaskStatus", "State", "status")
TIME_KEYS = ("CreateTime", "CreatedAt", "createTime", "SubmitTime")
TYPE_KEYS = ("TaskType", "Type", "taskType")

# 結果不完整或無法判定的原因；有任何一筆，exit code 就非零
INCOMPLETE = []


def incomplete(reason):
    reason = safe_text(reason)
    print(f"  ! 不完整：{reason}")
    INCOMPLETE.append(reason)


def safe_text(value):
    """網址去掉帳密、query 與 fragment。只用在本程式組出來的文字與網址類欄位；
    API 回傳的自由文字（錯誤說明等）一律不輸出。"""
    s = URL_USERINFO.sub(r"\1<redacted>@", str(value))
    return URL_QUERY.sub(r"\1?<redacted>", s)


def shape(obj, depth=0):
    """只印結構（欄位名稱與型別），不印值。"""
    if depth > 4:
        return type(obj).__name__
    if isinstance(obj, dict):
        return {k: shape(v, depth + 1) for k, v in obj.items()}
    if isinstance(obj, list):
        return [shape(obj[0], depth + 1)] if obj else []
    return type(obj).__name__


def call(client, action, body):
    if action not in READ_ONLY_ACTIONS:
        raise RuntimeError(f"refusing non read-only action: {action}")
    try:
        return client._request(action, body)
    except requests.HTTPError as e:
        resp = e.response
        status = getattr(resp, "status_code", "?")
        code = rid = ""
        try:
            meta = resp.json().get("ResponseMetadata", {})
            err = meta.get("Error") or {}
            code = err.get("Code") or err.get("CodeN") or ""
            rid = meta.get("RequestId", "")
        except Exception:
            pass
        # 不輸出遠端的錯誤說明（可能回顯憑證）；錯誤碼與 RequestId 已足夠查詢
        raise RuntimeError(f"{action}: HTTP {status} code={safe_code(code)} RequestId={safe_code(rid)}") from None
    except RuntimeError as e:
        # _request 對 API 錯誤丟出 "API Error: <code> - <message>"，只保留錯誤碼
        m = re.match(r"API Error: (\S+)", str(e))
        raise RuntimeError(f"{action}: API error code={safe_code(m.group(1) if m else '?')}") from None


def safe_code(value):
    """錯誤碼、RequestId 只允許常見字元，其餘一律遮掉。"""
    v = str(value)
    return v if re.fullmatch(r"[A-Za-z0-9_.:-]{0,80}", v) else "<unrecognized>"


def first_of(d, *keys):
    for k in keys:
        if isinstance(d, dict) and d.get(k) not in (None, ""):
            return d.get(k)
    return None


def extract_list(resp, action):
    """回傳 (result, items)。只有在「確定是空結果」時才回傳空清單；
    找不到已知清單欄位、或 Total=0 卻有其他非空清單，都印出結構並丟例外。"""
    result = resp.get("Result") if isinstance(resp, dict) else None
    if not isinstance(result, dict):
        print(f"  {action} 回應結構：{json.dumps(shape(resp), ensure_ascii=False)}")
        raise RuntimeError(f"{action}: 找不到 Result")
    known = [k for k in LIST_KEYS if isinstance(result.get(k), list)]
    nonempty = [k for k, v in result.items() if isinstance(v, list) and v]
    if len(known) == 1 and set(nonempty) <= set(known):
        return result, result[known[0]]
    if not nonempty and (known or result.get("Total") == 0):
        return result, []
    print(f"  {action} Result 結構：{json.dumps(shape(result), ensure_ascii=False)}")
    raise RuntimeError(f"{action}: 無法辨識清單欄位（已知：{', '.join(LIST_KEYS)}）")


def fetch_all(client, action, body, label):
    """翻完所有頁，翻到空頁或累計數達到 Total 為止（不假設伺服器採用要求的頁大小）。
    提前空頁、重複頁、累計數與 Total 不符、超過 MAX_PAGES，都標示不完整。"""
    items_all = []
    total = None
    seen_ids = set()
    for page in range(1, MAX_PAGES + 1):
        result, items = extract_list(call(client, action, dict(body, PageNum=page, PageSize=PAGE_SIZE)), action)
        total = result.get("Total") if isinstance(result.get("Total"), int) else total
        if not items:
            if total is not None and len(items_all) != total:
                incomplete(f"{label}: 第 {page} 頁是空的，但只讀到 {len(items_all)} 筆，Total={total}")
            return items_all, total
        ids = [record_id(it) for it in items]
        overlap = [i for i in ids if i in seen_ids]
        if overlap:
            incomplete(f"{label}: 第 {page} 頁有 {len(overlap)} 筆與前面重複，伺服器翻頁結果不可信")
            return items_all, total
        seen_ids.update(ids)
        items_all.extend(items)
        if total is not None and len(items_all) >= total:
            if len(items_all) > total:
                incomplete(f"{label}: 讀到 {len(items_all)} 筆，多於 Total={total}")
            return items_all, total
    incomplete(f"{label}: 已讀 {MAX_PAGES} 頁（{len(items_all)} 筆）仍未結束，Total={total}")
    return items_all, total


def record_id(item):
    """跨頁比對用的識別值：網域名稱、任務 ID，都沒有就用整筆內容。"""
    for k in ("Domain", "domain", "TaskID", "TaskId", "Id"):
        if isinstance(item, dict) and item.get(k):
            extra = first_of(item, "Url", "URL", "url") or ""
            return f"{k}={item[k]}|{extra}"
    return json.dumps(item, sort_keys=True, default=str)


def bucket_of(origin):
    """只認得出明確的 S3 端點格式；自訂網域、IP 一律回 None（無法確認）。"""
    s = str(origin).strip()
    parts = urlsplit(s if "//" in s[:12] else f"//{s}")
    host = (parts.hostname or "").lower()
    m = S3_VHOST.match(host)
    if m:
        return m.group("bucket")
    if S3_PATH_HOST.match(host):
        seg = parts.path.strip("/").split("/")[0]
        return seg.lower() or None
    return None


def origin_host(origin):
    """origin 只顯示主機（與 path-style 的 bucket 段），不顯示帳密、query。"""
    s = str(origin).strip()
    parts = urlsplit(s if "//" in s[:12] else f"//{s}")
    host = parts.hostname or "(無法解析)"
    if S3_PATH_HOST.match(host):
        seg = parts.path.strip("/").split("/")[0]
        return f"{host}/{seg}" if seg else host
    return host


def env_of_origin(origin):
    return ENV_BUCKETS.get(bucket_of(origin) or "")


def domain_name(item):
    return str(first_of(item, "Domain", "domain", "DomainName") or "")


def domain_origins(item):
    """回傳 (位址清單, 無法辨識的項目數)。物件只取已知的位址欄位，不把整個物件轉成字串。"""
    raw = first_of(item, "PrimaryOrigin", "primaryOrigin", "PrimaryOrigins")
    raw = raw if isinstance(raw, list) else ([] if raw is None else [raw])
    found, unknown = [], 0
    for o in raw:
        if isinstance(o, str):
            found.append(o)
        elif isinstance(o, dict) and isinstance(first_of(o, "Address", "Host", "Domain", "Origin"), str):
            found.append(first_of(o, "Address", "Host", "Domain", "Origin"))
        else:
            unknown += 1
    return found, unknown


def header(title):
    print(f"\n{'=' * 72}\n{title}\n{'=' * 72}")


def section_domains(client):
    header("1. ListCdnDomains：每個網域與 PrimaryOrigin")
    items, total = fetch_all(client, "ListCdnDomains", {}, "ListCdnDomains")
    print(f"Total={total}, fetched={len(items)}")
    if not items:
        raise RuntimeError("帳號下沒有任何網域，或憑證看不到網域")

    keys = sorted({k for it in items for k in it})
    print(f"欄位名稱：{', '.join(keys)}")
    print(f"與 origin 相關的欄位：{', '.join(k for k in keys if 'origin' in k.lower()) or '(無)'}")

    print("\n網域 | 狀態 | 服務類型 | 服務區域 | PrimaryOrigin -> S3 bucket / 環境")
    rows = []
    for it in items:
        domain, (origins, unknown) = domain_name(it), domain_origins(it)
        rows.append((domain, origins))
        # 每個 origin 各自標示 bucket／環境，避免部分命中被看成整個網域都屬於該環境
        per_origin = [f"{origin_host(o)} -> {bucket_of(o) or '?'} / {env_of_origin(o) or '?'}" for o in origins]
        print(f"  {domain or '(無法辨識)'} | {first_of(it, 'Status', 'status')} | "
              f"{first_of(it, 'ServiceType')} | {first_of(it, 'ServiceRegion')} | "
              f"{'; '.join(per_origin) or '-'}")
        if unknown:
            incomplete(f"網域 {domain or '(無名稱)'} 有 {unknown} 個 PrimaryOrigin 項目無法辨識，"
                       f"結構：{json.dumps(shape(it.get('PrimaryOrigin')), ensure_ascii=False)}")
        if not domain or not origins:
            incomplete(f"網域 {domain or '(無名稱)'} 缺少可辨識的名稱或 PrimaryOrigin，"
                       f"結構：{json.dumps(shape(it), ensure_ascii=False)}")

    print("\n第一筆的結構（只列欄位與型別，不列值）：")
    print(json.dumps(shape(items[0]), ensure_ascii=False, indent=2))
    return rows


def query_filter(client, value, label):
    items, _ = fetch_all(client, "ListCdnDomains", {"PrimaryOrigin": value}, f"PrimaryOrigin 篩選（{label}）")
    return {domain_name(it) for it in items}


def section_origin_filter(client, rows):
    header("2. PrimaryOrigin 篩選：完全比對、前綴比對、包含比對，還是被忽略")
    all_domains = {d for d, _ in rows}

    # 負對照：一定不存在的值。回傳全部網域代表 API 忽略了這個參數（這本身就是答案）
    bogus = f"no-such-origin-{uuid.uuid4().hex[:8]}.invalid"
    got = query_filter(client, bogus, "負對照")
    print(f"[負對照] PrimaryOrigin={bogus} -> 回傳 {len(got)} 筆")
    if got and got == all_domains:
        print("結論：API 忽略 PrimaryOrigin 參數（不能用它在伺服器端挑網域，只能列出全部後自己比對）")
        return
    if got:
        incomplete(f"API 對不存在的值仍回傳 {len(got)} 筆（不是全部），行為無法判定")
        return

    origins = sorted({o for _, os_ in rows for o in os_ if env_of_origin(o)})
    if not origins:
        origins = sorted({o for _, os_ in rows for o in os_})[:5]
        print("沒有 origin 對得上已知 bucket，改用前幾個 origin 測試")
    if not origins:
        incomplete("沒有任何 PrimaryOrigin 可以拿來測試篩選")
        return

    # 每種候選語意各自預測每次查詢該回傳哪些網域，用所有觀測結果淘汰不符的候選
    def predict(mode, probe):
        test = {
            "完全比對": lambda o: o == probe,
            "前綴比對": lambda o: o.startswith(probe),
            "包含比對": lambda o: probe in o,
        }[mode]
        return {d for d, os_ in rows if any(test(o) for o in os_)}

    candidates = {"完全比對", "前綴比對", "包含比對"}
    incomplete_before = len(INCOMPLETE)
    for origin in origins:
        head = origin.split(".")[0]
        mid = head[len("download-"):] if head.startswith("download-") else head[1:]
        probes = [("完整值", origin)]
        probes += [(lbl, p) for lbl, p in (("前段", head), ("中段", mid)) if p and p != origin]
        print(f"\n--- origin：{origin_host(origin)}")
        for label, probe in probes:
            got = query_filter(client, probe, label)
            fits = {m for m in candidates if predict(m, probe) == got}
            shown = origin_host(probe) if label == "完整值" else safe_text(probe)
            print(f"  [{label}] PrimaryOrigin={shown}  API={sorted(got)}  "
                  f"符合的候選：{', '.join(sorted(fits)) or '(都不符合)'}")
            candidates &= fits

    if len(INCOMPLETE) > incomplete_before:
        incomplete("部分篩選查詢的結果不完整，不下比對方式的結論")
    elif len(candidates) == 1:
        print(f"\n結論：{candidates.pop()}")
    elif not candidates:
        incomplete("觀測結果不符合完全／前綴／包含任何一種比對方式")
    else:
        incomplete(f"觀測結果無法區分：{', '.join(sorted(candidates))}")


def redact(obj):
    """名稱像機密的欄位整個遮掉；字串值去掉網址帳密與 query。只用在已知不含自由文字的回應（額度）。"""
    if isinstance(obj, dict):
        return {k: ("***" if SENSITIVE_KEY.search(str(k)) else redact(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact(v) for v in obj]
    if isinstance(obj, str):
        return safe_text(obj)
    return obj


def section_quota(client):
    header("3. DescribeContentQuota：刷新／預熱的實際額度")
    resp = call(client, "DescribeContentQuota", {})
    result = resp.get("Result") if isinstance(resp, dict) else None
    # 額度回應只有數字與類型名稱，整份（遮蔽後）印出，由人判讀哪個是目錄刷新額度
    print(json.dumps(redact(result), ensure_ascii=False, indent=2))

    def has_number(obj):
        if isinstance(obj, bool):
            return False
        if isinstance(obj, (int, float)):
            return True
        if isinstance(obj, str):
            return obj.strip().isdigit()
        if isinstance(obj, dict):
            return any(has_number(v) for v in obj.values())
        if isinstance(obj, list):
            return any(has_number(v) for v in obj)
        return False

    if not has_number(result):
        incomplete("DescribeContentQuota 沒有任何數值，無法得知額度")
    elif not re.search(r"dir", json.dumps(result), re.I):
        incomplete("DescribeContentQuota 找不到和目錄（dir）相關的欄位或類型，請人工確認哪個是目錄刷新額度")


def parse_time(value):
    """回傳 (時間, 有沒有時區)。支援 Unix 秒／毫秒、ISO 8601；解析不了回 (None, False)。
    沒有時區的字串先以 UTC+8 計，但會回報有幾筆時區未知。"""
    if value in (None, ""):
        return None, False
    try:
        n = int(value)
        return dt.datetime.fromtimestamp(n / 1000 if n > 10**11 else n, dt.timezone.utc), True
    except (TypeError, ValueError, OSError, OverflowError):
        pass
    try:
        t = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None, False
    if t.tzinfo:
        return t, True
    return t.replace(tzinfo=TZ_TW), False


def task_urls(task):
    """一筆任務可能帶多個目錄；有清單就逐一計算。"""
    many = first_of(task, "UrlList", "Urls", "URLs")
    if isinstance(many, list):
        return [str(u) for u in many]
    one = first_of(task, "Url", "URL", "url")
    return [str(one)] if one else []


def section_dir_usage(client):
    header(f"4. DescribeContentTasks：最近 {TASK_LOOKBACK_DAYS} 天的目錄刷新用量")
    now = time.time()
    since = dt.datetime.fromtimestamp(now - TASK_LOOKBACK_DAYS * 86400, dt.timezone.utc)
    until = dt.datetime.fromtimestamp(now + CLOCK_SKEW, dt.timezone.utc)
    base = {"TaskType": "refresh_dir"}
    ranged = dict(base, StartTime=int(since.timestamp()), EndTime=int(now))
    try:
        tasks, _ = fetch_all(client, "DescribeContentTasks", ranged, "DescribeContentTasks")
        used_range = True
        print(f"查詢條件：TaskType=refresh_dir，StartTime／EndTime = 最近 {TASK_LOOKBACK_DAYS} 天"
              "（API 是否真的套用時間條件，請對照下面的資料時間範圍）")
    except RuntimeError as e:
        print(f"帶 StartTime／EndTime 失敗（{safe_text(e)}），改用 API 預設區間")
        tasks, _ = fetch_all(client, "DescribeContentTasks", base, "DescribeContentTasks(預設區間)")
        used_range = False

    print(f"取得 {len(tasks)} 筆任務")
    if not tasks:
        print("API 回傳 0 筆。若 API 實際上忽略了時間條件並改用較短的預設區間，這不代表 7 天內都沒有目錄刷新。")
        if not used_range:
            incomplete("預設區間沒有資料，無法確認最近 7 天是否真的沒有目錄刷新")
        return
    print(f"欄位名稱：{', '.join(sorted({k for t in tasks for k in t}))}")

    per_day = collections.defaultdict(lambda: {"tasks": 0, "dirs": 0, "status": collections.Counter()})
    times = []
    excluded = collections.Counter()
    problems = collections.Counter()
    untyped = 0
    for t in tasks:
        ttype = first_of(t, *TYPE_KEYS)
        tnorm = str(ttype).lower() if ttype is not None else None
        if tnorm in NON_DIR_TASK_TYPES:
            excluded[f"非目錄刷新（{ttype}）"] += 1
            continue
        if tnorm is not None and tnorm not in DIR_TASK_TYPES:
            problems[f"任務類型無法辨識（{safe_code(ttype)}），已排除"] += 1
            continue
        if tnorm is None:
            untyped += 1
        when, has_tz = parse_time(first_of(t, *TIME_KEYS))
        if when is None:
            problems["建立時間無法解析，已排除"] += 1
            continue
        if not has_tz:
            problems["建立時間沒有時區，以 UTC+8 計"] += 1
        times.append(when)
        if when < since:
            excluded[f"早於 {TASK_LOOKBACK_DAYS} 天"] += 1
            continue
        if when > until:
            problems["建立時間晚於查詢結束時間，已排除"] += 1
            continue
        urls = task_urls(t)
        if not urls:
            problems["沒有目錄網址欄位，目錄數以 1 計"] += 1
        status = first_of(t, *STATUS_KEYS)
        if status is None:
            problems["狀態欄位無法辨識（已計入用量）"] += 1
        bucket = per_day[when.astimezone(TZ_TW).strftime("%Y-%m-%d")]
        bucket["tasks"] += 1
        bucket["dirs"] += max(1, len(urls))
        bucket["status"][safe_code(status) if status is not None else "?"] += 1

    if times:
        print(f"資料時間範圍(UTC+8)：{min(times).astimezone(TZ_TW):%Y-%m-%d %H:%M} ～ "
              f"{max(times).astimezone(TZ_TW):%Y-%m-%d %H:%M}")
    for reason, n in excluded.items():
        print(f"已排除 {n} 筆：{reason}")
    for reason, n in problems.items():
        incomplete(f"{n} 筆{reason}")
    if untyped:
        print(f"{untyped} 筆沒有任務類型欄位，依查詢條件 TaskType=refresh_dir 視為目錄刷新")
        if any(r.startswith("非目錄刷新") for r in excluded):
            incomplete("同一批資料裡有非目錄刷新的任務，代表 API 沒有套用類型條件；"
                       f"那 {untyped} 筆沒有類型的任務是否為目錄刷新無法確認")
    if not used_range and (not times or min(times) > since):
        incomplete(f"預設區間的資料沒有涵蓋完整 {TASK_LOOKBACK_DAYS} 天，用量可能少算")

    print("\n日期(UTC+8) | 任務數 | 目錄數 | 狀態分布")
    for day in sorted(per_day):
        b = per_day[day]
        print(f"  {day} | {b['tasks']} | {b['dirs']} | {dict(b['status'])}")

    print("\n最近 5 筆（只列安全欄位）：")
    for t in tasks[:5]:
        when, _ = parse_time(first_of(t, *TIME_KEYS))
        when_text = when.astimezone(TZ_TW).strftime("%Y-%m-%d %H:%M") if when else "(時間無法解析)"
        urls = ", ".join(safe_text(u) for u in task_urls(t)[:3]) or "-"
        print(f"  {urls} | {safe_code(first_of(t, *TYPE_KEYS))} | "
              f"{safe_code(first_of(t, *STATUS_KEYS))} | {when_text}")


def main():
    ak, sk = _resolve_byteplus_credentials()
    # GitHub 只遮蔽完整的 secret 字串；AK、SK 單獨出現（例如錯誤訊息）也要遮
    print(f"::add-mask::{ak}")
    print(f"::add-mask::{sk}")
    client = BytePlusCDNClient(ak, sk)
    failed = []
    rows = []

    def domains():
        rows.extend(section_domains(client))

    def origin_filter():
        if not rows:
            raise RuntimeError("沒有網域資料，無法測試篩選")
        section_origin_filter(client, rows)

    for name, fn in (
        ("domains", domains),
        ("origin-filter", origin_filter),
        ("quota", lambda: section_quota(client)),
        ("dir-usage", lambda: section_dir_usage(client)),
    ):
        try:
            fn()
        except Exception as e:  # 單一段落失敗不影響其他段落，最後統一回報
            print(f"\n  ! {name} 失敗：{type(e).__name__}: {safe_text(e)[:300]}")
            failed.append(name)

    header("結果")
    print(f"失敗段落：{', '.join(failed) or '無'}")
    print("不完整／無法判定：" + ("\n  - " + "\n  - ".join(INCOMPLETE) if INCOMPLETE else "無"))
    return 1 if failed or INCOMPLETE else 0


if __name__ == "__main__":
    sys.exit(main())
