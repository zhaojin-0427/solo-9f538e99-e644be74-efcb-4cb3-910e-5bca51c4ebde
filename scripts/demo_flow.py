#!/usr/bin/env python3
""" against 正在运行的签发 API 走一遍完整业务剧本。

用法：
    python3 scripts/demo_flow.py [BASE_URL]
默认 BASE_URL=http://127.0.0.1:8000

脚本使用时间戳+随机后缀生成当次运行专用的纸号/学号，因此可以对同一个
（已多次演示的）数据库重复运行而不被历史纸号冲突阻断。所有关键不变量
都带断言；任何一步不符合预期都会以非零码退出。
"""

from __future__ import annotations

import json
import sys
import time
import uuid
import urllib.error
import urllib.request
from typing import Any

BASE_URL = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://127.0.0.1:8000"
RUN = time.strftime("%m%d%H%M") + "-" + uuid.uuid4().hex[:4].upper()

P1 = f"P-{RUN}-001"   # 张三：先报印成 → 签发，撤批后保留有效
P2 = f"P-{RUN}-002"   # 李四：未印 → 撤批作废 → 旧纸迟报只记实物
P3 = f"P-{RUN}-003"   # 王五：未印 → 撤批作废 → 旧纸迟报只记实物
P4 = f"P-{RUN}-100"   # 冲突用：张三的新纸号（学员已有有效证）
P5 = f"P-{RUN}-200"   # 冲突用：复用旧纸号 P2
N2 = f"P-{RUN}-N02"   # 接替窗口给李四的新纸号
N3 = f"P-{RUN}-N03"   # 接替窗口给王五的新纸号
N4 = f"P-{RUN}-N04"   # 接替窗口成批登记给赵六的纸号

S1 = f"S{RUN}-01"
S2 = f"S{RUN}-02"
S3 = f"S{RUN}-03"
S4 = f"S{RUN}-04"

passed = 0


def section(title: str) -> None:
    print("\n" + "=" * 78)
    print(f"  {title}")
    print("=" * 78)


def call(method: str, path: str, body: dict[str, Any] | None = None,
         expect: int | None = None) -> tuple[int, Any]:
    url = BASE_URL + path
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json; charset=utf-8")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            status = resp.status
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        status = exc.code
        raw = exc.read().decode("utf-8")
    try:
        parsed = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        parsed = raw

    print(f"\n→ {method} {path}")
    if body is not None:
        print("  请求:", json.dumps(body, ensure_ascii=False)[:600])
    print(f"  ← HTTP {status}")
    pretty = json.dumps(parsed, ensure_ascii=False, indent=2) if not isinstance(parsed, str) else parsed
    print(pretty[:2200] + ("\n  …(截断)" if len(pretty) > 2200 else ""))

    if expect is not None and status != expect:
        raise AssertionError(f"期望 HTTP {expect}，实际 {status}：{raw[:500]}")
    return status, parsed


def check(name: str, condition: bool, detail: str = "") -> None:
    global passed
    if not condition:
        raise AssertionError(f"断言失败：{name} {detail}")
    passed += 1
    print(f"  ✅ {name}")


def error_codes(resp: dict[str, Any]) -> list[str]:
    err = resp.get("error", {}) if isinstance(resp, dict) else {}
    details = err.get("details", []) or []
    return [d.get("code", "") for d in details]


def main() -> int:
    print(f"演示目标：{BASE_URL}")
    print(f"本次运行标识 RUN={RUN}")

    # 0. 健康检查与窗口
    section("0. 健康检查 & 预置两个窗口")
    _, health = call("GET", "/health", expect=200)
    check("health.status=ok", health.get("status") == "ok")
    _, windows = call("GET", "/windows", expect=200)
    codes = {w["code"] for w in windows}
    check("预置 W01/W02 两个窗口", {"W01", "W02"} <= codes, str(codes))

    # 1. W01 成批登记 3 名学员
    section("1. 第一窗口 W01 成批登记（张三/李四/王五 + 预印纸号）")
    _, b1 = call("POST", "/batches", {
        "window_code": "W01",
        "reason": "培训班2026秋季班第一批",
        "items": [
            {"student_no": S1, "student_name": "张三", "paper_no": P1},
            {"student_no": S2, "student_name": "李四", "paper_no": P2},
            {"student_no": S3, "student_name": "王五", "paper_no": P3},
        ],
    }, expect=201)
    b1id = b1["id"]
    check("批次在办且 3 条待印", b1["status"] == "open" and b1["item_count"] == 3
          and b1["status_counts"]["pending"] == 3)

    _, batches_before = call("GET", "/batches?limit=200", expect=200)
    total_before = batches_before["total"]

    # 2. 冲突：纸号复用 → 整批退回
    section("2. 冲突演示 A：复用已登记纸号 P1 → 整批 409 退回")
    _, conflict_paper = call("POST", "/batches", {
        "window_code": "W01",
        "items": [{"student_no": S4, "student_name": "赵六", "paper_no": P1}],
    }, expect=409)
    check("错误码含 PAPER_ALREADY_REGISTERED",
          "PAPER_ALREADY_REGISTERED" in error_codes(conflict_paper),
          str(error_codes(conflict_paper)))
    _, batches_after_a = call("GET", "/batches?limit=200", expect=200)
    check("冲突批次未写入（批次数不变）", batches_after_a["total"] == total_before)

    # 3. 冲突：学员已有待印证 → 整批退回
    section("3. 冲突演示 B：张三已有待印证，换新纸号再登记 → 整批 409")
    _, conflict_student = call("POST", "/batches", {
        "window_code": "W01",
        "items": [{"student_no": S1, "student_name": "张三", "paper_no": P4}],
    }, expect=409)
    check("错误码含 STUDENT_HAS_ACTIVE_CERT",
          "STUDENT_HAS_ACTIVE_CERT" in error_codes(conflict_student),
          str(error_codes(conflict_student)))
    _, batches_after_b = call("GET", "/batches?limit=200", expect=200)
    check("该冲突批次同样未写入", batches_after_b["total"] == total_before)

    # 4. 张三报印成 → 即签发
    section("4. 对 P1 报送印成 → 在办批次立即签发")
    _, issued = call("POST", f"/papers/{P1}/print-report", {"note": "窗口打印机正常出证"}, expect=200)
    check("结果 outcome=issued", issued.get("report_outcome") == "issued")
    check("证书状态 issued 且生成证书编号",
          issued["certificate"]["status"] == "issued"
          and bool(issued["certificate"]["certificate_no"]))
    P1_CERT_NO = issued["certificate"]["certificate_no"]
    _, p1_view = call("GET", f"/papers/{P1}", expect=200)
    check("纸号查询：已报印成", p1_view["print"]["reported"] is True)
    check("纸号查询：证书有效", p1_view["certificate"]["status"] == "issued")

    _, dup = call("POST", f"/papers/{P1}/print-report", {}, expect=200)
    check("重复报送幂等（already_issued，不重复签发）",
          dup.get("report_outcome") == "already_issued"
          and dup["certificate"]["certificate_no"] == issued["certificate"]["certificate_no"])

    # 5. 撤批
    section("5. 第一窗口停办，撤销批次 B1：张三已签发保留，李四/王五纸号作废")
    _, cancelled = call("POST", f"/batches/{b1id}/cancel",
                         {"reason": "第一窗口停办，转第二窗口接续"}, expect=200)
    check("批次状态 cancelled", cancelled["status"] == "cancelled")
    check("撤批结果：作废 2、保留已签发 1",
          cancelled["cancel_result"]["voided_count"] == 2
          and cancelled["cancel_result"]["retained_issued_count"] == 1,
          str(cancelled.get("cancel_result")))
    p1_after = call("GET", f"/papers/{P1}", expect=200)[1]
    check("P1 已签发证照继续有效", p1_after["certificate"]["status"] == "issued"
          and p1_after["certificate"]["certificate_no"] == issued["certificate"]["certificate_no"])

    # 6. 旧纸迟报
    section("6. 撤批入账后，旧纸 P2/P3 迟报印成 → 只记实物结果，证书仍作废")
    for p in (P2, P3):
        _, late = call("POST", f"/papers/{p}/print-report",
                       {"note": "旧窗口打印机稍后才吐出纸"}, expect=200)
        check(f"{p} 迟报 outcome=physical_recorded_only",
              late.get("report_outcome") == "physical_recorded_only", late.get("message", ""))
        _, view = call("GET", f"/papers/{p}", expect=200)
        check(f"{p} 实物已报印成 print.reported=true", view["print"]["reported"] is True)
        check(f"{p} 标记为撤批后迟报", view["print"]["late_after_void"] is True)
        check(f"{p} 证书保持 void 且无证书编号",
              view["certificate"]["status"] == "void"
              and view["certificate"]["certificate_no"] is None
              and view["certificate"]["issued_at"] is None)

    # 7. 作废纸号仍不可复用；已签发学员仍不能重复办
    section("7. 接续前的两条硬约束：作废纸号不可复用 / 有效证学员不可重办")
    _, reuse_void = call("POST", "/batches", {
        "window_code": "W02",
        "items": [{"student_no": S4, "student_name": "赵六", "paper_no": P2}],
    }, expect=409)
    check("作废纸号 P2 再登记被拒 PAPER_ALREADY_REGISTERED",
          "PAPER_ALREADY_REGISTERED" in error_codes(reuse_void))

    _, reissue_zhang = call("POST", "/batches", {
        "window_code": "W02",
        "items": [{"student_no": S1, "student_name": "张三", "paper_no": P5}],
    }, expect=409)
    check("张三持有效证，新窗口重办被拒 STUDENT_HAS_ACTIVE_CERT",
          "STUDENT_HAS_ACTIVE_CERT" in error_codes(reissue_zhang))

    # 8. 接替窗口 W02 逐人办理李四（新纸号）
    section("8. 接替窗口 W02 用新纸号为李四逐人办理（无需等旧批清点）")
    _, b2 = call("POST", "/batches", {
        "window_code": "W02",
        "reason": "第二窗口接续办理（逐人）",
        "items": [{"student_no": S2, "student_name": "李四", "paper_no": N2}],
    }, expect=201)
    b2id = b2["id"]
    check("李四新批次登记成功（旧证已作废，不构成冲突）", b2["status"] == "open")
    _, n2_issued = call("POST", f"/papers/{N2}/print-report", {}, expect=200)
    check("李四新证签发有效",
          n2_issued["report_outcome"] == "issued"
          and n2_issued["certificate"]["status"] == "issued"
          and bool(n2_issued["certificate"]["certificate_no"]))

    # 9. W02 成批办理王五 + 赵六
    section("9. W02 成批登记王五（新纸）与赵六，并批量报印成")
    _, b3 = call("POST", "/batches", {
        "window_code": "W02",
        "items": [
            {"student_no": S3, "student_name": "王五", "paper_no": N3},
            {"student_no": S4, "student_name": "赵六", "paper_no": N4},
        ],
    }, expect=201)
    b3id = b3["id"]
    _, batch_rep = call("POST", f"/batches/{b3id}/print-reports",
                        {"paper_nos": [N3, N4, "P-NOT-EXIST"]}, expect=200)
    check("批量报送成功 2 条、失败 1 条（未知纸号逐条报错不影响其他）",
          batch_rep["succeeded"] == 2 and batch_rep["failed"] == 1)
    for p in (N3, N4):
        _, v = call("GET", f"/papers/{p}", expect=200)
        check(f"新纸 {p} 证书有效", v["certificate"]["status"] == "issued")

    # 10. 学员维度与流水核对
    section("10. 学员维度 & 纸号流水核对")
    _, s2view = call("GET", f"/students/{S2}/certificates", expect=200)
    check("李四名下 2 条记录、仅 1 张有效（新证）",
          s2view["total"] == 2 and s2view["active_count"] == 1
          and s2view["active"][0]["paper_no"] == N2,
          json.dumps({"total": s2view["total"], "active": s2view["active_count"]}, ensure_ascii=False))

    _, events_p2 = call("GET", f"/papers/{P2}/events", expect=200)
    types = [e["event_type"] for e in events_p2["events"]]
    check("P2 流水含 登记/作废/迟报",
          {"batch_registered", "certificate_voided", "print_reported_late"} <= set(types),
          str(types))
    late_event = next(e for e in events_p2["events"] if e["event_type"] == "print_reported_late")
    check("迟报流水明确 applied=false（未签发）",
          late_event["payload"].get("applied") is False)

    # 11. 未知纸号直查
    section("11. 未登记纸号直查（不报错，registered=false）")
    _, unknown = call("GET", "/papers/P-DOES-NOT-EXIST", expect=200)
    check("未知纸号 registered=false", unknown.get("registered") is False)

    # 12. 概览
    section("12. 全局统计")
    _, stats = call("GET", "/stats", expect=200)
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    check("统计中含已签发与作废计数",
          stats["certificates_issued"] >= 4 and stats["certificates_void"] >= 2
          and stats["late_reports_after_void"] >= 2)

    # 13. 结业核验：教务开码 → 单位领回执 → 撤回 → 原单补领 → 开新码再办
    section("13. 结业核验：用人单位入职材料要的「核验回执」全流程")
    EMP = f"E{RUN}"          # 本次运行专用单位编号
    REQ1 = f"REQ-{RUN}-1"    # 单位自编请求号
    _, emp = call("POST", "/employers", {"code": EMP, "name": f"演示用人单位-{RUN}"}, expect=201)
    check("用人单位登记成功（单位编号唯一）", emp["code"] == EMP)

    _, vc1 = call("POST", "/verification-codes", {
        "paper_no": P1, "employer_code": EMP,
        "consent_note": f"学员张三 {RUN} 书面同意向该单位核验",
    }, expect=201)
    CODE1 = vc1["code"]
    check("教务凭已签发纸号为指定单位开出核验码",
          vc1["status"] == "active" and vc1["employer_code"] == EMP)
    check("开码即快照证书编号与签发日",
          vc1["certificate_no"] == P1_CERT_NO and bool(vc1["issued_date"]))

    _, r1 = call("POST", "/verification-receipts", {
        "code": CODE1, "employer_code": EMP, "request_no": REQ1,
    }, expect=201)
    check("首次核验 result=issued", r1["result"] == "issued")
    check("回执正文仅 回执号/单位编号/证书编号/签发日 四项",
          set(r1["receipt"].keys())
          == {"receipt_no", "employer_code", "certificate_no", "issued_date"},
          str(sorted(r1["receipt"].keys())))
    check("回执单位编号与证书编号正确",
          r1["receipt"]["employer_code"] == EMP
          and r1["receipt"]["certificate_no"] == P1_CERT_NO)
    RCP1 = r1["receipt"]["receipt_no"]

    _, r1b = call("POST", "/verification-receipts", {
        "code": CODE1, "employer_code": EMP, "request_no": REQ1,
    }, expect=200)
    check("撤回前原单重报：返回原回执、原回执号",
          r1b["result"] == "existing" and r1b["receipt"]["receipt_no"] == RCP1)

    _, bad_req = call("POST", "/verification-receipts", {
        "code": CODE1, "employer_code": EMP, "request_no": REQ1 + "-X",
    }, expect=409)
    check("换请求号取不到已出具的回执（REQUEST_NO_MISMATCH）",
          bad_req["error"]["code"] == "REQUEST_NO_MISMATCH")
    _, bad_emp = call("POST", "/verification-receipts", {
        "code": CODE1, "employer_code": "E002", "request_no": REQ1,
    }, expect=403)
    check("换单位取不到已出具的回执（EMPLOYER_MISMATCH）",
          bad_emp["error"]["code"] == "EMPLOYER_MISMATCH")

    _, rv1 = call("POST", f"/verification-codes/{CODE1}/revoke",
                  {"reason": "学员撤回授权（演示）"}, expect=200)
    check("撤回成功，且提示该码已出具过回执",
          rv1["status"] == "revoked"
          and rv1["revoke_result"]["receipt_already_issued"] is True)

    _, r1c = call("POST", "/verification-receipts", {
        "code": CODE1, "employer_code": EMP, "request_no": REQ1,
    }, expect=200)
    check("撤回后原单重报：仍取回原回执、原回执号（原单补领，无需再开码）",
          r1c["result"] == "existing" and r1c["receipt"]["receipt_no"] == RCP1)

    # 先撤回再核验：另一张已签发证书（李四新证 N2）开码后立即撤回
    _, vc2 = call("POST", "/verification-codes", {
        "paper_no": N2, "employer_code": EMP,
        "consent_note": f"学员李四 {RUN} 书面同意",
    }, expect=201)
    CODE2 = vc2["code"]
    call("POST", f"/verification-codes/{CODE2}/revoke",
         {"reason": "演示：先撤回再核验"}, expect=200)
    _, r_rev = call("POST", "/verification-receipts", {
        "code": CODE2, "employer_code": EMP, "request_no": f"REQ-{RUN}-2",
    }, expect=409)
    check("先撤回再核验：一律不再出具（CODE_REVOKED）",
          r_rev["error"]["code"] == "CODE_REVOKED")

    # 开新码再办：同一纸号 P1 补开新码 → 单位用新码核验 → 新回执
    _, vc3 = call("POST", "/verification-codes", {
        "paper_no": P1, "employer_code": EMP,
        "consent_note": f"学员张三 {RUN} 再次书面同意（补开新码）",
    }, expect=201)
    _, r3 = call("POST", "/verification-receipts", {
        "code": vc3["code"], "employer_code": EMP, "request_no": f"REQ-{RUN}-3",
    }, expect=201)
    check("开新码再办：出具新回执（新回执号，不同于被撤回码的回执）",
          r3["result"] == "issued" and r3["receipt"]["receipt_no"] != RCP1)

    _, admin = call("GET", f"/verification-receipts?employer_code={EMP}", expect=200)
    check("教务台账：该单位共 2 份回执（撤回码的 1 份 + 新码的 1 份）",
          admin["total"] == 2, str(admin["total"]))

    _, vc_events = call("GET", f"/ledger?paper_no={P1}&limit=100", expect=200)
    vc_types = [e["event_type"] for e in vc_events["events"]]
    check("流水含 开码/出回执/撤回 事件",
          {"verification_code_issued", "verification_receipt_issued",
           "verification_code_revoked"} <= set(vc_types), str(vc_types))

    section("演示完成 ✅")
    print(f"全部 {passed} 项断言通过。运行标识 RUN={RUN}")
    print("可在 /docs 中按相同顺序交互式复现；数据库持久化在 SQLite 文件/卷中，重启后仍可查询。")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except AssertionError as exc:
        print(f"\n❌ {exc}", file=sys.stderr)
        sys.exit(1)
    except urllib.error.URLError as exc:
        print(f"\n❌ 无法连接 {BASE_URL}：{exc}。请先启动服务（docker compose up --build 或 uvicorn）。",
              file=sys.stderr)
        sys.exit(2)
