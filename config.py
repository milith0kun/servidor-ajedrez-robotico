"""Carga y validación de la configuración del servidor central."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Literal, Optional

import yaml
from pydantic import BaseModel, Field


class ServerSettings(BaseModel):
    host: str = "0.0.0.0"
    port: int = 8000
    log_level: str = "info"


class GameSettings(BaseModel):
    id_partida: str = "P1"
    board_mode: Literal["shared_board", "two_boards"] = "shared_board"
    game_mode: Literal[
        "robot_vs_robot",
        "human_vs_robot_white",
        "human_vs_robot_black",
        "manual",
    ] = "robot_vs_robot"
    verify_after_arm_move: bool = True
    strict_verify: bool = False
    verify_timeout_s: float = 15.0
    auto_play_on_start: bool = False
    auto_play_turn_delay_s: float = 2.5
    vision_driven_only: bool = False
    stockfish_path: Optional[str] = "../entrega_v2/tools/stockfish/stockfish.exe"
    stockfish_time_s: float = 0.3


class VisionNodeConfig(BaseModel):
    pc_ip: str = "127.0.0.1"
    esp32_cam_ip: str = "192.168.50.21"
    capture_url: str = "http://192.168.50.21/capture"


class ArmConfigEntry(BaseModel):
    name: str
    adapter: Literal["mock", "flutter_http", "esp32_ws", "esp32_serial", "esp32_tcp"] = "mock"
    kinematics_mode: Literal["hybrid", "central_ik"] = "hybrid"
    kinematics_profile: Literal["brazo_app_planar", "brazo_dh_6dof"] = "brazo_app_planar"
    # Flutter HTTP
    base_url: str = "http://192.168.50.31:8080"
    token: str = ""
    # ESP32 WebSocket
    ws_url: str = "ws://192.168.50.32:80/ws"
    move_mode: Literal["all", "seq"] = "all"
    auto_home_after_move: bool = True
    # ESP32 Serial (Plan B)
    serial_port: str = "COM6"
    baudrate: int = 115200
    native_usb: bool = False
    # ESP32 TCP directo
    tcp_host: str = "192.168.50.31"
    tcp_port: int = 5000
    tcp_protocol: Literal["raw_angles", "protocolo_brazo"] = "raw_angles"
    # Generales
    timeout_s: float = 180.0
    promo_source: Optional[list[float]] = None


class SpectatorSettings(BaseModel):
    enabled: bool = True
    host: str = "127.0.0.1"
    port: int = 45454
    heartbeat_interval_s: float = 10.0


class AppConfig(BaseModel):
    server: ServerSettings = Field(default_factory=ServerSettings)
    game: GameSettings = Field(default_factory=GameSettings)
    vision_nodes: dict[str, VisionNodeConfig] = Field(
        default_factory=lambda: {
            "blancas": VisionNodeConfig(
                pc_ip="192.168.50.11",
                esp32_cam_ip="192.168.50.21",
                capture_url="http://192.168.50.21/capture",
            ),
            "negras": VisionNodeConfig(
                pc_ip="192.168.50.12",
                esp32_cam_ip="192.168.50.22",
                capture_url="http://192.168.50.22/capture",
            ),
        }
    )
    arms: dict[str, ArmConfigEntry] = Field(
        default_factory=lambda: {
            "blancas": ArmConfigEntry(
                name="Brazo Blancas (Grupo App)",
                adapter="mock",
                kinematics_profile="brazo_app_planar",
            ),
            "negras": ArmConfigEntry(
                name="Brazo Negras (ESP32-CAM + PCA9685)",
                adapter="mock",
                kinematics_profile="brazo_dh_6dof",
            ),
        }
    )
    spectator: SpectatorSettings = Field(default_factory=SpectatorSettings)


BASE_DIR = Path(__file__).resolve().parent


def load_config(path: Optional[Path | str] = None) -> AppConfig:
    cfg_path = Path(path) if path else BASE_DIR / "config.yaml"
    if not cfg_path.exists():
        return AppConfig()
    with cfg_path.open("r", encoding="utf-8") as fh:
        raw: dict[str, Any] = yaml.safe_load(fh) or {}
    return AppConfig.model_validate(raw)
