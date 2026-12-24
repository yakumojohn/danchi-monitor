# notify.py
import requests


def send_discord(webhook_url: str, title: str, fields: list, color: int,
                 url: str = "", content: str = "") -> bool:
    if not webhook_url:
        return False
    embed = {"title": title[:256], "color": color, "fields": fields[:25]}
    if url:
        embed["url"] = (
            url if url.startswith("http")
            else "https://www.ur-net.go.jp" + url
        )
    payload = {"embeds": [embed]}
    if content:
        payload["content"] = content
    try:
        response = requests.post(webhook_url, json=payload, timeout=10)
        return response.status_code in (200, 204)
    except Exception:
        return False


def notify_room_event(webhook_url: str, event_type: str, info: dict,
                      previous: dict = None, changes: list = None) -> bool:
    """Notify every vacancy lifecycle or listing-data change; no scoring/filtering."""
    labels = {
        "new": ("🆕 东京23区 UR 新空室", 0x2ECC71),
        "updated": ("🔄 东京23区 UR 房源信息更新", 0xF39C12),
        "unavailable": ("⚠️ 东京23区 UR 空室从列表消失", 0xE74C3C),
        "restored": ("♻️ 东京23区 UR 空室重新出现", 0x3498DB),
    }
    title, color = labels.get(event_type, ("🔔 东京23区 UR 房源变化", 0x5865F2))
    danchi_name = str(info.get("danchi_name") or "UR团地")
    room_name = str(info.get("name") or info.get("room_id") or "")
    address = str(info.get("address") or "")
    fields = [
        {"name": "团地 / 房间", "value": f"{danchi_name} {room_name}".strip()[:1024], "inline": False},
        {"name": "地址", "value": address[:1024] or "未取得", "inline": True},
        {"name": "租金", "value": f'{info.get("rent", 0):,}円', "inline": True},
        {"name": "管理费", "value": f'{info.get("commonfee", 0):,}円', "inline": True},
        {"name": "户型 / 面积", "value": f'{info.get("madori", "")} / {info.get("area", 0)}㎡'[:1024], "inline": True},
        {"name": "楼层", "value": str(info.get("floor") or "未取得")[:1024], "inline": True},
    ]
    if changes:
        lines = []
        for change in changes:
            key = change.get("label", change.get("field", "信息"))
            before = change.get("before", "—")
            after = change.get("after", "—")
            lines.append(f"{key}: {before} → {after}")
        fields.append({"name": "变化内容", "value": "\n".join(lines)[:1024], "inline": False})
    if event_type == "unavailable":
        fields.append({
            "name": "状态说明",
            "value": "该房间已连续两次完整扫描未出现在 UR 当前空室列表中；可能已申请、募集停止或信息被撤下。",
            "inline": False,
        })
    mention = "@everyone " if event_type == "new" else ""
    content = f"{mention}{title}" if mention else ""
    return send_discord(
        webhook_url, title, fields, color, info.get("url") or "", content=content
    )


# Backward-compatible wrappers for the original scoring-based monitor.
def notify_new_room(webhook_url: str, room, score: float, reason: str,
                    mention: str = "@everyone") -> bool:
    info = {
        "room_id": room.room_id, "danchi_name": room.danchi_name,
        "name": room.name, "url": room.url, "rent": room.rent,
        "commonfee": room.commonfee, "madori": room.madori,
        "area": room.area, "floor": room.floor, "address": room.skcs,
    }
    return notify_room_event(webhook_url, "new", info)


def notify_llm_comment(webhook_url: str, room, comment: str) -> bool:
    fields = [{"name": "🤖 LLM点评", "value": comment or "（无）", "inline": False}]
    room_display = f"{room.danchi_name} {room.name}".strip()
    return send_discord(webhook_url, f"📝 {room_display} 点评", fields, 0x9b59b6, room.url)
