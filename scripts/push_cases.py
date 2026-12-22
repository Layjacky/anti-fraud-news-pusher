#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
把整理好的反诈新闻/案例写入 anti_fraud.fraud_case 表（小程序「动态」tab 数据源）。

用法：
  python push_cases.py --input cases.json            # 校验、去重并写入
  python push_cases.py --input cases.json --dry-run  # 只校验与去重（数据库不可达时退化为离线校验+批内去重）
  python push_cases.py --list 20                     # 查看最近 20 条未删除案例

连接参数优先读环境变量，缺省值与后端 application.yml 的本地开发配置一致：
  AF_DB_HOST (localhost)  AF_DB_PORT (3306)  AF_DB_NAME (anti_fraud)
  AF_DB_USER (root)      AF_DB_PASSWORD (123456)

输入 JSON：顶层是数组，或 {"cases": [...]}（也兼容 list / items）。每条字段见 ../references/schema.md。
退出码：
  0  全部成功 / 无新案例需要写入
  1  配置、输入读取或数据库错误
  2  缺少依赖 pymysql，或命令行参数错误（argparse 默认）
  3  部分成功：存在校验未通过的条目（其余合法条目已按模式正常处理）
"""

import argparse
import difflib
import json
import os
import re
import sys
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

try:
    import pymysql
except ImportError:
    sys.stderr.write("缺少依赖 pymysql，请先执行：pip install pymysql\n")
    sys.exit(2)

# 与 fraud_type 表 type_code 严格对应的 10 类，缺一不可
FRAUD_TYPES = {
    "LOAN": "网络贷款诈骗",
    "BRUSH": "网络刷单诈骗",
    "PIGBUTCHER": "杀猪盘诈骗",
    "FAKECS": "冒充客服退款诈骗",
    "FAKE_FRIEND": "假冒熟人诈骗",
    "POLICE": "冒充公检法诈骗",
    "STOCK": "荐股诈骗",
    "SHOP": "虚假购物诈骗",
    "CAMPUS_LOAN": "注销校园贷诈骗",
    "GAME": "买卖游戏币诈骗",
}

# 无法归入以上 10 类时使用
FALLBACK_TYPE = "OTHER"

# 字段长度与大小上限（对应建表语句）
MIN_TITLE = 6
MAX_TITLE = 200
MIN_DESC = 30
MAX_SOURCE = 100
MAX_TIPS = 500
MAX_TEXT_BYTES = 65535
MAX_AMOUNT = Decimal("9999999999.99")  # DECIMAL(12,2)

# 标题相似度超过该阈值即视为重复新闻
DUP_RATIO = 0.82

# 去重时比对最近这么多条未删除记录，避免全表扫描
DUP_LOOKBACK = 500

# 数据库连接超时（秒）
DB_CONNECT_TIMEOUT = 5

PUNCT = re.compile(r"[\s　，。、；：？！,.;:?!\"'“”‘’（）()【】\[\]《》<>·\-—_~]+")
TITLE_PREFIX = re.compile(r"^([^：:]{2,12})[：:](.+)$")
CURRENCY_TOKENS = re.compile(r"(?:人民币|rmb|元|块|\s)+", re.IGNORECASE)
PLAIN_NUMBER = re.compile(r"^\d+(?:\.\d+)?$")


def configure_io():
    """避免 Windows 默认 GBK 控制台在输出状态符号或读取 UTF-8 stdin 时出错。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def get_db_config():
    port_raw = os.environ.get("AF_DB_PORT", "3306")
    try:
        port = int(port_raw)
    except ValueError as e:
        raise ValueError(f"环境变量 AF_DB_PORT 不是有效端口：{port_raw!r}") from e
    return {
        "host": os.environ.get("AF_DB_HOST", "localhost"),
        "port": port,
        "user": os.environ.get("AF_DB_USER", "root"),
        "password": os.environ.get("AF_DB_PASSWORD", "123456"),
        "database": os.environ.get("AF_DB_NAME", "anti_fraud"),
    }


def connect(cfg):
    return pymysql.connect(
        host=cfg["host"],
        port=cfg["port"],
        user=cfg["user"],
        password=cfg["password"],
        database=cfg["database"],
        charset="utf8mb4",
        autocommit=False,
        connect_timeout=DB_CONNECT_TIMEOUT,
    )


def norm(text):
    """标题/文本归一化：去标点空白、统一小写，用于去重比对。"""
    return PUNCT.sub("", (text or "")).lower()


def split_title(text):
    """拆出「诈骗类型：正文」，用于避免相同类型前缀虚高相似度。"""
    match = TITLE_PREFIX.match((text or "").strip())
    if not match:
        return "", norm(text)
    return norm(match.group(1)), norm(match.group(2))


def format_amount(amount):
    if amount is None:
        return ""
    if amount == amount.to_integral_value():
        return f"{amount:,.0f}"
    return f"{amount:,.2f}"


def check_text_bytes(text, field, idx):
    size = len(text.encode("utf-8"))
    if size > MAX_TEXT_BYTES:
        raise ValueError(f"第 {idx} 条：{field} 超过 TEXT 上限（{size} > {MAX_TEXT_BYTES} 字节）")


def as_list(value, field, idx, rec_range=None):
    """typicalScripts / riskFeatures 必须是数组、JSON 数组字符串，或按换行/分号分隔的文本。"""
    if value is None or value == "":
        raise ValueError(f"第 {idx} 条：{field} 为必填项，不能为空")

    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise ValueError(f"第 {idx} 条：{field} 为必填项，不能为空")
        if stripped.startswith("["):
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError as e:
                raise ValueError(f"第 {idx} 条：{field} 不是合法 JSON 数组：{e}") from e
            if not isinstance(parsed, list):
                raise ValueError(f"第 {idx} 条：{field} 的 JSON 内容必须是数组")
            items = [str(x).strip() for x in parsed if str(x).strip()]
        elif stripped.startswith("{"):
            try:
                json.loads(stripped)
            except json.JSONDecodeError:
                items = [p.strip() for p in re.split(r"[\n；;]+", stripped) if p.strip()]
            else:
                raise ValueError(f"第 {idx} 条：{field} 不能是 JSON 对象，需要数组或文本")
        else:
            items = [p.strip() for p in re.split(r"[\n；;]+", stripped) if p.strip()]
    elif isinstance(value, list):
        items = [str(x).strip() for x in value if str(x).strip()]
    else:
        raise ValueError(f"第 {idx} 条：{field} 必须是数组或字符串，实际是 {type(value).__name__}")

    if not items:
        raise ValueError(f"第 {idx} 条：{field} 至少需要 1 条内容")

    encoded = json.dumps(items, ensure_ascii=False)
    check_text_bytes(encoded, field, idx)

    warnings = []
    if rec_range and not (rec_range[0] <= len(items) <= rec_range[1]):
        warnings.append(
            f"第 {idx} 条：{field} 当前有 {len(items)} 条（建议 {rec_range[0]}–{rec_range[1]} 条）"
        )
    return encoded, warnings


def parse_thousand_part(text):
    """解析不含 亿/万 的片段，支持纯数字及 千（如 2000、2千、2千5、2千500、1.5）。"""
    if not text:
        return None
    if text.count("千") > 1:
        return None
    if "千" not in text:
        return Decimal(text) if PLAIN_NUMBER.match(text) else None
    head, tail = text.split("千", 1)
    if not PLAIN_NUMBER.match(head):
        return None
    total = Decimal(head) * Decimal("1000")
    if tail:
        if not tail.isdigit():
            return None
        if len(tail) == 1:
            total += Decimal(tail) * Decimal("100")
        elif len(tail) == 3:
            total += Decimal(tail)
        else:
            return None
    return total


def parse_chinese_amount(text):
    """精确解析带 亿/万/千 单位的中文金额字符串（如 32万、1亿2千万、3万5千、3万5）。"""
    if text.count("亿") > 1 or text.count("万") > 1:
        return None
    total = Decimal("0")
    remaining = text
    prev_unit = None

    if "亿" in remaining:
        head, remaining = remaining.split("亿", 1)
        part = parse_thousand_part(head)
        if part is None:
            return None
        total += part * Decimal("100000000")
        prev_unit = Decimal("100000000")

    if "万" in remaining:
        head, remaining = remaining.split("万", 1)
        part = parse_thousand_part(head)
        if part is None:
            return None
        total += part * Decimal("10000")
        prev_unit = Decimal("10000")

    if remaining:
        if "千" in remaining:
            part = parse_thousand_part(remaining)
            if part is None:
                return None
            total += part
        elif PLAIN_NUMBER.match(remaining):
            if prev_unit is not None and remaining.isdigit() and len(remaining) == 1:
                # 支持常见口语简称：如 "3万5" = 35000、"1亿2" = 120000000
                total += Decimal(remaining) * (prev_unit / Decimal("10"))
            elif prev_unit == Decimal("10000") and not (remaining.isdigit() and len(remaining) == 4):
                # 避免把 "3万50" 之类歧义写法猜测成 30050 或 35000
                return None
            elif prev_unit == Decimal("100000000") and not (remaining.isdigit() and len(remaining) >= 4):
                return None
            else:
                total += Decimal(remaining)
        else:
            return None

    return total


def parse_amount(value, idx):
    """lossAmount 允许数字、金额字符串（支持 亿/万/千）或留空，返回 Decimal 或 None。"""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError(f"第 {idx} 条：lossAmount 不能是布尔值 -> {value!r}")

    if isinstance(value, (int, float, Decimal)):
        try:
            amount = Decimal(str(value))
        except InvalidOperation as e:
            raise ValueError(f"第 {idx} 条：lossAmount 无法解析为金额 -> {value!r}") from e
    elif isinstance(value, str):
        text = value.strip().replace(",", "").replace("，", "")
        if not text:
            return None
        text = CURRENCY_TOKENS.sub("", text)
        if not text:
            raise ValueError(f"第 {idx} 条：lossAmount 无法解析为金额 -> {value!r}")
        if PLAIN_NUMBER.match(text):
            amount = Decimal(text)
        elif any(u in text for u in ("亿", "万", "千")):
            amount = parse_chinese_amount(text)
            if amount is None:
                raise ValueError(f"第 {idx} 条：lossAmount 无法解析为金额 -> {value!r}")
        else:
            raise ValueError(f"第 {idx} 条：lossAmount 无法解析为金额 -> {value!r}")
    else:
        raise ValueError(f"第 {idx} 条：lossAmount 类型不支持 -> {type(value).__name__}")

    if not amount.is_finite():
        raise ValueError(f"第 {idx} 条：lossAmount 必须是有限数字 -> {value!r}")
    if amount < 0:
        raise ValueError(f"第 {idx} 条：lossAmount 不能为负数 -> {value!r}")

    amount = amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if amount > MAX_AMOUNT:
        raise ValueError(
            f"第 {idx} 条：lossAmount 超出 DECIMAL(12,2) 上限（最大 {format_amount(MAX_AMOUNT)}）-> {value!r}"
        )
    return amount


def load_payload(path):
    if path == "-":
        raw_bytes = getattr(sys.stdin, "buffer", None)
        if raw_bytes is not None:
            raw = raw_bytes.read().decode("utf-8-sig")
        else:
            raw = sys.stdin.read()
    else:
        with open(path, "r", encoding="utf-8-sig") as f:
            raw = f.read()

    data = json.loads(raw)
    if isinstance(data, dict):
        for key in ("cases", "list", "items"):
            if key in data:
                data = data[key]
                break
        else:
            raise ValueError("输入 JSON 顶层是对象时，必须包含 cases / list / items 数组字段")
    if not isinstance(data, list):
        raise ValueError("输入 JSON 顶层必须是数组，或含 cases / list / items 数组字段的对象")
    return data


def validate(cases):
    """返回 (可写入记录列表, 校验失败列表, 警告列表)。失败条目不会写库。"""
    ok, problems, warnings = [], [], []
    for idx, raw in enumerate(cases, start=1):
        if not isinstance(raw, dict):
            problems.append(f"第 {idx} 条：不是对象")
            continue
        try:
            title = str(raw.get("title") or "").strip()
            if len(title) < MIN_TITLE:
                raise ValueError(f"第 {idx} 条：title 缺失或过短（至少 {MIN_TITLE} 字）")
            if len(title) > MAX_TITLE:
                raise ValueError(f"第 {idx} 条：title 过长（{len(title)} > {MAX_TITLE} 字）")

            description = str(raw.get("description") or "").strip()
            if len(description) < MIN_DESC:
                raise ValueError(f"第 {idx} 条：description 缺失或过短（至少 {MIN_DESC} 字）")
            check_text_bytes(description, "description", idx)

            ftype_raw = raw.get("fraudType")
            ftype = str(ftype_raw or "").strip().upper()
            if not ftype:
                raise ValueError(
                    "第 %d 条：fraudType 为必填项，必须是 %s 之一（或 %s）"
                    % (idx, "/".join(FRAUD_TYPES), FALLBACK_TYPE)
                )
            if ftype not in FRAUD_TYPES and ftype != FALLBACK_TYPE:
                raise ValueError(
                    "第 %d 条：fraudType 必须是 %s 之一（或 %s），实际是 %r"
                    % (idx, "/".join(FRAUD_TYPES), FALLBACK_TYPE, ftype_raw)
                )

            source = str(raw.get("source") or "").strip()
            if not source:
                raise ValueError(f"第 {idx} 条：source 为必填项，不能为空")
            if len(source) > MAX_SOURCE:
                raise ValueError(f"第 {idx} 条：source 过长（{len(source)} > {MAX_SOURCE} 字）")

            tips = str(raw.get("preventionTips") or "").strip()
            if not tips:
                raise ValueError(f"第 {idx} 条：preventionTips 为必填项，不能为空")
            if len(tips) > MAX_TIPS:
                raise ValueError(f"第 {idx} 条：preventionTips 过长（{len(tips)} > {MAX_TIPS} 字）")

            scripts_json, script_warns = as_list(
                raw.get("typicalScripts"), "typicalScripts", idx, rec_range=(3, 5)
            )
            features_json, feat_warns = as_list(
                raw.get("riskFeatures"), "riskFeatures", idx, rec_range=(3, 4)
            )
            loss_amount = parse_amount(raw.get("lossAmount"), idx)
            url = str(raw.get("url") or "").strip()

            warnings.extend(script_warns)
            warnings.extend(feat_warns)
            ok.append(
                {
                    "title": title,
                    "fraud_type": ftype,
                    "description": description,
                    "typical_scripts": scripts_json,
                    "risk_features": features_json,
                    "prevention_tips": tips,
                    "loss_amount": loss_amount,
                    "source": source,
                    "url": url,
                }
            )
        except ValueError as e:
            problems.append(str(e))
    return ok, problems, warnings


def fetch_recent_titles(conn, limit=DUP_LOOKBACK):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id, title, source, created_at FROM fraud_case "
            "WHERE deleted = 0 ORDER BY id DESC LIMIT %s",
            (limit,),
        )
        return cur.fetchall()


def is_similar_title(title_a, title_b):
    """对比两个标题是否重复；若「类型前缀」相同，则仅比对冒号后的正文部分。"""
    key_a, key_b = norm(title_a), norm(title_b)
    if not key_a or not key_b:
        return False
    if key_a == key_b:
        return True

    prefix_a, body_a = split_title(title_a)
    prefix_b, body_b = split_title(title_b)
    if prefix_a and prefix_a == prefix_b and body_a and body_b:
        return difflib.SequenceMatcher(None, body_a, body_b).ratio() >= DUP_RATIO

    return difflib.SequenceMatcher(None, key_a, key_b).ratio() >= DUP_RATIO


def dedupe(records, existing):
    """单遍去重：依次与库中未删除记录及本批次已保留记录比对（含同批 URL 精确去重）。"""
    kept, skipped = [], []
    seen = [(row[0], row[1], "") for row in existing]

    for rec in records:
        rec_url = rec["url"].rstrip("/")
        hit = None
        for cid, ctitle, curl in seen:
            if rec_url and curl and rec_url == curl:
                hit = (cid, ctitle, "URL 相同")
                break
            if is_similar_title(rec["title"], ctitle):
                hit = (cid, ctitle, "标题高度相似")
                break
        if hit:
            cid, ctitle, why = hit
            if cid is None:
                skipped.append((rec["title"], f"与本批次内《{ctitle}》重复（{why}）"))
            else:
                skipped.append((rec["title"], f"与已有案例 #{cid}《{ctitle}》重复（{why}）"))
            continue
        seen.insert(0, (None, rec["title"], rec_url))
        kept.append(rec)
    return kept, skipped


def insert(conn, records):
    sql = (
        "INSERT INTO fraud_case "
        "(title, fraud_type, description, typical_scripts, risk_features, "
        " prevention_tips, loss_amount, source, status, views) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 1, 0)"
    )
    inserted = []
    try:
        with conn.cursor() as cur:
            for rec in records:
                cur.execute(
                    sql,
                    (
                        rec["title"],
                        rec["fraud_type"],
                        rec["description"],
                        rec["typical_scripts"],
                        rec["risk_features"],
                        rec["prevention_tips"],
                        rec["loss_amount"],
                        rec["source"],
                    ),
                )
                inserted.append((cur.lastrowid, rec["title"], rec["fraud_type"], rec["url"]))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return inserted


def cmd_list(conn, n):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id, fraud_type, status, source, created_at, title FROM fraud_case "
            "WHERE deleted = 0 ORDER BY id DESC LIMIT %s",
            (n,),
        )
        rows = cur.fetchall()
    if not rows:
        print("fraud_case 表中无未删除案例")
        return
    print(f"fraud_case 最近 {len(rows)} 条（已排除 deleted=1）：")
    for rid, ftype, status, source, created, title in rows:
        flag = "" if status == 1 else " [停用]"
        print(f"  #{rid:<5} [{ftype or '-':<12}] {str(created)[:16]}{flag}  {source or '-'}  {title}")


def main():
    configure_io()
    ap = argparse.ArgumentParser(description="写入反诈案例到 fraud_case 表")
    ap.add_argument("--input", help="输入 JSON 文件路径；传 - 表示从 stdin 读")
    ap.add_argument("--dry-run", action="store_true", help="只校验与去重，不写库")
    ap.add_argument("--list", type=int, metavar="N", help="列出最近 N 条未删除案例后退出")
    args = ap.parse_args()

    try:
        db_cfg = get_db_config()
    except ValueError as e:
        sys.stderr.write(f"配置错误：{e}\n")
        return 1

    target = f"{db_cfg['host']}:{db_cfg['port']}/{db_cfg['database']}"

    if args.list is not None:
        if args.list <= 0:
            ap.error("--list 的 N 必须大于 0")
        try:
            conn = connect(db_cfg)
        except pymysql.Error as e:
            sys.stderr.write(f"数据库连接失败（{target}）：{e}\n")
            return 1
        try:
            cmd_list(conn, args.list)
            return 0
        finally:
            conn.close()

    if not args.input:
        ap.error("需要 --input 或 --list")

    try:
        cases = load_payload(args.input)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as e:
        sys.stderr.write(f"读取输入失败：{e}\n")
        return 1

    if not cases:
        print("输入为空，无事可做")
        return 0

    records, problems, warnings = validate(cases)
    for w in warnings:
        print(f"  ! 提醒：{w}")
    for p in problems:
        print(f"  ✗ 校验未通过：{p}")

    conn = None
    existing = []
    offline = False
    try:
        conn = connect(db_cfg)
    except pymysql.Error as e:
        if args.dry_run:
            offline = True
            sys.stderr.write(
                f"提示：数据库不可达（{target}），--dry-run 退化为离线校验与批内去重：{e}\n"
            )
        else:
            sys.stderr.write(f"数据库连接失败（{target}）：{e}\n")
            return 1

    try:
        if conn is not None:
            print(f"目标库：{target}（去重回看最近 {DUP_LOOKBACK} 条未删除案例）")
            existing = fetch_recent_titles(conn)

        kept, skipped = dedupe(records, existing)
        for title, reason in skipped:
            print(f"  ⊘ 跳过《{title}》：{reason}")

        print(
            f"\n共 {len(cases)} 条输入 → 校验通过 {len(records)}，去重后待写入 {len(kept)}，"
            f"跳过 {len(skipped)}，校验失败 {len(problems)}"
        )

        if not kept:
            print("没有需要写入的新案例")
            return 3 if problems else 0

        if args.dry_run:
            mode = "离线，未比对库中已有案例" if offline else "已比对库中已有案例"
            print(f"\n[dry-run] 以下案例将被写入（未落库，{mode}）：")
            for rec in kept:
                amount = f"，涉案 {format_amount(rec['loss_amount'])} 元" if rec["loss_amount"] is not None else ""
                extra = f"  ← {rec['url']}" if rec["url"] else ""
                print(f"  + [{rec['fraud_type']}] {rec['title']}（{rec['source']}{amount}）{extra}")
            return 3 if problems else 0

        try:
            inserted = insert(conn, kept)
        except pymysql.Error as e:
            sys.stderr.write(f"写入数据库失败（已回滚）：{e}\n")
            return 1

        print("\n已写入 fraud_case：")
        for rid, title, ftype, url in inserted:
            extra = f"  ← {url}" if url else ""
            print(f"  ✓ #{rid} [{ftype}] {title}{extra}")
        print(f"\n完成：新增 {len(inserted)} 条。打开小程序「动态」tab 即可看到（需下拉或重新进入页面刷新）。")
        return 3 if problems else 0
    finally:
        if conn is not None:
            conn.close()


if __name__ == "__main__":
    sys.exit(main())
