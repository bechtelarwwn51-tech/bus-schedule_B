"""route.json 的資料格式"""
from pydantic import BaseModel, Field, model_validator


class Stop(BaseModel):
    seq: int = Field(ge=1, description="站序，從 1 開始")
    stop_id: str = Field(min_length=1)
    stop_name: str = Field(min_length=1)


class RouteParams(BaseModel):
    seat_capacity: int = Field(gt=0, description="每車可載人數")
    fleet_size: int = Field(gt=0, description="可用車輛數")
    one_way_minutes: int = Field(gt=0, description="單程行駛時間（分鐘）")
    layover_minutes: int = Field(ge=0, description="端點休息時間（分鐘）")
    target_load_factor: float = Field(gt=0, le=1, description="目標滿載率，例如 0.8")
    max_headway_minutes: int = Field(ge=5, le=120, description="最長班距（分鐘）")


class CollectorSpec(BaseModel):
    tp_route_id: str = Field(min_length=1, description="臺北市公車路線代碼 Id")
    tp_match_ids: list[str] = Field(default_factory=list, description="對應 BusSeatEvent 的 RouteID 清單")
    tp_route_name: str = Field(min_length=1, description="臺北市公車路線名稱")
    go_back: str = Field(pattern=r"^[01]$", description="0 去程、1 返程")
    enabled: bool = True


class Route(BaseModel):
    schema_version: str = "1.0"
    route_id: str = Field(min_length=1, max_length=30, pattern=r"^[A-Za-z0-9_-]+$")
    route_name: str = Field(min_length=1)
    direction: str = "去程"
    stops: list[Stop] = Field(min_length=2, description="至少 2 站")
    params: RouteParams
    collector: CollectorSpec | None = None

    @model_validator(mode="after")
    def check_stops(self):
        seqs = sorted(s.seq for s in self.stops)
        if seqs != list(range(1, len(seqs) + 1)):
            raise ValueError("站序必須從 1 開始連續編號，不能重複或跳號")
        ids = [s.stop_id for s in self.stops]
        if len(set(ids)) != len(ids):
            raise ValueError("同一條路線的 stop_id 不能重複")
        return self
