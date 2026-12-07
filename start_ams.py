#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
start_ams.py —— START 福利中心 AMS 接口直连（查任务 / 查状态 / 领奖励）

这是「接口路线」的验证产物，不依赖浏览器，只要一个有效的 start_token。

已验证能力：
    query_tasks   ✅ 拉任务清单
    query_status  ✅ 批量查任务状态
    provide       ✅ 领取已完成任务（按 status=2 过滤后提交）
    report_ad     ✅ APP 身份下伪造 vid 也记账（网页版身份会被静默忽略）
    watch         ✅ 一条命令完成看视频上报 + 领取（端到端积分已实测到账）

用法：
    python start_ams.py tasks     # 列出任务清单（网页版）
    python start_ams.py status    # 列出任务状态
    python start_ams.py claim     # 领取所有已完成任务
    python start_ams.py claim --dry-run   # 只看会领哪些，不提交
    python start_ams.py --app tasks      # APP 版任务集（含看视频 + 安卓专属）
    python start_ams.py --app watch      # 自动看完视频并领积分（每日 3 次）

--app 用 app_client.json 里的 APP 版 start_client_header 换掉网页版身份，
服务端据此下发 APP 任务，并放行 report_ad 的伪造 vid。凭证只在本地，勿提交。

凭证来源（按优先级）：
    1. --token 参数
    2. 环境变量 START_TOKEN
    3. 同目录 session_backup.json 里的 start_token cookie

注意：start_token 等同于账号登录态，不要提交、不要外传。
"""
import argparse
import json
import os
import random
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent

AMS_URL = "https://comm.ams.game.qq.com/ams/ame/amesvr"

# AMS 活动配置（来自 H5 内联 svip-tasks-ams-conf，线上固定）
ACTIVITY_ID = 535535
SDID = "d360519db9f36845a6b9fd3c88cc9384"
FLOW_QUERY_TASKS = 928412
FLOW_QUERY_STATUS = 928413
FLOW_PROVIDE = 928414
FLOW_REPORT_AD = 928416

CLIENT_VERSION = "0.10.200.19305"

# provide 返回码（已实测）
CODE_OK = 0
CODE_REPEAT = 31106       # 重复领取
CODE_NOT_QUALIFIED = 31163  # 不符合领取资格

CODE_MEANING = {
    CODE_OK: "成功",
    CODE_REPEAT: "重复领取",
    CODE_NOT_QUALIFIED: "不符合领取资格",
}

# task_status → 人话。语义来自 H5 源码 Task.vue，
# 不是靠猜：4/5 是「会员门槛未满足」，不是「已完成待领」。
STATUS_TEXT = {
    0: "未开始",
    1: "去完成",
    2: "已完成待领",
    3: "已领取",
    4: "会员门槛",
    5: "会员门槛",
}


def csrf_token(skey):
    """复刻 H5 的 ameCSRFToken()：djb2(skey) & 0x7fffffff。

    没有 skey 时 H5 用 "a1b2c3" 兜底。注意别直接写 5381——那是 djb2 的初始值，
    服务端会当成没带 g_tk 而报 "no g_tk"。
    """
    h = 5381
    for ch in (skey or "a1b2c3"):
        h = (h + ((h << 5) & 0xFFFFFFFF) + ord(ch)) & 0xFFFFFFFF
    if h >= 0x80000000:
        h -= 0x100000000
    return h & 0x7FFFFFFF


def load_credentials(token=None, use_app=False):
    """返回 (start_token, openid, cookie_header, skey, client_version)。

    use_app=True 时换上 APP 客户端身份（start_client_header + 版本号），
    服务端据此下发 APP 版任务集（含「每天看视频」和安卓专属任务）。
    身份来自 app_client.json，由 MuMu 里 APP 的 WebView cookie 库导出；
    未登录也会生成，与账号无关。默认 False，保持网页版行为不变。
    """
    backup = BASE_DIR / "session_backup.json"
    cookies = []
    if backup.exists():
        cookies = json.loads(backup.read_text(encoding="utf-8")).get("cookies", [])
    by_name = {c.get("name"): c.get("value", "") for c in cookies}

    if not token:
        token = os.environ.get("START_TOKEN", "").strip()
    if not token:
        token = by_name.get("start_token", "")
    if not token:
        sys.exit("没有 start_token：请先跑 python main.py login，或给 --token / START_TOKEN")

    openid = by_name.get("openid") or "unknown"
    skey = by_name.get("skey") or ""
    cookie_header = "; ".join(
        "%s=%s" % (c.get("name"), c.get("value", ""))
        for c in cookies if c.get("name")
    )

    version = CLIENT_VERSION
    if use_app:
        app_file = BASE_DIR / "app_client.json"
        if not app_file.exists():
            sys.exit("缺少 app_client.json：需先从 APP 导出 start_client_header")
        app = json.loads(app_file.read_text(encoding="utf-8"))
        header = app.get("header", "")
        if not header:
            sys.exit("app_client.json 里 header 为空")
        import re
        if re.search(r"(?:^|;\s*)start_client_header=", cookie_header):
            cookie_header = re.sub(
                r"start_client_header=[^;]*", "start_client_header=" + header, cookie_header
            )
        else:
            cookie_header += "; start_client_header=" + header
        version = app.get("version") or version

    return token, openid, cookie_header, skey, version


def ams(flow_id, data, creds, timeout=20):
    """调一次 AMS flow。

    踩过的坑（缺一条就报错）：
      - body 必须是 form-urlencoded，否则 no g_tk
      - g_tk 只要非空即可，服务端不校验内容
      - iActivityId / iFlowId / sSDID / sServiceType 必须同时出现在 query string
    """
    token, openid, cookie_header, skey, version = creds
    tag = "AMS-MILO-%d-%d-%s-%d-%s" % (
        ACTIVITY_ID, flow_id, openid, int(time.time() * 1000),
        "".join(random.choices("abcdef0123456789", k=6)),
    )
    query = {
        "sServiceType": "start",
        "sServiceDepartment": "group_l",
        "sSDID": SDID,
        "iActivityId": ACTIVITY_ID,
        "sMiloTag": tag,
    }
    body = {
        "g_tk": csrf_token(skey),
        "e_code": 0,
        "g_code": 0,
        "returnCodec": "utf8",
        "sServiceType": "start",
        "iActivityId": ACTIVITY_ID,
        "iFlowId": flow_id,
        "start_token": token,
        "start_client_version": version,
    }
    body.update(data)

    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "Origin": "https://my.start.qq.com",
        "Referer": "https://my.start.qq.com/",
        "User-Agent": "Mozilla/5.0 (Linux; Android 13) STARTCGPhone/%s" % version,
    }
    if cookie_header:
        headers["Cookie"] = cookie_header

    req = urllib.request.Request(
        AMS_URL + "?" + urllib.parse.urlencode(query),
        data=urllib.parse.urlencode(body).encode(),
        headers=headers,
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def unwrap(res):
    """剥掉 AMS 外层，返回 (是否成功, 业务数据, 可读消息)。"""
    if res.get("ret") == "-201":
        return False, None, "接口限流（目前访问人数过多），等 30~60 秒再试"

    mod = res.get("modRet") or {}
    jdata = mod.get("jData") or {}
    code = jdata.get("code")

    if code != CODE_OK:
        msg = urllib.parse.unquote(jdata.get("message") or "")
        return False, None, "%s(%s)" % (CODE_MEANING.get(code, msg or "失败"), code)

    return True, jdata.get("data"), "ok"


def flatten_tasks(data):
    """把 groups[].task_list[] 摊平成列表，含 sub_tasks。"""
    out = []
    for group in data.get("groups") or []:
        gname = (group.get("group") or {}).get("name", "")
        for task in group.get("task_list") or []:
            task["_group"] = gname
            out.append(task)
            for sub in task.get("sub_tasks") or []:
                sub["_group"] = gname
                sub["_parent"] = task.get("task_id")
                out.append(sub)
    return out


def cmd_tasks(creds, args):
    ok, data, msg = unwrap(ams(FLOW_QUERY_TASKS, {}, creds))
    if not ok:
        sys.exit("拉任务清单失败：%s" % msg)

    tasks = flatten_tasks(data)
    print("共 %d 条任务" % len(tasks))
    current = None
    for t in tasks:
        if t["_group"] != current:
            current = t["_group"]
            print("\n## %s" % current)
        mark = "  └" if t.get("_parent") else " -"
        print("%s [%s] %s  +%s  (%s)" % (
            mark, t.get("task_id"), t.get("task_name", "")[:36],
            t.get("jifen"), t.get("task_type"),
        ))
    return 0


def fetch_status(creds, task_ids):
    ok, data, msg = unwrap(ams(
        FLOW_QUERY_STATUS,
        {"act_version": 1, "act_list": ",".join(task_ids)},
        creds,
    ))
    if not ok:
        sys.exit("查任务状态失败：%s" % msg)
    return data or {}


def claimable_ids(status):
    """从任务状态里挑出「此刻确实能领」的 task_id。

    判定按 H5 源码的 task_status 语义：

        1  去完成    → 未完成，不能领
        2  已完成待领 → **普通任务唯一可领状态**
        3  已领取    → 已领过；只有 watch_ads 这种可多次领的，
                      在 receive_count < receive_limit 时还能再领
        4/5 会员门槛 → 需开通 VIP/SVIP，提交必返 31163，一律跳过

    两个坑都踩过，别再走回头路：
      - 单看 `receive_available > 0` 会误判会员门槛任务（它也返回 1），
        实测提交「今日登录」直接 31163；所以 4/5 必须靠 task_status 排除。
      - 单看 `task_status == 2` 会漏掉 watch_ads 第 2、3 次领取，
        那条领过第一次后状态就是 3；所以要额外看剩余次数。
    """
    picked = []
    for tid, v in status.items():
        ts = v.get("task_status")
        td = v.get("task_data") or {}
        if ts == 2:
            picked.append(tid)
            continue
        if ts == 3:
            # 只有「可多次领 + 还有剩余次数 + 当前确实攒出一份」才算能领。
            # 少了 receive_available 这个条件，刚上报前就提交会白挨一次 31163。
            limit = int(td.get("receive_limit") or 0)
            count = int(td.get("receive_count") or 0)
            avail = int(td.get("receive_available") or 0)
            if avail > 0 and limit and count < limit:
                picked.append(tid)
    return picked


def provide(creds, ids):
    """提交领取，返回 (成功领到的 id 列表, [(id, 失败原因)])。

    provide 是「全有或全无」：只要混进一条不够格的（SVIP 门槛、已领满），
    整批都会返回 31163 / 31106。所以批次失败时退回逐条提交——能领的领掉，
    领不了的按原因列出来，不让一条门槛任务拖死整批。
    """
    if not ids:
        return [], []
    ok, _, msg = unwrap(ams(FLOW_PROVIDE, {"act_list": ",".join(ids)}, creds))
    if ok:
        return list(ids), []
    if len(ids) == 1:
        return [], [(ids[0], msg)]
    done, failed = [], []
    for tid in ids:
        ok1, _, msg1 = unwrap(ams(FLOW_PROVIDE, {"act_list": tid}, creds))
        if ok1:
            done.append(tid)
        else:
            failed.append((tid, msg1))
        time.sleep(0.5)  # 逐条补发，间隔一下避开 -201 限流
    return done, failed


def cmd_status(creds, args):
    ok, data, msg = unwrap(ams(FLOW_QUERY_TASKS, {}, creds))
    if not ok:
        sys.exit("拉任务清单失败：%s" % msg)

    tasks = flatten_tasks(data)
    status = fetch_status(creds, [t["task_id"] for t in tasks])

    print("%-22s %-8s %-6s %s" % ("task_id", "状态", "可领", "任务名"))
    for t in tasks:
        tid = t["task_id"]
        st = status.get(tid) or {}
        td = st.get("task_data") or {}
        print("%-22s %-8s %-6s %s" % (
            tid,
            STATUS_TEXT.get(st.get("task_status"), st.get("task_status", "-")),
            td.get("receive_available", "-"),
            t.get("task_name", "")[:30],
        ))
    return 0


def start_sec_id():
    """复刻原生 f.o.n.e0.b.c()：秒级时间戳 + md5 尾巴。
    report_ad 的 ts 参数，纯本地可算，与广告无关。
    """
    import hashlib
    sec = int(time.time())
    md5 = hashlib.md5(("start-" + str(sec)).encode()).hexdigest()
    n = int(md5[-2:], 16)
    return str(sec) + ("000" + str(n))[-3:]


def cmd_watch(creds, args):
    """自动完成「每天看视频」：按剩余次数上报 report_ad，再统一领取。

    APP 版身份下服务端不校验 vid 真伪（实测伪造 vid 也记账），
    因此无需真实播放广告。默认 vid 用时间戳伪造，可用 --vid 覆盖。
    每轮上报后复查 total_completed，避免重复计数或限流空跑。
    """
    if not creds[4] or "0.10.200" not in creds[4]:
        print("提示：看视频任务需要 APP 客户端身份，建议加 --app（当前 version=%s）" % creds[4])

    # 拉取任务清单，定位 watch_ads 任务
    ok, data, msg = unwrap(ams(FLOW_QUERY_TASKS, {}, creds))
    if not ok:
        sys.exit("拉任务清单失败：%s" % msg)
    ad_tasks = [t for t in flatten_tasks(data) if t.get("task_type") == "watch_ads"]
    if not ad_tasks:
        print("当前任务集里没有看视频任务（是不是忘了 --app？）")
        return 0
    task = ad_tasks[0]
    tid = task["task_id"]

    def snapshot():
        status = fetch_status(creds, [tid])
        v = status.get(tid) or {}
        td = v.get("task_data") or {}
        return v, td

    _, td = snapshot()
    limit = int(td.get("receive_limit") or 3)
    received = int(td.get("receive_count") or 0)
    print("看视频任务 %s：今日已领 %d/%d 次" % (tid, received, limit))

    # 当天还能领几次 = 上限 - 已领。注意别用 total_completed，
    # 它在领满后会被服务端重置为 0，会误判成还能继续上报。
    rounds = max(0, limit - received)
    if rounds == 0:
        print("今日已领满，无需上报。")
        return 0
    if args.dry_run:
        print("--dry-run：将上报 %d 次，不提交。" % rounds)
        return 0

    # 每次上报的目标是让 receive_available 从 0 变 1（产生一次可领），
    # 领掉后归 0，再报下一次。上报 -> 领取 -> 再上报，循环 rounds 轮。
    for i in range(rounds):
        payload = {
            "task_id": tid,
            "vid": args.vid or str(int(time.time() * 1000)) + "000",
            "action": "watch_ad",
            "ts": start_sec_id(),
        }
        ok, _, msg = unwrap(ams(FLOW_REPORT_AD, payload, creds))
        if not ok:
            print("第 %d 次上报失败：%s（停止，避免限流空跑）" % (i + 1, msg))
            break
        time.sleep(1)
        # 复查是否真记账：看 receive_available 是否变为可领
        _, td2 = snapshot()
        avail = int(td2.get("receive_available") or 0)
        recv2 = int(td2.get("receive_count") or 0)
        print("第 %d 次上报：receive_available=%d receive_count=%d" % (i + 1, avail, recv2))
        if not avail and recv2 <= received:
            print("上报未被记账，停止（该客户端身份下 vid 可能被校验）。")
            break
        received = recv2
        time.sleep(1)  # 轻微间隔，避开 -201 限流

    # 领取：provide 每次只发一份奖励，看视频可领多次，
    # 所以要循环领到 receive_available=0（或到达 receive_limit）。
    # 判定用 claimable_ids（receive_available>0 且未领满），不要用 task_status。
    all_tasks = flatten_tasks(data)
    all_ids = [t["task_id"] for t in all_tasks]
    name_map = {t["task_id"]: t.get("task_name", "") or t["task_id"] for t in all_tasks}
    total_claimed = 0
    total_failed = []
    for _ in range(10):  # 防御上限，正常最多 3 轮
        status = fetch_status(creds, all_ids)
        claimable = claimable_ids(status)
        if not claimable:
            break
        done, failed = provide(creds, claimable)
        for tid in done:
            name = name_map.get(tid, tid)
            total_claimed += 1
            print("领取 +1 项：%s" % name)
        total_failed.extend(failed)
        if not done or failed:
            break
        time.sleep(1)
    if total_claimed == 0 and not total_failed:
        print("没有可领取的任务。")
    elif total_failed:
        print("共领取 %d 次奖励；以下任务提交失败：%s" % (
            total_claimed,
            "、".join("%s(%s)" % (name_map.get(t, t), why) for t, why in total_failed),
        ))
    else:
        print("共领取 %d 次奖励。" % total_claimed)
    return 0


def cmd_claim(creds, args):
    ok, data, msg = unwrap(ams(FLOW_QUERY_TASKS, {}, creds))
    if not ok:
        sys.exit("拉任务清单失败：%s" % msg)

    tasks = flatten_tasks(data)
    status = fetch_status(creds, [t["task_id"] for t in tasks])

    # 按 receive_available>0 且未领满筛选，不看 task_status（见 claimable_ids 注释）。
    claimable = claimable_ids(status)

    if not claimable:
        print("今天没有可领取的任务。")
        return 0

    name_of = {t["task_id"]: t.get("task_name", "") for t in tasks}
    print("可领取 %d 项：" % len(claimable))
    for tid in claimable:
        print("  - %s  %s" % (tid, name_of.get(tid, "")[:36]))

    if args.dry_run:
        print("\n--dry-run：不提交。")
        return 0

    done, failed = provide(creds, claimable)
    if done:
        print("\n领取成功 %d 项：" % len(done))
        for tid in done:
            print("  - %s  %s" % (tid, name_of.get(tid, "")[:36]))
    if failed:
        print("\n未能领取 %d 项：" % len(failed))
        for tid, why in failed:
            print("  - %s  %s —— %s" % (tid, name_of.get(tid, "")[:36], why))
    return 0 if done else 1


def main():
    parser = argparse.ArgumentParser(
        description="START 福利中心 AMS 接口直连（查任务/查状态/领奖励）"
    )
    parser.add_argument("--token", help="直接指定 start_token（默认读 session_backup.json）")
    parser.add_argument(
        "--app", action="store_true",
        help="用 APP 客户端身份（app_client.json），下发含看视频的 APP 版任务集",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("tasks", help="列出任务清单")
    sub.add_parser("status", help="列出任务状态")
    p_watch = sub.add_parser("watch", help="自动完成看视频任务并领取（需 --app）")
    p_watch.add_argument("--vid", help="指定广告 vid（默认伪造；一般无需给）")
    p_watch.add_argument("--dry-run", action="store_true", help="只看会报几次，不提交")
    p_claim = sub.add_parser("claim", help="领取所有已完成任务")
    p_claim.add_argument("--dry-run", action="store_true", help="只看会领哪些，不提交")

    args = parser.parse_args()
    creds = load_credentials(args.token, use_app=args.app)

    handlers = {"tasks": cmd_tasks, "status": cmd_status, "watch": cmd_watch, "claim": cmd_claim}
    return handlers[args.cmd](creds, args)


if __name__ == "__main__":
    sys.exit(main())
