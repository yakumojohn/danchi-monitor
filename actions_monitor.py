# actions_monitor.py — GitHub Actions 实时上新监控
# 每次运行: 抓全量在架房 → 快照 diff → 上新打分推送 Discord → 覆盖快照(有变化才 commit)
import json
import os
import subprocess
import sys
from copy import deepcopy

import costtime
import models as M
import notify
import score as S
from config import load_config
from ur_api import UrApi

SNAPSHOT_PATH = "snapshot/rooms.json"
SNAPSHOT_KEYS = ("table", "danchi_static", "rooms")


# ---- 快照读写 ----

def load_snapshot(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    return _normalize_snapshot(data)


def _normalize_snapshot(data):
    """Return a safe snapshot shape for both file and remote stores."""
    if not isinstance(data, dict):
        return None
    normalized = dict(data)
    for key in SNAPSHOT_KEYS:
        if not isinstance(normalized.get(key), dict):
            normalized[key] = {}
    return normalized


def _empty_snapshot():
    return {key: {} for key in SNAPSHOT_KEYS}


def save_snapshot(path, snapshot):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(snapshot, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


class FileStore:
    """默认快照存储：写本地 JSON 文件（GitHub Actions / 本地调试路径）。"""
    def __init__(self, path):
        self.path = path

    def load(self):
        return load_snapshot(self.path)

    def save(self, snapshot):
        save_snapshot(self.path, snapshot)


# ---- diff / 基线 ----

def diff_new(current, previous):
    """上一快照中没有的新房间 {room_id: info}；previous 空(首跑) → {} 静默基线。"""
    if not previous:
        return {}
    return {rid: info for rid, info in current.items() if rid not in previous}


# ---- 通勤表: cond 由 table 派生; table 静态缓存, 避免每次重下 185KB XML ----

def build_cond(dest_cd, table, cost_max, change_max):
    return costtime.build_station_condition(dest_cd, table, cost_max, change_max)


def _load_table(api, cfg, snapshot):
    if snapshot.get("table"):
        return snapshot["table"]
    xml = api.get_cost_time_xml(cfg.destination.station_cd)
    table = costtime.parse_cost_time(xml, cfg.destination.commute_max_min, cfg.destination.change_max)
    snapshot["table"] = table
    return table


# ---- 采集当前全量在架房 ----

def current_rooms(api, cfg, cond, table, danchi_static):
    """遍历 areas 收集当前全量在架房; 首次见到的团地算通勤/电梯并入缓存。返回 {room_id: info}。"""
    rooms = {}
    for area in cfg.areas:
        for d in api.get_danchi_list(area, cond, cfg.wide_filter, "tokyo"):
            if int(d.get("roomCount") or 0) <= 0:
                continue
            did = d["id"]
            danchi = M.parse_danchi(d, "tokyo")
            if did not in danchi_static:
                commute = costtime.resolve_commute_min(danchi.station_name, api, table)
                try:
                    elevator = "エレベーター" in (api.get_danchi_detail(did).get("facility") or "")
                except Exception:
                    continue
                danchi_static[did] = {"commute_min": commute, "has_elevator": elevator,
                                      "walk_min": danchi.walk_min, "name": d.get("name") or "",
                                      "skcs": d.get("skcs") or ""}
            st = danchi_static[did]
            danchi.commute_min = st["commute_min"]
            danchi.has_elevator = st["has_elevator"]
            for r in api.get_room_list(did, cond, cfg.wide_filter, "tokyo"):
                room = M.parse_room(r, danchi)
                rooms[room.room_id] = {"danchi_id": did, "name": room.name, "url": room.url,
                                       "rent": room.rent, "commonfee": room.commonfee,
                                       "madori": room.madori, "area": room.area, "floor": room.floor}
    return rooms


# ---- 上新: 富化+打分+通知 ----

def _build_room(rid, info, st):
    return M.Room(room_id=rid, danchi_id=info["danchi_id"], danchi_name=st["name"],
                  name=info["name"], url=info["url"], rent=info["rent"], commonfee=info["commonfee"],
                  madori=info["madori"], area=info["area"], floor=info["floor"], total_floors=0,
                  has_elevator=st["has_elevator"], renovated=False, walk_min=st["walk_min"],
                  commute_min=st["commute_min"], prefecture="tokyo", skcs=st["skcs"])


def _enrich_new_rooms(api, cfg, danchi_static, new_items, failed):
    """对每个新房间构建 Room + 拉详情富化。返回 {room_id: Room}；失败进 failed(下次运行重试)。"""
    enriched = {}
    for rid, info in new_items.items():
        st = danchi_static.get(info["danchi_id"])
        if not st:
            failed.add(rid)
            continue
        try:
            room = _build_room(rid, info, st)
            detail = api.get_room_detail(info["danchi_id"], rid)
            M.enrich_room_from_detail(room, detail, cfg.precise.renovated_keywords)
            enriched[rid] = room
        except Exception:
            failed.add(rid)
    return enriched


def _push_candidates(cfg, webhook, enriched, notify_fn):
    """推送新房源，返回 (推送数, 通知失败的 room_id 集合)。"""
    failed = set()
    top_n = getattr(cfg, "push_top_n", None)
    candidates = []
    commute_max = getattr(getattr(cfg, "destination", None), "commute_max_min", 60)

    for rid, room in enriched.items():
        if not S.hard_pass(room, cfg.precise, commute_max):
            continue
        score = S.score_room(room, cfg.weights, commute_max)
        if top_n is None:
            ok, score, reason = S.should_push(room, cfg)
            if not ok:
                continue
        else:
            reason = f"评分{score} 步行{room.walk_min}分 月租{room.rent:,}円 面积{room.area:.0f}㎡ {room.madori}"
            if room.has_elevator:
                reason += " 有电梯"
        candidates.append((score, rid, room, reason))

    if top_n is not None:
        candidates = sorted(candidates, key=lambda item: (-item[0], item[1]))[:top_n]

    pushed = 0
    for score, rid, room, reason in candidates:
        if notify_fn(webhook, room, score, reason):
            pushed += 1
        else:
            failed.add(rid)
    return pushed, failed


def run(cfg, api, snapshot_path=SNAPSHOT_PATH, notify_fn=None, store=None):
    if notify_fn is None:
        mention = getattr(getattr(cfg, "discord", None), "mention", "@everyone")
        notify_fn = lambda webhook, room, score, reason: notify.notify_new_room(
            webhook, room, score, reason, mention=mention
        )
    if store is None:
        store = FileStore(snapshot_path)
    webhook = getattr(getattr(cfg, "discord", None), "webhook_url", "")
    previous = _normalize_snapshot(store.load()) or _empty_snapshot()
    # 某些 Store（例如内存/Firebase fake）会返回内部可变对象；复制后再修改，
    # 才能可靠地比较本轮是否真的发生了变化。
    snapshot = deepcopy(previous)
    previous_rooms = previous["rooms"]   # 本次运行前的快照房间(计算 removed 用)
    table = _load_table(api, cfg, snapshot)
    cond = build_cond(cfg.destination.station_cd, table,
                      cfg.destination.commute_max_min, cfg.destination.change_max)
    danchi_static = snapshot["danchi_static"]
    rooms = current_rooms(api, cfg, cond, table, danchi_static)
    new_items = diff_new(rooms, previous_rooms)
    failed = set()
    enriched = _enrich_new_rooms(api, cfg, danchi_static, new_items, failed)
    pushed, notify_failed = _push_candidates(cfg, webhook, enriched, notify_fn)
    failed.update(notify_failed)  # 通知失败 → 不进快照，下次运行重试
    snapshot["danchi_static"] = danchi_static
    snapshot["rooms"] = {rid: info for rid, info in rooms.items() if rid not in failed}
    old = _normalize_snapshot(store.load()) or {}
    store.save(snapshot)
    added = [{"id": rid, "url": info.get("url", "")} for rid, info in new_items.items()]
    removed = [{"id": rid, "url": info.get("url", "")}
               for rid, info in previous_rooms.items() if rid not in rooms]
    return {"total": len(rooms), "new": len(new_items), "pushed": pushed,
            "changed": old != snapshot, "added": added, "removed": removed}


# ---- 提交快照(仅 Actions; 本地无 GITHUB_TOKEN 跳过) ----

def _commit_snapshot(path, room_count):
    if not os.environ.get("GITHUB_TOKEN"):
        return False
    branch = os.environ.get("GITHUB_REF_NAME") or "main"   # Actions 是 detached HEAD, 先回分支再 push
    # Keep the freshly generated snapshot aside, fast-forward to the latest
    # remote branch (which may contain a concurrent monitor snapshot commit),
    # then restore only our snapshot file. This avoids rebasing two competing
    # snapshots of the same JSON file and preserves code/config commits.
    temp_snapshot = "/tmp/danchi-monitor-snapshot.json"
    r = subprocess.run(["cp", path, temp_snapshot], capture_output=True, text=True)
    if r.returncode != 0:
        print(f"[commit] FAIL snapshot backup: {r.stderr.strip()}", file=sys.stderr)
        return False
    for cmd in (
        ["git", "config", "user.email", "github-actions[bot]@users.noreply.github.com"],
        ["git", "config", "user.name", "github-actions[bot]"],
        ["git", "fetch", "origin", branch],
        ["git", "checkout", "-B", branch, f"origin/{branch}"],
        ["cp", temp_snapshot, path],
        ["git", "add", path],
    ):
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            print(f"[commit] FAIL {' '.join(cmd[:2])}: {r.stderr.strip()}", file=sys.stderr)
            return False
    r = subprocess.run(["git", "commit", "-m", f"snapshot: {room_count} rooms"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        print(f"[commit] FAIL commit: {r.stderr.strip()}", file=sys.stderr)
        return False
    p = subprocess.run(["git", "push", "origin", branch], capture_output=True, text=True)
    if p.returncode != 0:
        print(f"[commit] FAIL push: {p.stderr.strip()}", file=sys.stderr)
        return False
    return True



# ---- All-change monitor: no score/rent/area/layout/floor/commute filtering ----

def _room_record(room, danchi):
    """Stable, JSON-serializable record of every material listing field."""
    return {
        "room_id": str(room.room_id),
        "danchi_id": str(room.danchi_id),
        "danchi_name": str(room.danchi_name or ""),
        "name": str(room.name or ""),
        "url": str(room.url or ""),
        "rent": int(room.rent or 0),
        "commonfee": int(room.commonfee or 0),
        "madori": str(room.madori or ""),
        "area": float(room.area or 0),
        "floor": int(room.floor or 0),
        "total_floors": int(room.total_floors or 0),
        "walk_min": int(room.walk_min or 0),
        "station_name": str(danchi.station_name or ""),
        "address": str(room.skcs or ""),
        "prefecture": str(room.prefecture or ""),
    }


def _field_changes(before, after):
    labels = {
        "danchi_name": "团地名称", "name": "房间名称", "rent": "租金",
        "commonfee": "管理费", "madori": "户型", "area": "面积",
        "floor": "楼层", "total_floors": "总楼层", "walk_min": "车站步行",
        "station_name": "最近车站", "address": "地址", "url": "房源链接",
    }
    ignored = {"room_id", "danchi_id", "prefecture"}
    changes = []
    for key in sorted(set(before) | set(after)):
        if key in ignored:
            continue
        old, new = before.get(key), after.get(key)
        if old != new:
            changes.append({"field": key, "label": labels.get(key, key),
                            "before": old, "after": new})
    return changes


def run_all_changes(cfg, api, snapshot_path=SNAPSHOT_PATH, notify_fn=None, store=None):
    """Monitor new/restored/unavailable listings; ignore detail-only changes."""
    if notify_fn is None:
        notify_fn = notify.notify_room_event
    if store is None:
        store = FileStore(snapshot_path)
    webhook = getattr(getattr(cfg, "discord", None), "webhook_url", "")
    previous = _normalize_snapshot(store.load()) or _empty_snapshot()
    old_rooms = previous["rooms"]
    table = _load_table(api, cfg, previous)
    cond = build_cond(cfg.destination.station_cd, table,
                      cfg.destination.commute_max_min, cfg.destination.change_max)

    current = {}
    # An exception from any ward aborts the entire scan. We must never interpret
    # a partial API response as 23-ward removals.
    for area in cfg.areas:
        danchi_list = api.get_danchi_list(area, "", None, "tokyo")
        for item in danchi_list:
            danchi = M.parse_danchi(item, "tokyo")
            danchi.has_elevator = False
            danchi.commute_min = 0
            room_list = api.get_room_list(danchi.danchi_id, "", None, "tokyo")
            for raw in room_list:
                room = M.parse_room(raw, danchi)
                rec = _room_record(room, danchi)
                # Preserve additional fields returned by UR (e.g. special rent,
                # application state, vacancy notes) for meaningful diff detection.
                rec["source"] = raw.get("_source", raw)
                current[room.room_id] = rec

    # If a previously populated inventory suddenly becomes empty, treat it as
    # an incomplete/invalid response rather than mass delisting.
    if old_rooms and not current:
        raise RuntimeError("All 23 wards returned zero rooms; refusing to infer removals")

    # Scope changed from the former Tokyo-metro-area monitor to Tokyo 23 wards.
    # Establish a fresh silent baseline so suburban listings in the old snapshot
    # are not misreported as delisted.
    if previous.get("scope") != "tokyo_23_wards" or not old_rooms:
        baseline = deepcopy(previous)
        baseline["scope"] = "tokyo_23_wards"
        baseline["rooms"] = current
        baseline["unavailable"] = {}
        store.save(baseline)
        return {"total": len(current), "new": 0, "updated": 0,
                "unavailable": 0, "changed": bool(current), "baseline": True}

    events = []
    unavailable_count = 0
    updated_count = 0
    new_count = 0

    for room_id, info in current.items():
        old = old_rooms.get(room_id)
        if old is None:
            event = "restored" if room_id in previous.get("unavailable", {}) else "new"
            events.append((event, info, None, []))
            new_count += 1
            continue
        # Detail-only changes (rent, common fee, area, layout, floor, etc.)
        # are intentionally ignored; keep monitoring lifecycle events only.

    # Track missing rooms across runs. The active-room snapshot drops a room
    # after its first miss, so also carry forward IDs in the unavailable map.
    # Notify only after two consecutive complete scans omit the same room.
    unavailable = dict(previous.get("unavailable") or {})
    missing_ids = (set(old_rooms) | set(unavailable)) - set(current)
    for room_id in missing_ids:
        prior = unavailable.get(room_id, {})
        old_record = old_rooms.get(room_id) or prior.get("record", {})
        state = dict(prior)
        state["misses"] = int(prior.get("misses", 0)) + 1
        state["record"] = old_record
        if state["misses"] >= 2 and not state.get("notified"):
            events.append(("unavailable", old_record, None, []))
            state["notified"] = True
            unavailable_count += 1
        unavailable[room_id] = state

    # Rooms that reappear are reported as restored, then removed from the
    # unavailable tracker. New rooms are handled in the loop above.
    for room_id in list(unavailable):
        if room_id in current:
            unavailable.pop(room_id, None)

    # Notify before committing. If Discord fails, preserve the previous snapshot
    # so the same event will be retried next scheduled run.
    for event_type, info, old, changes in events:
        if not notify_fn(webhook, event_type, info, old, changes):
            raise RuntimeError(f"Discord notification failed for {event_type}: {info.get('room_id')}")

    next_snapshot = deepcopy(previous)
    next_snapshot["rooms"] = current
    next_snapshot["unavailable"] = unavailable
    next_snapshot["table"] = table
    store.save(next_snapshot)
    return {
        "total": len(current), "new": new_count, "updated": updated_count,
        "unavailable": unavailable_count, "changed": bool(events),
        "baseline": False,
    }

def main():
    cfg = load_config("config.actions.yaml")
    webhook = getattr(getattr(cfg, "discord", None), "webhook_url", "")
    if not webhook:
        print("ERROR: DANCHI_DISCORD_WEBHOOK secret 未设置, 通知无法发出", file=sys.stderr)
        return 2
    api = UrApi(cfg.http.user_agent, cfg.http.timeout, cfg.http.retry_max, cfg.http.backoff_base_sec)
    stat = run_all_changes(cfg, api)
    print(
        f"total={stat['total']} new={stat['new']} updated={stat['updated']} "
        f"unavailable={stat['unavailable']} changed={stat['changed']} baseline={stat['baseline']}",
        flush=True,
    )
    if stat["changed"] and not _commit_snapshot(SNAPSHOT_PATH, stat["total"]):
        print("ERROR: 快照 commit/push 失败(见上方 [commit] 输出)", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
