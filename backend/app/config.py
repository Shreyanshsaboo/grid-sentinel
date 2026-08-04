"""Runtime configuration. Every value has a safe default so that
`docker compose up` works with an empty .env."""

from __future__ import annotations

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # --- infrastructure ---
    database_url: str = "sqlite+aiosqlite:///./data/grid.db"
    data_dir: Path = REPO_ROOT / "data"
    static_dir: Path = REPO_ROOT / "static"
    log_level: str = "INFO"

    # --- seeding ---
    seed_on_startup: bool = True
    regenerate_network: bool = False   # rebuild the CSVs instead of using the committed ones

    # --- detection engine ---
    detection_interval_s: float = 3.0
    # A dark region must persist this long before it becomes a ticket. Momentary
    # dips and auto-recloser operations clear well inside this window.
    debounce_s: float = 40.0
    # Large outages skip most of the debounce: 30 poles do not go dark by accident.
    debounce_large_s: float = 12.0
    debounce_large_poles: int = 25
    # A device is "silent" after this long with no message. Heartbeat is 15 min
    # +- 45 s, so this is two missed heartbeats plus jitter.
    silence_threshold_s: float = 1900.0
    # Dark-region clustering radius (metres) used only where topology is inferred.
    cluster_radius_m: float = 55.0
    # Restoration: this share of the monitored dark poles must report live.
    restore_fraction: float = 0.85
    restore_hold_s: float = 30.0
    # Scheduled outages routinely overrun; do not raise a ticket inside this grace.
    scheduled_overrun_grace_s: float = 2400.0

    # --- ingest ---
    ingest_queue_max: int = 200_000
    ingest_flush_ms: int = 250
    ingest_flush_rows: int = 1000
    telemetry_retention_rows: int = 2_000_000
    stale_message_max_age_s: float = 21_600.0   # 6 h of device retries

    # --- AI feature ---
    anthropic_api_key: str = ""
    anthropic_model: str = "claude-haiku-4-5-20251001"
    ai_timeout_s: float = 12.0
    ai_max_output_tokens: int = 700

    # --- simulator ---
    simulator_enabled: bool = True
    sim_power_lost_success: float = 0.70   # dying-gasp delivery rate
    sim_duplicate_rate: float = 0.04
    sim_reorder_rate: float = 0.15
    sim_clock_skew_s: float = 90.0
    sim_offline_fleet_fraction: float = 0.04

    operator_name: str = "Control Room Operator"


settings = Settings()
