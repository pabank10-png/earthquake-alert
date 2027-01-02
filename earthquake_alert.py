import os
import json
import requests
import smtplib
import time
from concurrent.futures import ThreadPoolExecutor
from html import escape
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from math import radians, cos, sin, asin, sqrt
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from datetime import datetime, timezone, timedelta

# ============================================================
# ⚙️ ตั้งค่าระบบ
# ============================================================
LINE_CHANNEL_ACCESS_TOKEN = os.getenv("LINE_TOKEN", "")
LINE_GROUP_IDS = [gid.strip() for gid in os.getenv("LINE_GROUP_IDS", "").split(",") if gid.strip()]
EMAIL_SENDER = os.getenv("EMAIL_SENDER", "")
EMAIL_PASSWORD = os.getenv("EMAIL_PASSWORD", "")
EMAIL_RECEIVERS = [email.strip() for email in os.getenv("EMAIL_RECEIVERS", "").split(",") if email.strip()]

SMTP_SERVER = "smtp.gmail.com"
SMTP_PORT = 587
MIN_MAGNITUDE = 5.0
HOURS_BACK = 0.25 
MAX_EVENT_AGE_HOURS = 36 
SENT_FILE = "sent_earthquakes.json"
MAX_HISTORY = 200
SOURCE_MATCH_TIME_MINUTES = 5
SOURCE_MATCH_DISTANCE_KM = 50
SOURCE_MATCH_MAG_DIFF = 0.6
TMD_RSS_URL = "https://earthquake.tmd.go.th/feed/rss_tmd.xml"

MONITORED_POINTS = [
    {"lat": 39.60594025, "lon": -8.852126644},
    {"lat": 52.50569518, "lon": 5.084352641},
    {"lat": 52.00712918, "lon": 4.165127331},
    {"lat": 51.56344144, "lon": 5.706959515},
    {"lat": 52.41243645, "lon": 4.828799606},
    {"lat": 52.40515851, "lon": 5.244806542}
]
RADIUS_KM = 600
MONITORED_BOUNDS = [
    {"min_lat": -15, "max_lat": 30, "min_lon": 88, "max_lon": 145},
]
ICT = timezone(timedelta(hours=7))

def haversine(lat1, lon1, lat2, lon2):
    R = 6371
    dLat = radians(lat2 - lat1)
    dLon = radians(lon2 - lon1)
    a = sin(dLat/2)**2 + cos(radians(lat1)) * cos(radians(lat2)) * sin(dLon/2)**2
    c = 2 * asin(sqrt(a))
    return R * c

def is_target_location(event):
    lat, lon = event['lat'], event['lon']

    for bounds in MONITORED_BOUNDS:
        if (
            bounds["min_lat"] <= lat <= bounds["max_lat"]
            and bounds["min_lon"] <= lon <= bounds["max_lon"]
        ):
            return True

    for point in MONITORED_POINTS:
        if haversine(point['lat'], point['lon'], lat, lon) <= RADIUS_KM:
            return True

    return False

def load_history():
    """Load sent history, including legacy ID-only entries."""
    try:
        with open(SENT_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return []

    if not isinstance(data, list):
        raise ValueError("Invalid alert history")

    history = []
    for item in data:
        if isinstance(item, str) and item:
            history.append({"legacy_id": item})
        elif isinstance(item, dict):
            history.append(item)
    return history


def save_history(history):
    """Save recent event fingerprints and source IDs."""
    unique = {}
    for item in history:
        key = item.get("legacy_id") or (item.get("source"), item.get("source_id") or item.get("fingerprint"))
        if key:
            unique[key] = item

    recent = list(unique.values())[-MAX_HISTORY:]
    with open(SENT_FILE, "w", encoding="utf-8") as f:
        json.dump(recent, f, ensure_ascii=False, indent=2)
    print(f"💾 บันทึก history แล้ว {len(recent)} รายการ")


def fetch_earthquakes():
    """ดึงข้อมูลจาก EMSC - จัดการ Error กรณีข้อมูลว่าง"""
    now = datetime.now(timezone.utc)
    updated_after = now - timedelta(hours=HOURS_BACK)
    event_start_time = now - timedelta(hours=MAX_EVENT_AGE_HOURS)
    
    url = "https://www.seismicportal.eu/fdsnws/event/1/query"
    params = {
        "format": "json",
        "updatedafter": updated_after.strftime("%Y-%m-%dT%H:%M:%S"),
        "start": event_start_time.strftime("%Y-%m-%dT%H:%M:%S"),
        "minmag": MIN_MAGNITUDE,
        "orderby": "time"
    }
    
    print(f"⚪ [EMSC] ดึงข้อมูลอัปเดตหลัง: {updated_after.astimezone(ICT).strftime('%H:%M:%S')} ICT")
    
    resp = requests.get(url, params=params, timeout=(5, 12))
    
    resp.raise_for_status()
    if resp.status_code == 204:
        return []
    try:
        data = resp.json()
    except ValueError:
        data = [json.loads(line) for line in resp.text.splitlines() if line.strip()]
        if not data:
            raise ValueError("Empty EMSC response")
    if isinstance(data, dict):
        data = data.get("features", [data] if "properties" in data or "time" in data else None)
    if not isinstance(data, list):
        raise ValueError("Unexpected EMSC response")
    return data


def parse_source_time(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        try:
            return parsedate_to_datetime(str(value)).astimezone(timezone.utc)
        except (TypeError, ValueError):
            return None


def is_recent_tmd_publication(event, now_utc):
    """Accept TMD entries published from now back through the last 15 minutes."""
    published_at = event.get("available_at")
    if published_at is None or published_at.tzinfo is None:
        return False

    publication_age = now_utc - published_at
    return timedelta(0) <= publication_age <= timedelta(hours=HOURS_BACK)


def fetch_tmd_earthquakes():
    """Fetch TMD's official RSS feed."""
    resp = requests.get(TMD_RSS_URL, timeout=(5, 12))
    resp.raise_for_status()
    root = ET.fromstring(resp.content)
    if root.find("channel") is None:
        raise ValueError("Unexpected TMD RSS")
    ns = {"geo": "http://www.w3.org/2003/01/geo/", "tmd": "http://www.earthquake.tmd.go.th"}
    events = []

    for item in root.findall("./channel/item"):
        try:
            event = parse_tmd_item(item, ns)
        except (ValueError, TypeError, OverflowError):
            event = None
        if event:
            events.append(event)
        else:
            print("::warning::Skipped invalid TMD event")
    if not events:
        raise ValueError("Empty or invalid TMD feed")
    return events


def parse_tmd_item(item, ns):
    link = item.findtext("link", "")
    event_time = parse_source_time(item.findtext("tmd:time", "", ns).replace(" UTC", "+00:00"))
    available_at = parse_source_time(item.findtext("pubDate", ""))
    if not event_time or not event_time.tzinfo:
        return None

    event_id = link.split("earthquake=")[-1] if "earthquake=" in link else ""
    return {
        "id": event_id or f"TMD-{event_time.isoformat()}",
        "source": "TMD",
        "source_id": event_id,
        "available_at": available_at,
        "event_dt_utc": event_time,
        "mag": float(item.findtext("tmd:magnitude", "0", ns)),
        "place": item.findtext("title", "Unknown Region").strip(),
        "time": event_time.astimezone(ICT).strftime("%d %b %Y %H:%M ICT"),
        "depth": float(item.findtext("tmd:depth", "0", ns)),
        "lat": float(item.findtext("geo:lat", "0", ns)),
        "lon": float(item.findtext("geo:long", "0", ns)),
        "source_url": link,
        "usgs_url": link,
        "map_url": f"https://www.google.com/maps?q={item.findtext('geo:lat', '0', ns)},{item.findtext('geo:long', '0', ns)}",
    }


def build_event_id(eq):
    # EMSC มี field ต่างจาก USGS เล็กน้อย
    if isinstance(eq, dict):
        props = eq.get("properties", eq)
        unid = props.get("unid") or eq.get("id")
        if unid: return str(unid)
        # ถ้าไม่มี ID จริงๆ ให้สร้างจากข้อมูล
        return f"{props.get('time')}|{props.get('mag')}|{props.get('lat')}|{props.get('lon')}"
    return str(eq)

def parse_event(eq):
    """แปลงข้อมูล EMSC ให้เข้ากับรูปแบบเดิมของเรา"""
    # ตรวจสอบว่าเป็นรูปแบบ GeoJSON (features) หรือแบบ Direct JSON
    props = eq.get("properties", eq)
    geom = eq.get("geometry", {})
    coords = geom.get("coordinates", [props.get("lon"), props.get("lat"), props.get("depth")])

    time_val = props.get("time", "")
    ev_dt = parse_source_time(time_val)
    if not ev_dt or not ev_dt.tzinfo:
        raise ValueError("Invalid EMSC event time")

    # EMSC ใช้ flynn_region สำหรับชื่อสถานที่
    place = props.get("flynn_region") or props.get("place") or "Unknown Region"
    unid = props.get("unid") or eq.get("id", "")
    
    return {
        "id": build_event_id(eq),
        "mag": float(props["mag"]),
        "place": place,
        "time": ev_dt.astimezone(ICT).strftime("%d %b %Y %H:%M ICT"),
        "event_dt_utc": ev_dt,
        "depth": abs(float(coords[2] or 0)) if len(coords) > 2 else 0,
        "lat": float(coords[1]),
        "lon": float(coords[0]),
        "usgs_url": f"https://www.seismicportal.eu/eventdetails.html?unid={unid}" if unid else "",
        "map_url": f"https://www.google.com/maps?q={coords[1]},{coords[0]}"
    }

def magnitude_emoji(mag):
    if mag >= 8: return "🔴🔴"
    if mag >= 7: return "🔴"
    if mag >= 6: return "🟠"
    return "🟡"

def send_line(events, group_id):
    lines = [f"🌍 แจ้งเตือนแผ่นดินไหว (≥ {MIN_MAGNITUDE})\n"]
    for i, e in enumerate(events[:10], 1):
        source = e.get("source", "ข้อมูลต้นทาง")
        source_url = e.get("source_url") or e.get("usgs_url", "")
        source_line = f"   🔗 {source}: {source_url}\n" if source_url else ""
        lines.append(
            f"{magnitude_emoji(e['mag'])} [{i}] M{e['mag']} — {e['place']}\n"
            f"   🕐 {e['time']}\n"
            f"   📍 ความลึก {e['depth']:.1f} กม.\n"
            f"   🗺 {e['map_url']}\n"
            f"{source_line}"
        )
    headers = {"Authorization": f"Bearer {LINE_CHANNEL_ACCESS_TOKEN}", "Content-Type": "application/json"}
    message_text = "\n".join(lines)
    resp = requests.post(
        "https://api.line.me/v2/bot/message/push",
        headers=headers,
        json={"to": group_id, "messages": [{"type": "text", "text": message_text}]},
        timeout=15,
    )
    return resp.status_code == 200


def send_email(events):
    now_str = datetime.now(ICT).strftime("%d %b %Y %H:%M ICT")
    sources = " + ".join(sorted({e["source"] for e in events}))
    rows = "".join([f"<tr><td style='text-align:center'>{i+1}</td><td style='text-align:center;font-weight:bold'>M{e['mag']}</td><td>{escape(e['place'])}</td><td style='text-align:center'>{e['time']}</td><td style='text-align:center'>{e['depth']:.1f} กม.</td><td style='text-align:center'><a href='{e['map_url']}'>📍 Map</a></td><td style='text-align:center'><a href='{e['usgs_url']}'>🔗 {e.get('source', 'EMSC')}</a></td></tr>" for i, e in enumerate(events)])
    body = f"<html><body><h2>🌍 รายงานแผ่นดินไหว ≥ {MIN_MAGNITUDE} ({sources})</h2><table border='1' cellpadding='8' cellspacing='0' style='border-collapse:collapse;width:100%'><thead><tr style='background:#2c3e50;color:white'><th>#</th><th>ขนาด</th><th>สถานที่</th><th>เวลา (ICT)</th><th>ความลึก</th><th>แผนที่</th><th>ข้อมูล</th></tr></thead><tbody>{rows}</tbody></table></body></html>"
    msg = MIMEMultipart("alternative"); msg["Subject"] = f"🌍 แจ้งเตือนแผ่นดินไหว | {now_str}"; msg["From"] = EMAIL_SENDER; msg["To"] = ", ".join(EMAIL_RECEIVERS); msg.attach(MIMEText(body, "html", "utf-8"))
    try:
        with smtplib.SMTP(SMTP_SERVER, SMTP_PORT, timeout=20) as server:
            server.starttls(); server.login(EMAIL_SENDER, EMAIL_PASSWORD); refused = server.sendmail(EMAIL_SENDER, EMAIL_RECEIVERS, msg.as_string())
        return not refused
    except (OSError, smtplib.SMTPException):
        return False

def same_event(a, b):
    """Match the same physical event across TMD and EMSC catalogs."""
    if a.get("source") == b.get("source") and a.get("source_id") and b.get("source_id"):
        return a["source_id"] == b["source_id"]
    time_diff = abs((a["event_dt_utc"] - b["event_dt_utc"]).total_seconds()) / 60
    distance = haversine(a["lat"], a["lon"], b["lat"], b["lon"])
    magnitude_diff = abs(float(a["mag"]) - float(b["mag"]))
    return (
        time_diff <= SOURCE_MATCH_TIME_MINUTES
        and distance <= SOURCE_MATCH_DISTANCE_KM
        and magnitude_diff <= SOURCE_MATCH_MAG_DIFF
    )


def find_record(event, history):
    for item in history:
        if event["source"] == item.get("source") and event["source_id"] and event["source_id"] == item.get("source_id"):
            return item
        if item.get("event_time"):
            stored = dict(item)
            stored["event_dt_utc"] = parse_source_time(item["event_time"])
            if stored["event_dt_utc"] and same_event(event, stored):
                return item
        if event["id"] == item.get("legacy_id"):
            return item
    return None


def history_record(event):
    return {
        "fingerprint": "|".join((
            event["event_dt_utc"].strftime("%Y-%m-%dT%H:%M:%S"),
            f"{event['lat']:.3f}",
            f"{event['lon']:.3f}",
        )),
        "event_time": event["event_dt_utc"].isoformat(),
        "lat": event["lat"],
        "lon": event["lon"],
        "mag": event["mag"],
        "source": event["source"],
        "source_id": event["source_id"],
    }


def choose_first_source(events):
    """Collapse cross-source duplicates and keep the earliest published record."""
    chosen = []
    for event in sorted(events, key=lambda item: item["available_at"]):
        match = next((item for item in chosen if same_event(event, item)), None)
        if match is None:
            chosen.append(event)
    return chosen


def read_source(name, fetch):
    for attempt in range(3):
        try:
            return fetch()
        except (requests.RequestException, ET.ParseError, ValueError) as exc:
            print(f"{name} attempt {attempt + 1}: {type(exc).__name__}")
            if attempt < 2:
                time.sleep(2 ** attempt)
    print(f"::warning::{name} unavailable after 3 attempts")
    return None


def collect():
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(read_source, "EMSC", fetch_earthquakes)
        second = pool.submit(read_source, "TMD", fetch_tmd_earthquakes)
        raw, tmd = first.result(), second.result()
    if raw is None and tmd is None:
        raise RuntimeError("Both earthquake sources unavailable")
    emsc = []
    for item in raw or []:
        try:
            event = parse_event(item)
            updated = parse_source_time(item.get("properties", item).get("lastupdate"))
            event.update(source="EMSC", source_id=event["id"], source_url=event["usgs_url"],
                         available_at=updated if updated and updated.tzinfo else event["event_dt_utc"])
            emsc.append(event)
        except (ValueError, TypeError, AttributeError, IndexError, KeyError):
            print("::warning::Skipped invalid EMSC event")
    if raw and not emsc and tmd is None:
        raise RuntimeError("No usable earthquake source")
    return emsc, tmd or []


def deliver(events, history):
    # Store only channel slots in the public history, never group IDs or emails.
    if events and (not LINE_GROUP_IDS or not EMAIL_RECEIVERS):
        raise RuntimeError("Missing notification destinations")
    targets = {f"line-{i}": group for i, group in enumerate(dict.fromkeys(LINE_GROUP_IDS))}
    targets["email"] = None
    pending = []
    for event in events:
        record = find_record(event, history)
        if record is None:
            record = history_record(event)
            record["pending"] = list(targets)
            history.append(record)
        if record.get("pending") and not any(r is record for _, r in pending):
            pending.append((event, record))

    print(f"Events needing delivery: {len(pending)}")
    for key, group in targets.items():
        queue = [(e, r) for e, r in pending if key in r.get("pending", [])]
        for start in range(0, len(queue), 10):
            batch = queue[start:start + 10]
            payload = [e for e, _ in batch]
            try:
                ok = send_line(payload, group) if group else send_email(payload)
            except requests.RequestException:
                ok = False
            if not ok:
                print(f"::error::Delivery failed for {key}")
                continue
            for _, record in batch:
                record["pending"].remove(key)
                if not record["pending"]:
                    del record["pending"]
    return not any(r.get("pending") for _, r in pending)


if __name__ == "__main__":
    print("🔍 [TMD + EMSC] เริ่มการตรวจสอบแผ่นดินไหว...")
    try:
        history = load_history()
        print(f"📚 โหลด history มาแล้ว {len(history)} รายการ")

        emsc_events, tmd_events = collect()
        now_utc = datetime.now(timezone.utc)
        recent_tmd_events = [
            event for event in tmd_events
            if is_recent_tmd_publication(event, now_utc)
        ]
        rejected_tmd_count = len(tmd_events) - len(recent_tmd_events)
        all_events = emsc_events + recent_tmd_events
        print(
            f"📊 EMSC {len(emsc_events)} รายการ | "
            f"TMD RSS {len(tmd_events)} รายการ | "
            f"TMD pubDate ≤ {HOURS_BACK * 60:.0f} นาที {len(recent_tmd_events)} รายการ"
        )
        if rejected_tmd_count:
            print(
                f"🧹 ตัด TMD {rejected_tmd_count} รายการ "
                "เพราะ pubDate เกิน 15 นาที ไม่มีค่า หรือเป็นเวลาในอนาคต"
            )

        recent = [e for e in all_events if (
            e["mag"] >= MIN_MAGNITUDE
            and timedelta(0) <= now_utc - e["event_dt_utc"] <= timedelta(hours=MAX_EVENT_AGE_HOURS)
        )]
        in_area = [e for e in recent if is_target_location(e)]
        selected = choose_first_source(in_area)
        print(f"เหตุที่ผ่านเกณฑ์ {len(selected)} รายการ")
        delivered = deliver(selected, history)
        save_history(history)
        if not delivered:
            raise RuntimeError("Notification delivery incomplete")
    except Exception as e:
        print(f"\n❌ เกิดข้อผิดพลาด: {e}")
        raise
