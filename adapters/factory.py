"""Fábrica de adaptadores de brazos a partir de config.yaml."""
from __future__ import annotations

from adapters.arm_esp32_serial import Esp32SerialArmAdapter
from adapters.arm_esp32_tcp import Esp32TcpArmAdapter
from adapters.arm_esp32_ws import Esp32WsArmAdapter
from adapters.arm_flutter_http import FlutterHttpArmAdapter
from adapters.arm_mock import MockArmAdapter
from adapters.base import ArmAdapter
from config import ArmConfigEntry
from core.protocol import ColorSide
from kinematics.fk_ik_service import KinematicsHub


def build_arm_adapter(color: ColorSide, cfg: ArmConfigEntry, kinematics: KinematicsHub) -> ArmAdapter:
    if cfg.adapter == "flutter_http":
        return FlutterHttpArmAdapter(color, cfg, kinematics)
    if cfg.adapter == "esp32_ws":
        return Esp32WsArmAdapter(color, cfg, kinematics)
    if cfg.adapter == "esp32_serial":
        return Esp32SerialArmAdapter(color, cfg, kinematics)
    if cfg.adapter == "esp32_tcp":
        return Esp32TcpArmAdapter(color, cfg, kinematics)
    return MockArmAdapter(color, cfg, kinematics)
