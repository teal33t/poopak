"""
Configuration module for the web crawler application.

This module provides centralized configuration management using environment
variables with sensible defaults.
"""

import os
from typing import Dict
from urllib.parse import quote


class Settings:
    """
    Centralized configuration settings for the application.

    All configuration values are loaded from environment variables with
    sensible defaults for development.
    """

    # Redis Configuration
    REDIS_HOST: str = os.getenv("REDIS_HOST", "redis")
    REDIS_PORT: int = int(os.getenv("REDIS_PORT", "6379"))
    REDIS_DB_PANEL: int = int(os.getenv("REDIS_DB_PANEL", "0"))
    REDIS_DB_APP: int = int(os.getenv("REDIS_DB_APP", "1"))
    REDIS_DB_DETECTOR: int = int(os.getenv("REDIS_DB_DETECTOR", "2"))
    REDIS_DB_CRAWLER: int = int(os.getenv("REDIS_DB_CRAWLER", "3"))

    # MongoDB Configuration
    MONGODB_HOST: str = os.getenv("MONGODB_HOST", "mongodb")
    MONGODB_PORT: int = int(os.getenv("MONGODB_PORT", "27017"))
    MONGODB_USERNAME: str = os.getenv("MONGODB_USERNAME", os.getenv("MONGO_ROOT_USER", "admin"))
    MONGODB_PASSWORD: str = os.getenv("MONGODB_PASSWORD", os.getenv("MONGO_ROOT_PASSWORD", "123qwe"))
    MONGODB_DATABASE: str = os.getenv("MONGODB_DATABASE", "crawler")
    REDIS_PASSWORD: str = os.getenv("REDIS_PASSWORD", "")

    # Flask Application Configuration
    SECRET_KEY: str = os.getenv("SECRET_KEY", "change-this-to-a-random-secret-key")
    WTF_CSRF_ENABLED: bool = os.getenv("WTF_CSRF_ENABLED", "True").lower() == "true"
    SESSION_TYPE: str = os.getenv("SESSION_TYPE", "filesystem")

    # Captcha Configuration
    CAPTCHA_ENABLE: bool = os.getenv("CAPTCHA_ENABLE", "True").lower() == "true"
    CAPTCHA_LENGTH: int = int(os.getenv("CAPTCHA_LENGTH", "4"))

    # File Upload Directories
    SEED_UPLOAD_DIR: str = os.getenv("SEED_UPLOAD_DIR", "/application/files/seeds/")
    SCREENSHOT_UPLOAD_DIR: str = os.getenv("SCREENSHOT_UPLOAD_DIR", "/application/files/screenshots/")
    EXIF_PATH: str = os.getenv("EXIF_PATH", "/application/files/exif/")
    ARCHIVE_UPLOAD_DIR: str = os.getenv("ARCHIVE_UPLOAD_DIR", "/application/files/archives/")

    # External Services
    SPACY_SERVER_URL: str = os.getenv("SPACY_SERVER_URL", "http://spacy:8000/dep/")
    TOR_POOL_URL: str = os.getenv("TOR_POOL_URL", "torpool")
    TOR_POOL_PORT: int = int(os.getenv("TOR_POOL_PORT", "5566"))
    TOR_CONTROL_HOST: str = os.getenv("TOR_CONTROL_HOST", "torpool")
    TOR_CONTROL_PORT: int = int(os.getenv("TOR_CONTROL_PORT", "9051"))
    TOR_CONTROL_PASSWORD: str = os.getenv("TOR_CONTROL_PASSWORD", "")

    # Pagination
    ITEMS_PER_PAGE: int = int(os.getenv("ITEMS_PER_PAGE", "20"))

    # Localhost mode (for development)
    LOCALHOST: bool = os.getenv("LOCALHOST", "False").lower() == "true"

    # Error Tracking Configuration
    ERROR_TRACKING_ENABLED: bool = os.getenv("ERROR_TRACKING_ENABLED", "False").lower() == "true"
    SENTRY_DSN: str = os.getenv("SENTRY_DSN", "")
    SENTRY_TRACES_SAMPLE_RATE: float = float(os.getenv("SENTRY_TRACES_SAMPLE_RATE", "0.1"))
    ENVIRONMENT: str = os.getenv("ENVIRONMENT", os.getenv("FLASK_ENV", "development"))
    APP_VERSION: str = os.getenv("APP_VERSION", "1.0.0")

    # Crawl engine. Limits are environment-driven so a larger host only needs
    # new values, not code changes.
    BATCH_SLICE_SECONDS: int = int(os.getenv("BATCH_SLICE_SECONDS", "240"))
    STALE_SLICE_SECONDS: int = int(os.getenv("STALE_SLICE_SECONDS", "600"))
    DISK_MIN_FREE_GB: float = float(os.getenv("DISK_MIN_FREE_GB", "2"))
    DISK_SCREENSHOT_MIN_FREE_GB: float = float(os.getenv("DISK_SCREENSHOT_MIN_FREE_GB", "4"))
    ALERT_WEBHOOK_URL: str = os.getenv("ALERT_WEBHOOK_URL", "")
    ALERT_TELEGRAM_BOT_TOKEN: str = os.getenv("ALERT_TELEGRAM_BOT_TOKEN", "")
    ALERT_TELEGRAM_CHAT_ID: str = os.getenv("ALERT_TELEGRAM_CHAT_ID", "")
    ALERT_EMAIL_RESEND_KEY: str = os.getenv("ALERT_EMAIL_RESEND_KEY", "")
    ALERT_EMAIL_FROM: str = os.getenv("ALERT_EMAIL_FROM", "")
    ALERT_EMAIL_TO: str = os.getenv("ALERT_EMAIL_TO", "")
    PUBLIC_BASE_URL: str = os.getenv("PUBLIC_BASE_URL", "")
    CRAWL_WORKER_ID: str = os.getenv("CRAWL_WORKER_ID", os.getenv("HOSTNAME", "crawler-worker"))
    PLAYWRIGHT_ENABLED: bool = os.getenv("PLAYWRIGHT_ENABLED", "true").lower() == "true"
    SCHEDULER_TICK_SECONDS: int = int(os.getenv("SCHEDULER_TICK_SECONDS", "20"))

    # Elasticsearch Configuration
    ELASTICSEARCH_ENABLED: bool = os.getenv("ELASTICSEARCH_ENABLED", "true").lower() == "true"
    ELASTICSEARCH_HOSTS: str = os.getenv("ELASTICSEARCH_HOSTS", "http://elasticsearch:9200")
    ELASTICSEARCH_INDEX: str = os.getenv("ELASTICSEARCH_INDEX", "onion_documents")
    ELASTICSEARCH_TIMEOUT: int = int(os.getenv("ELASTICSEARCH_TIMEOUT", "30"))

    @property
    def mongodb_uri(self) -> str:
        """
        Construct MongoDB connection URI.

        Returns:
            MongoDB connection string
        """
        return (
            f"mongodb://{self.MONGODB_USERNAME}:{self.MONGODB_PASSWORD}"
            f"@{self.MONGODB_HOST}:{self.MONGODB_PORT}/{self.MONGODB_DATABASE}"
        )

    @property
    def redis_uri(self) -> str:
        """
        Construct Redis connection URI.

        Returns:
            Redis connection string
        """
        credentials = f":{quote(self.REDIS_PASSWORD, safe='')}@" if self.REDIS_PASSWORD else ""
        return f"redis://{credentials}{self.REDIS_HOST}:{self.REDIS_PORT}"

    @property
    def upload_directories(self) -> Dict[str, str]:
        """
        Get all upload directory paths.

        Returns:
            Dictionary of upload directory paths
        """
        return {"seeds": self.SEED_UPLOAD_DIR, "screenshots": self.SCREENSHOT_UPLOAD_DIR, "exif": self.EXIF_PATH, "archives": self.ARCHIVE_UPLOAD_DIR}

    def get_exif_save_path(self, filename: str, ext: str) -> str:
        """
        Construct EXIF file save path.

        Args:
            filename: Base filename
            ext: File extension

        Returns:
            Full path for EXIF file
        """
        return f"{self.EXIF_PATH}{filename}{ext}"


# Create a default settings instance
settings = Settings()
