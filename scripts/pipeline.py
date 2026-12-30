#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
壹家电视 tv-web 纯数据规则包自动编译 / 校验 / 发布脚本（GPL-3.0）。

流程（与 App 端 TvWebCloudUpdater / TvWebValidator / TvWebHotUpdatePolicy 完全对齐）：
1. 读取 upstream-tv-web/js/cctv/tv2.yml（或 tv2.json），复刻上游 huo.js 的 URL 规范化规则；
2. 应用我们的 overlay（分组改名、屏蔽/增补频道、自有 url_mapping.json）；
3. 按 App 端同款规则严格校验（总数/央视组/卫视组不得低于种子 50%、无空台名、非法 URL<=5%）；
4. 计算数据指纹，数据有变化才自增我们自己的单调版本号（与上游版本号解耦）；
5. 只打包 3 个白名单 JSON：update.json、js/cctv/tv2.json、config/url_mapping.json；
6. 先上传版本化 zip 到 R2，再上传 tv-web/update.json 配置，并做线上回读校验。

用法:
  python3 scripts/pipeline.py --upload        # 执行完整编译校验并上传 R2
  python3 scripts/pipeline.py                 # 仅本地编译校验与产物生成（不联网）
"""
import argparse
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.parse
import zipfile

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UPSTREAM_DIR = os.path.join(ROOT, "upstream-tv-web")
OVERLAY_DIR = os.path.join(ROOT, "overlay")
STATE_FILE = os.path.join(ROOT, "state.json")
BUILD_DIR = os.path.join(ROOT, "build")
DIST_DIR = os.path.join(ROOT, "dist")

BASE_URL = os.environ.get("TVWEB_BASE_URL", "https://oneiptvapk.alibabagroup.de5.net").rstrip("/")
MIN_RATIO = 0.5
MAX_INVALID_URL_RATIO = 0.05


def huo_transform_url(url: str):
    """复刻上游 huo.js 规则：过滤 huya.com 条目；去掉 URL 中 tv-web/ 之前的前缀。"""
    if not isinstance(url, str):
        return url
    if re.match(r"^https://www\.huya\.com", url, re.IGNORECASE):
        return None
    low = url.lower()
    idx = low.find("tv-web/")
    if idx != -1:
        url = url[idx + len("tv-web/"):]
    # 壹家电视 App 兼容规范化：上游相对入口 js/tv/<site>/live.html?query ->
    # live_com.html?script=js/tv/<site>/live.js&query（sctv 脚本名为 sctv.js），否则 App 无法解析
    m = re.match(r"^js/tv/([^/]+)/live\.html(?:\?(.*))?$", url)
    if m:
        site = m.group(1)
        query = m.group(2) or ""
        script = "js/tv/sctv/sctv.js" if site == "sctv" else f"js/tv/{site}/live.js"
        return f"live_com.html?script={script}" + (f"&{query}" if query else "")
    return url


def load_upstream_tv2():
    yml_path = os.path.join(UPSTREAM_DIR, "js", "cctv", "tv2.yml")
    json_path = os.path.join(UPSTREAM_DIR, "js", "cctv", "tv2.json")
    if os.path.isfile(yml_path) and os.path.getsize(yml_path) > 0:
        with io.open(yml_path, encoding="utf-8") as f:
            doc = yaml.safe_load(f)
        groups = doc.get("data", []) if isinstance(doc, dict) else []
    elif os.path.isfile(json_path) and os.path.getsize(json_path) > 0:
        with io.open(json_path, encoding="utf-8") as f:
            doc = json.load(f)
        groups = doc.get("data", []) if isinstance(doc, dict) else []
    else:
        raise RuntimeError("upstream-tv-web missing both js/cctv/tv2.yml and tv2.json")

    # huo.js 规则 + 清理空分组
    out = []
    for g in groups:
        if not isinstance(g, dict):
            continue
        vods = []
        for v in (g.get("vods") or []):
            if not isinstance(v, dict):
                continue
            nv = dict(v)
            if isinstance(nv.get("url"), str):
                transformed = huo_transform_url(nv["url"])
                if transformed is None:
                    continue
                nv["url"] = transformed
            vods.append(nv)
        if vods:
            ng = dict(g)
            ng["vods"] = vods
            out.append(ng)
    return out


def apply_overlay(groups, overlay):
    name_override = overlay.get("group_name_overrides", {})
    block = overlay.get("block_channel_names", {})
    extra = overlay.get("extra_channels", {})
    for g in groups:
        tag = str(g.get("tag", "")).strip()
        if tag in name_override:
            g["name"] = name_override[tag]
        vods = list(g.get("vods") or [])
        blocked = set(block.get(tag, []))
        if blocked:
            vods = [v for v in vods if v.get("name") not in blocked]
        existing = {v.get("name") for v in vods}
        for ev in extra.get(tag, []):
            if ev.get("name") not in existing:
                vods.append(dict(ev))
                existing.add(ev.get("name"))
        if not vods:
            raise RuntimeError(f"overlay 处理后分组 {tag} 为空")
        g["vods"] = vods
    return groups


def is_allowed_channel_url(url):
    if not isinstance(url, str):
        return False
    return url.startswith("http://") or url.startswith("https://") or url.startswith("live.html?") or url.startswith("live_com.html?")


def validate_tv2(groups, baseline):
    if not groups:
        raise RuntimeError("数据校验失败：分组为空")
    if any(not g.get("vods") for g in groups):
        raise RuntimeError("数据校验失败：存在 vods 为空的分组")
    total = sum(len(g.get("vods") or []) for g in groups)
    if total < baseline["total"] * MIN_RATIO:
        raise RuntimeError(f"数据校验失败：总频道数 {total} 低于种子 {baseline['total']} 的 50%")
    if len(groups) < max(1, int(baseline.get("groups", 0) * MIN_RATIO)):
        raise RuntimeError(f"数据校验失败：分组数 {len(groups)} 异常减少（种子 {baseline.get('groups')}）")
    cctv = sum(len(g.get("vods") or []) for g in groups if "cctv" in str(g.get("tag", "")))
    if baseline["cctv"] > 0 and cctv < baseline["cctv"] * MIN_RATIO:
        raise RuntimeError(f"数据校验失败：cctv 系分组频道数 {cctv} 低于种子 {baseline['cctv']} 的 50%")
    ws = sum(len(g.get("vods") or []) for g in groups if g.get("tag") == "ws")
    if baseline["ws"] > 0 and ws < baseline["ws"] * MIN_RATIO:
        raise RuntimeError(f"数据校验失败：ws 分组频道数 {ws} 低于种子 {baseline['ws']} 的 50%")
    all_vods = [v for g in groups for v in (g.get("vods") or [])]
    if any(not str(v.get("name", "")).strip() for v in all_vods):
        raise RuntimeError("数据校验失败：存在名称为空的频道")
    bad = sum(1 for v in all_vods if not is_allowed_channel_url(v.get("url")))
    if bad / total > MAX_INVALID_URL_RATIO:
        raise RuntimeError(f"数据校验失败：非法 URL 比例 {bad}/{total} 超过 5%")
    return {"total": total, "groups": len(groups), "cctv": cctv, "ws": ws, "badUrls": bad}


def upload_r2(local_path, key, content_type, cache_control, acc, tok, bucket):
    escaped_key = urllib.parse.quote(key, safe="")
    api_url = f"https://api.cloudflare.com/client/v4/accounts/{acc}/r2/buckets/{bucket}/objects/{escaped_key}"
    hf = tempfile.NamedTemporaryFile("w", delete=False, encoding="utf-8")
    hf.write(f"Authorization: Bearer {tok}\n")
    hf.close()
    try:
        cmd = [
            "curl", "-sS", "--fail-with-body", "--max-time", "180",
            "-H", f"@{hf.name}",
            "-H", f"Content-Type: {content_type}",
            "-H", f"Cache-Control: {cache_control}",
            "-X", "PUT",
            "--data-binary", f"@{local_path}",
            api_url,
        ]
        r = subprocess.run(cmd, capture_output=True, timeout=200)
        if r.returncode != 0:
            raise RuntimeError(f"R2 PUT {key} curl failed rc={r.returncode}: {r.stderr.decode('utf-8', errors='replace')[:200]}")
        try:
            j = json.loads(r.stdout.decode("utf-8", errors="replace"))
        except Exception:
            raise RuntimeError(f"R2 PUT {key} non-JSON response: {r.stdout[:200]}")
        if j.get("success") is not True:
            raise RuntimeError(f"R2 PUT {key} failed: {j.get('errors')}")
        size = os.path.getsize(local_path)
        remote_size = int((j.get("result") or {}).get("size", 0) or 0)
        if remote_size != size:
            raise RuntimeError(f"R2 PUT {key} size mismatch local={size} remote={remote_size}")
        return j
    finally:
        try:
            os.remove(hf.name)
        except Exception:
            pass


def curl_text(url):
    r = subprocess.run(["curl", "-sS", "--fail", "--max-time", "45", url], capture_output=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError(f"curl GET failed {url}: {r.stderr.decode('utf-8', errors='replace')[:200]}")
    return r.stdout.decode("utf-8", errors="replace")


def curl_head_len(url):
    r = subprocess.run(["curl", "-sS", "-I", "-L", "--max-time", "45", "-w", "\nHTTP=%{http_code}", url], capture_output=True, timeout=60)
    txt = r.stdout.decode("utf-8", errors="replace")
    code = txt.split("HTTP=")[-1].strip()
    clen = None
    for line in txt.splitlines():
        if line.lower().startswith("content-length:"):
            clen = int(line.split(":", 1)[1].strip())
    return code, clen


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--upload", action="store_true", help="校验通过且数据有变化时上传到 R2")
    ap.add_argument("--force-version", action="store_true", help="即使数据指纹未变也强制发新版本（仅调试）")
    args = ap.parse_args()

    overlay = json.loads(io.open(os.path.join(OVERLAY_DIR, "overlay.json"), encoding="utf-8").read())
    url_mapping_raw = io.open(os.path.join(OVERLAY_DIR, "url_mapping.json"), encoding="utf-8").read()
    url_mapping_bytes = json.dumps(json.loads(url_mapping_raw), ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    groups = load_upstream_tv2()
    groups = apply_overlay(groups, overlay)
    stats = validate_tv2(groups, overlay["baseline"])
    tv2_bytes = json.dumps({"data": groups}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    data_hash = hashlib.sha256()
    data_hash.update(tv2_bytes)
    data_hash.update(b"\n")
    data_hash.update(url_mapping_bytes)
    data_hash_hex = data_hash.hexdigest()
    print(f"[pipeline] merged stats: {json.dumps(stats, ensure_ascii=False)}", flush=True)

    upstream_sha = os.environ.get("UPSTREAM_SHA", "").strip()
    if not upstream_sha:
        try:
            upstream_sha = io.open(os.path.join(ROOT, ".upstream_sha"), encoding="utf-8").read().strip()
        except Exception:
            upstream_sha = ""
    state = {}
    if os.path.isfile(STATE_FILE):
        state = json.loads(io.open(STATE_FILE, encoding="utf-8").read())
    state.setdefault("ourVersion", 63)
    state.setdefault("dataHash", "")
    state.setdefault("upstreamSha", "")

    os.makedirs(BUILD_DIR, exist_ok=True)
    os.makedirs(DIST_DIR, exist_ok=True)
    io.open(os.path.join(BUILD_DIR, "tv2.json"), "wb").write(tv2_bytes)
    io.open(os.path.join(BUILD_DIR, "url_mapping.json"), "wb").write(url_mapping_bytes)

    changed = args.force_version or data_hash_hex != state.get("dataHash", "")
    if not changed:
        print("[pipeline] NO_DATA_CHANGE (data hash unchanged, skip publishing)", flush=True)
        if upstream_sha and state.get("upstreamSha") != upstream_sha:
            state["upstreamSha"] = upstream_sha
            io.open(STATE_FILE, "w", encoding="utf-8").write(json.dumps(state, ensure_ascii=False, indent=2) + "\n")
        print(f"PUBLISHED=false\nNEW_VERSION={state.get('ourVersion', 63)}")
        return 0

    new_version = int(state.get("ourVersion", 63)) + 1
    zip_key = f"tv-web-v{new_version}.zip"
    zip_url = f"{BASE_URL}/{zip_key}"
    update_obj = {"res": {"skipFirst": False, "update": True, "url": zip_url, "version": new_version}}
    update_bytes = json.dumps(update_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    zip_path = os.path.join(BUILD_DIR, zip_key)
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as z:
        for name, data in [
            ("update.json", update_bytes),
            ("js/cctv/tv2.json", tv2_bytes),
            ("config/url_mapping.json", url_mapping_bytes),
        ]:
            zi = zipfile.ZipInfo(name, date_time=(2020, 1, 1, 0, 0, 0))
            zi.compress_type = zipfile.ZIP_DEFLATED
            zi.external_attr = 0o644 << 16
            z.writestr(zi, data)
    update_cfg_path = os.path.join(DIST_DIR, "update.json")
    io.open(update_cfg_path, "wb").write(update_bytes)
    print(f"[pipeline] prepared version={new_version} zip={zip_key} size={os.path.getsize(zip_path)} bytes", flush=True)

    if not args.upload:
        print("PUBLISHED=false (dry-run no --upload)")
        print(f"NEW_VERSION={new_version}")
        return 0

    acc = os.environ.get("R2_ACCOUNT_ID", "").strip()
    tok = os.environ.get("R2_API_TOKEN", "").strip()
    bucket = os.environ.get("R2_BUCKET", "oneiptvapk").strip() or "oneiptvapk"
    if not acc or not tok:
        raise RuntimeError("R2_ACCOUNT_ID / R2_API_TOKEN 未设置（GitHub Secrets 或环境变量）")

    upload_r2(zip_path, zip_key, "application/zip", "public, max-age=31536000, immutable", acc, tok, bucket)
    print(f"[pipeline] uploaded zip {zip_key}", flush=True)
    upload_r2(update_cfg_path, "tv-web/update.json", "application/json; charset=utf-8", "no-cache, max-age=60", acc, tok, bucket)
    print("[pipeline] uploaded config tv-web/update.json", flush=True)

    # 线上回读校验
    ts = int(__import__("time").time())
    remote_text = curl_text(f"{BASE_URL}/tv-web/update.json?t={ts}")
    remote = json.loads(remote_text)
    if (remote.get("res") or {}).get("version") != new_version or (remote.get("res") or {}).get("url") != zip_url:
        raise RuntimeError(f"线上 config 回读不一致: {remote_text[:300]}")
    code, clen = curl_head_len(zip_url)
    if code != "200" or clen != os.path.getsize(zip_path):
        raise RuntimeError(f"线上 zip 校验失败: HTTP={code} len={clen} local={os.path.getsize(zip_path)}")

    state["ourVersion"] = new_version
    state["dataHash"] = data_hash_hex
    if upstream_sha:
        state["upstreamSha"] = upstream_sha
    state["publishedAtUtc"] = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    io.open(STATE_FILE, "w", encoding="utf-8").write(json.dumps(state, ensure_ascii=False, indent=2) + "\n")
    print(f"[pipeline] verified online ok; state updated to version={new_version}", flush=True)
    print("PUBLISHED=true")
    print(f"NEW_VERSION={new_version}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        print(f"[pipeline] ERROR: {e}", file=sys.stderr)
        sys.exit(1)
