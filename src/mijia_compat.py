"""mijiaAPI 适配层：把对第三方库（含私有方法）的依赖收在一处。

扫码登录走的是库的私有方法 `_get_qr_login_data` / `_complete_qr_login`，
上游改个签名就会崩。业务代码一律经由本模块调用，升级 mijiaAPI 时只需要
回归本文件与 tests/test_mijia_compat.py，不用全局搜索私有方法名。
"""
from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger(__name__)

# 耗材接口路径：库的 get_consumable_items() 只取第一个状态分组，要走底层请求补全
_CONSUMABLE_URI = "/v2/home/standard_consumable_items"

# 版本不匹配时的统一提示：requirements.txt 里锁的是 5.0.x
_VERSION_HINT = (
    "当前 mijiaAPI 版本不支持扫码登录（缺少 {name}），"
    "请把 requirements.txt 里的 mijiaAPI 固定为 5.0.x 后重建镜像"
)


def open_api(auth_file: str) -> Any:
    """构造库实例；缺依赖或认证文件损坏时给出可操作的错误。"""
    try:
        from mijiaAPI import mijiaAPI
    except ImportError as exc:  # pragma: no cover - 依赖缺失只在部署环境出现
        raise RuntimeError(
            "缺少 mijiaAPI 依赖，请在容器中执行 pip install mijiaAPI 或重建镜像"
        ) from exc
    try:
        return mijiaAPI(str(auth_file))
    except ValueError as exc:
        raise RuntimeError(
            f"认证文件格式损坏（{auth_file}），请在后台重新扫码登录：{exc}"
        ) from exc


def qr_start(api: Any) -> dict:
    """拿到二维码数据（库的私有方法，失败时提示版本）。"""
    fn = getattr(api, "_get_qr_login_data", None)
    if fn is None:
        raise RuntimeError(_VERSION_HINT.format(name="_get_qr_login_data"))
    data = fn()
    if not isinstance(data, dict):
        raise RuntimeError("mijiaAPI 返回的二维码数据格式异常（不是 dict）")
    return data


def qr_finish(api: Any, data: dict) -> None:
    """等待扫码完成并写回库实例的 auth_data（私有方法）。"""
    fn = getattr(api, "_complete_qr_login", None)
    if fn is None:
        raise RuntimeError(_VERSION_HINT.format(name="_complete_qr_login"))
    fn(data)


def refresh(api: Any) -> None:
    """免扫码续期：库内部用 passToken 换 serviceToken。"""
    api.check_new_msg(refresh_token=True)


def list_devices(api: Any) -> list:
    return list(api.get_devices_list() or [])


def list_shared_devices(api: Any) -> list:
    return list(api.get_shared_devices_list() or [])


def list_consumables(api: Any) -> list:
    """拉取全部耗材/电池项，跨所有家庭、所有状态分组。

    库的 ``get_consumable_items()`` 内部只取 ``ret["items"][0]["consumes_data"]``，
    即第一个状态分组。米家把结果按状态分成多组（未知/充足/不足/耗尽），
    "耗材未知"排在第一组时，后面整组充足的电池和滤芯就被丢掉了——表现就是
    米家 App 有二十项、本服务只剩两项。这里走底层请求遍历所有分组补全。

    底层私有方法缺失时退回库的公开方法，避免升级 mijiaAPI 后彻底不可用。
    """
    request = getattr(api, "_request", None)
    owner = getattr(api, "_get_home_owner", None)
    if not (callable(request) and callable(owner)):
        log.warning("mijiaAPI 缺少底层请求能力，耗材可能不完整（只取第一组）")
        return list(api.get_consumable_items() or [])

    out: list[dict] = []
    for home in api.get_homes_list() or []:
        if not isinstance(home, dict):
            continue
        home_id = str(home.get("id") or "")
        if not home_id:
            continue
        try:
            owner_id = owner(home_id)
            ret = request(_CONSUMABLE_URI, {
                "home_id": int(home_id),
                "owner_id": owner_id,
                "filter_ignore": True,
            })
        except Exception as exc:
            # 单个家庭失败不影响其它家庭，也能返回部分结果
            log.warning("拉取家庭 %s 的耗材失败：%s", home_id, exc)
            continue
        if not isinstance(ret, dict):
            continue
        groups = ret.get("items")
        if not isinstance(groups, list):
            continue
        for group in groups:
            if not isinstance(group, dict):
                continue
            consumes = group.get("consumes_data")
            if not isinstance(consumes, list):
                continue
            for raw in consumes:
                if not isinstance(raw, dict):
                    continue
                item = dict(raw)
                # 与库行为一致：单耗材时把 list 折成 dict，简化调用方解析
                details = item.get("details")
                if isinstance(details, list) and len(details) == 1:
                    item["details"] = details[0]
                item["home_id"] = home_id
                out.append(item)
    return out


def room_map(api: Any) -> dict[str, str]:
    """did -> 房间名。

    设备列表接口不返回 room_name；房间归属要单独查
    `/v2/homeroom/gethome_merged`（库把它包装成 get_homes_list），
    返回的 roomlist[].dids 才是 did 到房间的映射。
    """
    mapping: dict[str, str] = {}
    for home in api.get_homes_list() or []:
        for room in (home.get("roomlist") or []):
            name = str(room.get("name") or "").strip()
            if not name:
                continue
            for did in (room.get("dids") or []):
                mapping[str(did)] = name
    return mapping


def missing_capabilities(api_cls: Any) -> list[str]:
    """当前库缺少的扫码私有方法，供升级回归与排障使用。"""
    return [name for name in ("_get_qr_login_data", "_complete_qr_login")
            if not hasattr(api_cls, name)]
