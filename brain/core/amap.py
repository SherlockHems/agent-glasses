"""高德 Web 服务（可选）：漫游用的「坐标 → 在哪条路 + 附近值得走过去看的地方」。

接口（官方文档 lbs.amap.com/api/webservice）：
- 逆地理编码  GET https://restapi.amap.com/v3/geocode/regeo
    参数：key、location=经度,纬度（≤ 6 位小数）、extensions=all（才带 roads / pois / aois）、radius（0～3000 米，默认 1000）、roadlevel=0
    回包：status "1" 成功；regeocode.addressComponent{province, city, district, township, streetNumber{street, number, direction, distance}}、
          roads[{name, distance, direction, location}]、aois[{name, type, distance（0 = 就在它里面）}]、pois[…]。
          值不存在时回空数组 []（直辖市的 city 就是 []）
- 周边搜索 2.0  GET https://restapi.amap.com/v5/place/around
    参数：key、location=经度,纬度、radius（0～50000，默认 5000）、types（分类码，用 | 分）、sortrule（distance / weight）、page_size（1～25）
    回包：status "1"、infocode "10000"、count、pois[{name, id, parent, location, distance, type, typecode, pname, cityname, adname, address}]
- 坐标系：高德全线是 GCJ-02（国内地图坐标）；手机给的是 WGS-84 → 本地公式 wgs_to_gcj 换算（误差 1～2 米，省一次请求；
  单测对过公开参考值）。高德回的坐标也是 GCJ-02，算方位、距离时两边都用 GCJ-02

key：AMAP_API_KEY（util.load_key：环境变量 → [gemini] key_file），永不打印、不落盘、不进日志（日志只记接口名、耗时、
infocode、坐标 3 位小数）。没有 key → Amap.from_cfg / AmapLocator.from_cfg 回 None，漫游改用手机地址 / 联网搜索（只到区），不报错。
[walk] amap_proxy 空 = 直连。
"""
import collections
import json
import math
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from .util import load_key, log, ssl_context

# 周边搜索默认分类（高德 POI 分类码表）：110000 风景名胜（含公园广场 1101xx、风景名胜 1102xx）、140100 博物馆、140200 展览馆、
# 140400 美术馆、061001 步行街。不合适就改 [walk] amap_types
DEFAULT_TYPES = "110000|140100|140200|140400|061001"
# 这些不算「值得走过去看」：公园里的设施、门、厕所、停车场之类（按名字 / 类型判，分类码可能不全）
_SKIP_NAME = re.compile(r"停车|厕所|卫生间|公厕|出入口|入口|出口|售票|游客中心|服务中心|管理处|东门|西门|南门|北门|[东西南北]\d*号门|正门|侧门|后门")
_SKIP_TYPE = re.compile(r"公园内部设施|停车|厕所")
# 高德这些 infocode 说明 key 本身不能用（无效 / 没权限 / 被回收 / 超日限），本次漫游不再调高德
FATAL_CODES = {"10001", "10002", "10003", "10009", "10012", "10013", "10044"}
DIRS = ("北", "东北", "东", "东南", "南", "西南", "西", "西北")


class AmapError(Exception):
    def __init__(self, msg, infocode=None):
        super().__init__(msg)
        self.infocode = str(infocode) if infocode is not None else None


# ============================================================ 坐标小工具（纯函数）
def out_of_china(lat, lon):
    return not (72.004 <= lon <= 137.8347 and 0.8293 <= lat <= 55.8271)


def wgs_to_gcj(lat, lon):
    """WGS-84（手机 GPS）→ GCJ-02（高德 / 国内地图坐标），公开的近似公式，误差 1～2 米；国外坐标原样返回。
    walk.py 也 import 它。"""
    if out_of_china(lat, lon):
        return lat, lon
    a, ee = 6378245.0, 0.00669342162296594323
    x, y = lon - 105.0, lat - 35.0
    dlat = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
    dlat += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    dlat += (20.0 * math.sin(y * math.pi) + 40.0 * math.sin(y / 3.0 * math.pi)) * 2.0 / 3.0
    dlat += (160.0 * math.sin(y / 12.0 * math.pi) + 320.0 * math.sin(y * math.pi / 30.0)) * 2.0 / 3.0
    dlon = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
    dlon += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    dlon += (20.0 * math.sin(x * math.pi) + 40.0 * math.sin(x / 3.0 * math.pi)) * 2.0 / 3.0
    dlon += (150.0 * math.sin(x / 12.0 * math.pi) + 300.0 * math.sin(x / 30.0 * math.pi)) * 2.0 / 3.0
    rad = lat / 180.0 * math.pi
    magic = 1 - ee * math.sin(rad) ** 2
    sq = math.sqrt(magic)
    dlat = (dlat * 180.0) / ((a * (1 - ee)) / (magic * sq) * math.pi)
    dlon = (dlon * 180.0) / (a / sq * math.cos(rad) * math.pi)
    return lat + dlat, lon + dlon


def haversine_m(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6371000.0 * math.asin(min(1.0, math.sqrt(a)))


def bearing_deg(lat1, lon1, lat2, lon2):
    """从点 1 看点 2 的方位角：0 = 正北，90 = 正东。"""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def dir_cn(deg):
    return DIRS[int(((deg % 360) + 22.5) // 45) % 8]


def fmt_dist(m):
    """米 → 人话：「约 300 米」「约 1.2 公里」（50 米一档，别报得太准：定位本身就偏几十米）。"""
    if m < 1000:
        return f"约 {max(50, int(round(m / 50.0)) * 50)} 米"
    return f"约 {m / 1000:.1f} 公里"


def rel_text(lat1, lon1, lat2, lon2):
    """主人在点 1，地方在点 2 → 「西边约 300 米」；60 米内 →「就在旁边」。两点都用 GCJ-02。"""
    d = haversine_m(lat1, lon1, lat2, lon2)
    if d < 60:
        return "就在旁边"
    return f"{dir_cn(bearing_deg(lat1, lon1, lat2, lon2))}边{fmt_dist(d)}"


def _s(v):
    """高德的值：不存在时回空数组 [] / 空 dict → 空字符串。"""
    if v is None or isinstance(v, (list, dict)):
        return ""
    return str(v).strip()


def _num(v, default=None):
    try:
        return float(_s(v))
    except (TypeError, ValueError):
        return default


def _loc(v):
    """「经度,纬度」→ (纬度, 经度)；解析不了 → None。"""
    m = re.match(r"^\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*$", _s(v))
    return (float(m.group(2)), float(m.group(1))) if m else None


def _fmt_loc(lat, lon):
    return f"{lon:.6f},{lat:.6f}"           # 高德：经度在前，≤ 6 位小数


# ============================================================ 回包解析（纯函数，单测照官方字段构造假回包）
def parse_regeo(d):
    """逆地理回包 → {province, city, district, township, street, road, road_dist, aoi, aoi_type, formatted}。门牌号不要。"""
    rg = d.get("regeocode") or {}
    ac = rg.get("addressComponent") or {}
    sn = ac.get("streetNumber") or {}
    roads = [r for r in (rg.get("roads") or []) if isinstance(r, dict) and _s(r.get("name"))]
    roads.sort(key=lambda r: _num(r.get("distance"), 1e9))
    aois = [a for a in (rg.get("aois") or []) if isinstance(a, dict) and _s(a.get("name"))]
    aois.sort(key=lambda a: _num(a.get("distance"), 1e9))
    inside = [a for a in aois if _num(a.get("distance"), 1e9) <= 0]
    out = {"province": _s(ac.get("province")), "city": _s(ac.get("city")), "district": _s(ac.get("district")),
           "township": _s(ac.get("township")), "street": _s(sn.get("street")),
           "street_dist": _num(sn.get("distance")),
           "road": _s(roads[0].get("name")) if roads else "", "road_dist": _num(roads[0].get("distance")) if roads else None,
           "aoi": _s(inside[0].get("name")) if inside else "", "aoi_type": _s(inside[0].get("type")) if inside else "",
           "formatted": _s(rg.get("formatted_address"))}
    return out


def regeo_text(r):
    """→「某市某区青石路附近」：市（直辖市 city 为空用省）+ 区 + 路名（门牌号那条街，没有就最近的路，再没有就街道）+ 附近。"""
    city = r.get("city") or r.get("province") or ""
    district = r.get("district") or ""
    if district and district == city:
        district = ""
    road = r.get("street") or r.get("road") or ""
    if road and r.get("street") and r.get("road") and (r.get("street_dist") or 0) > 150 and (r.get("road_dist") or 1e9) < 60:
        road = r["road"]                    # 门牌那条街离得远、身边就有条路：说身边那条
    if road:
        return f"{city}{district}{road}附近"
    return f"{city}{district}{r.get('township') or ''}"


def _short_type(t):
    """「风景名胜;公园广场;公园」→「公园」。"""
    parts = [x for x in _s(t).split(";") if x]
    return parts[-1] if parts else ""


def _base_name(name):
    return re.sub(r"[（(][^）)]*[）)]$", "", name).strip()


def parse_around(d, n=6):
    """周边搜索回包 → [{name, what, typecode, glat, glon, dist_m}]：去掉门 / 厕所 / 停车场、子 POI，同名（去括号）只留一个。"""
    out, seen = [], set()
    for p in d.get("pois") or []:
        if not isinstance(p, dict):
            continue
        name = _s(p.get("name"))
        typ = _s(p.get("type"))
        if not name or _SKIP_NAME.search(name) or _SKIP_TYPE.search(typ) or _s(p.get("parent")):
            continue
        base = _base_name(name)
        if not base or base in seen:
            continue
        loc = _loc(p.get("location"))
        if loc is None:
            continue
        seen.add(base)
        out.append({"name": name, "what": _short_type(typ), "typecode": _s(p.get("typecode")), "glat": loc[0], "glon": loc[1],
                    "dist_m": _num(p.get("distance"))})
        if len(out) >= n:
            break
    return out


# ============================================================ HTTP 客户端
class Amap:
    """高德 Web 服务的两个接口（逆地理、周边搜索）。http_fn(url, timeout) → dict 可注入（单测）。key 只在发请求那一刻拼进 URL。"""

    def __init__(self, cfg, key, http_fn=None):
        c = cfg.get("walk") or {}
        self.endpoint = (c.get("amap_endpoint") or "https://restapi.amap.com").rstrip("/")
        self.proxy = c.get("amap_proxy") or ""
        self.timeout = float(c.get("amap_timeout_s", 4))
        self.regeo_radius = int(c.get("amap_regeo_radius_m", 300))
        self.around_radius = int(c.get("amap_around_radius_m", 1200))
        self.types = str(c.get("amap_types") or DEFAULT_TYPES)
        self.sortrule = str(c.get("amap_sortrule") or "weight")
        self.n = int(c.get("nearby_n", 6))
        self._key = key
        self.http_fn = http_fn or self._http
        self.stats = collections.Counter()

    @classmethod
    def from_cfg(cls, cfg, http_fn=None):
        """有 AMAP_API_KEY → Amap；没有 → None（调用方改用手机地址 / 联网搜索）。"""
        c = cfg.get("walk") or {}
        if not c.get("amap", True):
            return None
        try:
            key = load_key(c.get("amap_key_name") or "AMAP_API_KEY",
                           (cfg.get("gemini") or {}).get("key_file"))
        except RuntimeError:
            return None
        return cls(cfg, key, http_fn=http_fn) if key else None

    def _scrub(self, s):
        s = str(s)
        return s.replace(self._key, "***") if self._key else s

    def _http(self, url, timeout):
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": self.proxy, "https": self.proxy} if self.proxy else {}),   # {} = 不读环境变量里的代理
            urllib.request.HTTPSHandler(context=ssl_context()))
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        try:
            with opener.open(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            raise AmapError(f"HTTP {e.code}") from None
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise AmapError(self._scrub(f"{type(e).__name__}: {getattr(e, 'reason', e)}")) from None

    def _get(self, path, params, what):
        q = dict(params, key=self._key, output="JSON")
        url = f"{self.endpoint}{path}?{urllib.parse.urlencode(q)}"
        t0 = time.perf_counter()
        self.stats[what] += 1
        try:
            d = self.http_fn(url, self.timeout)
        except AmapError:
            self.stats[what + "_err"] += 1
            raise
        except Exception as e:  # noqa: BLE001  注入的 http_fn 抛什么都按失败算，消息里去掉 key
            self.stats[what + "_err"] += 1
            raise AmapError(self._scrub(f"{type(e).__name__}: {e}")) from None
        ms = int((time.perf_counter() - t0) * 1000)
        if not isinstance(d, dict) or str(d.get("status")) != "1":
            self.stats[what + "_err"] += 1
            info = _s((d or {}).get("info")) if isinstance(d, dict) else "回包不是 JSON 对象"
            raise AmapError(self._scrub(f"{what} 失败：{info}"), (d or {}).get("infocode") if isinstance(d, dict) else None)
        d["_ms"] = ms
        return d

    def regeo(self, glat, glon):
        """GCJ-02 坐标 → parse_regeo 的 dict（多一个 ms）。"""
        d = self._get("/v3/geocode/regeo", {"location": _fmt_loc(glat, glon), "extensions": "all",
                                             "radius": self.regeo_radius, "roadlevel": 0}, "regeo")
        return dict(parse_regeo(d), ms=d["_ms"])

    def around(self, glat, glon, radius=None, types=None, n=None):
        """GCJ-02 坐标 → (附近列表, 毫秒)。按权重排（热门的在前），多要几个、过滤后留 n 个。"""
        n = int(n or self.n)
        d = self._get("/v5/place/around", {"location": _fmt_loc(glat, glon), "radius": int(radius or self.around_radius),
                                            "types": types or self.types, "sortrule": self.sortrule,
                                            "page_size": min(25, max(10, n * 3)), "page_num": 1}, "around")
        return parse_around(d, n), d["_ms"]


# ============================================================ 带缓存的「坐标 → 位置 + 附近」
class AmapLocator:
    """漫游用：WGS-84 坐标 → {text「某市某区某路附近」, items 附近列表（带 GCJ 坐标，方位距离由调用方按主人当前位置现算）, …}。
    - 离上次逆地理的点 ≥ regeo_move_m（150 米）才重查逆地理，离上次周边搜索的点 ≥ around_move_m（400 米）才重查周边
    - 查过的点记在内存（regeo 50 米内、周边 150 米内直接用），来回走不重复花次数；不写盘（不留主人的轨迹）
    - 失败：retry_s（30 秒）内不再试，lookup 回 None → 调用方这段时间改用手机地址 / 联网搜索；key 无效 / 没权限 / 超日限 → 本次不再用高德
    lookup 在 PhonePlace 的后台线程里跑，不阻塞回话。"""

    def __init__(self, amap, cfg, clock=time.time, log_fn=None):
        c = cfg.get("walk") or {}
        self.amap, self.clock, self.log_fn = amap, clock, log_fn
        self.regeo_move_m = float(c.get("amap_regeo_move_m", 150))
        self.around_move_m = float(c.get("amap_around_move_m", 400))
        self.retry_s = float(c.get("amap_retry_s", 30))
        self.keep_m = float(c.get("loc_keep_m", 1000))
        self.lock = threading.Lock()
        self.reg = None             # {"lat", "lon"（GCJ）, "r": parse_regeo, "text"}
        self.near = None            # {"lat", "lon", "items"}
        self.reg_cache = collections.deque(maxlen=64)
        self.near_cache = collections.deque(maxlen=32)
        self.fail_t = None
        self.dead = None
        self.stats = collections.Counter()

    @classmethod
    def from_cfg(cls, cfg, clock=time.time, log_fn=None, http_fn=None):
        a = Amap.from_cfg(cfg, http_fn=http_fn)
        return cls(a, cfg, clock=clock, log_fn=log_fn) if a is not None else None

    @property
    def usable(self):
        return self.dead is None

    def _log(self, **kw):
        if self.log_fn is not None:
            try:
                self.log_fn("amap", **kw)
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _near(cache, glat, glon, within):
        best = None
        for x in cache:
            d = haversine_m(x["lat"], x["lon"], glat, glon)
            if d <= within and (best is None or d < best[0]):
                best = (d, x)
        return best[1] if best else None

    def _fail(self, what, e, glat, glon):
        self.stats[what + "_fail"] += 1
        self.fail_t = self.clock()
        code = getattr(e, "infocode", None)
        if code in FATAL_CODES:
            self.dead = f"高德 {what} infocode={code}：{e}"
            log.warning("漫游定位：高德不可用（%s），本次改用手机地址 / 联网搜索（只到区）", self.dead)
        else:
            log.info("漫游定位：高德 %s 失败（%s），%d 秒内改用手机地址 / 联网搜索", what, e, int(self.retry_s))
        self._log(what=what, ok=False, infocode=code, err=str(e)[:160], lat=round(glat, 3), lon=round(glon, 3))

    def lookup(self, lat, lon, now=None):
        """WGS-84 → {"text", "items", "glat", "glon", "aoi", "regeo_new", "around_new"}；
        高德不可用 / 第一次逆地理就失败 / 离上次查到地名的点超过 keep_m 又查不了 → None（调用方改用手机地址 / 联网搜索）。
        逆地理失败但走得不远：先沿用旧路名；周边失败：沿用旧列表（没有就空），retry_s 后再试。"""
        if self.dead:
            return None
        now = self.clock() if now is None else now
        glat, glon = wgs_to_gcj(lat, lon)
        with self.lock:
            reg, near = self.reg, self.near
        d_reg = haversine_m(reg["lat"], reg["lon"], glat, glon) if reg else None
        need_reg = reg is None or d_reg >= self.regeo_move_m
        need_near = near is None or haversine_m(near["lat"], near["lon"], glat, glon) >= self.around_move_m
        recent_fail = self.fail_t is not None and now - self.fail_t < self.retry_s
        reg_new = near_new = failed = False
        if need_reg:
            hit = self._near(self.reg_cache, glat, glon, 50)
            if hit is not None:
                reg = hit
                self.stats["regeo_cache"] += 1
            elif not recent_fail:
                try:
                    r = self.amap.regeo(glat, glon)
                    text = regeo_text(r)
                    if not text:
                        raise AmapError("回包里没有市 / 区 / 路名")
                    reg = {"lat": glat, "lon": glon, "r": r, "text": text}
                    self.reg_cache.append(reg)
                    reg_new = True
                    self.stats["regeo"] += 1
                    self._log(what="regeo", ok=True, ms=r.get("ms"), text=text, aoi=r.get("aoi") or None,
                              lat=round(glat, 3), lon=round(glon, 3))
                except AmapError as e:
                    self._fail("regeo", e, glat, glon)
                    failed = True
                    if self.dead:
                        return None
            if not reg_new and hit is None and d_reg is not None and d_reg > self.keep_m:
                return None                         # 旧路名离这儿太远了，不能再用
            if reg is None:
                return None
        if need_near:
            hit = self._near(self.near_cache, glat, glon, 150)
            if hit is not None:
                near = hit
                self.stats["around_cache"] += 1
            elif not (recent_fail or failed):
                try:
                    items, ms = self.amap.around(glat, glon)
                    near = {"lat": glat, "lon": glon, "items": items}
                    self.near_cache.append(near)
                    near_new = True
                    self.stats["around"] += 1
                    self._log(what="around", ok=True, ms=ms, n=len(items), names=[x["name"] for x in items],
                              lat=round(glat, 3), lon=round(glon, 3))
                except AmapError as e:
                    self._fail("around", e, glat, glon)
                    failed = True
                    if self.dead:
                        return None
        with self.lock:
            self.reg = reg
            if near is not None:
                self.near = near
        if not failed and (reg_new or near_new):
            self.fail_t = None
        return {"text": reg["text"], "items": [dict(x) for x in (near or {}).get("items") or []], "glat": glat, "glon": glon,
                "aoi": reg["r"].get("aoi") or "", "regeo_new": reg_new, "around_new": near_new}

    def snapshot(self):
        return dict(self.stats, dead=self.dead, amap=dict(self.amap.stats) if self.amap is not None else None)


def describe_items(items, glat=None, glon=None):
    """附近列表 → [{name, what, dist}]：有主人当前 GCJ 坐标就按它现算「西边约 300 米」，没有就用高德回的直线距离。"""
    out = []
    for x in items or []:
        dist = x.get("dist") or ""
        if glat is not None and x.get("glat") is not None:
            dist = rel_text(glat, glon, x["glat"], x["glon"])
        elif x.get("dist_m") is not None and not dist:
            dist = fmt_dist(float(x["dist_m"]))
        out.append({"name": x["name"], "what": x.get("what") or "", "dist": dist})
    return out
