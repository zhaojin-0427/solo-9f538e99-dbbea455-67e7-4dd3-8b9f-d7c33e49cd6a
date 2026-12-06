"""Pydantic 请求/响应模型。

注意：字段不能直接命名为 ``filter``，它会与 pydantic BaseModel 的内部方法冲突
（字段被静默丢弃并报 422）。内部统一用 ``filter_``，通过序列化别名对外保持 ``filter``。
"""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

FilterName = Literal["B", "V"]
QCStatus = Literal["good", "waste"]


class ConfigIn(BaseModel):
    max_time_diff: float = Field(..., ge=0, description="B/V 两帧曝光中点允许的最大时差（秒）")


class ConfigOut(BaseModel):
    max_time_diff: float
    updated_at: Optional[str] = None


class FrameReport(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    frame_no: str = Field(..., min_length=1, description="帧号，全晚唯一")
    target: str = Field(..., min_length=1, description="目标编号/名称")
    filter_: FilterName = Field(..., alias="filter", description="滤镜：B 或 V")
    midpoint_sec: float = Field(..., ge=0, description="曝光中点秒数（当晚相对秒）")
    qc: QCStatus = Field(..., description="质检结果：good 好片 / waste 废片")


class FrameOut(BaseModel):
    model_config = ConfigDict(from_attributes=True, populate_by_name=True)

    frame_no: str
    target: str
    filter_: FilterName = Field(alias="filter")
    midpoint_sec: float
    qc: QCStatus
    active_claim_id: Optional[int]
    version: int
    created_at: str
    updated_at: str


class FrameReportResult(BaseModel):
    frame: FrameOut
    inserted: bool
    withdrawn_claims: list["ClaimOut"] = []


class PairCandidate(BaseModel):
    target: str
    frame_b: str
    frame_v: str
    midpoint_b: float
    midpoint_v: float
    time_diff: float


class ClaimIn(BaseModel):
    frame_b: str = Field(..., min_length=1)
    frame_v: str = Field(..., min_length=1)


class ClaimOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    frame_b: str
    frame_v: str
    target: str
    midpoint_b: float
    midpoint_v: float
    time_diff: float
    status: Literal["active", "withdrawn"]
    withdraw_reason: Optional[str]
    created_at: str
    withdrawn_at: Optional[str]


class SupplementMatch(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    frame_no: str
    target: str
    filter_: FilterName = Field(alias="filter")
    midpoint_sec: float
    time_diff: float


class SupplementResult(BaseModel):
    frame: FrameOut
    rule: Optional[ConfigOut]
    matches: list[SupplementMatch]


class StatusOut(BaseModel):
    config: Optional[ConfigOut]
    frames_total: int
    frames_good: int
    frames_waste: int
    frames_in_pool: int
    frames_claimed: int
    claims_active: int
    claims_withdrawn: int
    candidate_pairs: list[PairCandidate]


class Message(BaseModel):
    detail: str


FrameReportResult.model_rebuild()
