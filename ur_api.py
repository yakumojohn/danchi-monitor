# ur_api.py
import logging
import random
import re
import time
import urllib.parse
import urllib.request
from urllib.error import HTTPError

log = logging.getLogger("ur_api")

API_BASE = "https://chintai.r6.ur-net.go.jp/chintai/api/"
_DANCHI_ID_RE = re.compile(r"^\\d+_\\d+$")


class RateLimitedError(Exception):
    pass


class UrApi:
    def __init__(self, user_agent, timeout=30, retry_max=3, backoff_base_sec=2):
        self.user_agent = user_agent
        self.timeout = timeout
        self.retry_max = retry_max
        self.backoff_base_sec = backoff_base_sec
        # Filled by get_danchi_list(): the area endpoint already includes vacancy rooms.
        self._rooms_by_danchi = {}

    def _request(self, req: urllib.request.Request) -> bytes:
        """Send a request with bounded retries and exponential backoff."""
        for attempt in range(self.retry_max):
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    return r.read()
            except HTTPError as e:
                if e.code in (403, 429):
                    if attempt == self.retry_max - 1:
                        raise RateLimitedError("rate limited") from e
                    self._sleep_before_retry(attempt)
                else:
                    raise
            except Exception:
                if attempt == self.retry_max - 1:
                    raise
                self._sleep_before_retry(attempt)
        raise RuntimeError("request loop exhausted unexpectedly")

    def _sleep_before_retry(self, attempt: int) -> None:
        delay = self.backoff_base_sec * (2 ** attempt)
        time.sleep(delay + random.uniform(0.05, 0.15))

    def _post(self, path: str, params: dict) -> bytes:
        data = urllib.parse.urlencode(params).encode()
        req = urllib.request.Request(
            API_BASE + path,
            data=data,
            headers={
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                "User-Agent": self.user_agent,
                "Referer": "https://www.ur-net.go.jp/",
                "X-Requested-With": "XMLHttpRequest",
            },
        )
        return self._request(req)

    def _get(self, url: str) -> bytes:
        req = urllib.request.Request(url, headers={"User-Agent": self.user_agent})
        return self._request(req)

    def suggest_station(self, name: str, block: str = "kanto") -> list:
        import json
        return json.loads(self._post(
            "station/suggest/", {"search_value": name, "block": block}
        ).decode("utf-8"))

    def get_cost_time_xml(self, station_cd: str) -> bytes:
        url = (
            "https://www.ur-net.go.jp/chintai/common/xml/cost-time/"
            f"cost-time_{int(station_cd):08d}.xml"
        )
        return self._get(url)

    @staticmethod
    def _normalize_area_property(item: dict) -> dict:
        """Convert UR's area-search response into the project's existing model shape."""
        shisya = str(item.get("shisya") or "")
        danchi = str(item.get("danchi") or "")
        shikibetu = str(item.get("shikibetu") or "0")
        if not (shisya and danchi):
            raise ValueError(f"UR area result missing property identifiers: {item!r}")

        danchi_id = f"{shisya}_{danchi}{shikibetu}"
        normalized_rooms = []
        for room in item.get("room") or []:
            room_id = str(room.get("id") or "")
            if not room_id:
                continue
            room_url = room.get("roomDetailLink") or room.get("urlDetail") or ""
            if not room_url:
                room_url = (
                    f"/chintai/kanto/tokyo/{danchi_id}_room.html?JKSS={room_id}"
                )
            room_name = " ".join(
                part for part in (
                    str(room.get("roomNmMain") or "").strip(),
                    str(room.get("roomNmSub") or "").strip(),
                ) if part
            )
            normalized_rooms.append({
                "id": room_id,
                "name": room_name,
                "rent": room.get("rent") or room.get("rent_normal") or "",
                "commonfee": room.get("commonfee") or "",
                "type": room.get("type") or "",
                "floorspace": room.get("floorspace") or "",
                "floor": room.get("floor") or "",
                "urlDetail": room_url,
                "_source": dict(room),
            })

        return {
            "id": danchi_id,
            "name": item.get("danchiNm") or "",
            "skcs": item.get("place") or "",
            "roomCount": len(normalized_rooms),
            "access": item.get("traffic") or "",
            "_rooms": normalized_rooms,
        }

    def get_danchi_list(self, area: str, station_condition: str = "", wide=None,
                        prefecture: str = "tokyo") -> list:
        """Fetch every property with vacant rooms for one Tokyo ward (UR skcs code).

        Uses the same area endpoint as UR's ward pages. No rent, size, layout,
        walking-time or station/commute filters are sent.
        """
        import json

        results = []
        page_index = 0
        page_size = 100
        while True:
            params = {
                "mode": "area",
                "skcs": str(area),
                "block": "kanto",
                "tdfk": "13",
                "rireki_tdfk": "13",
                "orderByField": "0",
                "pageSize": str(page_size),
                "pageIndex": str(page_index),
                "shisya": "",
                "danchi": "",
                "shikibetu": "",
                "pageIndexRoom": "0",
                "sp": "",
            }
            raw = self._post("bukken/result/bukken_result/", params)
            payload = json.loads(raw.decode("utf-8"))
            if not isinstance(payload, list):
                raise ValueError(
                    f"Unexpected UR area response for skcs={area}: "
                    f"{type(payload).__name__}"
                )
            for item in payload:
                normalized = self._normalize_area_property(item)
                self._rooms_by_danchi[normalized["id"]] = normalized.pop("_rooms")
                results.append(normalized)
            if len(payload) < page_size:
                break
            page_index += 1
            if page_index >= 20:
                raise RuntimeError(f"UR area pagination safety limit reached: skcs={area}")
        return results

    def get_room_list(self, danchi_id: str, station_condition: str = "", wide=None,
                      prefecture: str = "tokyo") -> list:
        """Return the vacancy rooms embedded in the last area-search response."""
        return list(self._rooms_by_danchi.get(danchi_id, []))

    def _split_danchi_id(self, danchi_id: str):
        if not _DANCHI_ID_RE.match(danchi_id or ""):
            log.warning("非法 danchi_id，跳过详情获取: %r", danchi_id)
            return None
        shisya, rest = danchi_id.split("_", 1)
        if len(shisya) != 2 or len(rest) != 4:
            log.warning("danchi_id 长度异常，跳过详情获取: %r", danchi_id)
            return None
        return shisya, rest[:3], rest[3]

    def get_room_detail(self, danchi_id: str, room_id: str) -> dict:
        import json
        parts = self._split_danchi_id(danchi_id)
        if parts is None:
            return {}
        shisya, danchi, shikibetu = parts
        params = {
            "id": room_id, "shisya": shisya, "danchi": danchi,
            "shikibetu": shikibetu, "sp": "",
        }
        raw = self._post("bukken/detail/detail_room/", params)
        data = json.loads(raw.decode("utf-8"))
        return data[0] if data else {}

    def get_danchi_detail(self, danchi_id: str) -> dict:
        import json
        parts = self._split_danchi_id(danchi_id)
        if parts is None:
            return {}
        shisya, danchi, shikibetu = parts
        params = {
            "id": danchi_id, "shisya": shisya, "danchi": danchi,
            "shikibetu": shikibetu, "sp": "",
        }
        raw = self._post("bukken/detail/detail_bukken_bukken/", params)
        data = json.loads(raw.decode("utf-8"))
        return data[0] if data else {}
