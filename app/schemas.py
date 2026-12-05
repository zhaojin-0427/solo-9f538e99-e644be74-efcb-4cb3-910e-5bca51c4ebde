"""API 请求/响应模型（请求体校验；响应主要由 services 组装为 dict）。"""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field, field_validator

#: 纸号/学号会直接出现在 URL 路径中，排除路径分隔符与片段符号
_UNSAFE_IN_PATH = set("/\\?#")


def _ensure_path_safe(value: str, field_name: str) -> str:
    bad = sorted({ch for ch in value if ch in _UNSAFE_IN_PATH})
    if bad:
        raise ValueError(f"{field_name} 不能包含 / \\ ? # 等 URL 路径字符：{''.join(bad)}")
    return value


class WindowCreate(BaseModel):
    code: str = Field(
        min_length=1,
        max_length=32,
        pattern=r"^[A-Za-z0-9_-]+$",
        description="窗口代码，全局唯一，如 W03",
        examples=["W03"],
    )
    name: str = Field(min_length=1, max_length=64, description="窗口名称，如 接替窗口")

    @field_validator("code", "name")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.strip()


class BatchItemIn(BaseModel):
    student_no: str = Field(
        min_length=1,
        max_length=64,
        description="学员稳定身份键（学号/工号），用于“每人至多一张待印或有效证”判定",
        examples=["S2026001"],
    )
    student_name: str = Field(min_length=1, max_length=64, description="学员姓名", examples=["张三"])
    paper_no: str = Field(
        min_length=1,
        max_length=64,
        description="证书纸上的预印号，全局唯一且登记后永不可复用（大小写不敏感、去首尾空格）",
        examples=["P-2026-0001"],
    )

    @field_validator("student_no", "student_name", "paper_no")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.strip()

    @field_validator("student_no")
    @classmethod
    def _check_student_path(cls, v: str) -> str:
        return _ensure_path_safe(v, "student_no")

    @field_validator("paper_no")
    @classmethod
    def _check_paper_path(cls, v: str) -> str:
        return _ensure_path_safe(v, "paper_no")


class BatchCreate(BaseModel):
    window_code: str = Field(
        min_length=1, max_length=32, description="办理窗口代码，如 W01 / W02", examples=["W01"]
    )
    batch_no: Optional[str] = Field(
        default=None, max_length=64, description="可选批次号；不传则自动生成"
    )
    reason: Optional[str] = Field(default=None, max_length=200, description="批次备注")
    items: list[BatchItemIn] = Field(
        min_length=1,
        max_length=500,
        description="本批登记的学员与预印纸号清单；存在任一冲突则整批退回、全部不写入",
    )

    @field_validator("window_code", "batch_no", "reason")
    @classmethod
    def _strip_optional(cls, v: Optional[str]) -> Optional[str]:
        return v.strip() if isinstance(v, str) else v


class CancelRequest(BaseModel):
    reason: Optional[str] = Field(
        default=None, max_length=200, description="撤批原因，如“第一窗口停办”"
    )


class PrintReportRequest(BaseModel):
    note: Optional[str] = Field(default=None, max_length=200, description="报印成备注")


class BatchPrintReportRequest(BaseModel):
    paper_nos: list[str] = Field(
        min_length=1,
        max_length=500,
        description="本批已报印成的纸号列表（可只报部分；逐条返回结果）",
    )
    note: Optional[str] = Field(default=None, max_length=200)

    @field_validator("paper_nos")
    @classmethod
    def _strip_papers(cls, v: list[str]) -> list[str]:
        return [x.strip() for x in v if x.strip()]


class WindowCloseRequest(BaseModel):
    reason: Optional[str] = Field(default=None, max_length=200, description="停办原因")


# ---------------------------------------------------------------------------
# 用人单位 / 核验码 / 核验回执
# ---------------------------------------------------------------------------

class EmployerCreate(BaseModel):
    code: str = Field(
        min_length=1,
        max_length=32,
        pattern=r"^[A-Za-z0-9_-]+$",
        description="单位编号，全局唯一，如 E003（去首尾空格并统一大写）",
        examples=["E003"],
    )
    name: str = Field(min_length=1, max_length=64, description="单位名称", examples=["某科技有限公司"])

    @field_validator("code", "name")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.strip()


class VerificationCodeCreate(BaseModel):
    paper_no: str = Field(
        min_length=1,
        max_length=64,
        description="已签发证书的预印纸号（证书须为“有效/已签发”状态）",
        examples=["P-2026-0001"],
    )
    employer_code: str = Field(
        min_length=1,
        max_length=32,
        description="指定用人单位编号（须已在名册中）",
        examples=["E001"],
    )
    consent_note: str = Field(
        min_length=1,
        max_length=200,
        description="学员同意凭据（教务须先取得学员同意，如“学员张三 2026-12-05 书面同意”）",
        examples=["学员张三 2026-12-05 书面同意向该单位核验"],
    )

    @field_validator("paper_no", "employer_code", "consent_note")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.strip()


class VerificationCodeRevokeRequest(BaseModel):
    reason: Optional[str] = Field(
        default=None, max_length=200, description="撤回原因，如“学员撤回授权”"
    )


class VerificationReceiptSubmit(BaseModel):
    code: str = Field(
        min_length=1,
        max_length=64,
        description="核验码（教务开出后交给单位）",
        examples=["VC-20261205-9F3A7C2E"],
    )
    employer_code: str = Field(
        min_length=1,
        max_length=32,
        description="单位编号（须与开码时指定的单位一致）",
        examples=["E001"],
    )
    request_no: str = Field(
        min_length=1,
        max_length=64,
        description="单位自编请求号（原样保存、区分大小写；同一码重报须用原请求号才能取回原回执）",
        examples=["REQ-20261205-001"],
    )

    @field_validator("code", "employer_code", "request_no")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.strip()
