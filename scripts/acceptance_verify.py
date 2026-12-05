#!/usr/bin/env python3
"""交付验收实测：针对运行中的服务验证三条关键核验规则。

用法（BASE_URL 默认 http://127.0.0.1:8000，STATE 默认 /tmp/acceptance-state.json）：

    # 阶段一（服务运行中）：
    python3 scripts/acceptance_verify.py phase1 [BASE_URL] [STATE]
    # 然后重启服务（同一个 SQLite 库 / 同一个卷）：
    #   docker compose restart          # 或杀掉 uvicorn 再用同一 CERT_DB_PATH 重启
    # 阶段二：
    python3 scripts/acceptance_verify.py phase2 [BASE_URL] [STATE]

覆盖的三条验收场景：
1. 两笔不同请求同时用一码：恰有一笔出具回执，其余被拒（REQUEST_NO_MISMATCH），
   库里只有一份回执；同一请求号并发重报则全部拿到同一回执号。
2. 先撤回再核验：一律 CODE_REVOKED，不出具。
3. 出具后断线（单位未收到回包）→ 教务撤回 → 服务用原库重启 →
   单位按原码+原单位编号+原请求号重报，仍取回原回执、原回执号；
   换请求号/换单位仍取不到。
"""

from __future__ import annotations

import json
import sys
import threading
import time
import uuid
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

BASE_URL = (sys.argv[2] if len(sys.argv) > 2 else "http://127.0.0.1:8000").rstrip("/")
STATE = Path(sys.argv[3] if len(sys.argv) > 3 else "/tmp/acceptance-state.json")
PHASE = sys.argv[1] if len(sys.argv) > 1 else "phase1"

RUN = time.strftime("%m%d%H%M") + "-" + uuid.uuid4().hex[:4].upper()
passed = 0


def call(method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, Any]:
    url = BASE_URL + path
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json; charset=utf-8")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, raw


def check(name: str, condition: bool, detail: str = "") -> None:
    global passed
    if not condition:
        raise AssertionError(f"断言失败：{name} {detail}")
    passed += 1
    print(f"  ✅ {name}")


def setup_issued_cert(tag: str) -> tuple[str, str]:
    """登记+签发一张纸，返回 (paper_no, cert_no)。"""
    paper = f"P-ACC-{RUN}-{tag}"
    st, _ = call("POST", "/batches", {
        "window_code": "W01",
        "items": [{"student_no": f"S-ACC-{RUN}-{tag}", "student_name": "验收学员",
                   "paper_no": paper}],
    })
    assert st == 201, st
    st, rep = call("POST", f"/papers/{paper}/print-report", {})
    assert st == 200 and rep["report_outcome"] == "issued", rep
    return paper, rep["certificate"]["certificate_no"]


def phase1() -> None:
    print(f"阶段一：并发同码 / 先撤回再核验 / 出具+撤回（BASE={BASE_URL}, RUN={RUN}）")

    # --- 场景 1：两笔不同请求同时用一码 -------------------------------
    print("\n[场景 1] 10 个线程同时用同一核验码提交不同请求号")
    paper1, _ = setup_issued_cert("RACE")
    st, emp = call("POST", "/employers", {"code": f"EA{RUN}", "name": f"验收单位A-{RUN}"})
    assert st == 201, emp
    employer = emp["code"]
    st, vc = call("POST", "/verification-codes", {
        "paper_no": paper1, "employer_code": employer, "consent_note": "学员书面同意",
    })
    assert st == 201, vc
    code = vc["code"]

    barrier = threading.Barrier(10)
    results: list[tuple[int, Any]] = []
    lock = threading.Lock()

    def worker(i: int) -> None:
        barrier.wait()
        st_, body = call("POST", "/verification-receipts", {
            "code": code, "employer_code": employer, "request_no": f"REQ-RACE-{i}",
        })
        with lock:
            results.append((st_, body))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    issued = [b for s, b in results if s == 201 and isinstance(b, dict)
              and b.get("result") == "issued"]
    mismatches = [b for s, b in results if s == 409 and isinstance(b, dict)
                  and b.get("error", {}).get("code") == "REQUEST_NO_MISMATCH"]
    check("恰有一笔出具回执（201 issued）", len(issued) == 1, str(results))
    check("其余 9 笔均被拒 REQUEST_NO_MISMATCH", len(mismatches) == 9, str(results))
    st, admin = call("GET", f"/verification-receipts?code={code}")
    check("台账确认该码只有 1 份回执", admin["total"] == 1, str(admin["total"]))

    # 同一请求号并发重报：全部拿到同一回执号
    print("\n[场景 1b] 6 个线程同时用同一码+同一请求号重报")
    st, vc_b = call("POST", "/verification-codes", {
        "paper_no": paper1, "employer_code": employer, "consent_note": "学员再次书面同意",
    })
    assert st == 201, vc_b
    code_b = vc_b["code"]
    barrier2 = threading.Barrier(6)
    receipts: list[str] = []

    def worker2() -> None:
        barrier2.wait()
        st_, body = call("POST", "/verification-receipts", {
            "code": code_b, "employer_code": employer, "request_no": "REQ-SAME",
        })
        assert st_ in (200, 201), (st_, body)
        with lock:
            receipts.append(body["receipt"]["receipt_no"])

    threads2 = [threading.Thread(target=worker2) for _ in range(6)]
    for t in threads2:
        t.start()
    for t in threads2:
        t.join(timeout=30)
    check("6 笔全部成功且回执号完全相同（只出具一份）",
          len(receipts) == 6 and len(set(receipts)) == 1, str(receipts))

    # --- 场景 2：先撤回再核验 -----------------------------------------
    print("\n[场景 2] 开码 → 先撤回 → 再核验")
    paper2, _ = setup_issued_cert("REV")
    st, vc2 = call("POST", "/verification-codes", {
        "paper_no": paper2, "employer_code": employer, "consent_note": "学员书面同意",
    })
    assert st == 201, vc2
    st, _ = call("POST", f"/verification-codes/{vc2['code']}/revoke",
                 {"reason": "验收：先撤回再核验"})
    assert st == 200
    st, body = call("POST", "/verification-receipts", {
        "code": vc2["code"], "employer_code": employer, "request_no": "REQ-REV-1",
    })
    check("撤回后核验被拒 CODE_REVOKED",
          st == 409 and body["error"]["code"] == "CODE_REVOKED", f"{st} {body}")
    st, admin2 = call("GET", f"/verification-receipts?code={vc2['code']}")
    check("该码台账为 0（未出具任何回执）", admin2["total"] == 0)

    # --- 场景 3 前半：出具回执（模拟断线：不回读结果）→ 教务撤回 --------
    print("\n[场景 3] 出具回执 →（断线）→ 撤回，状态落库待重启")
    paper3, cert3 = setup_issued_cert("RST")
    st, vc3 = call("POST", "/verification-codes", {
        "paper_no": paper3, "employer_code": employer, "consent_note": "学员书面同意",
    })
    assert st == 201, vc3
    st, issued3 = call("POST", "/verification-receipts", {
        "code": vc3["code"], "employer_code": employer, "request_no": "REQ-RST-1",
    })
    assert st == 201, issued3
    receipt_no = issued3["receipt"]["receipt_no"]
    check("回执已出具并入账", receipt_no.startswith("RCP-"), receipt_no)
    st, _ = call("POST", f"/verification-codes/{vc3['code']}/revoke",
                 {"reason": "验收：出具后撤回"})
    assert st == 200

    STATE.write_text(json.dumps({
        "run": RUN,
        "employer": employer,
        "restart": {
            "code": vc3["code"],
            "request_no": "REQ-RST-1",
            "receipt_no": receipt_no,
            "cert_no": cert3,
        },
    }, ensure_ascii=False, indent=2))
    print(f"\n状态已写入 {STATE}；请重启服务（同一个库）后运行 phase2。")
    print(f"阶段一通过 {passed} 项断言。")


def phase2() -> None:
    state = json.loads(STATE.read_text())
    rst = state["restart"]
    employer = state["employer"]
    print(f"阶段二：原库重启后重报（BASE={BASE_URL}，沿用 RUN={state['run']}）")

    # --- 场景 3 后半：原码+原单位编号+原请求号重报 ---------------------
    st, body = call("POST", "/verification-receipts", {
        "code": rst["code"], "employer_code": employer, "request_no": rst["request_no"],
    })
    check("重启后原单重报返回 200 existing", st == 200 and body["result"] == "existing",
          f"{st} {body}")
    check("回执号与断线前一致（原回执号）",
          body["receipt"]["receipt_no"] == rst["receipt_no"],
          f"{body['receipt']['receipt_no']} != {rst['receipt_no']}")
    check("回执正文仍只有四项且证书编号一致",
          set(body["receipt"].keys())
          == {"receipt_no", "employer_code", "certificate_no", "issued_date"}
          and body["receipt"]["certificate_no"] == rst["cert_no"])

    st, body = call("POST", "/verification-receipts", {
        "code": rst["code"], "employer_code": employer, "request_no": rst["request_no"] + "-X",
    })
    check("换请求号仍取不到（REQUEST_NO_MISMATCH）",
          st == 409 and body["error"]["code"] == "REQUEST_NO_MISMATCH")
    st, body = call("POST", "/verification-receipts", {
        "code": rst["code"], "employer_code": "E002", "request_no": rst["request_no"],
    })
    check("换单位仍取不到（EMPLOYER_MISMATCH）",
          st == 403 and body["error"]["code"] == "EMPLOYER_MISMATCH")

    st, admin = call("GET", f"/verification-receipts?code={rst['code']}")
    check("台账仍只有 1 份回执（未因重报重复出具）", admin["total"] == 1)

    print(f"\n阶段二通过 {passed} 项断言。三条验收场景全部实测通过 ✅")


def main() -> int:
    if PHASE == "phase1":
        phase1()
    elif PHASE == "phase2":
        phase2()
    else:
        print(f"未知阶段 {PHASE}（应为 phase1 / phase2）", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except AssertionError as exc:
        print(f"\n❌ {exc}", file=sys.stderr)
        sys.exit(1)
    except urllib.error.URLError as exc:
        print(f"\n❌ 无法连接 {BASE_URL}：{exc}", file=sys.stderr)
        sys.exit(2)
