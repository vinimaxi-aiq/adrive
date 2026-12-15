# Copyright (C) 2026 Lenovo
# All Rights Reserved.
# Lenovo Confidential Restricted.

"""UIAutomator XML inspection and consent approval over ADB Farm /exec."""

import logging
import re
import time
from typing import Optional
from urllib.parse import quote
import xml.etree.ElementTree as ET

import requests

BOUNDS_RE = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")
RELAY_BOOTSTRAP_COMPONENT = "com.lenovo.qira.adapter.relay/.RelayBootstrapActivity"


class FarmExecForbidden(RuntimeError):
    """Raised when the current Farm session does not own /exec for the device."""


def farm_login(farm_url: str, farm_api_key: str, insecure: bool = False) -> requests.Session:
    session = requests.Session()
    session.max_redirects = 0
    session.verify = not insecure
    resp = session.post(
        f"{farm_url.rstrip('/')}/api/login",
        json={"api_key": farm_api_key},
        timeout=30,
        allow_redirects=False,
    )
    resp.raise_for_status()
    return session


def farm_exec(session: requests.Session, farm_url: str, device_id: str, command: str) -> str:
    url = f"{farm_url.rstrip('/')}/api/devices/{quote(device_id, safe='')}/exec"
    resp = session.post(url, json={"command": command}, timeout=30, allow_redirects=False)
    if resp.status_code == 403:
        raise FarmExecForbidden(f"Farm /exec forbidden for device_id={device_id}")
    resp.raise_for_status()
    data = resp.json() if resp.content else {}
    return str(data.get("stdout") or data.get("output") or data.get("result") or "")


def parse_bounds(bounds_str: str) -> Optional[tuple[int, int]]:
    match = BOUNDS_RE.fullmatch(bounds_str.strip())
    if not match:
        return None
    x1, y1, x2, y2 = map(int, match.groups())
    if x2 <= x1 or y2 <= y1:
        return None
    return (x1 + x2) // 2, (y1 + y2) // 2


def parse_ui_nodes(xml_text: str) -> list[dict]:
    if not xml_text or "<" not in xml_text or ">" not in xml_text:
        return []
    sliced = xml_text[xml_text.find("<"): xml_text.rfind(">") + 1]
    try:
        root = ET.fromstring(sliced)
    except ET.ParseError:
        return []
    nodes: list[dict] = []
    for elem in root.iter("node"):
        nodes.append(
            {
                "text": (elem.attrib.get("text") or "").strip(),
                "desc": (elem.attrib.get("content-desc") or "").strip(),
                "resource_id": (elem.attrib.get("resource-id") or "").strip(),
                "checkable": elem.attrib.get("checkable") == "true",
                "checked": elem.attrib.get("checked") == "true",
                "clickable": elem.attrib.get("clickable") == "true",
                "enabled": elem.attrib.get("enabled", "true") == "true",
                "bounds": elem.attrib.get("bounds") or "",
            }
        )
    return nodes


def raise_consent_surface(session: requests.Session, farm_url: str, device_id: str) -> None:
    farm_exec(
        session,
        farm_url,
        device_id,
        f"am start -n {RELAY_BOOTSTRAP_COMPONENT} --es dialog_mode consent",
    )


def dump_ui_nodes(session: requests.Session, farm_url: str, device_id: str) -> list[dict]:
    raw = farm_exec(
        session,
        farm_url,
        device_id,
        "uiautomator dump /sdcard/_qira_consent.xml >/dev/null 2>&1; "
        "cat /sdcard/_qira_consent.xml; rm -f /sdcard/_qira_consent.xml",
    )
    return parse_ui_nodes(raw)


def _all_text(nodes: list[dict]) -> str:
    return "\n".join(part for n in nodes for part in (n["text"], n["desc"]) if part)


def _find_button_center(nodes: list[dict], label: str) -> Optional[tuple[int, int]]:
    target = label.strip().casefold()
    for node in nodes:
        if not node["enabled"]:
            continue
        if node["text"].casefold() == target or node["desc"].casefold() == target:
            center = parse_bounds(node["bounds"])
            if center is not None:
                return center
    return None


def _tap(session: requests.Session, farm_url: str, device_id: str, xy: tuple[int, int]) -> None:
    farm_exec(session, farm_url, device_id, f"input tap {xy[0]} {xy[1]}")


def approve_pairing_prompt(
    session: requests.Session,
    farm_url: str,
    device_id: str,
    expected_pin: Optional[str],
    logger: logging.Logger,
) -> bool:
    if not expected_pin:
        logger.warning("No pairing PIN available for in-memory verification; skipping auto-approve.")
        return False

    nodes = dump_ui_nodes(session, farm_url, device_id)
    joined = _all_text(nodes)
    if "Permissions request" not in joined:
        raise_consent_surface(session, farm_url, device_id)
        time.sleep(0.8)
        nodes = dump_ui_nodes(session, farm_url, device_id)
        joined = _all_text(nodes)

    if "Permissions request" not in joined or "Connect to Qira" not in joined:
        return False
    if expected_pin not in joined:
        logger.warning("Pairing dialog visible but PIN did not match; refusing to auto-approve.")
        return False

    done_xy = _find_button_center(nodes, "Done")
    if done_xy is None:
        return False

    _tap(session, farm_url, device_id, done_xy)
    logger.info("Approved Qira Adapter pairing prompt via Farm /exec.")
    return True


def approve_capability_prompt(
    session: requests.Session,
    farm_url: str,
    device_id: str,
    logger: logging.Logger,
) -> bool:
    nodes = dump_ui_nodes(session, farm_url, device_id)
    joined = _all_text(nodes)
    if "Permissions request" not in joined:
        raise_consent_surface(session, farm_url, device_id)
        time.sleep(0.8)
        nodes = dump_ui_nodes(session, farm_url, device_id)
        joined = _all_text(nodes)

    if "Permissions request" not in joined or "Connect to Qira" in joined:
        return False

    all_toggle = next(
        (
            n for n in nodes
            if n["checkable"] and not n["checked"] and (
                n["text"].casefold() == "all" or n["desc"].casefold() == "all"
            )
        ),
        None,
    )
    if all_toggle is not None:
        toggle_xy = parse_bounds(all_toggle["bounds"])
        if toggle_xy is not None:
            _tap(session, farm_url, device_id, toggle_xy)
            time.sleep(0.4)
            nodes = dump_ui_nodes(session, farm_url, device_id)

    done_xy = _find_button_center(nodes, "Done")
    if done_xy is None:
        return False

    _tap(session, farm_url, device_id, done_xy)
    logger.info("Approved Qira capability consent prompt via Farm /exec.")
    return True
